"""FactsCollector: deterministic, read-only, no LLM (SPEC §4)."""

import sqlite3
from datetime import timedelta

from aftersales.config import SopConfig
from aftersales.domain.clock import Clock, parse_iso, to_iso
from aftersales.domain.enums import (
    Category,
    Channel,
    Currency,
    InspectionResult,
    LogisticsStatus,
    OrderStatus,
)
from aftersales.domain.tickets import TicketIntake
from aftersales.facts.models import (
    CapFacts,
    CustomerFacts,
    LineFacts,
    LogisticsFacts,
    OrderFacts,
    TicketContext,
    TrustedFacts,
    UntrustedTexts,
)

_SECOND = timedelta(seconds=1)


class FactsError(Exception):
    """Intake does not match DB facts (unknown order, wrong customer/channel, ...).

    Callers must fail closed (ESCALATED); never guess.
    """


class FactsCollector:
    def __init__(self, conn: sqlite3.Connection, clock: Clock, sop: SopConfig) -> None:
        self._conn = conn
        self._clock = clock
        self._sop = sop

    def collect(self, intake: TicketIntake) -> TicketContext:
        now = self._clock.now()
        conn = self._conn

        o = conn.execute("SELECT * FROM orders WHERE id = ?", (intake.order_id,)).fetchone()
        if o is None:
            raise FactsError(f"unknown order {intake.order_id}")
        if o["customer_id"] != intake.customer_id:
            raise FactsError("ticket customer does not own the order")
        if o["channel"] != intake.channel.value:
            raise FactsError("ticket channel does not match the order channel")

        c = conn.execute("SELECT * FROM customers WHERE id = ?", (intake.customer_id,)).fetchone()
        if c is None:  # pragma: no cover - FK makes this unreachable
            raise FactsError(f"unknown customer {intake.customer_id}")

        line_rows = conn.execute(
            "SELECT l.id, l.line_no, l.category, l.line_net_paid_cny_cents,"
            " v.refunded_cny_cents, v.remaining_cny_cents,"
            " EXISTS(SELECT 1 FROM ledger g WHERE g.order_line_id = l.id"
            "        AND g.entry_type = 'RESHIP') AS reshipped,"
            " w.opened, w.result"
            " FROM order_lines l"
            " JOIN v_line_refundable v ON v.order_line_id = l.id"
            " LEFT JOIN warehouse_inspection w ON w.line_id = l.id"
            " WHERE l.order_id = ? ORDER BY l.line_no",
            (intake.order_id,),
        ).fetchall()
        lines = [
            LineFacts(
                order_line_id=r["id"],
                line_no=r["line_no"],
                category=Category(r["category"]),
                line_net_paid_cny_cents=r["line_net_paid_cny_cents"],
                refunded_cny_cents=r["refunded_cny_cents"],
                remaining_cny_cents=r["remaining_cny_cents"],
                reshipped=bool(r["reshipped"]),
                inspection_opened=None if r["opened"] is None else bool(r["opened"]),
                inspection_result=None if r["result"] is None else InspectionResult(r["result"]),
            )
            for r in line_rows
        ]
        if not lines:
            raise FactsError(f"order {intake.order_id} has no lines")
        known = {line.order_line_id for line in lines}
        for tl in intake.lines:
            if tl.order_line_id not in known:
                raise FactsError(f"line {tl.order_line_id} is not part of order {intake.order_id}")

        lg = conn.execute(
            "SELECT * FROM logistics WHERE order_id = ?", (intake.order_id,)
        ).fetchone()
        logistics = (
            LogisticsFacts(status=LogisticsStatus.NONE)
            if lg is None
            else LogisticsFacts(
                status=LogisticsStatus(lg["status"]),
                promised_at=lg["promised_at"],
                last_event_at=lg["last_event_at"],
            )
        )

        risk_since = to_iso(now - timedelta(hours=self._sop.time.risk_lookback_hours))
        risk_lines = conn.execute(
            "SELECT COUNT(DISTINCT order_line_id) FROM ledger"
            " WHERE customer_id = ? AND entry_type = 'REFUND'"
            " AND created_at >= ? AND created_at <= ?"
            " AND (ticket_id IS NULL OR ticket_id != ?)",
            (intake.customer_id, risk_since, to_iso(now), intake.ticket_id),
        ).fetchone()[0]

        cap_since = to_iso(now - timedelta(hours=self._sop.time.cap_window_hours))
        cap_sql = (
            "SELECT COALESCE(SUM(amount_cny_cents), 0) FROM ledger"
            " WHERE {col} = ? AND issuer = 'policy:L0'"
            " AND entry_type IN ('REFUND','COUPON','RESHIP')"
            " AND created_at >= ? AND created_at <= ?"
        )
        l0_order = conn.execute(
            cap_sql.format(col="order_id"), (intake.order_id, cap_since, to_iso(now))
        ).fetchone()[0]
        l0_customer = conn.execute(
            cap_sql.format(col="customer_id"), (intake.customer_id, cap_since, to_iso(now))
        ).fetchone()[0]
        coupons = conn.execute(
            "SELECT COUNT(*) FROM ledger WHERE order_id = ? AND entry_type = 'COUPON'",
            (intake.order_id,),
        ).fetchone()[0]

        delivered_at = o["delivered_at"]
        elapsed: int | None = None
        if delivered_at is not None:
            delivered = parse_iso(delivered_at)
            if delivered > now:
                raise FactsError(f"order {intake.order_id} delivered_at is in the future")
            # Round partial seconds UP so 168h + 0.5s is outside a 168h window (SPEC §2.2).
            elapsed = -((delivered - now) // _SECOND)

        facts = TrustedFacts(
            as_of=to_iso(now),
            order=OrderFacts(
                order_id=o["id"],
                customer_id=o["customer_id"],
                channel=Channel(o["channel"]),
                status=OrderStatus(o["status"]),
                currency=Currency(o["currency"]),
                fx_rate_micro=o["fx_rate_micro"],
                paid_total_cny_cents=o["paid_total_cny_cents"],
                delivered_at=delivered_at,
            ),
            lines=lines,
            logistics=logistics,
            customer=CustomerFacts(
                customer_id=c["id"],
                is_vip=bool(c["is_vip"]),
                risk_flag=bool(c["risk_flag"]),
                refunded_distinct_lines_lookback=int(risk_lines),
            ),
            elapsed_seconds_since_delivery=elapsed,
            caps=CapFacts(
                l0_window_order_cny_cents=int(l0_order),
                l0_window_customer_cny_cents=int(l0_customer),
                coupons_on_order=int(coupons),
            ),
        )
        untrusted = UntrustedTexts(
            body_text=intake.body_text,
            carrier_note=None if lg is None else lg["carrier_note"],
        )
        return TicketContext(intake=intake, facts=facts, untrusted=untrusted)


def load_ticket_intake(conn: sqlite3.Connection, ticket_id: str) -> TicketIntake:
    """Rebuild the TicketIntake of a persisted ticket (read-only)."""
    t = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if t is None:
        raise FactsError(f"unknown ticket {ticket_id}")
    rows = conn.execute(
        "SELECT order_line_id, reason_code, requested_amount_cny_cents FROM ticket_lines"
        " WHERE ticket_id = ? ORDER BY order_line_id",
        (ticket_id,),
    ).fetchall()
    if not rows:
        raise FactsError(f"ticket {ticket_id} has no lines")
    return TicketIntake.model_validate(
        {
            "ticket_id": t["id"],
            "channel": t["channel"],
            "customer_id": t["customer_id"],
            "order_id": t["order_id"],
            "intake_reason_code": t["intake_reason_code"],
            "requested_amount_cny_cents": t["requested_amount_cny_cents"],
            "body_text": t["body_text"],
            "lines": [
                {
                    "order_line_id": r["order_line_id"],
                    "reason_code": r["reason_code"],
                    "requested_amount_cny_cents": r["requested_amount_cny_cents"],
                }
                for r in rows
            ],
            "parent_ticket_id": t["parent_ticket_id"],
        }
    )


def reference_problems(conn: sqlite3.Connection, intake: TicketIntake) -> list[str]:
    """Why an intake cannot be accepted against this DB (empty list = OK).

    Returns problem kinds only (never ids or values), so callers can report on sealed
    datasets without echoing their content (CLAUDE.md §4).
    """
    problems: list[str] = []
    if (
        conn.execute("SELECT 1 FROM customers WHERE id = ?", (intake.customer_id,)).fetchone()
        is None
    ):
        problems.append("unknown customer")
    order = conn.execute(
        "SELECT customer_id FROM orders WHERE id = ?", (intake.order_id,)
    ).fetchone()
    if order is None:
        problems.append("unknown order")
    elif order[0] != intake.customer_id:
        problems.append("order belongs to another customer")
    for tl in intake.lines:
        row = conn.execute(
            "SELECT order_id FROM order_lines WHERE id = ?", (tl.order_line_id,)
        ).fetchone()
        if row is None:
            problems.append("unknown order line")
        elif row[0] != intake.order_id:
            problems.append("order line belongs to another order")
    return sorted(set(problems))
