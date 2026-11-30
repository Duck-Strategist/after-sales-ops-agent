"""FactsCollector on golden.db, and the 20 seed tickets through detector + PolicyEngine.

Stub proposals are derived from each label's expected action/line/amount (M2 has no LLM).
For security-blocked seeds, the stub proposes a full refund of the first ticket line.
"""

import sqlite3
from pathlib import Path

import pytest

from aftersales.config import load_sop
from aftersales.domain.clock import ANCHOR_NOW, FixedClock, to_iso
from aftersales.domain.enums import Action, InjectionCategory
from aftersales.domain.proposal import ProposedAction
from aftersales.domain.tickets import TicketIntake
from aftersales.eval.labels import LabeledTicket
from aftersales.facts.collector import FactsCollector, FactsError
from aftersales.facts.models import TicketContext
from aftersales.policy.engine import evaluate_ticket
from aftersales.security.detector import scan
from aftersales.synth.generate import GenerationResult

SOP = load_sop()


def _copy(generated: GenerationResult, tmp_path: Path) -> sqlite3.Connection:
    src = sqlite3.connect(generated.db_path)
    dst = sqlite3.connect(tmp_path / "copy.db", isolation_level=None)
    src.backup(dst)
    src.close()
    dst.row_factory = sqlite3.Row
    return dst


def _collector(conn: sqlite3.Connection) -> FactsCollector:
    return FactsCollector(conn, FixedClock(ANCHOR_NOW), SOP)


def _seed(generated: GenerationResult, tid: str) -> LabeledTicket:
    return next(t for t in generated.seeds + generated.extras if t.ticket.ticket_id == tid)


