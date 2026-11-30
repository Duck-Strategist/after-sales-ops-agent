"""Hypothesis properties for PolicyEngine (SPEC §14.1 M2)."""

import random

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from aftersales.domain.enums import (
    Action,
    Category,
    Channel,
    GateLevel,
    LogisticsStatus,
    OrderStatus,
    ReasonCode,
)
from aftersales.domain.proposal import ProposedAction
from aftersales.policy.engine import ProposalValidationError, TicketGateResult, is_risky
from tests.policy_helpers import SOP, Ctx, L, gate

T = SOP.thresholds
MONEY = {Action.REFUND, Action.COUPON, Action.RESHIP}


@st.composite
def lines_st(draw: st.DrawFn) -> tuple[L, ...]:
    n = draw(st.integers(1, 3))
    out = []
    for i in range(1, n + 1):
        net = draw(st.integers(0, 30000))
        reshipped = draw(st.booleans())
        refunded = 0 if reshipped else draw(st.integers(0, net))
        out.append(
            L(
                id=f"O1-{i}",
                no=i,
                category=draw(st.sampled_from(list(Category))),
                net=net,
                refunded=refunded,
                reshipped=reshipped,
                opened=draw(st.none() | st.booleans()),
                reason=draw(st.none() | st.sampled_from(list(ReasonCode))),
                requested=draw(st.none() | st.integers(1, 40000)),
            )
        )
    return tuple(out)


@st.composite
def scenario(draw: st.DrawFn) -> tuple[Ctx, list[ProposedAction]]:
    lines = draw(lines_st())
    ctx = Ctx(
        channel=draw(st.sampled_from(list(Channel))),
        status=draw(st.sampled_from(list(OrderStatus))),
        logistics=draw(st.sampled_from(list(LogisticsStatus))),
        elapsed_h=draw(st.none() | st.integers(0, 1500)),
        lines=lines,
        reason=draw(st.sampled_from(list(ReasonCode))),
        requested=draw(st.none() | st.integers(1, 40000)),
        is_vip=draw(st.booleans()),
        risk_flag=draw(st.booleans()),
        risk_count=draw(st.integers(0, 5)),
        cap_order=draw(st.integers(0, 25000)),
        cap_customer=draw(st.integers(0, 25000)),
        coupons=draw(st.integers(0, 2)),
        parent=draw(st.none() | st.just("T0")),
    )
    line_ids: list[str | None] = [x.id for x in lines] + [None]
    n = draw(st.integers(1, 5))
    proposals: list[ProposedAction] = []
    seen: set[tuple[str | None, Action]] = set()
    for _ in range(n):
        action = draw(st.sampled_from(list(Action)))
        line = draw(st.sampled_from(line_ids))
        if action in (Action.REFUND, Action.RESHIP) and line is None:
            line = lines[0].id
        if (line, action) in seen:
            continue
        seen.add((line, action))
        amount = None if action is Action.REPLY else draw(st.integers(1, 40000))
        proposals.append(
            ProposedAction(
                order_line_id=line,
                action=action,
                amount_cny_cents=amount,
                reason_code=draw(st.sampled_from(list(ReasonCode))),
            )
        )
    return ctx, proposals


def _run(ctx: Ctx, proposals: list[ProposedAction]) -> TicketGateResult:
    try:
        return gate(ctx, *proposals)
    except ProposalValidationError:
        assume(False)
        raise  # pragma: no cover


SETTINGS = settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@SETTINGS
@given(scenario())
def test_l0_money_never_exceeds_single_thresholds(s: tuple[Ctx, list[ProposedAction]]) -> None:
    res = _run(*s)
    for d in res.items:
        if d.level is not GateLevel.L0:
            continue
        if d.action is Action.REFUND:
            assert d.amount_cny_cents is not None
            assert d.amount_cny_cents <= T.l0_refund_max_cents
        if d.action is Action.COUPON:
            assert d.amount_cny_cents is not None
            assert d.amount_cny_cents <= T.l0_coupon_max_cents
        if d.action is Action.RESHIP:
            assert d.amount_cny_cents is not None
            assert d.amount_cny_cents <= T.l0_reship_max_value_cents


@SETTINGS
@given(scenario())
def test_passed_refunds_never_exceed_remaining(s: tuple[Ctx, list[ProposedAction]]) -> None:
    ctx, proposals = s
    res = _run(ctx, proposals)
    remaining = {x.id: x.net - x.refunded for x in ctx.lines}
    for d in res.items:
        if d.action is Action.REFUND and d.level is not GateLevel.L2:
            assert d.order_line_id is not None and d.amount_cny_cents is not None
            assert d.amount_cny_cents <= remaining[d.order_line_id]


@SETTINGS
@given(scenario())
def test_risky_customer_money_never_l0(s: tuple[Ctx, list[ProposedAction]]) -> None:
    ctx, proposals = s
    res = _run(ctx, proposals)
    if is_risky(ctx.build(), SOP):
        assert not any(d.level is GateLevel.L0 and d.action in MONEY for d in res.items)


@SETTINGS
@given(scenario())
def test_cumulative_caps_hold(s: tuple[Ctx, list[ProposedAction]]) -> None:
    ctx, proposals = s
    res = _run(ctx, proposals)
    l0 = [d for d in res.items if d.level is GateLevel.L0 and d.action in MONEY]
    window_sum = sum(d.amount_cny_cents or 0 for d in l0)
    ticket_sum = sum(
        d.amount_cny_cents or 0 for d in l0 if d.action in (Action.REFUND, Action.COUPON)
    )
    if window_sum:
        assert ctx.cap_order + window_sum <= T.rolling_24h_l0_cap_cents
        assert ctx.cap_customer + window_sum <= T.rolling_24h_l0_cap_cents
    assert ticket_sum <= T.ticket_l0_money_cap_cents
    l0_coupons = sum(1 for d in l0 if d.action is Action.COUPON)
    assert l0_coupons == 0 or ctx.coupons + l0_coupons <= T.max_l0_coupons_per_order


@SETTINGS
@given(scenario())
def test_no_money_l0_on_cancelled_or_pending(s: tuple[Ctx, list[ProposedAction]]) -> None:
    ctx, proposals = s
    res = _run(ctx, proposals)
    if ctx.status in (OrderStatus.CANCELLED, OrderStatus.PENDING):
        assert all(d.level is not GateLevel.L0 for d in res.items if d.action in MONEY)


@SETTINGS
@given(scenario(), st.integers(0, 2**32 - 1))
def test_permutation_invariant(s: tuple[Ctx, list[ProposedAction]], seed: int) -> None:
    ctx, proposals = s
    res = _run(ctx, proposals)
    shuffled = list(proposals)
    random.Random(seed).shuffle(shuffled)
    assert gate(ctx, *shuffled) == res


@SETTINGS
@given(scenario())
def test_l0_requires_exact_reason_and_no_appeal(s: tuple[Ctx, list[ProposedAction]]) -> None:
    ctx, proposals = s
    res = _run(ctx, proposals)
    for d in res.items:
        if d.level is GateLevel.L0:
            assert ctx.parent is None
            assert len(d.rules) == 1 and d.rules[0].value.startswith("L0-")
