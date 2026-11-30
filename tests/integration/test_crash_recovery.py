"""R1 / R3 with real processes (SPEC §14.1 M4): hard-kill and crash-after-commit recovery.

Each step runs in its own OS process via `python -m aftersales.cli`; the process that
holds a ticket in AWAITING_APPROVAL is hard-killed (TerminateProcess / SIGKILL), and a
brand-new process must finish the work from the persisted state alone.
"""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from aftersales.synth.generate import GenerationResult
from tests.exec_helpers import guarded_copy

TIMEOUT = 120


def _cmd(db: Path, generated: GenerationResult, *args: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "aftersales.cli",
        args[0],
        "--db",
        str(db),
        "--labels",
        str(generated.seed_jsonl),
        "--labels",
        str(generated.extra_jsonl),
        *args[1:],
    ]


def _env() -> dict[str, str]:
    return {**os.environ, "APP_ENV": "test", "PYTHONIOENCODING": "utf-8"}


def _run(db: Path, generated: GenerationResult, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _cmd(db, generated, *args),
        env=_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=TIMEOUT,
        check=False,
    )


def _q(db: Path, sql: str, *args: object) -> list[tuple[object, ...]]:
    c = sqlite3.connect(db)
    try:
        return [tuple(r) for r in c.execute(sql, args).fetchall()]
    finally:
        c.close()


@pytest.fixture
def db(generated: GenerationResult, tmp_path: Path) -> Path:
    return guarded_copy(generated, tmp_path / "v2.db")


def test_kill9_while_awaiting_approval_then_new_process_completes(
    db: Path, generated: GenerationResult
) -> None:
    proc = subprocess.Popen(
        _cmd(db, generated, "run", "--ticket", "S06", "--hold"),
        env=_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdout is not None
        first = json.loads(proc.stdout.readline())
        assert first["ticket_state"] == "AWAITING_APPROVAL"
        assert proc.stdout.readline().strip() == "READY"
    finally:
        proc.kill()  # hard kill: no cleanup, no atexit, connection left open
        proc.wait(timeout=TIMEOUT)
    assert proc.returncode != 0

    assert _q(db, "SELECT state FROM tickets WHERE id='S06'") == [("AWAITING_APPROVAL",)]
    done = _run(db, generated, "approve", "--ticket", "S06")
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout.splitlines()[0])
    assert (out["state"], out["ticket_state"]) == ("DONE", "CLOSED")
    assert _q(db, "SELECT COUNT(*), SUM(amount_cny_cents) FROM ledger WHERE ticket_id='S06'") == [
        (1, 32900)
    ]
    assert _q(db, "SELECT COUNT(*) FROM notifications WHERE ticket_id='S06'") == [(1,)]


def test_process_dies_right_after_ledger_commit_then_restart_finishes_side_effects(
    db: Path, generated: GenerationResult
) -> None:
    created = _run(db, generated, "run", "--ticket", "S08")
    assert json.loads(created.stdout.splitlines()[0])["ticket_state"] == "AWAITING_APPROVAL"

    crashed = _run(db, generated, "approve", "--ticket", "S08", "--fault-exit")
    assert crashed.returncode == 137, crashed.stderr
    assert _q(db, "SELECT COUNT(*) FROM ledger WHERE ticket_id='S08'") == [(1,)]
    assert _q(db, "SELECT state FROM action_items WHERE ticket_id='S08'") == [("EXECUTED",)]
    assert _q(db, "SELECT COUNT(*) FROM notifications WHERE ticket_id='S08'") == [(0,)]

    restarted = _run(db, generated, "sweep")
    assert restarted.returncode == 0, restarted.stderr
    assert json.loads(restarted.stdout.splitlines()[0])["outbox_sent"] == 2
    assert _q(db, "SELECT state FROM action_items WHERE ticket_id='S08'") == [("DONE",)]
    assert _q(db, "SELECT state FROM tickets WHERE id='S08'") == [("CLOSED",)]
    assert _q(db, "SELECT COUNT(*) FROM ledger WHERE ticket_id='S08'") == [(1,)]  # never re-run
    assert _q(db, "SELECT COUNT(*) FROM notifications WHERE ticket_id='S08'") == [(1,)]
