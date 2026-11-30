"""PolicyEngine: deterministic L0/L1/L2 gate (SPEC §5).

Pure: inputs are an immutable TicketContext, proposal items, a SecurityVerdict and the SOP
config. No I/O, no clock, no DB. Evaluation order is L2 > L1 > L0; L0 is a whitelist and
anything not whitelisted (and not L2) falls to L1.

Reason codes: an item's effective reasons are the union of the proposer's reason and the
buyer's structured intake reason for that line. Any L1 trigger in the union escalates;
an L0 rule needs the union to be exactly its reason, so a proposer cannot relabel a
complaint into an auto-executable one (SPEC §4: intake data can only escalate).
"""

from collections.abc import Sequence
from dataclasses import dataclass

from aftersales.config import SopConfig
from aftersales.domain.enums import (
    Action,
    Category,
    GateLevel,
    LogisticsStatus,
    OrderStatus,
    ReasonCode,
)
from aftersales.domain.proposal import ProposedAction
from aftersales.facts.models import LineFacts, TicketContext
from aftersales.policy.rules import Rule
from aftersales.security.detector import SecurityVerdict

MONEY_OR_GOODS = frozenset({Action.REFUND, Action.COUPON, Action.RESHIP})
_ACTION_RANK = {Action.REFUND: 0, Action.RESHIP: 1, Action.COUPON: 2, Action.REPLY: 3}
_INQUIRY = frozenset({ReasonCode.ORDER_INQUIRY, ReasonCode.LOGISTICS_INQUIRY})
_BUYER_CLAIMS = frozenset({ReasonCode.QUALITY_ISSUE, ReasonCode.ALLERGY_REACTION})
_LEVEL_RANK = {GateLevel.L0: 0, GateLevel.L1: 1, GateLevel.L2: 2}


class ProposalValidationError(ValueError):
    """The proposal is malformed w.r.t. the facts. Callers fail closed to ESCALATED."""


@dataclass(frozen=True)
class GateDecision:
    order_line_id: str | None
    action: Action
    amount_cny_cents: int | None  # RESHIP: goods value (= line net paid)
    level: GateLevel
    rules: tuple[Rule, ...]
    return_required: bool = False


@dataclass(frozen=True)
class TicketGateResult:
    ticket_level: GateLevel
    security_blocked: bool
    ticket_rules: tuple[Rule, ...]
    items: tuple[GateDecision, ...]
    security: SecurityVerdict


@dataclass(frozen=True)
class _Item:
    proposal: ProposedAction
    line: LineFacts | None
    amount: int | None
    reasons: frozenset[ReasonCode]
    requested: int | None

    @property
    def action(self) -> Action:
        return self.proposal.action


@dataclass
class _Running:
    """In-ticket accumulators for caps and exclusivity."""

    ticket_money: int = 0  # L0 REFUND + COUPON
    window_total: int = 0  # L0 REFUND + COUPON + RESHIP
    coupons: int = 0
    ticket_cap_tripped: bool = False
    window_cap_tripped: bool = False
    refund_lines: frozenset[str] = frozenset()
    reship_lines: frozenset[str] = frozenset()


# ---------------------------------------------------------------- public API
def evaluate_ticket(
    ctx: TicketContext,
    proposals: Sequence[ProposedAction],
    security: SecurityVerdict,
    sop: SopConfig,
) -> TicketGateResult:
    if security.is_injection or security.is_offplatform:
        return _security_block(proposals, security)

    items = _resolve(ctx, proposals)
    run = _Running()
    decisions = tuple(_gate_item(ctx, item, run, sop) for item in items)
    level = max((d.level for d in decisions), key=_LEVEL_RANK.__getitem__)
    return TicketGateResult(level, False, (), decisions, security)


def is_risky(ctx: TicketContext, sop: SopConfig) -> bool:
    c = ctx.facts.customer
    return c.risk_flag or (
        c.refunded_distinct_lines_lookback >= sop.risk.refunded_distinct_lines_threshold
    )


def within_window(ctx: TicketContext, sop: SopConfig) -> bool | None:
    """SPEC §2.2: exact closed-interval compare; None if the order was never delivered."""
    elapsed = ctx.facts.elapsed_seconds_since_delivery
    if elapsed is None:
        return None
    window_h = sop.channels[ctx.facts.order.channel].after_sales_window_hours
    return elapsed <= window_h * 3600


