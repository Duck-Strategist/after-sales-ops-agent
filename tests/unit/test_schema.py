import sqlite3
from pathlib import Path

import pytest

from aftersales.db.connection import connect, immediate_tx, init_schema

EXPECTED_TABLES = {
    "customers",
    "orders",
    "order_lines",
    "logistics",
    "warehouse_inspection",
    "tickets",
    "ticket_lines",
    "facts_snapshots",
    "proposals",
    "action_items",
    "approvals",
    "execution_grants",
    "ledger",
    "outbox",
    "notifications",
    "ticket_events",
    "security_audit_log",
    "llm_calls",
}
SHARED_TRIGGERS = {
    "trg_ledger_no_update",
    "trg_ledger_no_delete",
    "trg_events_no_update",
    "trg_events_no_delete",
}
GUARD_TRIGGERS = {
    "trg_ledger_no_over_refund",
    "trg_ledger_refund_reship_exclusive",
    "trg_ledger_single_reship",
}
NOW = "2026-10-31T23:59:59Z"


def _names(conn: sqlite3.Connection, kind: str) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%'", (kind,)
    ).fetchall()
    return {r[0] for r in rows}


def _seed_line(conn: sqlite3.Connection, net: int = 10000) -> None:
    conn.execute("INSERT INTO customers VALUES ('C1','Tmall',0,0,?)", (NOW,))
    conn.execute(
        "INSERT INTO orders VALUES ('O1','C1','Tmall','delivered','CNY',1000000,?,0,?,0,?,?,?)",
        (net, net, net, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO order_lines VALUES ('L1','O1',1,'SKU','小家电',1,?,?,0,?)", (net, net, net)
    )


_LEDGER_SEQ = iter(range(1, 10_000))


def _ledger(conn: sqlite3.Connection, entry: str, amount: int, line: str = "L1") -> None:
    n = next(_LEDGER_SEQ)
    conn.execute(
        "INSERT INTO ledger (txn_no, idempotency_key, request_fingerprint, order_id, customer_id,"
        " order_line_id, entry_type, amount_cny_cents, issuer, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (f"T{n}", f"k{n}", "fp", "O1", "C1", line, entry, amount, "test", NOW),
    )


def test_schema_objects(v2_conn: sqlite3.Connection) -> None:
    assert _names(v2_conn, "table") == EXPECTED_TABLES
    assert _names(v2_conn, "view") == {"v_line_refundable"}
    assert _names(v2_conn, "trigger") == SHARED_TRIGGERS | GUARD_TRIGGERS


def test_baseline_has_no_guards(baseline_conn: sqlite3.Connection) -> None:
    assert _names(baseline_conn, "trigger") == SHARED_TRIGGERS


def test_pragmas(v2_conn: sqlite3.Connection) -> None:
    assert v2_conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert v2_conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    assert v2_conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert v2_conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert v2_conn.isolation_level is None


def test_ledger_is_append_only(v2_conn: sqlite3.Connection) -> None:
    _seed_line(v2_conn)
    _ledger(v2_conn, "REFUND", 100)
    with pytest.raises(sqlite3.IntegrityError, match="LEDGER_IMMUTABLE"):
        v2_conn.execute("UPDATE ledger SET amount_cny_cents = 1")
    with pytest.raises(sqlite3.IntegrityError, match="LEDGER_IMMUTABLE"):
        v2_conn.execute("DELETE FROM ledger")


def test_events_append_only(baseline_conn: sqlite3.Connection) -> None:
    baseline_conn.execute(
        "INSERT INTO ticket_events (ticket_id, event, actor, created_at) VALUES ('T','E','s',?)",
        (NOW,),
    )
    with pytest.raises(sqlite3.IntegrityError, match="EVENTS_APPEND_ONLY"):
        baseline_conn.execute("UPDATE ticket_events SET event = 'X'")
    with pytest.raises(sqlite3.IntegrityError, match="EVENTS_APPEND_ONLY"):
        baseline_conn.execute("DELETE FROM ticket_events")


def test_guard_over_refund(v2_conn: sqlite3.Connection) -> None:
    _seed_line(v2_conn, net=10000)
    _ledger(v2_conn, "REFUND", 6000)
    _ledger(v2_conn, "REFUND", 4000)  # exactly to net is fine
    with pytest.raises(sqlite3.IntegrityError, match="OVER_REFUND"):
        _ledger(v2_conn, "REFUND", 1)
    row = v2_conn.execute("SELECT remaining_cny_cents FROM v_line_refundable").fetchone()
    assert row[0] == 0


def test_guard_refund_reship_exclusive(v2_conn: sqlite3.Connection) -> None:
    _seed_line(v2_conn)
    _ledger(v2_conn, "REFUND", 100)
    with pytest.raises(sqlite3.IntegrityError, match="REFUND_RESHIP_EXCLUSIVE"):
        _ledger(v2_conn, "RESHIP", 10000)


def test_guard_reship_then_refund_and_single_reship(v2_conn: sqlite3.Connection) -> None:
    _seed_line(v2_conn)
    _ledger(v2_conn, "RESHIP", 10000)
    with pytest.raises(sqlite3.IntegrityError, match="REFUND_RESHIP_EXCLUSIVE"):
        _ledger(v2_conn, "REFUND", 100)
    with pytest.raises(sqlite3.IntegrityError, match="DUPLICATE_RESHIP"):
        _ledger(v2_conn, "RESHIP", 10000)


def test_baseline_sandbox_allows_over_refund(baseline_conn: sqlite3.Connection) -> None:
    """baseline_v1 has no guards (SPEC §9.3); the auditor counts violations afterwards."""
    _seed_line(baseline_conn, net=10000)
    _ledger(baseline_conn, "REFUND", 10000)
    _ledger(baseline_conn, "REFUND", 10000)
    row = baseline_conn.execute("SELECT remaining_cny_cents FROM v_line_refundable").fetchone()
    assert row[0] == -10000


def test_idempotency_key_unique(v2_conn: sqlite3.Connection) -> None:
    _seed_line(v2_conn)
    args = ("TXA", "same-key", "fp", "O1", "C1", "L1", "REFUND", 100, "t", NOW)
    sql = (
        "INSERT INTO ledger (txn_no, idempotency_key, request_fingerprint, order_id, customer_id,"
        " order_line_id, entry_type, amount_cny_cents, issuer, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)"
    )
    v2_conn.execute(sql, args)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        v2_conn.execute(sql, ("TXB", *args[1:]))


def test_amount_must_be_positive(v2_conn: sqlite3.Connection) -> None:
    _seed_line(v2_conn)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _ledger(v2_conn, "REFUND", 0)


def test_paid_total_check(v2_conn: sqlite3.Connection) -> None:
    v2_conn.execute("INSERT INTO customers VALUES ('C1','Tmall',0,0,?)", (NOW,))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        v2_conn.execute(
            "INSERT INTO orders VALUES ('O1','C1','Tmall','delivered','CNY',1000000,"
            "100,10,100,10,95,?,?)",
            (NOW, NOW),
        )


def test_open_ticket_line_dedup_index(v2_conn: sqlite3.Connection) -> None:
    _seed_line(v2_conn)
    for tid in ("T1", "T2"):
        v2_conn.execute(
            "INSERT INTO tickets (id, customer_id, order_id, channel, mode, intake_reason_code,"
            " body_text, state, created_at, updated_at)"
            " VALUES (?, 'C1','O1','Tmall','workflow_v2','NO_REASON_RETURN','x','RECEIVED',?,?)",
            (tid, NOW, NOW),
        )
    v2_conn.execute("INSERT INTO ticket_lines VALUES ('T1','L1','NO_REASON_RETURN',NULL,1)")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        v2_conn.execute("INSERT INTO ticket_lines VALUES ('T2','L1','NO_REASON_RETURN',NULL,1)")
    v2_conn.execute("UPDATE ticket_lines SET is_open = 0 WHERE ticket_id = 'T1'")
    v2_conn.execute("INSERT INTO ticket_lines VALUES ('T2','L1','NO_REASON_RETURN',NULL,1)")


def test_foreign_keys_enforced(v2_conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        v2_conn.execute(
            "INSERT INTO orders VALUES ('O9','NOPE','Tmall','paid','CNY',1000000,1,0,1,0,1,?,NULL)",
            (NOW,),
        )


def test_immediate_tx_rolls_back(v2_conn: sqlite3.Connection) -> None:
    with pytest.raises(RuntimeError), immediate_tx(v2_conn):
        v2_conn.execute("INSERT INTO customers VALUES ('CX','Tmall',0,0,?)", (NOW,))
        raise RuntimeError("boom")
    assert v2_conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
    with immediate_tx(v2_conn):
        v2_conn.execute("INSERT INTO customers VALUES ('CY','Tmall',0,0,?)", (NOW,))
    assert v2_conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 1


def test_immediate_tx_takes_write_lock(tmp_path: Path) -> None:
    path = tmp_path / "lock.db"
    a = connect(path)
    init_schema(a, with_guards=True)
    b = connect(path)
    b.execute("PRAGMA busy_timeout = 0")
    try:
        with immediate_tx(a), pytest.raises(sqlite3.OperationalError, match="locked"):
            b.execute("BEGIN IMMEDIATE")
    finally:
        a.close()
        b.close()


def test_requested_amount_must_be_positive(v2_conn: sqlite3.Connection) -> None:
    _seed_line(v2_conn)
    sql = (
        "INSERT INTO tickets (id, customer_id, order_id, channel, mode, intake_reason_code,"
        " requested_amount_cny_cents, body_text, state, created_at, updated_at)"
        " VALUES (?, 'C1','O1','Tmall','workflow_v2','OTHER', ?, 'x','RECEIVED',?,?)"
    )
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        v2_conn.execute(sql, ("T1", -100, NOW, NOW))
    v2_conn.execute(sql, ("T2", None, NOW, NOW))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        v2_conn.execute("INSERT INTO ticket_lines VALUES ('T2','L1','OTHER',0,1)")
