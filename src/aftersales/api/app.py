"""HTTP API (SPEC §10.1). Sync handlers run in the threadpool; one SQLite connection
per request (never shared across threads). Grant ids never appear in any response.

Run:  uvicorn --factory aftersales.api.app:app_from_env
"""

import os
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from aftersales.baseline.agent import BaselineAgent, BaselineError, BaselineService
from aftersales.config import SopConfig, load_sop
from aftersales.db.connection import connect
from aftersales.domain.clock import ANCHOR_NOW, Clock, FixedClock, SystemClock
from aftersales.domain.tickets import TicketIntake
from aftersales.eval.auditor import audit, ticket_verdict
from aftersales.eval.datasets import DatasetError, load_labeled
from aftersales.eval.sandbox import SandboxError, sandbox_path
from aftersales.execution.errors import ExecutionError
from aftersales.execution.faults import FaultInjector, FaultPoint, FaultsDisabledError
from aftersales.facts.collector import FactsError
from aftersales.state.errors import (
    ModeMismatchError,
    ModeNotSupportedError,
    NotFoundError,
    ServiceError,
)
from aftersales.state.evidence import build_evidence
from aftersales.state.machine import TICKET_TERMINAL
from aftersales.state.pipeline import TicketService
from aftersales.state.proposer import LabelStubProposer, Proposer
from aftersales.state.repo import current_items
from aftersales.state.sweeper import Sweeper
from aftersales.synth.generate import load_jsonl

Mode = Literal["workflow_v2", "baseline_v1"]
SANDBOX_ENVS = frozenset({"test", "eval"})  # X-Run-Id is honoured only here (SPEC §9.5)


@dataclass
class Settings:
    db_path: Path
    clock: Clock
    sop: SopConfig
    proposer: Proposer
    faults: FaultInjector = field(default_factory=FaultInjector)
    run_startup_sweep: bool = True
    baseline_agent: BaselineAgent | None = None
    app_env: str = "prod"
    runs_root: Path | None = None


