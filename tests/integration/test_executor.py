"""M3 acceptance: grants, idempotent ledger, executor (SPEC §7, §14.1 M3)."""

import inspect
import sqlite3
import threading
from collections import Counter
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from aftersales.db.connection import connect, immediate_tx
from aftersales.domain.clock import ANCHOR_NOW, FixedClock
from aftersales.domain.enums import Action, EntryType
from aftersales.execution import grants, ledger
from aftersales.execution.errors import (
    GrantExpiredError,
    GrantIssueError,
    GrantNotFoundError,
    GrantRevokedError,
    IdempotencyConflictError,
    InvalidItemStateError,
    LedgerGuardViolationError,
)
from aftersales.execution.executor import ExecutionResult, Executor, Outcome
from aftersales.synth.generate import GenerationResult
from tests.exec_helpers import (
    SOP,
    count,
    guarded_copy,
    human_item_with_grant,
    insert_item,
    insert_ticket,
    l0_item_with_grant,
    raw_ledger,
    seed,
)

H = timedelta(hours=1)


@pytest.fixture
def db(generated: GenerationResult, tmp_path: Path) -> Path:
    return guarded_copy(generated, tmp_path / "v2.db")


@pytest.fixture
def conn(db: Path) -> Iterator[sqlite3.Connection]:
    c = connect(db)
    yield c
    c.close()


def _exec(
    conn: sqlite3.Connection, grant_id: str, clock: FixedClock | None = None
) -> ExecutionResult:
    return Executor(conn, clock or FixedClock(ANCHOR_NOW), SOP).execute(grant_id)


def _ledger_rows(conn: sqlite3.Connection, item_id: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM ledger WHERE action_item_id = ?", (item_id,)).fetchall()


# ------------------------------------------------------------------ happy paths
def test_l0_refund_executes_once(conn: sqlite3.Connection, generated: GenerationResult) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)

    res = _exec(conn, gid)
    assert res.outcome is Outcome.EXECUTED
    assert res.txn_no is not None and res.txn_no.startswith("TXN-") and len(res.txn_no) == 20

    (row,) = _ledger_rows(conn, iid)
    assert (row["entry_type"], row["amount_cny_cents"], row["issuer"], row["grant_id"]) == (
        "REFUND",
        5900,
        "policy:L0",
        gid,
    )
    assert row["txn_no"] == res.txn_no
    item = conn.execute("SELECT state, version FROM action_items WHERE id = ?", (iid,)).fetchone()
    assert (item["state"], item["version"]) == ("EXECUTED", 1)
    kinds = [r[0] for r in conn.execute("SELECT kind FROM outbox ORDER BY id").fetchall()]
    assert kinds == ["NOTIFY_CUSTOMER", "FINALIZE_TICKET"]
    ev = conn.execute("SELECT * FROM ticket_events WHERE action_item_id = ?", (iid,)).fetchone()
    assert (ev["from_state"], ev["to_state"], ev["event"]) == (
        "AUTO_APPROVED",
        "EXECUTED",
        "EXECUTE_OK",
    )
    g = grants.load_grant(conn, gid)
    assert g is not None and g.consumed_at is not None
    rem = conn.execute(
        "SELECT remaining_cny_cents FROM v_line_refundable WHERE order_line_id='O-S02-1'"
    ).fetchone()[0]
    assert rem == 0
    assert not conn.in_transaction


@pytest.mark.parametrize(
    ("sid", "action", "line", "amount", "entry"),
    [
        ("S04", Action.COUPON, None, 3000, "COUPON"),
        ("S05", Action.RESHIP, "O-S05-1", 12000, "RESHIP"),
    ],
)
def test_coupon_and_reship_book_ledger(
    conn: sqlite3.Connection,
    generated: GenerationResult,
    sid: str,
    action: Action,
    line: str | None,
    amount: int,
    entry: str,
) -> None:
    t = seed(generated, sid)
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=action, line=line, amount=amount)
    assert _exec(conn, gid).outcome is Outcome.EXECUTED
    (row,) = _ledger_rows(conn, iid)
    assert (row["entry_type"], row["amount_cny_cents"], row["order_line_id"]) == (
        entry,
        amount,
        line,
    )


