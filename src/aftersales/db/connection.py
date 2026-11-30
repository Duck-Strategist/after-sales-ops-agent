"""SQLite connection and transaction helpers (SPEC §3.1).

- Autocommit mode (isolation_level=None); every write path uses explicit BEGIN IMMEDIATE.
- One connection per request/thread; never share across threads.
"""

import os
import sqlite3
import uuid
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


def clone_database(src: Path, dst: Path, *, with_guards: bool) -> None:
    """Copy a read-only source DB (e.g. golden.db) to `dst` with the SQLite backup API.

    The source is opened with mode=ro and never written. The copy is built under a temp
    name and renamed on success, so a failure never leaves a half-built DB behind; it is
    switched to WAL and optionally gets the workflow_v2 guards. Refuses to overwrite.
    """
    if dst.exists():
        raise FileExistsError(f"database already exists: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    # Unique temp name per caller, so concurrent creators never clobber each other.
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex}.building")
    try:
        source = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True)
        target = sqlite3.connect(str(tmp))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        conn = connect(tmp)
        try:
            if with_guards:
                load_guards(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        _publish_no_overwrite(tmp, dst)
    except BaseException:
        _remove_db_files(tmp)
        raise
    finally:
        _remove_db_files(tmp, sidecars_only=True)


def _publish_no_overwrite(tmp: Path, dst: Path) -> None:
    """Atomically publish `tmp` as `dst`, failing if `dst` appeared in the meantime.

    A hard link is atomic and never replaces an existing file. Filesystems without hard
    links (some container bind mounts) fall back to an exists-check + rename.
    """
    try:
        os.link(tmp, dst)
    except FileExistsError:
        raise
    except OSError:  # pragma: no cover - filesystem without hard links
        if dst.exists():
            raise FileExistsError(f"database already exists: {dst}") from None
        tmp.replace(dst)
        return
    tmp.unlink()


def _remove_db_files(db: Path, *, sidecars_only: bool = False) -> None:
    for suffix in ("-wal", "-shm") if sidecars_only else ("", "-wal", "-shm"):
        db.with_name(db.name + suffix).unlink(missing_ok=True)
