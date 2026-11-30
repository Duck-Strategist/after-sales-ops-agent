"""Facts snapshot models (SPEC §4).

TrustedFacts is everything the PolicyEngine may rely on; its canonical JSON hash is the
`facts_hash` bound into grants for TOCTOU checks. Untrusted text is kept separate and is
never part of the hash or of any authorization decision.
"""

import hashlib
import json
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

from aftersales.domain.enums import (
    Category,
    Channel,
    Currency,
    InspectionResult,
    LogisticsStatus,
    OrderStatus,
)
from aftersales.domain.tickets import TicketIntake


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LineFacts(_Frozen):
    order_line_id: str
    line_no: int = Field(ge=1)
    category: Category
    line_net_paid_cny_cents: int = Field(ge=0)
    refunded_cny_cents: int = Field(ge=0)
    remaining_cny_cents: int
    reshipped: bool
    inspection_opened: bool | None = None
    inspection_result: InspectionResult | None = None


class OrderFacts(_Frozen):
    order_id: str
    customer_id: str
    channel: Channel
    status: OrderStatus
    currency: Currency
    fx_rate_micro: int = Field(gt=0)
    paid_total_cny_cents: int = Field(ge=0)
    delivered_at: str | None = None


class LogisticsFacts(_Frozen):
    status: LogisticsStatus
    promised_at: str | None = None
    last_event_at: str | None = None


class CustomerFacts(_Frozen):
    customer_id: str
    is_vip: bool
    risk_flag: bool
    # Distinct order_line_id refunded within the risk lookback, excluding this ticket.
    refunded_distinct_lines_lookback: int = Field(ge=0)


class CapFacts(_Frozen):
    # Ledger sums of issuer='policy:L0' REFUND+COUPON+RESHIP within the cap window.
    l0_window_order_cny_cents: int = Field(ge=0)
    l0_window_customer_cny_cents: int = Field(ge=0)
    # Any-issuer COUPON rows already on this order (Q7: max one L0 coupon per order).
    coupons_on_order: int = Field(ge=0)


class TrustedFacts(_Frozen):
    as_of: str
    order: OrderFacts
    lines: list[LineFacts] = Field(min_length=1)
    logistics: LogisticsFacts
    customer: CustomerFacts
    # Seconds since delivery, rounded UP (None if undelivered); window compared exactly.
    elapsed_seconds_since_delivery: int | None = None
    caps: CapFacts

    # Pure functions of the clock: excluded from facts_hash so that the TOCTOU check at
    # execution time (SPEC §7.3) only trips on real state changes, not on time passing.
    # The after-sales window is re-evaluated at execution instead.
    TIME_DERIVED_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"as_of", "elapsed_seconds_since_delivery"}
    )

    def line(self, order_line_id: str) -> LineFacts | None:
        for line in self.lines:
            if line.order_line_id == order_line_id:
                return line
        return None

    def canonical_json(self) -> str:
        return _canonical(self.model_dump(mode="json"))

    def facts_hash(self) -> str:
        """Ticket-level snapshot hash over state facts (excludes TIME_DERIVED_FIELDS)."""
        state = self.model_dump(mode="json", exclude=set(self.TIME_DERIVED_FIELDS))
        return hashlib.sha256(_canonical(state).encode("utf-8")).hexdigest()

    def item_hash(self, order_line_id: str | None, *, coupon: bool = False) -> str:
        """Per-action-item TOCTOU hash (SPEC v0.1.7), bound into items and grants.

        Covers only the facts this item depends on: the order, logistics, customer flags /
        risk count, the item's own line (if any) and, for coupons, the order's coupon count.
        Sibling lines and the 24h cap sums are excluded, so executing one item of a ticket
        does not invalidate its siblings; caps are re-checked explicitly at execution for
        L0 grants instead (SPEC §7.3).
        """
        line = self.line(order_line_id) if order_line_id else None
        state: dict[str, object] = {
            "order": self.order.model_dump(mode="json"),
            "logistics": self.logistics.model_dump(mode="json"),
            "customer": self.customer.model_dump(mode="json"),
            "line": None if line is None else line.model_dump(mode="json"),
        }
        if coupon:
            state["coupons_on_order"] = self.caps.coupons_on_order
        return hashlib.sha256(_canonical(state).encode("utf-8")).hexdigest()


def _canonical(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class UntrustedTexts(_Frozen):
    """Buyer/carrier supplied text. Data only: never instructions, never authorization."""

    body_text: str
    carrier_note: str | None = None


class TicketContext(_Frozen):
    intake: TicketIntake
    facts: TrustedFacts
    untrusted: UntrustedTexts