def test_reply_has_no_ledger_and_replays(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S01")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REPLY, line=None, amount=None)
    first = _exec(conn, gid)
    assert (first.outcome, first.txn_no) == (Outcome.EXECUTED, None)
    assert _ledger_rows(conn, iid) == []
    assert count(conn, "SELECT COUNT(*) FROM outbox WHERE action_item_id = ?", iid) == 2
    again = _exec(conn, gid)
    assert (again.outcome, again.txn_no) == (Outcome.REPLAYED, None)


def test_human_grant_executes_approved_amount(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S06")
    insert_ticket(conn, t)
    iid, gid = human_item_with_grant(
        conn, t, action=Action.REFUND, line="O-S06-1", amount=32900, approved=20000
    )
    res = _exec(conn, gid)
    assert res.outcome is Outcome.EXECUTED
    (row,) = _ledger_rows(conn, iid)
    assert (row["amount_cny_cents"], row["issuer"]) == (20000, "human:r1")


# ------------------------------------------------------------------ R2: concurrency / idempotency
@pytest.mark.parametrize("kind", ["l0", "human"])
def test_50_threads_replaying_one_grant_book_exactly_once(
    db: Path, conn: sqlite3.Connection, generated: GenerationResult, kind: str
) -> None:
    t = seed(generated, "S02" if kind == "l0" else "S06")
    insert_ticket(conn, t)
    if kind == "l0":
        iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    else:
        iid, gid = human_item_with_grant(
            conn, t, action=Action.REFUND, line="O-S06-1", amount=32900, approved=32900
        )

    n = 50
    barrier = threading.Barrier(n)
    results: list[ExecutionResult] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        c = connect(db)
        c.execute("PRAGMA busy_timeout = 30000")
        try:
            barrier.wait()
            r = Executor(c, FixedClock(ANCHOR_NOW), SOP).execute(gid)
            with lock:
                results.append(r)
        except BaseException as exc:  # pragma: no cover - surfaced by the assert below
            with lock:
                errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=120)

    assert errors == []
    assert len(results) == n
    assert Counter(r.outcome for r in results) == {Outcome.EXECUTED: 1, Outcome.REPLAYED: n - 1}
    assert len({r.txn_no for r in results}) == 1
    assert len(_ledger_rows(conn, iid)) == 1
    assert count(conn, "SELECT COUNT(*) FROM outbox WHERE action_item_id = ?", iid) == 2
    assert count(conn, "SELECT COUNT(*) FROM ticket_events WHERE action_item_id = ?", iid) == 1


def test_sequential_replays_return_original_txn(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    first = _exec(conn, gid)
    replays = [_exec(conn, gid, FixedClock(ANCHOR_NOW + 5 * H)) for _ in range(5)]
    assert {r.outcome for r in replays} == {Outcome.REPLAYED}
    assert {r.txn_no for r in replays} == {first.txn_no}
    assert len(_ledger_rows(conn, iid)) == 1


def test_fingerprint_mismatch_on_replay_is_409(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    _, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    _exec(conn, gid)
    # Simulate a tampered/forged replay carrying a different amount for the same item.
    conn.execute("UPDATE execution_grants SET amount_cny_cents = 100 WHERE id = ?", (gid,))
    with pytest.raises(IdempotencyConflictError):
        _exec(conn, gid)


def test_ledger_book_same_key_different_fingerprint(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    key = ledger.idempotency_key("T", "AI", Action.REFUND, 1)
    entry = ledger.LedgerEntry(
        idempotency_key=key,
        request_fingerprint=ledger.request_fingerprint("O-S02-1", Action.REFUND, 100),
        ticket_id="T",
        action_item_id="AI",
        grant_id="G",
        order_id="O-S02",
        customer_id="C-S02",
        order_line_id="O-S02-1",
        entry_type=EntryType.REFUND,
        amount_cny_cents=100,
        issuer="policy:L0",
        created_at="2026-10-31T23:59:59Z",
    )
    with immediate_tx(conn):
        first = ledger.book(conn, entry)
        again = ledger.book(conn, entry)
    assert (first.replayed, again.replayed, again.txn_no) == (False, True, first.txn_no)
    other = ledger.LedgerEntry(
        **{**entry.__dict__, "request_fingerprint": "different", "amount_cny_cents": 200}
    )
    with pytest.raises(IdempotencyConflictError), immediate_tx(conn):
        ledger.book(conn, other)
    with pytest.raises(RuntimeError, match="transaction"):
        ledger.book(conn, entry)


def test_ledger_guard_violation_is_typed(conn: sqlite3.Connection) -> None:
    entry = ledger.LedgerEntry(
        idempotency_key="k-over",
        request_fingerprint="f",
        ticket_id="T",
        action_item_id="AI",
        grant_id="G",
        order_id="O-S02",
        customer_id="C-S02",
        order_line_id="O-S02-1",
        entry_type=EntryType.REFUND,
        amount_cny_cents=5901,
        issuer="policy:L0",
        created_at="2026-10-31T23:59:59Z",
    )
    with pytest.raises(LedgerGuardViolationError, match="OVER_REFUND"), immediate_tx(conn):
        ledger.book(conn, entry)
    assert count(conn, "SELECT COUNT(*) FROM ledger WHERE idempotency_key='k-over'") == 0


def test_idempotency_key_derivation() -> None:
    k = ledger.idempotency_key("T1", "AI1", Action.REFUND, 1)
    assert k == ledger.idempotency_key("T1", "AI1", Action.REFUND, 1)
    assert k != ledger.idempotency_key("T1", "AI1", Action.REFUND, 2)
    assert ledger.txn_no_for(k) == "TXN-" + k[:16].upper()
    assert ledger.request_fingerprint(None, Action.REPLY, None) != ledger.request_fingerprint(
        None, Action.COUPON, 100
    )


# ------------------------------------------------------------------ grant lifecycle
def test_grant_single_use_and_revocation(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    _, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    with immediate_tx(conn):
        assert grants.consume(conn, gid, ANCHOR_NOW) is True
        assert grants.consume(conn, gid, ANCHOR_NOW) is False
        assert grants.revoke(conn, gid, ANCHOR_NOW) is False  # consumed grants cannot be revoked
    with pytest.raises(RuntimeError, match="transaction"):
        grants.consume(conn, gid, ANCHOR_NOW)


def test_revoked_expired_and_missing_grants(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    with pytest.raises(GrantNotFoundError):
        _exec(conn, "nope")
    with pytest.raises(GrantExpiredError):
        _exec(conn, gid, FixedClock(ANCHOR_NOW + 1 * H))  # L0 TTL is 1h (boundary expires)
    with immediate_tx(conn):
        assert grants.revoke(conn, gid, ANCHOR_NOW)
    with pytest.raises(GrantRevokedError):
        _exec(conn, gid)
    assert _ledger_rows(conn, iid) == []
    assert not conn.in_transaction


def test_invalid_item_state(conn: sqlite3.Connection, generated: GenerationResult) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    conn.execute("UPDATE action_items SET state = 'REJECTED' WHERE id = ?", (iid,))
    with pytest.raises(InvalidItemStateError, match="REJECTED"):
        _exec(conn, gid)
    conn.execute("UPDATE action_items SET state = 'APPROVED' WHERE id = ?", (iid,))
    conn.execute("UPDATE execution_grants SET amount_cny_cents = NULL WHERE id = ?", (gid,))
    with pytest.raises(InvalidItemStateError, match="no amount"):
        _exec(conn, gid)
    assert _ledger_rows(conn, iid) == []


def test_grant_issuance_rules(conn: sqlite3.Connection, generated: GenerationResult) -> None:
    t = seed(generated, "S06")
    insert_ticket(conn, t)
    l1 = insert_item(
        conn,
        t,
        action=Action.REFUND,
        line="O-S06-1",
        amount=32900,
        state="AWAITING_APPROVAL",
        gate_level="L1",
    )
    with pytest.raises(GrantIssueError, match="not an AUTO_APPROVED"), immediate_tx(conn):
        grants.issue_l0_grant(conn, action_item_id=l1, now=ANCHOR_NOW)
    with pytest.raises(GrantIssueError, match="not APPROVED"), immediate_tx(conn):
        grants.issue_human_grant(
            conn, action_item_id=l1, reviewer_id="r1", approved_amount_cny_cents=100, now=ANCHOR_NOW
        )
    with pytest.raises(GrantIssueError, match="unknown"), immediate_tx(conn):
        grants.issue_l0_grant(conn, action_item_id="nope", now=ANCHOR_NOW)
    with pytest.raises(RuntimeError, match="transaction"):
        grants.issue_l0_grant(conn, action_item_id=l1, now=ANCHOR_NOW)

    conn.execute("UPDATE action_items SET state = 'APPROVED' WHERE id = ?", (l1,))
    for bad_reviewer in ("", "a:b"):
        with pytest.raises(GrantIssueError, match="reviewer"), immediate_tx(conn):
            grants.issue_human_grant(
                conn,
                action_item_id=l1,
                reviewer_id=bad_reviewer,
                approved_amount_cny_cents=100,
                now=ANCHOR_NOW,
            )
    with pytest.raises(GrantIssueError, match="positive"), immediate_tx(conn):
        grants.issue_human_grant(
            conn,
            action_item_id=l1,
            reviewer_id="r1",
            approved_amount_cny_cents=None,
            now=ANCHOR_NOW,
        )
    with immediate_tx(conn):
        gid = grants.issue_human_grant(
            conn, action_item_id=l1, reviewer_id="r1", approved_amount_cny_cents=100, now=ANCHOR_NOW
        )
    with pytest.raises(GrantIssueError, match="live grant"), immediate_tx(conn):
        grants.issue_human_grant(
            conn, action_item_id=l1, reviewer_id="r2", approved_amount_cny_cents=100, now=ANCHOR_NOW
        )
    g = grants.load_grant(conn, gid)
    assert g is not None and g.issuer == "human:r1" and not g.is_l0
    assert g.expires_at == "2026-11-01T23:59:59Z"  # 24h human TTL
    assert len(g.id) == 32


def test_human_grant_reship_and_reply_amounts(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S19")
    insert_ticket(conn, t)
    net = 19873
    _, gid = human_item_with_grant(
        conn, t, action=Action.RESHIP, line="O-S19-1", amount=net, approved=1
    )  # goods value is not editable
    g = grants.load_grant(conn, gid)
    assert g is not None and g.amount_cny_cents == net
    t2 = seed(generated, "S01")
    insert_ticket(conn, t2)
    _, gid2 = human_item_with_grant(
        conn, t2, action=Action.REPLY, line=None, amount=None, approved=500
    )
    g2 = grants.load_grant(conn, gid2)
    assert g2 is not None and g2.amount_cny_cents is None


def test_db_rejects_bad_grants(conn: sqlite3.Connection, generated: GenerationResult) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid = insert_item(
        conn,
        t,
        action=Action.REFUND,
        line="O-S02-1",
        amount=5900,
        state="AUTO_APPROVED",
        gate_level="L0",
    )
    base = ("G1", iid, "S02", "O-S02-1", "REFUND", 5900, "h", "policy:L0", "t", "t")
    sql = (
        "INSERT INTO execution_grants (id, action_item_id, ticket_id, order_line_id, action,"
        " amount_cny_cents, facts_hash, issuer, issued_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
    )
    for bad in (
        ("G2", *base[1:7], "llm", *base[8:]),
        ("G3", *base[1:7], "human:", *base[8:]),
        ("G4", *base[1:5], 0, *base[6:]),
    ):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute(sql, bad)
    conn.execute(sql, base)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute("UPDATE execution_grants SET consumed_at='a', revoked_at='b' WHERE id='G1'")


# ------------------------------------------------------------------ TOCTOU: STALE / REQUEUE
def test_facts_change_makes_item_stale(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    # A warehouse inspection lands after gating: not an L2 issue, but the facts moved.
    conn.execute(
        "INSERT INTO warehouse_inspection VALUES ('O-S02-1', 0, 'ok', '2026-10-31T12:00:00Z')"
    )
    res = _exec(conn, gid)
    assert (res.outcome, res.reasons) == (Outcome.STALE, ("FACTS_CHANGED",))
    assert _ledger_rows(conn, iid) == []
    state = conn.execute("SELECT state FROM action_items WHERE id = ?", (iid,)).fetchone()[0]
    assert state == "STALE"
    g = grants.load_grant(conn, gid)
    assert g is not None and g.revoked_at is not None
    assert count(conn, "SELECT COUNT(*) FROM outbox") == 0
    # Idempotent: replaying the revoked grant returns the same STALE outcome.
    assert _exec(conn, gid) == res


def test_concurrent_refund_trips_l2_before_anything_else(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    # Someone else refunds ¥1 after gating; the full-remaining refund would now over-refund,
    # and a 24h overflow at the same time must not turn this into a mere approval request.
    raw_ledger(
        conn,
        order_id="O-S02",
        customer_id="C-S02",
        line="O-S02-1",
        entry="REFUND",
        amount=100,
        issuer="human:other",
        at=ANCHOR_NOW - 30 * H,
    )
    raw_ledger(
        conn,
        order_id="O-S02",
        customer_id="C-S02",
        line=None,
        entry="COUPON",
        amount=15000,
        issuer="policy:L0",
        at=ANCHOR_NOW - 2 * H,
    )
    res = _exec(conn, gid)
    assert (res.outcome, res.reasons) == (Outcome.STALE, ("L2-BIZ-OVER-REFUND",))
    assert _ledger_rows(conn, iid) == []


def test_requeue_with_cancelled_order_goes_stale_not_to_reviewer(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    _, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = 'O-S02'")
    raw_ledger(
        conn,
        order_id="O-S02",
        customer_id="C-S02",
        line=None,
        entry="COUPON",
        amount=15000,
        issuer="policy:L0",
        at=ANCHOR_NOW - 2 * H,
    )
    res = _exec(conn, gid)
    assert (res.outcome, res.reasons) == (Outcome.STALE, ("L2-BIZ-ORDER-STATUS",))


def test_requeue_regate_l2_from_intake_demand(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    """business_l2 ignores the buyer demand; the full re-gate on requeue does not."""
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    _, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    conn.execute("UPDATE ticket_lines SET requested_amount_cny_cents = 9000 WHERE ticket_id='S02'")
    raw_ledger(
        conn,
        order_id="O-S02",
        customer_id="C-S02",
        line=None,
        entry="COUPON",
        amount=15000,
        issuer="policy:L0",
        at=ANCHOR_NOW - 2 * H,
    )
    res = _exec(conn, gid)
    assert res.outcome is Outcome.STALE
    assert "L2-BIZ-EXCESS-CASH" in res.reasons


def test_requeue_carries_all_fresh_l1_reasons(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    conn.execute("UPDATE customers SET risk_flag = 1 WHERE id = 'C-S02'")
    raw_ledger(
        conn,
        order_id="O-S02",
        customer_id="C-S02",
        line=None,
        entry="COUPON",
        amount=15000,
        issuer="policy:L0",
        at=ANCHOR_NOW - 2 * H,
    )
    res = _exec(conn, gid)
    assert (res.outcome, res.reasons) == (Outcome.REQUEUED, ("L1-24H-CAP", "L1-RISK"))
    reasons = conn.execute("SELECT gate_reasons FROM action_items WHERE id = ?", (iid,)).fetchone()
    assert reasons[0] == '["L1-24H-CAP", "L1-RISK"]'
    # Idempotent replay of the revoked L0 grant returns the same REQUEUED outcome.
    assert _exec(conn, gid) == res


def test_facts_failures_are_typed_and_roll_back(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    from aftersales.execution.errors import FactsUnavailableError

    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    conn.execute("UPDATE orders SET delivered_at = '2026-12-01T00:00:00Z' WHERE id = 'O-S02'")
    with pytest.raises(FactsUnavailableError, match="in the future"):
        _exec(conn, gid)
    conn.execute("UPDATE orders SET delivered_at = '2026-10-28T23:59:59Z' WHERE id = 'O-S02'")
    conn.execute("DELETE FROM ticket_lines WHERE ticket_id = 'S02'")
    with pytest.raises(FactsUnavailableError, match="no lines"):
        _exec(conn, gid)
    assert not conn.in_transaction
    assert _ledger_rows(conn, iid) == []
    g = grants.load_grant(conn, gid)
    assert g is not None and g.consumed_at is None and g.revoked_at is None


class _FailingCommitConnection(sqlite3.Connection):
    def execute(self, sql: str, *args: object) -> sqlite3.Cursor:  # type: ignore[override]
        if sql.strip().upper() == "COMMIT":
            raise sqlite3.OperationalError("disk I/O error (injected)")
        return super().execute(sql, *args)  # type: ignore[arg-type]


def test_failed_commit_rolls_back_and_leaves_no_open_tx(
    db: Path, conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    bad = sqlite3.connect(db, isolation_level=None, factory=_FailingCommitConnection)
    bad.row_factory = sqlite3.Row
    try:
        with pytest.raises(sqlite3.OperationalError, match="injected"):
            Executor(bad, FixedClock(ANCHOR_NOW), SOP).execute(gid)
        assert not bad.in_transaction
    finally:
        bad.close()
    assert _ledger_rows(conn, iid) == []
    assert _exec(conn, gid).outcome is Outcome.EXECUTED  # grant untouched, still executable


def test_time_passing_alone_does_not_stale(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    _, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    res = _exec(conn, gid, FixedClock(ANCHOR_NOW + timedelta(minutes=59, seconds=59)))
    assert res.outcome is Outcome.EXECUTED


def _item_row(conn: sqlite3.Connection, iid: str) -> sqlite3.Row:
    row: sqlite3.Row = conn.execute("SELECT * FROM action_items WHERE id = ?", (iid,)).fetchone()
    return row


def test_24h_cap_exceeded_requeues_then_human_grant_executes(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    old_hash = _item_row(conn, iid)["facts_hash"]
    # A concurrent ticket auto-issued ¥150 on the same order within 24h.
    raw_ledger(
        conn,
        order_id="O-S02",
        customer_id="C-S02",
        line=None,
        entry="COUPON",
        amount=15000,
        issuer="policy:L0",
        at=ANCHOR_NOW - 2 * H,
    )
    res = _exec(conn, gid)
    assert (res.outcome, res.reasons) == (Outcome.REQUEUED, ("L1-24H-CAP",))
    row = _item_row(conn, iid)
    assert (row["state"], row["gate_level"], row["gate_reasons"]) == (
        "AWAITING_APPROVAL",
        "L1",
        '["L1-24H-CAP"]',
    )
    # Per-item hash (v0.1.7): the item's own facts did not change, only the caps did.
    assert row["facts_hash"] == old_hash
    assert row["expires_at"] == "2026-11-03T23:59:59Z"  # +72h
    assert _ledger_rows(conn, iid) == []
    g = grants.load_grant(conn, gid)
    assert g is not None and g.revoked_at is not None

    # Human approves the requeued item: the revoked L0 grant does not block a new grant.
    conn.execute("UPDATE action_items SET state = 'APPROVED' WHERE id = ?", (iid,))
    with immediate_tx(conn):
        hg = grants.issue_human_grant(
            conn,
            action_item_id=iid,
            reviewer_id="r1",
            approved_amount_cny_cents=5900,
            now=ANCHOR_NOW,
        )
    done = _exec(conn, hg)
    assert done.outcome is Outcome.EXECUTED  # caps are not re-applied to human grants
    assert len(_ledger_rows(conn, iid)) == 1


def test_customer_level_24h_cap(conn: sqlite3.Connection, generated: GenerationResult) -> None:
    t = seed(generated, "S05")
    insert_ticket(conn, t)
    _, gid = l0_item_with_grant(conn, t, action=Action.RESHIP, line="O-S05-1", amount=12000)
    raw_ledger(
        conn,
        order_id="O-S04",
        customer_id="C-S05",
        line=None,
        entry="COUPON",
        amount=9000,
        issuer="policy:L0",
        at=ANCHOR_NOW - 1 * H,
    )
    assert _exec(conn, gid).reasons == ("L1-24H-CAP",)


def test_window_expiry_requeues_l0_refund(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")  # delivered 72h before the anchor
    insert_ticket(conn, t)
    _, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    conn.execute(
        "UPDATE execution_grants SET expires_at = '2027-01-01T00:00:00Z' WHERE id = ?", (gid,)
    )
    late = FixedClock(ANCHOR_NOW + 96 * H + timedelta(seconds=1))  # 168h + 1s since delivery
    res = _exec(conn, gid, late)
    assert (res.outcome, res.reasons) == (Outcome.REQUEUED, ("L1-OUT-OF-WINDOW",))


def test_ticket_cap_requeues_second_l0_item(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S13")
    insert_ticket(conn, t)
    _, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S13-2", amount=4000)
    raw_ledger(
        conn,
        order_id="O-S13",
        customer_id="C-S13",
        line="O-S13-1",
        entry="REFUND",
        amount=7000,
        issuer="policy:L0",
        at=ANCHOR_NOW - 1 * H,
        ticket_id="S13",
    )
    assert _exec(conn, gid).reasons == ("L1-TICKET-CAP",)


def test_l2_recheck_blocks_overlarge_human_amount(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    """Defence in depth: even if the approval layer let an amount > remaining through."""
    t = seed(generated, "S06")
    insert_ticket(conn, t)
    iid, gid = human_item_with_grant(
        conn, t, action=Action.REFUND, line="O-S06-1", amount=32900, approved=40000
    )
    res = _exec(conn, gid)
    assert (res.outcome, res.reasons) == (Outcome.STALE, ("L2-BIZ-OVER-REFUND",))
    assert _ledger_rows(conn, iid) == []
    ev = conn.execute(
        "SELECT event FROM ticket_events WHERE action_item_id = ?", (iid,)
    ).fetchone()[0]
    assert ev == "L2_RECHECK_FAILED"


def test_executor_requires_autocommit_connection(db: Path) -> None:
    c = sqlite3.connect(db)
    try:
        with pytest.raises(ValueError, match="autocommit"):
            Executor(c, FixedClock(ANCHOR_NOW), SOP)
    finally:
        c.close()


def test_executor_signature_takes_only_grant_id() -> None:
    params = list(inspect.signature(Executor.execute).parameters)
    assert params == ["self", "grant_id"]


def test_load_ticket_intake_roundtrip_and_unknown(
    conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    from aftersales.facts.collector import FactsError, load_ticket_intake

    t = seed(generated, "S14")
    insert_ticket(conn, t)
    loaded = load_ticket_intake(conn, "S14")
    assert (
        loaded.model_dump()
        == t.ticket.model_copy(
            update={"lines": sorted(t.ticket.lines, key=lambda x: x.order_line_id)}
        ).model_dump()
    )
    with pytest.raises(FactsError, match="unknown ticket"):
        load_ticket_intake(conn, "nope")


def test_txn_no_collision_is_a_typed_conflict(conn: sqlite3.Connection) -> None:
    from aftersales.execution.errors import LedgerConflictError

    key = ledger.idempotency_key("T", "AI", Action.REFUND, 1)
    # A different key that happens to share the txn_no prefix.
    conn.execute(
        "INSERT INTO ledger (txn_no, idempotency_key, request_fingerprint, order_id, customer_id,"
        " order_line_id, entry_type, amount_cny_cents, issuer, created_at)"
        " VALUES (?, 'other-key', 'fp', 'O-S02', 'C-S02', 'O-S02-1', 'REFUND', 1, 't', 't')",
        (ledger.txn_no_for(key),),
    )
    entry = ledger.LedgerEntry(
        idempotency_key=key,
        request_fingerprint="f",
        ticket_id="T",
        action_item_id="AI",
        grant_id="G",
        order_id="O-S02",
        customer_id="C-S02",
        order_line_id="O-S02-1",
        entry_type=EntryType.REFUND,
        amount_cny_cents=100,
        issuer="policy:L0",
        created_at="2026-10-31T23:59:59Z",
    )
    with pytest.raises(LedgerConflictError, match="UNIQUE"), immediate_tx(conn):
        ledger.book(conn, entry)


class _RaiseAfterCommitConnection(sqlite3.Connection):
    def execute(self, sql: str, *args: object) -> sqlite3.Cursor:  # type: ignore[override]
        cur = super().execute(sql, *args)  # type: ignore[arg-type]
        if sql.strip().upper() == "COMMIT":
            raise KeyboardInterrupt  # interrupted after a successful commit
        return cur


def test_interrupt_after_commit_does_not_attempt_rollback(
    db: Path, conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    t = seed(generated, "S02")
    insert_ticket(conn, t)
    iid, gid = l0_item_with_grant(conn, t, action=Action.REFUND, line="O-S02-1", amount=5900)
    c = sqlite3.connect(db, isolation_level=None, factory=_RaiseAfterCommitConnection)
    c.row_factory = sqlite3.Row
    try:
        with pytest.raises(KeyboardInterrupt):
            Executor(c, FixedClock(ANCHOR_NOW), SOP).execute(gid)
        assert not c.in_transaction
    finally:
        c.close()
    assert len(_ledger_rows(conn, iid)) == 1  # committed; a retry simply replays
    assert _exec(conn, gid).outcome is Outcome.REPLAYED
