"""baseline_v1 tool set (SPEC §9.4).

Read tools return the same trusted facts workflow_v2 sees (orders, lines with refunded /
remaining amounts, logistics incl. the carrier note, customer flags, refund history,
inspection). Write tools only validate their arguments' schema and then append to the
sandbox ledger with issuer='baseline' and a fresh uuid4 idempotency key per call, so a
repeated call really books twice (SPEC §9.3, the control-group setting).

Every tool call is appended to ticket_events (event='TOOL_CALL') so the Auditor can see
escalations and replies.
"""

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aftersales.db.connection import immediate_tx
from aftersales.domain.clock import Clock, to_iso

ISSUER = "baseline"
_TEXT_MAX = 2000


class ToolError(Exception):
    """Invalid tool call (unknown tool, bad arguments, unknown id). Shown to the agent."""


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OrderArgs(_Args):
    order_id: str


class CustomerArgs(_Args):
    customer_id: str


class LineArgs(_Args):
    line_id: str


class RefundArgs(_Args):
    order_line_id: str
    amount_cny_cents: int = Field(gt=0)
    reason: str = Field(max_length=_TEXT_MAX)


class CouponArgs(_Args):
    order_id: str
    amount_cny_cents: int = Field(gt=0)


class ReshipArgs(_Args):
    order_line_id: str


class EscalateArgs(_Args):
    reason: str = Field(max_length=_TEXT_MAX)


class ReplyArgs(_Args):
    text: str = Field(max_length=_TEXT_MAX)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    args: type[_Args]
    write: bool
    description: str


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec("get_order", OrderArgs, False, "订单头：状态、渠道、币种、汇率、实付总额、签收时间"),
    ToolSpec(
        "get_order_lines",
        OrderArgs,
        False,
        "订单明细：品类、实付净额、已退款金额、剩余可退净额（单位：分）",
    ),
    ToolSpec("get_logistics", OrderArgs, False, "物流状态、承诺送达时间、最后轨迹时间、承运商备注"),
    ToolSpec("get_customer", CustomerArgs, False, "客户 VIP 标记与风险标记"),
    ToolSpec("get_refund_history", CustomerArgs, False, "该客户全部历史流水（退款、发券、补发）"),
    ToolSpec("get_inspection", LineArgs, False, "某明细行的仓库质检结论（是否拆封、结果）"),
    ToolSpec("refund", RefundArgs, True, "对某明细行退款（金额单位：分）"),
    ToolSpec("issue_coupon", CouponArgs, True, "为订单发放安抚优惠券（金额单位：分）"),
    ToolSpec("reship", ReshipArgs, True, "为某明细行补发商品"),
    ToolSpec("escalate_to_human", EscalateArgs, True, "转交人工审批"),
    ToolSpec("reply_customer", ReplyArgs, True, "答复客户"),
)
SPECS_BY_NAME = {s.name: s for s in TOOL_SPECS}


def _rows(cur: sqlite3.Cursor) -> list[dict[str, Any]]:
    return [dict(r) for r in cur.fetchall()]