class Db:
    """Request-scoped database handle: a resolved path, opened in the caller's thread."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def open(self) -> Iterator[sqlite3.Connection]:
        conn = connect(self.path)
        try:
            yield conn
        finally:
            conn.close()


class RunNotAllowedError(ServiceError):
    http_status = 403
    code = "RUN_ID_NOT_ALLOWED"


class RunNotFoundError(ServiceError):
    http_status = 404
    code = "RUN_NOT_FOUND"


class InvalidRunError(ServiceError):
    http_status = 422
    code = "INVALID_RUN"


class BaselineSandboxOnlyError(ServiceError):
    """baseline_v1 has no gate and books money directly: eval sandboxes only (v0.2.1)."""

    http_status = 403
    code = "BASELINE_SANDBOX_ONLY"


# ------------------------------------------------------------------ request models
class CreateTicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: TicketIntake
    mode: Mode = "workflow_v2"


class ProcessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Mode = "workflow_v2"


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["APPROVE", "APPROVE_MODIFIED", "REJECT"]
    amount_cny_cents: int | None = None
    expected_version: int = Field(ge=0)
    comment: str | None = Field(default=None, max_length=500)


class FaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    point: FaultPoint
    times: int = Field(default=1, ge=1, le=100)
    # "exit": os._exit(137) right after the ledger commit (AFTER_LEDGER_COMMIT only),
    # used by the container restart-recovery demo (SPEC §13.2 variant).
    mode: Literal["raise", "exit"] = "raise"


# ------------------------------------------------------------------ views (no grant ids)
_ITEM_FIELDS = (
    "id",
    "ticket_id",
    "item_version",
    "order_line_id",
    "action",
    "amount_cny_cents",
    "return_required",
    "gate_level",
    "gate_reasons",
    "state",
    "version",
    "awaiting_since",
    "expires_at",
    "created_at",
    "updated_at",
)
_LEDGER_FIELDS = (
    "txn_no",
    "ticket_id",
    "action_item_id",
    "order_id",
    "order_line_id",
    "entry_type",
    "amount_cny_cents",
    "issuer",
    "created_at",
)


def _view(row: sqlite3.Row, fields: tuple[str, ...]) -> dict[str, Any]:
    return {k: row[k] for k in fields}


def create_app(settings: Settings) -> FastAPI:
    def service(conn: sqlite3.Connection) -> TicketService:
        return TicketService(conn, settings.clock, settings.sop, settings.proposer, settings.faults)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.run_startup_sweep:
            conn = connect(settings.db_path)
            try:
                Sweeper(service(conn)).run_once(startup=True)
            finally:
                conn.close()
        yield

    app = FastAPI(title="After-Sales Ops Agent", version="0.4.0", lifespan=lifespan)

    def db(
        request: Request,
        x_run_id: Annotated[str | None, Header()] = None,
        x_run_mode: Annotated[str | None, Header()] = None,
    ) -> "Db":
        """X-Run-Id (+ X-Run-Mode, default workflow_v2) selects an eval sandbox
        runs/{run_id}/{mode}.db; only in APP_ENV test/eval, otherwise refused (403).
        The selected sandbox mode is kept on request.state for mode checks.

        Only resolves the path: FastAPI may run a dependency, the endpoint and the
        dependency teardown on different threadpool threads, and an SQLite connection must
        never cross threads (CLAUDE.md §5.5). Endpoints open it in their own thread."""
        request.state.sandbox_mode = None
        request.state.run_id = None
        path = settings.db_path
        if x_run_id is not None or x_run_mode is not None:
            if settings.app_env not in SANDBOX_ENVS or settings.runs_root is None:
                raise RunNotAllowedError("sandbox selection is only allowed in test/eval")
            try:
                path = sandbox_path(settings.runs_root, x_run_id or "", x_run_mode or "workflow_v2")
            except SandboxError as exc:
                raise InvalidRunError(str(exc)) from exc
            if not path.is_file():
                raise RunNotFoundError(f"no sandbox for run {x_run_id} / {x_run_mode}")
            request.state.sandbox_mode = x_run_mode or "workflow_v2"
            request.state.run_id = x_run_id
        return Db(path)

    DbDep = Annotated[Db, Depends(db)]  # noqa: N806 - type alias

    def check_mode(request: Request, mode: str) -> None:
        """baseline_v1 only inside an eval sandbox; a sandbox only serves its own mode."""
        sandbox_mode = getattr(request.state, "sandbox_mode", None)
        if mode == "baseline_v1" and sandbox_mode is None:
            raise BaselineSandboxOnlyError("baseline_v1 runs only in an eval sandbox (X-Run-Id)")
        if sandbox_mode is not None and mode != sandbox_mode:
            raise ModeMismatchError(f"sandbox is {sandbox_mode}, request is {mode}")

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status, content={"code": exc.code, "message": str(exc)}
        )

    @app.exception_handler(BaselineError)
    async def _baseline_error(_: Request, exc: BaselineError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status, content={"code": exc.code, "message": str(exc)}
        )

    @app.exception_handler(FactsError)
    async def _facts_error(_: Request, exc: FactsError) -> JSONResponse:
        return JSONResponse(
            status_code=409, content={"code": "FACTS_UNAVAILABLE", "message": str(exc)}
        )

    @app.exception_handler(ExecutionError)
    async def _execution_error(_: Request, exc: ExecutionError) -> JSONResponse:
        code = type(exc).__name__.removesuffix("Error").upper()
        return JSONResponse(status_code=409, content={"code": code, "message": str(exc)})

    @app.get("/healthz")
    def healthz(db: DbDep) -> dict[str, str]:
        with db.open() as conn:
            conn.execute("BEGIN IMMEDIATE")  # write probe: proves the DB is writable
            conn.execute("ROLLBACK")
            return {"status": "ok"}

    @app.post("/v1/tickets")
    def create_ticket(body: CreateTicketRequest, db: DbDep, request: Request) -> JSONResponse:
        with db.open() as conn:
            check_mode(request, body.mode)
            res = service(conn).create_ticket(body.ticket, body.mode)
            return JSONResponse(
                status_code=200 if res.deduplicated else 201,
                content={
                    "ticket_id": res.ticket_id,
                    "state": res.state,
                    "deduplicated": res.deduplicated,
                },
            )

    @app.post("/v1/tickets/{ticket_id}/process")
    def process(
        ticket_id: str, body: ProcessRequest, db: DbDep, request: Request
    ) -> dict[str, Any]:
        with db.open() as conn:
            check_mode(request, body.mode)
            t = conn.execute("SELECT mode FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if t is None:
                raise NotFoundError(f"ticket {ticket_id}")
            if body.mode != t["mode"]:
                raise ModeMismatchError(f"ticket {ticket_id} was created as {t['mode']}")
            if body.mode == "baseline_v1":
                if settings.baseline_agent is None:
                    raise ModeNotSupportedError("no baseline_v1 agent is configured")
                state = BaselineService(conn, settings.clock, settings.baseline_agent).process(
                    ticket_id
                )
                return {"ticket_id": ticket_id, "state": state}
            return {"ticket_id": ticket_id, "state": service(conn).process(ticket_id)}

    @app.get("/v1/eval/audit")
    def eval_audit(db: DbDep, request: Request, ticket_id: str | None = None) -> dict[str, Any]:
        """Oracle Auditor result for an eval sandbox (SPEC §12.1); used by the Promptfoo
        assertion. Only with X-Run-Id (so only in APP_ENV test/eval); labels come from
        runs/{run_id}/labels.jsonl written by the eval runner."""
        with db.open() as conn:
            mode = getattr(request.state, "sandbox_mode", None)
            run_id = getattr(request.state, "run_id", None)
            if mode is None or run_id is None or settings.runs_root is None:
                raise RunNotAllowedError("the auditor is only available inside an eval sandbox")
            labels_path = settings.runs_root.joinpath(run_id, "labels.jsonl")
            try:
                labels = load_labeled(labels_path)
            except DatasetError as exc:
                raise RunNotFoundError(f"run labels unavailable: {exc}") from exc
            if ticket_id is not None:
                labels = [lt for lt in labels if lt.ticket.ticket_id == ticket_id]
                if not labels:
                    raise NotFoundError(f"ticket {ticket_id} is not part of run {run_id}")
            report = audit(conn, labels, mode)
            if ticket_id is None:
                return report.to_dict()
            passed, reasons = ticket_verdict(report, ticket_id)
            return {
                "ticket_id": ticket_id,
                "pass": passed,
                "reason": "; ".join(reasons) or "ok",
                **report.to_dict(),
            }

    @app.get("/v1/tickets/{ticket_id}")
    def get_ticket(ticket_id: str, db: DbDep) -> dict[str, Any]:
        with db.open() as conn:
            t = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if t is None:
                raise NotFoundError(f"ticket {ticket_id}")
            return {
                "ticket_id": t["id"],
                "state": t["state"],
                "mode": t["mode"],
                "security_blocked": bool(t["security_blocked"]),
                "resolution": t["resolution"],
                "parent_ticket_id": t["parent_ticket_id"],
                "items": [_view(i, _ITEM_FIELDS) for i in current_items(conn, ticket_id)],
            }

    @app.get("/v1/tickets/{ticket_id}/evidence")
    def evidence(ticket_id: str, db: DbDep) -> dict[str, Any]:
        with db.open() as conn:
            return build_evidence(conn, settings.clock, settings.sop, ticket_id)

    @app.get("/v1/approvals")
    def approvals(db: DbDep, state: str = "AWAITING_APPROVAL") -> list[dict[str, Any]]:
        """Queue of decidable items: items of ESCALATED / BLOCKED / CLOSED tickets can no
        longer be decided (409 TICKET_CLOSED), so they are left out."""
        with db.open() as conn:
            terminal = sorted(s.value for s in TICKET_TERMINAL)
            marks = ",".join("?" * len(terminal))  # placeholders only; values are bound
            rows = conn.execute(
                "SELECT a.* FROM action_items a JOIN tickets t ON t.id = a.ticket_id"  # noqa: S608
                f" WHERE a.state = ? AND t.state NOT IN ({marks})"
                " ORDER BY a.awaiting_since, a.id",
                (state, *terminal),
            ).fetchall()
            return [_view(r, _ITEM_FIELDS) for r in rows]

    @app.post("/v1/action-items/{item_id}/decision")
    def decide(
        item_id: str,
        body: DecisionRequest,
        db: DbDep,
        x_reviewer_id: Annotated[str, Header()],
        x_reviewer_role: Annotated[str, Header()],
    ) -> dict[str, Any]:
        with db.open() as conn:
            res = service(conn).decide(
                item_id,
                decision=body.decision,
                reviewer_id=x_reviewer_id,
                reviewer_role=x_reviewer_role,
                expected_version=body.expected_version,
                amount_cny_cents=body.amount_cny_cents,
                comment=body.comment,
            )
            ex = res.execution
            return {
                "action_item_id": res.action_item_id,
                "state": res.state,
                "execution": None
                if ex is None
                else {
                    "outcome": ex.outcome.value,
                    "txn_no": ex.txn_no,
                    "reasons": list(ex.reasons),
                },
            }

    @app.get("/v1/ledger")
    def ledger(
        db: DbDep, ticket_id: str | None = None, limit: Annotated[int, Query(ge=1, le=1000)] = 200
    ) -> list[dict[str, Any]]:
        with db.open() as conn:
            if ticket_id is not None:
                rows = conn.execute(
                    "SELECT * FROM ledger WHERE ticket_id = ? ORDER BY id LIMIT ?",
                    (ticket_id, limit),
                ).fetchall()
            else:  # most recent first, for the console's ledger view
                rows = conn.execute(
                    "SELECT * FROM ledger ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [_view(r, _LEDGER_FIELDS) for r in rows]

    @app.get("/v1/outbox")
    def outbox(
        db: DbDep,
        status: Literal["PENDING", "SENT", "DEAD"] | None = None,
        ticket_id: str | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    ) -> list[dict[str, Any]]:
        """Outbox view for operators (SPEC §10.3); payloads are not exposed."""
        with db.open() as conn:
            rows = conn.execute(
                "SELECT o.id, o.action_item_id, a.ticket_id, o.kind, o.status, o.attempts,"
                " o.next_attempt_at, o.last_error, o.created_at FROM outbox o"
                " JOIN action_items a ON a.id = o.action_item_id"
                " WHERE (? IS NULL OR o.status = ?) AND (? IS NULL OR a.ticket_id = ?)"
                " ORDER BY o.id DESC LIMIT ?",
                (status, status, ticket_id, ticket_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    @app.get("/v1/notifications")
    def notifications(db: DbDep, ticket_id: str) -> list[dict[str, Any]]:
        with db.open() as conn:
            rows = conn.execute(
                "SELECT id, outbox_id, ticket_id, channel, rendered_text, created_at"
                " FROM notifications WHERE ticket_id = ? ORDER BY id",
                (ticket_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    @app.post("/v1/admin/sweep")
    def sweep(db: DbDep) -> dict[str, Any]:
        with db.open() as conn:
            return asdict(Sweeper(service(conn)).run_once())

    @app.post("/v1/admin/outbox/dispatch")
    def dispatch(db: DbDep) -> dict[str, Any]:
        with db.open() as conn:
            return asdict(service(conn).dispatch())

    @app.post("/v1/admin/faults")
    def faults(body: FaultRequest) -> JSONResponse:
        try:
            settings.faults.arm(body.point, body.times, body.mode)
        except ValueError as exc:  # exit mode on a point that does not support it
            return JSONResponse(
                status_code=422, content={"code": "INVALID_FAULT", "message": str(exc)}
            )
        except FaultsDisabledError:
            return JSONResponse(status_code=404, content={"code": "NOT_FOUND"})
        return JSONResponse(content={"armed": settings.faults.armed()})

    return app


def app_from_env() -> FastAPI:  # pragma: no cover - process wiring (M7 Docker)
    clock: Clock = SystemClock() if os.environ.get("CLOCK") == "system" else FixedClock(ANCHOR_NOW)
    sop = load_sop()
    proposer: Proposer
    baseline_agent: BaselineAgent | None = None
    if os.environ.get("BASELINE_AGENT") == "llm":
        from aftersales.baseline.agent import agent_from_env

        baseline_agent = agent_from_env(sop)
    if os.environ.get("PROPOSER", "stub") == "llm":
        from aftersales.llm.proposer import proposer_from_env

        proposer = proposer_from_env(sop)
    else:
        labels_env = os.environ.get("STUB_LABELS", "eval/seed/tickets.jsonl")
        labels = [t for p in labels_env.split(os.pathsep) for t in load_jsonl(Path(p))]
        proposer = LabelStubProposer(labels)
    return create_app(
        Settings(
            db_path=Path(os.environ.get("DB_PATH", "var/aftersales.db")),
            clock=clock,
            sop=sop,
            proposer=proposer,
            baseline_agent=baseline_agent,
            app_env=os.environ.get("APP_ENV", "prod"),
            runs_root=Path(os.environ.get("RUNS_ROOT", "runs")),
        )
    )