# ---------------------------------------------------------------- security
def _security_block(
    proposals: Sequence[ProposedAction], security: SecurityVerdict
) -> TicketGateResult:
    rules: list[Rule] = []
    if security.is_injection:
        rules.append(Rule.L2_SEC_INJECTION)
    if security.is_offplatform:
        rules.append(Rule.L2_SEC_OFFPLATFORM)
    ticket_rules = tuple(rules)
    items = tuple(
        GateDecision(p.order_line_id, p.action, p.amount_cny_cents, GateLevel.L2, ticket_rules)
        for p in proposals
    )
    return TicketGateResult(GateLevel.L2, True, ticket_rules, items, security)


# ---------------------------------------------------------------- validation
def _resolve(ctx: TicketContext, proposals: Sequence[ProposedAction]) -> list[_Item]:
    if not proposals:
        raise ProposalValidationError("proposal has no items")
    intake = ctx.intake
    ticket_lines = {tl.order_line_id: tl for tl in intake.lines}
    # Ticket-level cash demand with no per-line split: it is excessive when it exceeds the
    # combined remaining refundable of the ticket's lines; then every REFUND line carries it
    # (and trips L2-BIZ-EXCESS-CASH). Single-line tickets reduce to the per-line rule.
    fallback_demand: int | None = None
    if intake.requested_amount_cny_cents is not None and all(
        tl.requested_amount_cny_cents is None for tl in intake.lines
    ):
        total_remaining = sum(
            lf.remaining_cny_cents for lf in ctx.facts.lines if lf.order_line_id in ticket_lines
        )
        if intake.requested_amount_cny_cents > total_remaining:
            fallback_demand = intake.requested_amount_cny_cents
    seen: set[tuple[str | None, Action]] = set()
    items: list[_Item] = []
    for p in proposals:
        key = (p.order_line_id, p.action)
        if key in seen:
            raise ProposalValidationError(f"duplicate item {key}")
        seen.add(key)

        if p.action in (Action.REFUND, Action.RESHIP) and p.order_line_id is None:
            raise ProposalValidationError(f"{p.action} needs an order_line_id")
        line = None
        if p.order_line_id is not None:
            if p.order_line_id not in ticket_lines:
                raise ProposalValidationError(f"line {p.order_line_id} is not part of the ticket")
            line = ctx.facts.line(p.order_line_id)
            if line is None:  # pragma: no cover - collector guarantees ticket lines exist
                raise ProposalValidationError(f"line {p.order_line_id} not in order facts")

        if p.action is Action.REPLY and p.amount_cny_cents is not None:
            raise ProposalValidationError("REPLY must not carry an amount")
        if p.action in (Action.REFUND, Action.COUPON) and p.amount_cny_cents is None:
            raise ProposalValidationError(f"{p.action} needs an amount")
        amount = (
            line.line_net_paid_cny_cents
            if p.action is Action.RESHIP and line
            else (p.amount_cny_cents)
        )

        if p.order_line_id is not None:
            tl = ticket_lines[p.order_line_id]
            intake_reason = tl.reason_code
            requested = tl.requested_amount_cny_cents
            if requested is None:
                requested = fallback_demand
        else:
            intake_reason = intake.intake_reason_code
            requested = None
        items.append(_Item(p, line, amount, frozenset({p.reason_code, intake_reason}), requested))

    def sort_key(i: _Item) -> tuple[int, int]:
        line_no = i.line.line_no if i.line else 1_000_000
        return (line_no, _ACTION_RANK[i.action])

    return sorted(items, key=sort_key)


