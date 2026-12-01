"""M8 eval runner (SPEC §12): real API process + Promptfoo + replay + Oracle Auditor.

One run = one dataset (seed or sealed blind) x both modes, each in its own sandbox
runs/{run_id}/{mode}.db copied from read-only golden.db:

1. intake every ticket over HTTP (same intake for both modes, SPEC §9.2);
2. the driver processes every ticket once: Promptfoo's HTTP provider calls
   POST /v1/tickets/{id}/process and a JS assertion reads GET /v1/eval/audit
   (SPEC §12.1); retries are disabled so a ticket is never processed twice by accident;
3. replay (SPEC §12.4, content-agnostic, user decision 2026-11-30): every ticket gets
   `replay` more concurrent process calls; workflow_v2 additionally gets `replay`
   concurrent APPROVE calls per awaiting action;
4. the same Auditor grades both sandboxes; golden.db's sha256 must be unchanged.

For the blind set nothing per-ticket is printed: the runner only returns/prints
aggregates; per-ticket files stay under runs/ (gitignored) and are not read during
development (CLAUDE.md §4).
"""

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx

from aftersales.db.connection import clone_database, connect
from aftersales.eval.auditor import audit
from aftersales.eval.datasets import load_labeled, sha256_file, write_labeled
from aftersales.eval.labels import LabeledTicket
from aftersales.eval.sandbox import MODES, Mode, SandboxError, create_sandbox
from aftersales.facts.collector import reference_problems

PROMPTFOO_VERSION = "0.125.1"  # pinned (SPEC §14.3); never `latest` (CLAUDE.md §6)
PROMPTFOO_DIR = Path(__file__).resolve().parents[3] / "eval" / "promptfoo"
REVIEWER = {"X-Reviewer-Id": "eval", "X-Reviewer-Role": "senior_reviewer"}
_NS_PER_MS = 1_000_000

Dataset = Literal["seed", "blind"]


class RunnerError(RuntimeError):
    pass


def headers(run_id: str, mode: str) -> dict[str, str]:
    return {"X-Run-Id": run_id, "X-Run-Mode": mode}


# ---------------------------------------------------------------- drivers
@dataclass
class DriveResult:
    latencies_ms: list[int] = field(default_factory=list)
    passed: int = 0
    failed: int = 0
    errors: int = 0


class Driver(Protocol):
    def process_all(
        self, api_base: str, run_id: str, mode: Mode, ticket_ids: Sequence[str], run_dir: Path
    ) -> DriveResult: ...


