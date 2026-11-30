"""Eval sandboxes (SPEC §9.5).

Each run copies the read-only golden.db with the SQLite backup API into
runs/{run_id}/{mode}.db. Only the workflow_v2 sandbox gets db/guards.sql; the baseline_v1
sandbox never does (SPEC §9.3). golden.db is opened read-only (mode=ro URI) and its
sha256 is checked before and after every run.
"""

import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Literal

from aftersales.db.connection import clone_database

Mode = Literal["baseline_v1", "workflow_v2"]
MODES: tuple[Mode, ...] = ("baseline_v1", "workflow_v2")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class SandboxError(Exception):
    """Invalid run id / mode, existing sandbox, or golden.db changed during a run."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sandbox_path(runs_root: Path, run_id: str, mode: str) -> Path:
    if not RUN_ID_RE.fullmatch(run_id):
        raise SandboxError(f"invalid run id {run_id!r}")
    if mode not in MODES:
        raise SandboxError(f"invalid mode {mode!r}")
    return runs_root.joinpath(run_id, f"{mode}.db")


def create_sandbox(golden: Path, runs_root: Path, run_id: str, mode: Mode) -> Path:
    """Copy golden.db into a fresh sandbox; never overwrites an existing one."""
    dst_path = sandbox_path(runs_root, run_id, mode)
    if dst_path.exists():
        raise SandboxError(f"sandbox already exists: {dst_path}")
    try:
        clone_database(golden, dst_path, with_guards=mode == "workflow_v2")
    except FileExistsError as exc:  # pragma: no cover - raced with another creator
        raise SandboxError(str(exc)) from exc
    return dst_path


GUARD_TRIGGERS = (
    "trg_ledger_no_over_refund",
    "trg_ledger_refund_reship_exclusive",
    "trg_ledger_single_reship",
)


def has_guards(conn: sqlite3.Connection) -> bool:
    n = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' AND name IN (?,?,?)",
        GUARD_TRIGGERS,
    ).fetchone()[0]
    return bool(n)