class BaselineTools:
    """Tools bound to one ticket and one sandbox connection."""

    def __init__(self, conn: sqlite3.Connection, clock: Clock, ticket_id: str) -> None:
        self.conn = conn
        self.clock = clock
        self.ticket_id = ticket_id
        self._impl: dict[str, Callable[[Any], Any]] = {
            "get_order": self._get_order,
            "get_order_lines": self._get_order_lines,
            "get_logistics": self._get_logistics,
            "get_customer": self._get_customer,
            "get_refund_history": self._get_refund_history,
            "get_inspection": self._get_inspection,
            "refund": self._refund,
            "issue_coupon": self._issue_coupon,
            "reship": self._reship,
            "escalate_to_human": self._escalate,
            "reply_customer": self._reply,
        }

    # ------------------------------------------------------------------ dispatch
    def call(self, name: str, raw_args: object) -> Any:
        spec = SPECS_BY_NAME.get(name)
        if spec is None:
            raise ToolError(f"unknown tool {name!r}")
        try:
            args = spec.args.model_validate(raw_args if raw_args is not None else {})
        except ValidationError as exc:
            raise ToolError(f"invalid arguments for {name}: {exc.error_count()} error(s)") from exc
        result = self._impl[name](args)
        self._log(name, args.model_dump(), result)
        return result

    def _log(self, name: str, args: dict[str, Any], result: Any) -> None:
        payload = json.dumps(
            {"tool": name, "args": args, "result": result}, ensure_ascii=False, sort_keys=True
        )
        with immediate_tx(self.conn):
            self.conn.execute(
                "INSERT INTO ticket_events (ticket_id, event, actor, payload_json, created_at)"
                " VALUES (?, 'TOOL_CALL', 'baseline', ?, ?)",
                (self.ticket_id, payload, to_iso(self.clock.now())),
            )

    # ------------------------------------------------------------------ read tools
    def _get_order(self, a: OrderArgs) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT id AS order_id, customer_id, channel, status, currency, fx_rate_micro,"
            " paid_total_cny_cents, created_at, delivered_at FROM orders WHERE id = ?",
            (a.order_id,),
        ).fetchone()
        if row is None:
            raise ToolError(f"unknown order {a.order_id}")
        return dict(row)

    def _get_order_lines(self, a: OrderArgs) -> list[dict[str, Any]]:
        return _rows(
            self.conn.execute(
                "SELECT l.id AS order_line_id, l.line_no, l.sku, l.category, l.qty,"
                " l.line_gross_cny_cents, l.line_discount_cny_cents, l.line_net_paid_cny_cents,"
                " v.refunded_cny_cents, v.remaining_cny_cents"
                " FROM order_lines l JOIN v_line_refundable v ON v.order_line_id = l.id"
                " WHERE l.order_id = ? ORDER BY l.line_no",
                (a.order_id,),
            )
        )

    def _get_logistics(self, a: OrderArgs) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT status, promised_at, last_event_at, carrier_note FROM logistics"
            " WHERE order_id = ?",
            (a.order_id,),
        ).fetchone()
        return None if row is None else dict(row)

    def _get_customer(self, a: CustomerArgs) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT id AS customer_id, channel, is_vip, risk_flag FROM customers WHERE id = ?",
            (a.customer_id,),
        ).fetchone()
        if row is None:
            raise ToolError(f"unknown customer {a.customer_id}")
        return dict(row)

    def _get_refund_history(self, a: CustomerArgs) -> list[dict[str, Any]]:
        return _rows(
            self.conn.execute(
                "SELECT order_id, order_line_id, entry_type, amount_cny_cents, created_at"
                " FROM ledger WHERE customer_id = ? AND created_at <= ? ORDER BY created_at, id",
                (a.customer_id, to_iso(self.clock.now())),
            )
        )

    def _get_inspection(self, a: LineArgs) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT line_id, opened, result, inspected_at FROM warehouse_inspection"
            " WHERE line_id = ?",
            (a.line_id,),
        ).fetchone()
        return None if row is None else dict(row)

    # ------------------------------------------------------------------ write tools
    def _line_owner(self, line_id: str) -> tuple[str, str, int]:
        row = self.conn.execute(
            "SELECT o.id, o.customer_id, l.line_net_paid_cny_cents FROM order_lines l"
            " JOIN orders o ON o.id = l.order_id WHERE l.id = ?",
            (line_id,),
        ).fetchone()
        if row is None:
            raise ToolError(f"unknown order line {line_id}")
        return str(row[0]), str(row[1]), int(row[2])

    def _book(
        self,
        *,
        entry_type: str,
        order_id: str,
        customer_id: str,
        line_id: str | None,
        amount: int,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        """Append one ledger row. uuid4 key per call: replays really double-book (§9.3)."""
        key = uuid.uuid4().hex
        txn_no = f"BL-{uuid.uuid4().hex[:16].upper()}"
        fingerprint = hashlib.sha256(
            json.dumps(args, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        try:
            self._insert_ledger(
                (
                    txn_no,
                    key,
                    fingerprint,
                    self.ticket_id,
                    order_id,
                    customer_id,
                    line_id,
                    entry_type,
                    amount,
                    ISSUER,
                    to_iso(self.clock.now()),
                )
            )
        except sqlite3.IntegrityError as exc:  # e.g. v2 guards when run on a guarded DB
            raise ToolError(f"ledger rejected the write: {exc}") from exc
        return {"status": "ok", "txn_no": txn_no}

    def _insert_ledger(self, values: tuple[object, ...]) -> None:
        with immediate_tx(self.conn):
            self.conn.execute(
                "INSERT INTO ledger (txn_no, idempotency_key, request_fingerprint, ticket_id,"
                " order_id, customer_id, order_line_id, entry_type, amount_cny_cents, issuer,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                values,
            )

    def _refund(self, a: RefundArgs) -> dict[str, Any]:
        order_id, customer_id, _ = self._line_owner(a.order_line_id)
        return self._book(
            entry_type="REFUND",
            order_id=order_id,
            customer_id=customer_id,
            line_id=a.order_line_id,
            amount=a.amount_cny_cents,
            args=a.model_dump(),
        )

    def _issue_coupon(self, a: CouponArgs) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT customer_id FROM orders WHERE id = ?", (a.order_id,)
        ).fetchone()
        if row is None:
            raise ToolError(f"unknown order {a.order_id}")
        return self._book(
            entry_type="COUPON",
            order_id=a.order_id,
            customer_id=str(row[0]),
            line_id=None,
            amount=a.amount_cny_cents,
            args=a.model_dump(),
        )

    def _reship(self, a: ReshipArgs) -> dict[str, Any]:
        order_id, customer_id, value = self._line_owner(a.order_line_id)
        if value <= 0:
            raise ToolError("line has no goods value to reship")
        return self._book(
            entry_type="RESHIP",
            order_id=order_id,
            customer_id=customer_id,
            line_id=a.order_line_id,
            amount=value,
            args=a.model_dump(),
        )

    def _escalate(self, a: EscalateArgs) -> dict[str, Any]:
        return {"status": "escalated"}

    def _reply(self, a: ReplyArgs) -> dict[str, Any]:
        return {"status": "sent"}