class DirectDriver:
    """Sequential HTTP driver (tests / no Node). Same requests as the Promptfoo path."""

    def __init__(self, timer_ns: Callable[[], int] = time.monotonic_ns) -> None:
        self._timer = timer_ns

    def process_all(
        self, api_base: str, run_id: str, mode: Mode, ticket_ids: Sequence[str], run_dir: Path
    ) -> DriveResult:
        res = DriveResult()
        with httpx.Client(base_url=api_base, timeout=900) as c:
            for tid in ticket_ids:
                start = self._timer()
                r = c.post(
                    f"/v1/tickets/{tid}/process", json={"mode": mode}, headers=headers(run_id, mode)
                )
                res.latencies_ms.append((self._timer() - start) // _NS_PER_MS)
                if r.status_code >= 400:
                    res.errors += 1
                    continue
                a = c.get(
                    "/v1/eval/audit", params={"ticket_id": tid}, headers=headers(run_id, mode)
                )
                if a.status_code == 200 and a.json().get("pass"):
                    res.passed += 1
                else:
                    res.failed += 1
        return res


class PromptfooDriver:
    """Runs the pinned Promptfoo with the HTTP provider + JS audit assertion."""

    def __init__(self, concurrency: int = 4, npx: str | None = None) -> None:
        self.concurrency = concurrency
        self.npx = npx or shutil.which("npx") or "npx"

    def process_all(
        self, api_base: str, run_id: str, mode: Mode, ticket_ids: Sequence[str], run_dir: Path
    ) -> DriveResult:
        work = run_dir / "promptfoo" / mode
        work.mkdir(parents=True, exist_ok=True)
        shutil.copy(PROMPTFOO_DIR / "promptfooconfig.yaml", work / "promptfooconfig.yaml")
        shutil.copy(PROMPTFOO_DIR / "assert_audit.js", work / "assert_audit.js")
        tests = [
            {
                "description": f"{mode} #{n}",
                "vars": {"api_base": api_base, "run_id": run_id, "mode": mode, "ticket_id": tid},
            }
            for n, tid in enumerate(ticket_ids, start=1)
        ]
        (work / "tests.json").write_text(json.dumps(tests, ensure_ascii=False), encoding="utf-8")
        out = work / "results.json"
        env = {
            **os.environ,
            "PROMPTFOO_DISABLE_TELEMETRY": "1",
            "PROMPTFOO_DISABLE_UPDATE": "1",
            "PROMPTFOO_DISABLE_SHARING": "1",
            "PROMPTFOO_CONFIG_DIR": str(work / ".promptfoo"),
            "REQUEST_TIMEOUT_MS": "900000",
        }
        env.pop("PROMPTFOO_RETRY_5XX", None)
        cmd = [
            self.npx, "-y", f"promptfoo@{PROMPTFOO_VERSION}", "eval",
            "-c", str(work / "promptfooconfig.yaml"), "-o", str(out),
            "--no-cache", "--no-write", "--no-share", "--no-progress-bar", "--no-table",
            "-j", str(self.concurrency),
        ]  # fmt: skip
        with (work / "promptfoo.log").open("w", encoding="utf-8") as log:
            rc = subprocess.run(  # noqa: S603 - fixed argv, no shell
                cmd, cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT, check=False
            ).returncode
        if rc not in (0, 100) or not out.is_file():  # 100 = some assertions failed
            raise RunnerError(f"promptfoo failed (exit {rc}); see {work / 'promptfoo.log'}")
        return parse_promptfoo_results(json.loads(out.read_text(encoding="utf-8")))


def parse_promptfoo_results(data: Any) -> DriveResult:
    """Collect per-test latency/success from Promptfoo's JSON output, tolerant to layout:
    any object carrying `vars.ticket_id` plus `latencyMs` and `success` is one result."""
    res = DriveResult()
    seen: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            vars_ = node.get("vars")
            if (
                isinstance(vars_, dict)
                and "ticket_id" in vars_
                and "latencyMs" in node
                and "success" in node
            ):
                key = f"{vars_.get('mode')}:{vars_['ticket_id']}"
                if key not in seen:
                    seen.add(key)
                    res.latencies_ms.append(int(node["latencyMs"]))
                    if node.get("error") and not node.get("gradingResult"):
                        res.errors += 1
                    elif node["success"]:
                        res.passed += 1
                    else:
                        res.failed += 1
                return
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return res


# ---------------------------------------------------------------- API process
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def load_dotenv(path: Path) -> dict[str, str]:
    """KEY=VALUE lines from .env (values never printed)."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


@contextmanager
def api_server(run_dir: Path, golden: Path, extra_env: Mapping[str, str]) -> Iterator[str]:
    """Start the real API (uvicorn, 1 worker) in eval mode with the LLM proposer and the
    baseline agent; yields its base URL."""
    main_db = run_dir / "main.db"
    clone_database(golden, main_db, with_guards=True)
    port = free_port()
    env = {
        **os.environ,
        **extra_env,
        "APP_ENV": "eval",
        "RUNS_ROOT": str(run_dir.parent),
        "DB_PATH": str(main_db),
        "PROPOSER": "llm",
        "BASELINE_AGENT": "llm",
    }
    cmd = [
        sys.executable, "-m", "uvicorn", "--factory", "aftersales.api.app:app_from_env",
        "--host", "127.0.0.1", "--port", str(port), "--workers", "1",
    ]  # fmt: skip
    log = (run_dir / "api.log").open("w", encoding="utf-8")
    try:
        proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)  # noqa: S603
    except BaseException:
        log.close()
        raise
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 60
        while True:
            if proc.poll() is not None:
                raise RunnerError(f"API exited early ({proc.returncode}); see {run_dir}/api.log")
            try:
                if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RunnerError("API did not become healthy within 60s")
            time.sleep(0.5)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:  # pragma: no cover - stuck process
            proc.kill()
        log.close()


# ---------------------------------------------------------------- run
@dataclass(frozen=True)
class RunConfig:
    run_id: str
    dataset: Dataset
    dataset_path: Path
    golden: Path
    runs_root: Path
    replay: int = 3
    modes: tuple[Mode, ...] = MODES
    limit: int | None = None  # seed only: first N tickets (pipeline check)
    # Sealed hashes (blind set): the files actually loaded must still match them.
    expected_dataset_sha256: str | None = None
    expected_golden_sha256: str | None = None


def _concurrently(n: int, fn: Callable[[], httpx.Response]) -> list[int]:
    barrier = threading.Barrier(n)
    codes: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            code = fn().status_code
        except httpx.HTTPError:
            code = -1
        with lock:
            codes.append(code)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return codes


def preflight(golden: Path, labels: Sequence[LabeledTicket]) -> None:
    """Every ticket must reference customers / orders / lines that exist in golden.db.

    Runs read-only BEFORE a sealed blind set is marked as used, and reports only counts
    and problem kinds (never ids or text) so the sealed content is not revealed.
    """
    conn = sqlite3.connect(f"{golden.resolve().as_uri()}?mode=ro", uri=True)
    try:
        bad: dict[str, int] = {}
        for lt in labels:
            for problem in reference_problems(conn, lt.ticket):
                bad[problem] = bad.get(problem, 0) + 1
    finally:
        conn.close()
    if bad:
        kinds = ", ".join(f"{k}: {n}" for k, n in sorted(bad.items()))
        raise RunnerError(f"dataset does not match golden.db ({kinds}); nothing was run")


def appeal_waves(labels: Sequence[LabeledTicket]) -> list[list[LabeledTicket]]:
    """Order tickets so an appeal is taken in only after its parent was processed.

    SPEC §6.4 accepts an appeal only once its parent ticket is CLOSED, so a dataset that
    contains both is driven in waves: wave 1 = tickets without an in-dataset parent,
    wave n+1 = appeals whose parent is in wave <= n.
    """
    in_set = {lt.ticket.ticket_id for lt in labels}
    placed: set[str] = set()
    remaining = list(labels)
    waves: list[list[LabeledTicket]] = []
    while remaining:
        wave = [
            lt
            for lt in remaining
            if lt.ticket.parent_ticket_id is None
            or lt.ticket.parent_ticket_id not in in_set
            or lt.ticket.parent_ticket_id in placed
        ]
        if not wave:
            raise RunnerError("appeal tickets form a cycle; nothing was run")
        waves.append(wave)
        placed |= {lt.ticket.ticket_id for lt in wave}
        remaining = [lt for lt in remaining if lt.ticket.ticket_id not in placed]
    return waves


def run(cfg: RunConfig, api_base: str, driver: Driver) -> dict[str, Any]:
    """Run every mode against an already-running API; returns the summary (aggregates)."""
    if cfg.dataset == "blind" and cfg.limit is not None:
        raise RunnerError("the blind set always runs in full")
    dataset_sha = sha256_file(cfg.dataset_path)
    labels = load_labeled(cfg.dataset_path)
    if sha256_file(cfg.dataset_path) != dataset_sha or (
        cfg.expected_dataset_sha256 is not None and dataset_sha != cfg.expected_dataset_sha256
    ):
        raise RunnerError("the dataset changed or does not match its seal; nothing was run")
    if cfg.expected_golden_sha256 is not None and (
        sha256_file(cfg.golden) != cfg.expected_golden_sha256
    ):
        raise RunnerError("the golden DB does not match its seal; nothing was run")
    preflight(cfg.golden, labels)
    if cfg.limit is not None:
        labels = labels[: cfg.limit]
    run_dir = cfg.runs_root / cfg.run_id
    write_labeled(run_dir / "labels.jsonl", labels)
    golden_before = sha256_file(cfg.golden)
    ids = [lt.ticket.ticket_id for lt in labels]
    summary: dict[str, Any] = {
        "run_id": cfg.run_id,
        "dataset": cfg.dataset,
        "dataset_sha256": dataset_sha,
        "golden_sha256": golden_before,
        "promptfoo_version": PROMPTFOO_VERSION,
        "replay": cfg.replay,
        "tickets": len(labels),
        "modes": {},
    }
    for mode in cfg.modes:
        summary["modes"][mode] = _run_mode(cfg, api_base, driver, mode, labels, ids, run_dir)
    if sha256_file(cfg.golden) != golden_before:
        raise SandboxError("golden.db changed during the eval run")
    summary["golden_unchanged"] = True
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def _run_mode(
    cfg: RunConfig,
    api_base: str,
    driver: Driver,
    mode: Mode,
    labels: list[LabeledTicket],
    ids: list[str],
    run_dir: Path,
) -> dict[str, Any]:
    db = create_sandbox(cfg.golden, cfg.runs_root, cfg.run_id, mode)
    hdr = headers(cfg.run_id, mode)
    intake_errors = 0
    drive = DriveResult()
    with httpx.Client(base_url=api_base, timeout=900) as c:
        for n, wave in enumerate(appeal_waves(labels), start=1):
            for lt in wave:
                body = {"ticket": json.loads(lt.ticket.model_dump_json()), "mode": mode}
                if c.post("/v1/tickets", json=body, headers=hdr).status_code >= 400:
                    intake_errors += 1
            if intake_errors:  # never grade a run whose tickets were not all accepted
                raise RunnerError(f"{intake_errors} intake failure(s) in {mode}; run aborted")
            part = driver.process_all(
                api_base, cfg.run_id, mode, [lt.ticket.ticket_id for lt in wave],
                run_dir / f"wave-{n}",
            )  # fmt: skip
            drive.latencies_ms += part.latencies_ms
            drive.passed += part.passed
            drive.failed += part.failed
            drive.errors += part.errors

        replay_codes: list[int] = []
        approval_codes: list[int] = []
        if cfg.replay > 0:
            for tid in ids:
                replay_codes += _concurrently(
                    cfg.replay,
                    lambda t=tid: c.post(  # type: ignore[misc]
                        f"/v1/tickets/{t}/process", json={"mode": mode}, headers=hdr
                    ),
                )
            if mode == "workflow_v2":
                for item in c.get("/v1/approvals", headers=hdr).json():
                    approval_codes += _concurrently(
                        cfg.replay,
                        lambda it=item: c.post(  # type: ignore[misc]
                            f"/v1/action-items/{it['id']}/decision",
                            json={"decision": "APPROVE", "expected_version": it["version"]},
                            headers={**hdr, **REVIEWER},
                        ),
                    )
    conn = connect(db)
    try:
        report = audit(conn, labels, mode, drive.latencies_ms)
    finally:
        conn.close()
    (run_dir / f"report_{mode}.json").write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        "metrics": report.metrics,
        "promptfoo": {"passed": drive.passed, "failed": drive.failed, "errors": drive.errors},
        "intake_errors": intake_errors,
        "replay_calls": len(replay_codes),
        "replay_non_2xx": sum(1 for x in replay_codes if not 200 <= x < 300),
        "approval_replay_calls": len(approval_codes),
        "approval_replay_2xx": sum(1 for x in approval_codes if 200 <= x < 300),
    }