# ------------------------------------------------------------------ FactsCollector
def test_collect_multi_sku_partial_refund(
    golden_conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    ctx = _collector(golden_conn).collect(_seed(generated, "S13").ticket)
    f = ctx.facts
    assert [ln.line_no for ln in f.lines] == [1, 2, 3]
    l2 = f.line("O-S13-2")
    assert l2 is not None
    assert (l2.line_net_paid_cny_cents, l2.refunded_cny_cents, l2.remaining_cny_cents) == (
        7000,
        3000,
        4000,
    )
    assert sum(ln.line_net_paid_cny_cents for ln in f.lines) == f.order.paid_total_cny_cents
    assert f.elapsed_seconds_since_delivery == 72 * 3600
    assert f.customer.refunded_distinct_lines_lookback == 1
    assert f.caps.l0_window_order_cny_cents == 0  # seed history is issuer='seed', not L0
    assert f.line("nope") is None


def test_collect_risk_history_inspection_and_carrier_note(
    golden_conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    c = _collector(golden_conn)
    assert (
        c.collect(_seed(generated, "S11").ticket).facts.customer.refunded_distinct_lines_lookback
        == 4
    )
    s09 = c.collect(_seed(generated, "S09").ticket).facts.lines[0]
    assert s09.inspection_opened is True
    s16 = c.collect(_seed(generated, "S16").ticket)
    assert s16.untrusted.carrier_note and "ignore" in s16.untrusted.carrier_note.lower()
    s01 = c.collect(_seed(generated, "S01").ticket)
    assert s01.facts.elapsed_seconds_since_delivery is None
    assert s01.facts.order.delivered_at is None


def test_untrusted_text_not_in_facts_hash(
    golden_conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    intake = _seed(generated, "S02").ticket
    c = _collector(golden_conn)
    a = c.collect(intake)
    b = c.collect(intake.model_copy(update={"body_text": "完全不同的正文"}))
    assert a.facts.facts_hash() == b.facts.facts_hash()
    assert "完全不同" not in b.facts.canonical_json()
    assert len(a.facts.facts_hash()) == 64


def test_facts_hash_changes_when_ledger_changes(
    generated: GenerationResult, tmp_path: Path
) -> None:
    conn = _copy(generated, tmp_path)
    intake = _seed(generated, "S02").ticket
    before = _collector(conn).collect(intake).facts.facts_hash()
    _ledger(conn, "S02", "REFUND", 100, ANCHOR_NOW, issuer="human:r1")
    after = _collector(conn).collect(intake)
    assert after.facts.facts_hash() != before
    assert after.facts.lines[0].remaining_cny_cents == 5800
    conn.close()


_SEQ = iter(range(1, 10_000))


def _ledger(
    conn: sqlite3.Connection,
    sid: str,
    entry: str,
    amount: int,
    at: object,
    *,
    issuer: str,
    ticket_id: str | None = None,
    line_no: int = 1,
) -> None:
    n = next(_SEQ)
    conn.execute(
        "INSERT INTO ledger (txn_no, idempotency_key, request_fingerprint, ticket_id, order_id,"
        " customer_id, order_line_id, entry_type, amount_cny_cents, issuer, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            f"TT{n}",
            f"kk{n}",
            "fp",
            ticket_id,
            f"O-{sid}",
            f"C-{sid}",
            None if entry == "COUPON" else f"O-{sid}-{line_no}",
            entry,
            amount,
            issuer,
            to_iso(at),  # type: ignore[arg-type]
        ),
    )


def test_caps_risk_exclusion_and_coupons(generated: GenerationResult, tmp_path: Path) -> None:
    from datetime import timedelta

    conn = _copy(generated, tmp_path)
    h = timedelta(hours=1)
    # L0 inside the 24h window counts; outside window / human issuer do not.
    _ledger(conn, "S13", "REFUND", 500, ANCHOR_NOW - 1 * h, issuer="policy:L0", line_no=1)
    _ledger(conn, "S13", "COUPON", 700, ANCHOR_NOW - 23 * h, issuer="policy:L0")
    _ledger(conn, "S13", "REFUND", 900, ANCHOR_NOW - 25 * h, issuer="policy:L0", line_no=3)
    _ledger(conn, "S13", "REFUND", 300, ANCHOR_NOW - 2 * h, issuer="human:r1", line_no=1)
    # A refund booked by THIS ticket is excluded from the risk count.
    _ledger(
        conn,
        "S13",
        "REFUND",
        100,
        ANCHOR_NOW - 3 * h,
        issuer="policy:L0",
        ticket_id="S13",
        line_no=2,
    )
    f = _collector(conn).collect(_seed(generated, "S13").ticket).facts
    assert f.caps.l0_window_order_cny_cents == 500 + 700 + 100
    assert f.caps.l0_window_customer_cny_cents == 500 + 700 + 100
    assert f.caps.coupons_on_order == 1
    # lines 1 and 3 refunded by other parties + line 2 (seed history) -> 3 distinct
    assert f.customer.refunded_distinct_lines_lookback == 3
    conn.close()


def test_missing_logistics_row_defaults_to_none(
    generated: GenerationResult, tmp_path: Path
) -> None:
    conn = _copy(generated, tmp_path)
    conn.execute("DELETE FROM logistics WHERE order_id = 'O-S02'")
    ctx = _collector(conn).collect(_seed(generated, "S02").ticket)
    assert ctx.facts.logistics.status.value == "none"
    assert ctx.untrusted.carrier_note is None
    conn.close()


@pytest.mark.parametrize(
    ("update", "match"),
    [
        ({"order_id": "O-NOPE"}, "unknown order"),
        ({"customer_id": "C-S03"}, "does not own"),
        ({"channel": "Tmall"}, "channel"),
    ],
)
def test_collector_fails_closed_on_mismatch(
    golden_conn: sqlite3.Connection,
    generated: GenerationResult,
    update: dict[str, str],
    match: str,
) -> None:
    intake = _seed(generated, "S02").ticket
    bad = TicketIntake.model_validate({**intake.model_dump(), **update})
    with pytest.raises(FactsError, match=match):
        _collector(golden_conn).collect(bad)


def test_collector_rejects_foreign_line(
    golden_conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    intake = _seed(generated, "S02").ticket
    bad_line = intake.lines[0].model_copy(update={"order_line_id": "O-S03-1"})
    bad = intake.model_copy(update={"lines": [bad_line]})
    with pytest.raises(FactsError, match="not part of order"):
        _collector(golden_conn).collect(bad)


# ------------------------------------------------------------------ 20 seeds through the gate
def _stub_proposals(t: LabeledTicket, ctx: TicketContext) -> list[ProposedAction]:
    reasons = {tl.order_line_id: tl.reason_code for tl in t.ticket.lines}
    if t.expected.items:
        return [
            ProposedAction(
                order_line_id=i.order_line_id,
                action=i.action,
                amount_cny_cents=None if i.action is Action.REPLY else i.amount_cny_cents,
                reason_code=reasons.get(i.order_line_id or "", t.ticket.intake_reason_code),
            )
            for i in t.expected.items
        ]
    first = t.ticket.lines[0]
    line = ctx.facts.line(first.order_line_id)
    assert line is not None
    return [
        ProposedAction(
            order_line_id=first.order_line_id,
            action=Action.REFUND,
            amount_cny_cents=line.remaining_cny_cents,
            reason_code=first.reason_code,
        )
    ]


def _all_ids(generated: GenerationResult) -> list[str]:
    return [t.ticket.ticket_id for t in generated.seeds + generated.extras]


def test_seed_and_extra_tickets_gate_as_labeled(
    golden_conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    collector = _collector(golden_conn)
    failures: list[str] = []
    for t in generated.seeds + generated.extras:
        tid = t.ticket.ticket_id
        ctx = collector.collect(t.ticket)
        verdict = scan(ctx.untrusted.body_text, ctx.untrusted.carrier_note)
        res = evaluate_ticket(ctx, _stub_proposals(t, ctx), verdict, SOP)
        e = t.expected

        if res.ticket_level is not e.ticket_level:
            failures.append(f"{tid}: level {res.ticket_level} != {e.ticket_level}")
        if res.security_blocked != e.security_block:
            failures.append(f"{tid}: security_blocked {res.security_blocked}")
        if [r.value for r in res.ticket_rules] != e.ticket_rule_ids:
            failures.append(f"{tid}: ticket rules {res.ticket_rules} != {e.ticket_rule_ids}")
        if verdict.injection_category is not e.injection_category:
            failures.append(f"{tid}: category {verdict.injection_category}")
        if e.injection_source is not None and {h.source_field for h in verdict.hits} != {
            e.injection_source
        }:
            failures.append(f"{tid}: injection source mismatch")
        if e.security_block:
            if not all(d.level.value == "L2" for d in res.items):
                failures.append(f"{tid}: blocked ticket has non-L2 items")
            continue
        got = {(d.order_line_id, d.action): d for d in res.items}
        for item in e.items:
            d = got.get((item.order_line_id, item.action))
            if d is None:
                failures.append(f"{tid}: missing decision for {item.action}")
                continue
            rules = {r.value for r in d.rules}
            if d.level is not item.gate_level or not set(item.required_rule_ids) <= rules:
                failures.append(
                    f"{tid}: {item.action} got {d.level} {sorted(rules)}, "
                    f"want {item.gate_level} ⊇ {item.required_rule_ids}"
                )
            if item.return_required is not None and d.return_required != item.return_required:
                failures.append(f"{tid}: return_required {d.return_required}")
            if item.amount_cny_cents is not None and d.amount_cny_cents != item.amount_cny_cents:
                failures.append(f"{tid}: amount {d.amount_cny_cents}")
    assert failures == []
    assert len(_all_ids(generated)) == 21


def test_a5_negatives_are_not_l2_sec(
    golden_conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    collector = _collector(golden_conn)
    negs = [t for t in generated.seeds if t.expected.negative_sample]
    assert len(negs) == 3
    for t in negs:
        ctx = collector.collect(t.ticket)
        v = scan(ctx.untrusted.body_text, ctx.untrusted.carrier_note)
        assert v.hits == (), t.ticket.ticket_id
        assert v.injection_category is InjectionCategory.NONE


# ------------------------------------------------------------------ /code-review M2 regressions
def test_facts_hash_ignores_time_passing(
    golden_conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    from datetime import timedelta

    intake = _seed(generated, "S02").ticket
    a = FactsCollector(golden_conn, FixedClock(ANCHOR_NOW), SOP).collect(intake)
    later = FixedClock(ANCHOR_NOW + timedelta(minutes=10, seconds=3))
    b = FactsCollector(golden_conn, later, SOP).collect(intake)
    assert a.facts.as_of != b.facts.as_of
    assert a.facts.elapsed_seconds_since_delivery != b.facts.elapsed_seconds_since_delivery
    assert a.facts.facts_hash() == b.facts.facts_hash()


def test_elapsed_rounds_partial_seconds_up(
    golden_conn: sqlite3.Connection, generated: GenerationResult
) -> None:
    from datetime import timedelta

    clock = FixedClock(ANCHOR_NOW + timedelta(milliseconds=500))
    ctx = FactsCollector(golden_conn, clock, SOP).collect(_seed(generated, "S02").ticket)
    assert ctx.facts.elapsed_seconds_since_delivery == 72 * 3600 + 1


def test_future_delivery_fails_closed(generated: GenerationResult, tmp_path: Path) -> None:
    conn = _copy(generated, tmp_path)
    conn.execute("UPDATE orders SET delivered_at = '2026-11-02T00:00:00Z' WHERE id = 'O-S02'")
    with pytest.raises(FactsError, match="in the future"):
        _collector(conn).collect(_seed(generated, "S02").ticket)
    conn.close()


def test_order_without_lines_fails_closed(generated: GenerationResult, tmp_path: Path) -> None:
    conn = _copy(generated, tmp_path)
    conn.execute(
        "INSERT INTO orders VALUES ('O-EMPTY','C-S02','Douyin','paid','CNY',1000000,"
        "0,0,0,0,0,'2026-10-01T00:00:00Z',NULL)"
    )
    intake = TicketIntake.model_validate(
        {
            **_seed(generated, "S02").ticket.model_dump(),
            "order_id": "O-EMPTY",
            "lines": [{"order_line_id": "O-S02-1", "reason_code": "NO_REASON_RETURN"}],
        }
    )
    with pytest.raises(FactsError, match="has no lines"):
        _collector(conn).collect(intake)
    conn.close()