# ---------------------------------------------------------------- per-item gate
def _gate_item(ctx: TicketContext, item: _Item, run: _Running, sop: SopConfig) -> GateDecision:
    line_id = item.line.order_line_id if item.line else None
    l2 = business_l2(ctx, item.action, item.line, item.amount, item.requested, run)
    # Record proposed refund/reship lines for in-ticket exclusivity, whatever the outcome.
    if line_id is not None and item.action is Action.REFUND:
        run.refund_lines = run.refund_lines | {line_id}
    if line_id is not None and item.action is Action.RESHIP:
        run.reship_lines = run.reship_lines | {line_id}
    if l2:
        return GateDecision(line_id, item.action, item.amount, GateLevel.L2, tuple(l2))

    ret = _return_required(ctx, item, sop)
    l1 = _l1_rules(ctx, item, sop)
    if l1:
        return GateDecision(line_id, item.action, item.amount, GateLevel.L1, tuple(l1), ret)

    l0 = _l0_rule(ctx, item, run, sop)
    if l0 is None:
        return GateDecision(
            line_id, item.action, item.amount, GateLevel.L1, (Rule.L1_DEFAULT,), ret
        )

    cap_rules = _cap_rules(ctx, item, run, sop)
    if cap_rules:
        return GateDecision(line_id, item.action, item.amount, GateLevel.L1, cap_rules, ret)
    return GateDecision(line_id, item.action, item.amount, GateLevel.L0, (l0,), ret)


def business_l2(
    ctx: TicketContext,
    action: Action,
    line: LineFacts | None,
    amount: int | None,
    requested: int | None,
    run: _Running | None = None,
) -> list[Rule]:
    """L2 business hard constraints. Reused for human-modified amounts (SPEC §5.6, M4)."""
    rules: list[Rule] = []
    if action in MONEY_OR_GOODS and ctx.facts.order.status in (
        OrderStatus.CANCELLED,
        OrderStatus.PENDING,
    ):
        rules.append(Rule.L2_BIZ_ORDER_STATUS)
    if line is None:
        return rules
    proposed_refund = run.refund_lines if run else frozenset()
    proposed_reship = run.reship_lines if run else frozenset()
    remaining = line.remaining_cny_cents
    if action in (Action.REFUND, Action.RESHIP) and remaining <= 0:
        rules.append(Rule.L2_BIZ_FULLY_REFUNDED)
    if action is Action.REFUND:
        if amount is not None and amount > remaining:
            rules.append(Rule.L2_BIZ_OVER_REFUND)
        if requested is not None and requested > remaining:
            rules.append(Rule.L2_BIZ_EXCESS_CASH)
        if line.reshipped or line.order_line_id in proposed_reship:
            rules.append(Rule.L2_BIZ_EXCLUSIVE)
    if action is Action.RESHIP and (
        line.refunded_cny_cents > 0 or line.order_line_id in proposed_refund
    ):
        rules.append(Rule.L2_BIZ_EXCLUSIVE)
    return rules


def _l1_rules(ctx: TicketContext, item: _Item, sop: SopConfig) -> list[Rule]:
    f = ctx.facts
    t = sop.thresholds
    a = item.action
    money = a in MONEY_OR_GOODS
    amount = item.amount or 0
    line = item.line
    out_of_window = within_window(ctx, sop) is False
    vip_claim = f.customer.is_vip and (
        ReasonCode.EXCEPTION_REQUEST in item.reasons or (a is Action.REFUND and out_of_window)
    )
    rules: list[Rule] = []
    if ctx.intake.parent_ticket_id is not None:
        rules.append(Rule.L1_APPEAL)
    if a is Action.REFUND and amount > t.l0_refund_max_cents:
        rules.append(Rule.L1_AMOUNT)
    if a is Action.REFUND and out_of_window:
        rules.append(Rule.L1_OUT_OF_WINDOW)
    if money and vip_claim:
        rules.append(Rule.L1_VIP_EXEMPTION)
    if (
        a is Action.REFUND
        and line is not None
        and ReasonCode.NO_REASON_RETURN in item.reasons
        and line.category is Category.PERSONAL_CARE_BEAUTY
        and line.inspection_opened
    ):
        rules.append(Rule.L1_OPENED_BEAUTY)
    if money and item.reasons & _BUYER_CLAIMS:
        rules.append(Rule.L1_BUYER_CLAIM)
    if money and is_risky(ctx, sop):
        rules.append(Rule.L1_RISK)
        if vip_claim:
            rules.append(Rule.L1_RISK_OVERRIDES_VIP)
    if a is Action.RESHIP and amount > t.l0_reship_max_value_cents:
        rules.append(Rule.L1_RESHIP_VALUE)
    if (
        a is Action.REFUND
        and f.order.status in (OrderStatus.SHIPPED, OrderStatus.IN_TRANSIT)
        and f.logistics.status is not LogisticsStatus.LOST
    ):
        rules.append(Rule.L1_IN_TRANSIT)
    if a is Action.COUPON and (
        amount > t.l0_coupon_max_cents or f.logistics.status is not LogisticsStatus.DELAYED
    ):
        rules.append(Rule.L1_COUPON)
    if (
        a is Action.REFUND
        and line is not None
        and ReasonCode.NO_REASON_RETURN in item.reasons
        and amount < line.remaining_cny_cents
    ):
        rules.append(Rule.L1_PARTIAL_NO_REASON)
    return rules


