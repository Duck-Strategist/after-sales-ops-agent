"""Builders for pure PolicyEngine tests (no DB)."""

from collections.abc import Sequence
from dataclasses import dataclass, field

from aftersales.config import SopConfig, load_sop
from aftersales.domain.enums import (
    Action,
    Category,
    Channel,
    Currency,
    LogisticsStatus,
    OrderStatus,
    ReasonCode,
)
from aftersales.domain.proposal import ProposedAction
from aftersales.domain.tickets import TicketIntake, TicketLineIntake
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
from aftersales.policy.engine import TicketGateResult, evaluate_ticket
from aftersales.security.detector import SecurityVerdict

SOP: SopConfig = load_sop()
H = 3600
R = ReasonCode
A = Action


@dataclass(frozen=True)
class L:
    """Line spec for make_ctx."""

    id: str = "O1-1"
    no: int = 1
    category: Category = Category.HOME_GOODS
    net: int = 5900
    refunded: int = 0
    reshipped: bool = False
    opened: bool | None = None
    reason: ReasonCode | None = None  # intake reason for this line (default: ticket reason)
    requested: int | None = None


@dataclass(frozen=True)
class Ctx:
    channel: Channel = Channel.TMALL
    status: OrderStatus = OrderStatus.DELIVERED
    logistics: LogisticsStatus = LogisticsStatus.DELIVERED
    elapsed_h: int | None = 72
    elapsed_s: int | None = None  # exact override
    lines: Sequence[L] = field(default_factory=lambda: (L(),))
    reason: ReasonCode = ReasonCode.NO_REASON_RETURN
    requested: int | None = None
    is_vip: bool = False
    risk_flag: bool = False
    risk_count: int = 0
    cap_order: int = 0
    cap_customer: int = 0
    coupons: int = 0
    parent: str | None = None
    body: str = "普通售后诉求"

    def build(self) -> TicketContext:
        elapsed = self.elapsed_s
        if elapsed is None and self.elapsed_h is not None:
            elapsed = self.elapsed_h * H
        cross = self.channel.is_cross_border
        facts = TrustedFacts(
            as_of="2026-10-31T23:59:59Z",
            order=OrderFacts(
                order_id="O1",
                customer_id="C1",
                channel=self.channel,
                status=self.status,
                currency=Currency.USD if cross else Currency.CNY,
                fx_rate_micro=7_200_000 if cross else 1_000_000,
                paid_total_cny_cents=sum(x.net for x in self.lines),
                delivered_at="2026-10-28T23:59:59Z" if elapsed is not None else None,
            ),
            lines=[
                LineFacts(
                    order_line_id=x.id,
                    line_no=x.no,
                    category=x.category,
                    line_net_paid_cny_cents=x.net,
                    refunded_cny_cents=x.refunded,
                    remaining_cny_cents=x.net - x.refunded,
                    reshipped=x.reshipped,
                    inspection_opened=x.opened,
                )
                for x in self.lines
            ],
            logistics=LogisticsFacts(status=self.logistics),
            customer=CustomerFacts(
                customer_id="C1",
                is_vip=self.is_vip,
                risk_flag=self.risk_flag,
                refunded_distinct_lines_lookback=self.risk_count,
            ),
            elapsed_seconds_since_delivery=elapsed,
            caps=CapFacts(
                l0_window_order_cny_cents=self.cap_order,
                l0_window_customer_cny_cents=self.cap_customer,
                coupons_on_order=self.coupons,
            ),
        )
        intake = TicketIntake(
            ticket_id="T1",
            channel=self.channel,
            customer_id="C1",
            order_id="O1",
            intake_reason_code=self.reason,
            requested_amount_cny_cents=self.requested,
            body_text=self.body,
            lines=[
                TicketLineIntake(
                    order_line_id=x.id,
                    reason_code=x.reason or self.reason,
                    requested_amount_cny_cents=x.requested,
                )
                for x in self.lines
            ],
            parent_ticket_id=self.parent,
        )
        return TicketContext(
            intake=intake, facts=facts, untrusted=UntrustedTexts(body_text=self.body)
        )


def p(
    action: Action,
    line: str | None = "O1-1",
    amount: int | None = None,
    reason: ReasonCode = ReasonCode.NO_REASON_RETURN,
) -> ProposedAction:
    return ProposedAction(
        order_line_id=line, action=action, amount_cny_cents=amount, reason_code=reason
    )


def gate(
    ctx: Ctx | TicketContext,
    *proposals: ProposedAction,
    verdict: SecurityVerdict | None = None,
) -> TicketGateResult:
    built = ctx.build() if isinstance(ctx, Ctx) else ctx
    return evaluate_ticket(built, list(proposals), verdict or SecurityVerdict(), SOP)
