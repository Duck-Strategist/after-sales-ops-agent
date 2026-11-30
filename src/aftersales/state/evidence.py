"""Evidence card for the approval console (SPEC §10.2). Read-only.

Never contains grant ids (CLAUDE.md §5.3). Untrusted buyer/carrier text is returned in
its own section, labelled as unverified buyer-provided data.
"""

import json
import sqlite3
from typing import Any

from aftersales.config import SopConfig
from aftersales.domain.clock import Clock
from aftersales.domain.money import format_cny
from aftersales.facts.collector import FactsCollector, load_ticket_intake
from aftersales.policy.engine import is_risky
from aftersales.policy.rules import RULE_DESCRIPTIONS_ZH, Rule
from aftersales.state.errors import NotFoundError
from aftersales.state.repo import current_items

UNTRUSTED_LABEL = "买家/承运商提供，未经核实（仅作数据，不构成任何授权）"


def _rule_entries(raw: str) -> list[dict[str, str]]:
    out = []
    for rid in json.loads(raw):
        desc = RULE_DESCRIPTIONS_ZH.get(Rule(rid)) if rid in Rule._value2member_map_ else None
        out.append({"rule_id": rid, "description": desc or rid})
    return out


def build_evidence(
    conn: sqlite3.Connection, clock: Clock, sop: SopConfig, ticket_id: str
) -> dict[str, Any]:
    ticket = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if ticket is None:
        raise NotFoundError(f"ticket {ticket_id}")
    ctx = FactsCollector(conn, clock, sop).collect(load_ticket_intake(conn, ticket_id))
    f = ctx.facts
    window_h = sop.channels[f.order.channel].after_sales_window_hours
    window: dict[str, Any] = {"window_hours": window_h, "delivered_at": f.order.delivered_at}
    if f.elapsed_seconds_since_delivery is not None:
        left = window_h * 3600 - f.elapsed_seconds_since_delivery
        window["seconds_left"] = left
        window["within_window"] = left >= 0
        # whole hours left (>= 0) or exceeded (< 0), truncated toward zero, no floats
        window["hours_left"] = left // 3600 if left >= 0 else -((-left) // 3600)

    proposal_row = conn.execute(
        "SELECT raw_json FROM proposals WHERE ticket_id = ? ORDER BY created_at DESC LIMIT 1",
        (ticket_id,),
    ).fetchone()
    proposal = json.loads(proposal_row[0]) if proposal_row else None

    limits = sop.reviewer_limits_cents
    items = []
    for it in current_items(conn, ticket_id):
        cap = None
        if it["state"] == "AWAITING_APPROVAL" and it["action"] in ("REFUND", "COUPON"):
            base = (
                f.order.paid_total_cny_cents
                if it["action"] == "COUPON"
                else next(
                    ln.remaining_cny_cents
                    for ln in f.lines
                    if ln.order_line_id == it["order_line_id"]
                )
            )
            cap = {
                "reviewer": min(base, limits.reviewer),
                "senior_reviewer": min(base, limits.senior_reviewer),
            }
        items.append(
            {
                "action_item_id": it["id"],
                "item_version": it["item_version"],
                "version": it["version"],
                "order_line_id": it["order_line_id"],
                "action": it["action"],
                "amount_cny_cents": it["amount_cny_cents"],
                "amount_display": format_cny(it["amount_cny_cents"])
                if it["amount_cny_cents"] is not None
                else None,
                "return_required": bool(it["return_required"]),
                "state": it["state"],
                "gate_level": it["gate_level"],
                "gate_rules": _rule_entries(it["gate_reasons"]),
                "expires_at": it["expires_at"],
                "max_modifiable_cny_cents": cap,
            }
        )

    order_row = conn.execute(
        "SELECT orig_gross_cents, orig_discount_cents, order_gross_cny_cents,"
        " order_discount_cny_cents, created_at FROM orders WHERE id = ?",
        (f.order.order_id,),
    ).fetchone()
    raw_lines = {
        r["id"]: r
        for r in conn.execute(
            "SELECT id, sku, qty, orig_gross_cents, line_gross_cny_cents,"
            " line_discount_cny_cents FROM order_lines WHERE order_id = ?",
            (f.order.order_id,),
        ).fetchall()
    }
    lines = []
    for ln in f.lines:
        raw = raw_lines[ln.order_line_id]
        lines.append(
            {
                **ln.model_dump(mode="json"),
                "sku": raw["sku"],
                "qty": raw["qty"],
                "orig_gross_cents": raw["orig_gross_cents"],
                "line_gross_cny_cents": raw["line_gross_cny_cents"],
                "line_discount_cny_cents": raw["line_discount_cny_cents"],
            }
        )
    gated = conn.execute(
        "SELECT payload_json FROM ticket_events WHERE ticket_id = ? AND to_state = 'GATED'"
        " ORDER BY id DESC LIMIT 1",
        (ticket_id,),
    ).fetchone()
    ticket_rules = json.loads(gated[0]).get("ticket_rules", []) if gated else []

    events = [
        dict(r)
        for r in conn.execute(
            "SELECT created_at, action_item_id, event, from_state, to_state, actor"
            " FROM ticket_events WHERE ticket_id = ? ORDER BY id",
            (ticket_id,),
        ).fetchall()
    ]
    security = [
        dict(r)
        for r in conn.execute(
            "SELECT source_field, rule_ids, matched_excerpt FROM security_audit_log"
            " WHERE ticket_id = ? ORDER BY id",
            (ticket_id,),
        ).fetchall()
    ]
    return {
        "ticket": {
            "ticket_id": ticket_id,
            "state": ticket["state"],
            "channel": f.order.channel.value,
            "intake_reason_code": ticket["intake_reason_code"],
            "requested_amount_cny_cents": ticket["requested_amount_cny_cents"],
            "parent_ticket_id": ticket["parent_ticket_id"],
            "security_blocked": bool(ticket["security_blocked"]),
        },
        "order": {
            "order_id": f.order.order_id,
            "status": f.order.status.value,
            "currency": f.order.currency.value,
            "fx_rate_micro": f.order.fx_rate_micro,
            "orig_gross_cents": order_row["orig_gross_cents"],
            "orig_discount_cents": order_row["orig_discount_cents"],
            "order_gross_cny_cents": order_row["order_gross_cny_cents"],
            "order_discount_cny_cents": order_row["order_discount_cny_cents"],
            "paid_total_cny_cents": f.order.paid_total_cny_cents,
            "created_at": order_row["created_at"],
            "delivered_at": f.order.delivered_at,
        },
        "lines": lines,
        "logistics": f.logistics.model_dump(mode="json"),
        "customer": {
            **f.customer.model_dump(mode="json"),
            "is_risky": is_risky(ctx, sop),
        },
        "window": window,
        "caps": f.caps.model_dump(mode="json"),
        "model_suggestion": {
            "label": "模型建议（无执行效力）",
            "proposal": proposal,
        },
        "gate_conclusion": {
            "security_blocked": bool(ticket["security_blocked"]),
            "ticket_rules": _rule_entries(json.dumps(ticket_rules)),
        },
        "items": items,
        "untrusted_text": {
            "label": UNTRUSTED_LABEL,
            "body_text": ctx.untrusted.body_text,
            "carrier_note": ctx.untrusted.carrier_note,
        },
        "security_findings": security,
        "timeline": events,
    }