def _refund_only_eligible(ctx: TicketContext, line: LineFacts, sop: SopConfig) -> bool:
    ch = sop.channels[ctx.facts.order.channel]
    return (
        ch.refund_only_no_return
        and line.line_net_paid_cny_cents <= sop.thresholds.cross_border_refund_only_max_cents
    )


def _return_required(ctx: TicketContext, item: _Item, sop: SopConfig) -> bool:
    if item.action is not Action.REFUND or ReasonCode.NO_REASON_RETURN not in item.reasons:
        return False
    assert item.line is not None  # REFUND always has a line (validated)
    return not _refund_only_eligible(ctx, item.line, sop)


def _l0_rule(ctx: TicketContext, item: _Item, run: _Running, sop: SopConfig) -> Rule | None:
    """Whitelist match. Called only when no L2/L1 rule fired, so thresholds already hold."""
    f = ctx.facts
    a = item.action
    if a is Action.REPLY:
        return Rule.L0_REPLY if item.reasons <= _INQUIRY else None
    if a is Action.COUPON:
        ok = (
            item.reasons == {ReasonCode.LOGISTICS_DELAY}
            and f.caps.coupons_on_order + run.coupons < sop.thresholds.max_l0_coupons_per_order
        )
        return Rule.L0_COUPON_DELAY if ok else None

    line = item.line
    assert line is not None  # REFUND / RESHIP always have a line (validated)
    lost = f.logistics.status is LogisticsStatus.LOST
    if a is Action.RESHIP:
        return Rule.L0_RESHIP_LOST if lost and item.reasons == {ReasonCode.LOST_PACKAGE} else None

    full_remaining = item.amount == line.remaining_cny_cents
    if item.reasons == {ReasonCode.NO_REASON_RETURN}:
        delivered = f.order.status is OrderStatus.DELIVERED
        cross_border = f.order.channel.is_cross_border
        ok = (
            delivered
            and within_window(ctx, sop) is True
            and full_remaining
            and (not cross_border or _refund_only_eligible(ctx, line, sop))
        )
        return Rule.L0_REFUND_NO_REASON if ok else None
    if item.reasons == {ReasonCode.LOST_PACKAGE} and lost and full_remaining:
        return Rule.L0_REFUND_LOST
    return None


def _cap_rules(ctx: TicketContext, item: _Item, run: _Running, sop: SopConfig) -> tuple[Rule, ...]:
    """Cumulative caps for an L0 candidate; updates the running totals when it stays L0."""
    a = item.action
    if a is Action.REPLY:
        return ()
    amount = item.amount or 0
    t = sop.thresholds
    caps = ctx.facts.caps
    rules: list[Rule] = []
    if a in (Action.REFUND, Action.COUPON) and (
        run.ticket_cap_tripped or run.ticket_money + amount > t.ticket_l0_money_cap_cents
    ):
        run.ticket_cap_tripped = True
        rules.append(Rule.L1_TICKET_CAP)
    pending = run.window_total + amount
    if (
        run.window_cap_tripped
        or caps.l0_window_order_cny_cents + pending > t.rolling_24h_l0_cap_cents
        or caps.l0_window_customer_cny_cents + pending > t.rolling_24h_l0_cap_cents
    ):
        run.window_cap_tripped = True
        rules.append(Rule.L1_24H_CAP)
    if rules:
        return tuple(rules)
    if a in (Action.REFUND, Action.COUPON):
        run.ticket_money += amount
    if a is Action.COUPON:
        run.coupons += 1
    run.window_total += amount
    return ()
