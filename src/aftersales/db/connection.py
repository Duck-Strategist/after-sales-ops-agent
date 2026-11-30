"""SQLite connection and transaction helpers (SPEC §3.1).

- Autocommit mode (isolation_level=None); every write path uses explicit BEGIN IMMEDIATE.
- One connection per request/thread; never share across threads.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Literal

JournalMode = Literal["WAL", "DELETE"]


def _read_sql(name: str) -> str:
    return resources.files("aftersales.db").joinpath(name).read_text(encoding="utf-8")


def schema_sql() -> str:
    return _read_sql("schema.sql")


def guards_sql() -> str:
    return _read_sql("guards.sql")


def connect(path: Path | str, *, journal_mode: JournalMode = "WAL") -> sqlite3.Connection:
    """Open a connection with the mandatory pragmas.

    journal_mode="DELETE" is used only for building the read-only golden.db artifact so the
    single file is self-contained and byte-reproducible; runtime connections use WAL.
    """
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=True)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA journal_mode = {journal_mode}")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def immediate_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, ROLLBACK on any exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def init_schema(conn: sqlite3.Connection, *, with_guards: bool) -> None:
    """Create base schema; optionally load workflow_v2 guards (never for baseline_v1)."""
    conn.executescript(schema_sql())
    if with_guards:
        load_guards(conn)


def load_guards(conn: sqlite3.Connection) -> None:
    conn.executescript(guards_sql())
