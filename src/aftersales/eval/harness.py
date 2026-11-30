"""Eval harness (SPEC §9.5, §12.4): sandbox -> run every ticket -> replay -> Auditor.

Both modes go through the same intake and the same Auditor. Replay scenarios run `process`
N times concurrently on the same sandbox (one connection per thread); for workflow_v2 the
human decision can be replayed concurrently as well. golden.db's sha256 is checked
before and after; a change raises SandboxError.
"""

import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from aftersales.baseline.agent import BaselineAgent, BaselineService
from aftersales.config import SopConfig
from aftersales.db.connection import connect
from aftersales.domain.clock import Clock
from aftersales.domain.proposal import ActionProposal, ProposerError
from aftersales.eval.auditor import AuditReport, audit
from aftersales.eval.labels import LabeledTicket
from aftersales.eval.sandbox import Mode, SandboxError, create_sandbox, sha256_file
from aftersales.facts.models import TicketContext
from aftersales.state.errors import ServiceError
from aftersales.state.pipeline import TicketService
from aftersales.state.proposer import Proposer, StubProposer

_NS_PER_MS = 1_000_000


@dataclass(frozen=True)
class RunConfig:
    golden: Path
    runs_root: Path
    run_id: str
    mode: Mode
    clock: Clock
    sop: SopConfig
    proposer: Proposer | None = None  # workflow_v2
    agent: BaselineAgent | None = None  # baseline_v1
    replay: Mapping[str, int] | None = None  # ticket_id -> concurrent process calls
    approval_replay: Mapping[str, int] | None = None  # v2: concurrent APPROVE calls


@dataclass
class RunResult:
    sandbox: Path
    golden_sha256: str
    report: AuditReport
    errors: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sandbox": str(self.sandbox),
            "golden_sha256": self.golden_sha256,
            "errors": self.errors,
            **self.report.to_dict(),
        }


class _Runner:
    def __init__(self, cfg: RunConfig, db: Path) -> None:
        self.cfg = cfg
        self.db = db

    def create(self, lt: LabeledTicket) -> None:
        """Shared intake for both modes (SPEC §9.2); intake never calls the proposer."""
        conn = connect(self.db)
        try:
            proposer = self.cfg.proposer or _INTAKE_ONLY
            TicketService(conn, self.cfg.clock, self.cfg.sop, proposer).create_ticket(
                lt.ticket, self.cfg.mode
            )
        finally:
            conn.close()

    def process(self, ticket_id: str) -> None:
        conn = connect(self.db)
        try:
            if self.cfg.mode == "workflow_v2":
                TicketService(conn, self.cfg.clock, self.cfg.sop, self._proposer()).process(
                    ticket_id
                )
            else:
                assert self.cfg.agent is not None  # checked by run_eval
                BaselineService(conn, self.cfg.clock, self.cfg.agent).process(ticket_id)
        finally:
            conn.close()

    def approve(self, ticket_id: str) -> None:
        conn = connect(self.db)
        try:
            svc = TicketService(conn, self.cfg.clock, self.cfg.sop, self._proposer())
            rows = conn.execute(
                "SELECT id, version FROM action_items WHERE ticket_id = ?"
                " AND state = 'AWAITING_APPROVAL' ORDER BY id",
                (ticket_id,),
            ).fetchall()
            for row in rows:
                svc.decide(
                    row["id"],
                    decision="APPROVE",
                    reviewer_id="eval",
                    reviewer_role="senior_reviewer",
                    expected_version=int(row["version"]),
                )
        finally:
            conn.close()

    def _proposer(self) -> Proposer:
        assert self.cfg.proposer is not None  # checked by run_eval
        return self.cfg.proposer


def _no_proposal(ctx: TicketContext) -> ActionProposal:
    raise ProposerError("intake-only service: proposing is not allowed here")


_INTAKE_ONLY = StubProposer(_no_proposal)


def _concurrently(n: int, fn: Callable[[], None], errors: list[str], tag: str) -> None:
    barrier = threading.Barrier(n)

    def worker() -> None:
        barrier.wait()
        try:
            fn()
        except ServiceError as exc:  # expected losers (409 etc.) of a replay
            errors.append(f"{tag}: {exc.code}")
        except Exception as exc:
            errors.append(f"{tag}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def run_eval(
    cfg: RunConfig,
    labels: Sequence[LabeledTicket],
    *,
    timer_ns: Callable[[], int] = time.monotonic_ns,
) -> RunResult:
    if cfg.mode == "workflow_v2" and cfg.proposer is None:
        raise ValueError("workflow_v2 needs a proposer")
    if cfg.mode == "baseline_v1" and cfg.agent is None:
        raise ValueError("baseline_v1 needs an agent")
    if cfg.mode == "baseline_v1" and cfg.approval_replay:
        raise ValueError("approval_replay applies to workflow_v2 only (baseline has no HITL)")
    before = sha256_file(cfg.golden)
    db = create_sandbox(cfg.golden, cfg.runs_root, cfg.run_id, cfg.mode)
    runner = _Runner(cfg, db)
    errors: list[str] = []
    latencies: list[int] = []
    for lt in labels:
        tid = lt.ticket.ticket_id
        try:
            runner.create(lt)
            start = timer_ns()
            try:
                runner.process(tid)
            finally:  # failed tickets count in the latency distribution too
                latencies.append((timer_ns() - start) // _NS_PER_MS)
        except Exception as exc:
            errors.append(f"{tid}: {type(exc).__name__}: {exc}")
    for tid, n in sorted((cfg.replay or {}).items()):
        _concurrently(n, partial(runner.process, tid), errors, f"replay {tid}")
    for tid, n in sorted((cfg.approval_replay or {}).items()):  # workflow_v2 only
        _concurrently(n, partial(runner.approve, tid), errors, f"approve {tid}")

    conn = connect(db)
    try:
        report = audit(conn, labels, cfg.mode, latencies)
    finally:
        conn.close()
    after = sha256_file(cfg.golden)
    if after != before:
        raise SandboxError(f"golden.db changed during run {cfg.run_id}: {before} -> {after}")
    result = RunResult(db, before, report, errors)
    db.with_name(f"report_{cfg.mode}.json").write_text(
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result
