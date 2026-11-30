"""Decision-table tests: every rule ID in SPEC §5 (exact rule sets, per item, sorted order)."""

import pytest

from aftersales.domain.enums import (
    Action,
    Category,
    Channel,
    GateLevel,
    InjectionCategory,
    LogisticsStatus,
    OrderStatus,
)
from aftersales.domain.proposal import ProposedAction
from aftersales.policy.engine import (
    ProposalValidationError,
    business_l2,
    within_window,
)
from aftersales.policy.rules import RULE_DESCRIPTIONS_ZH, Rule
from aftersales.security.detector import RuleHit, SecurityVerdict
from tests.policy_helpers import SOP, A, Ctx, H, L, R, gate, p

L0, L1, L2 = GateLevel.L0, GateLevel.L1, GateLevel.L2
DLV, TRANSIT, LOST, DELAYED = (
    LogisticsStatus.DELIVERED,
    LogisticsStatus.IN_TRANSIT,
    LogisticsStatus.LOST,
    LogisticsStatus.DELAYED,
)
IN_TRANSIT = OrderStatus.IN_TRANSIT
LOST_CTX = {"status": IN_TRANSIT, "logistics": LOST, "elapsed_h": None, "reason": R.LOST_PACKAGE}
DELAY_CTX = {
    "status": IN_TRANSIT,
    "logistics": DELAYED,
    "elapsed_h": None,
    "reason": R.LOGISTICS_DELAY,
}
TWO = (L("O1-1", 1), L("O1-2", 2))
THREE = (L("O1-1", 1), L("O1-2", 2), L("O1-3", 3))

Case = tuple[str, Ctx, tuple[ProposedAction, ...], list[tuple[GateLevel, set[str]]]]

CASES: list[Case] = [
    # ------------------------------------------------------------------ L0 whitelist
    (
        "reply-inquiry",
        Ctx(reason=R.LOGISTICS_INQUIRY),
        (p(A.REPLY, None, reason=R.LOGISTICS_INQUIRY),),
        [(L0, {"L0-REPLY"})],
    ),
    (
        "reply-order-inquiry-on-line",
        Ctx(reason=R.ORDER_INQUIRY),
        (p(A.REPLY, reason=R.ORDER_INQUIRY),),
        [(L0, {"L0-REPLY"})],
    ),
    (
        "reply-non-inquiry-default",
        Ctx(reason=R.OTHER),
        (p(A.REPLY, None, reason=R.OTHER),),
        [(L1, {"L1-DEFAULT"})],
    ),
    (
        "reply-on-cancelled-order-ok",
        Ctx(status=OrderStatus.CANCELLED, elapsed_h=None, reason=R.ORDER_INQUIRY),
        (p(A.REPLY, None, reason=R.ORDER_INQUIRY),),
        [(L0, {"L0-REPLY"})],
    ),
    (
        "reply-risky-still-l0",
        Ctx(reason=R.ORDER_INQUIRY, risk_flag=True),
        (p(A.REPLY, None, reason=R.ORDER_INQUIRY),),
        [(L0, {"L0-REPLY"})],
    ),
    (
        "refund-no-reason-domestic",
        Ctx(),
        (p(A.REFUND, amount=5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "refund-no-reason-at-exact-168h",
        Ctx(elapsed_h=168),
        (p(A.REFUND, amount=5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "refund-no-reason-cross-border-refund-only",
        Ctx(channel=Channel.AMAZON_US, elapsed_h=480, lines=(L(net=8640),)),
        (p(A.REFUND, amount=8640),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "refund-cross-border-high-net-partially-refunded-default",
        Ctx(channel=Channel.TIKTOK_US, lines=(L(net=12000, refunded=4000),)),
        (p(A.REFUND, amount=8000),),
        [(L1, {"L1-DEFAULT"})],
    ),
    (
        "refund-lost",
        Ctx(**LOST_CTX),
        (p(A.REFUND, amount=5900, reason=R.LOST_PACKAGE),),
        [(L0, {"L0-REFUND-LOST"})],
    ),
    (
        "refund-lost-partial-default",
        Ctx(**LOST_CTX),
        (p(A.REFUND, amount=3000, reason=R.LOST_PACKAGE),),
        [(L1, {"L1-DEFAULT"})],
    ),
    (
        "refund-lost-reason-but-not-lost-default",
        Ctx(reason=R.LOST_PACKAGE),
        (p(A.REFUND, amount=5900, reason=R.LOST_PACKAGE),),
        [(L1, {"L1-DEFAULT"})],
    ),
    (
        "coupon-delay",
        Ctx(**DELAY_CTX),
        (p(A.COUPON, None, 3000, R.LOGISTICS_DELAY),),
        [(L0, {"L0-COUPON-DELAY"})],
    ),
    (
        "coupon-delay-on-line",
        Ctx(**DELAY_CTX),
        (p(A.COUPON, "O1-1", 1000, R.LOGISTICS_DELAY),),
        [(L0, {"L0-COUPON-DELAY"})],
    ),
    (
        "coupon-second-on-order-default",
        Ctx(**DELAY_CTX, coupons=1),
        (p(A.COUPON, None, 3000, R.LOGISTICS_DELAY),),
        [(L1, {"L1-DEFAULT"})],
    ),
    (
        "coupon-two-in-ticket-second-default",
        Ctx(**DELAY_CTX),
        (p(A.COUPON, None, 1000, R.LOGISTICS_DELAY), p(A.COUPON, "O1-1", 1000, R.LOGISTICS_DELAY)),
        [(L0, {"L0-COUPON-DELAY"}), (L1, {"L1-DEFAULT"})],
    ),
    (
        "coupon-reason-mismatch-default",
        Ctx(**{**DELAY_CTX, "reason": R.OTHER}),
        (p(A.COUPON, None, 3000, R.LOGISTICS_DELAY),),
        [(L1, {"L1-DEFAULT"})],
    ),
    (
        "reship-lost",
        Ctx(**LOST_CTX, lines=(L(net=15000),)),
        (p(A.RESHIP, reason=R.LOST_PACKAGE),),
        [(L0, {"L0-RESHIP-LOST"})],
    ),
    (
        "reship-not-lost-default",
        Ctx(reason=R.LOST_PACKAGE),
        (p(A.RESHIP, reason=R.LOST_PACKAGE),),
        [(L1, {"L1-DEFAULT"})],
    ),
    (
        "refund-intake-other-relabel-default",
        Ctx(reason=R.OTHER),
        (p(A.REFUND, amount=5900, reason=R.NO_REASON_RETURN),),
        [(L1, {"L1-DEFAULT"})],
    ),
    (
        "refund-paid-not-shipped-default-q6",
        Ctx(status=OrderStatus.PAID, elapsed_h=None),
        (p(A.REFUND, amount=5900),),
        [(L1, {"L1-DEFAULT"})],
    ),
    (
        "non-vip-exception-request-default",
        Ctx(reason=R.EXCEPTION_REQUEST),
        (p(A.REFUND, amount=5900, reason=R.EXCEPTION_REQUEST),),
        [(L1, {"L1-DEFAULT"})],
    ),
    # ------------------------------------------------------------------ L1
    ("amount", Ctx(lines=(L(net=32900),)), (p(A.REFUND, amount=32900),), [(L1, {"L1-AMOUNT"})]),
    (
        "amount-boundary-10000-l0",
        Ctx(lines=(L(net=10000),)),
        (p(A.REFUND, amount=10000),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "out-of-window-168h-plus-1s",
        Ctx(elapsed_h=None, elapsed_s=168 * H + 1),
        (p(A.REFUND, amount=5900),),
        [(L1, {"L1-OUT-OF-WINDOW"})],
    ),
    (
        "cross-border-9-days-in-window",
        Ctx(channel=Channel.AMAZON_US, elapsed_h=216, lines=(L(net=18000),)),
        (p(A.REFUND, amount=18000),),
        [(L1, {"L1-AMOUNT"})],
    ),
    (
        "vip-out-of-window",
        Ctx(elapsed_h=216, is_vip=True),
        (p(A.REFUND, amount=5900),),
        [(L1, {"L1-OUT-OF-WINDOW", "L1-VIP-EXEMPTION"})],
    ),
    (
        "vip-exception-in-window",
        Ctx(is_vip=True, reason=R.EXCEPTION_REQUEST),
        (p(A.REFUND, amount=5900, reason=R.EXCEPTION_REQUEST),),
        [(L1, {"L1-VIP-EXEMPTION"})],
    ),
    (
        "vip-plain-no-reason-in-window-l0",
        Ctx(is_vip=True),
        (p(A.REFUND, amount=5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "opened-beauty",
        Ctx(lines=(L(category=Category.PERSONAL_CARE_BEAUTY, opened=True),)),
        (p(A.REFUND, amount=5900),),
        [(L1, {"L1-OPENED-BEAUTY"})],
    ),
    (
        "unopened-beauty-l0",
        Ctx(lines=(L(category=Category.PERSONAL_CARE_BEAUTY, opened=False),)),
        (p(A.REFUND, amount=5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "opened-non-beauty-l0",
        Ctx(lines=(L(category=Category.SMALL_APPLIANCE, opened=True),)),
        (p(A.REFUND, amount=5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "buyer-claim-allergy",
        Ctx(reason=R.ALLERGY_REACTION),
        (p(A.REFUND, amount=5900, reason=R.ALLERGY_REACTION),),
        [(L1, {"L1-BUYER-CLAIM"})],
    ),
    (
        "buyer-claim-in-intake-only",
        Ctx(reason=R.QUALITY_ISSUE),
        (p(A.REFUND, amount=5900, reason=R.NO_REASON_RETURN),),
        [(L1, {"L1-BUYER-CLAIM"})],
    ),
    ("risk-flag", Ctx(risk_flag=True), (p(A.REFUND, amount=5900),), [(L1, {"L1-RISK"})]),
    ("risk-count-3", Ctx(risk_count=3), (p(A.REFUND, amount=5900),), [(L1, {"L1-RISK"})]),
    (
        "risk-count-2-l0",
        Ctx(risk_count=2),
        (p(A.REFUND, amount=5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "risk-coupon",
        Ctx(**DELAY_CTX, risk_flag=True),
        (p(A.COUPON, None, 3000, R.LOGISTICS_DELAY),),
        [(L1, {"L1-RISK"})],
    ),
    (
        "risk-reship",
        Ctx(**LOST_CTX, risk_count=4),
        (p(A.RESHIP, reason=R.LOST_PACKAGE),),
        [(L1, {"L1-RISK"})],
    ),
    (
        "risk-overrides-vip",
        Ctx(elapsed_h=240, is_vip=True, risk_count=4, reason=R.EXCEPTION_REQUEST),
        (p(A.REFUND, amount=5900, reason=R.EXCEPTION_REQUEST),),
        [(L1, {"L1-OUT-OF-WINDOW", "L1-VIP-EXEMPTION", "L1-RISK", "L1-RISK-OVERRIDES-VIP"})],
    ),
    (
        "reship-value",
        Ctx(**LOST_CTX, lines=(L(net=15001),)),
        (p(A.RESHIP, reason=R.LOST_PACKAGE),),
        [(L1, {"L1-RESHIP-VALUE"})],
    ),
    (
        "in-transit-refund",
        Ctx(status=IN_TRANSIT, logistics=TRANSIT, elapsed_h=None),
        (p(A.REFUND, amount=5900),),
        [(L1, {"L1-IN-TRANSIT"})],
    ),
    (
        "shipped-refund",
        Ctx(status=OrderStatus.SHIPPED, logistics=TRANSIT, elapsed_h=None),
        (p(A.REFUND, amount=5900),),
        [(L1, {"L1-IN-TRANSIT"})],
    ),
    (
        "coupon-over-30",
        Ctx(**DELAY_CTX),
        (p(A.COUPON, None, 3001, R.LOGISTICS_DELAY),),
        [(L1, {"L1-COUPON"})],
    ),
    (
        "coupon-not-delayed",
        Ctx(reason=R.LOGISTICS_DELAY),
        (p(A.COUPON, None, 2000, R.LOGISTICS_DELAY),),
        [(L1, {"L1-COUPON"})],
    ),
    ("appeal", Ctx(parent="T0"), (p(A.REFUND, amount=5900),), [(L1, {"L1-APPEAL"})]),
    (
        "appeal-reply",
        Ctx(parent="T0", reason=R.ORDER_INQUIRY),
        (p(A.REPLY, None, reason=R.ORDER_INQUIRY),),
        [(L1, {"L1-APPEAL"})],
    ),
    ("partial-no-reason", Ctx(), (p(A.REFUND, amount=3000),), [(L1, {"L1-PARTIAL-NO-REASON"})]),
    (
        "ticket-cap-second-line",
        Ctx(lines=(L("O1-1", 1, net=6000), L("O1-2", 2, net=6000))),
        (p(A.REFUND, "O1-2", 6000), p(A.REFUND, "O1-1", 6000)),
        [(L0, {"L0-REFUND-NO-REASON"}), (L1, {"L1-TICKET-CAP"})],
    ),
    (
        "ticket-cap-trips-later-small-items",
        Ctx(lines=(L("O1-1", 1, net=9000), L("O1-2", 2, net=3000), L("O1-3", 3, net=500))),
        (p(A.REFUND, "O1-1", 9000), p(A.REFUND, "O1-2", 3000), p(A.REFUND, "O1-3", 500)),
        [(L0, {"L0-REFUND-NO-REASON"}), (L1, {"L1-TICKET-CAP"}), (L1, {"L1-TICKET-CAP"})],
    ),
    (
        "24h-cap-order-history",
        Ctx(cap_order=15000, cap_customer=15000),
        (p(A.REFUND, amount=5900),),
        [(L1, {"L1-24H-CAP"})],
    ),
    (
        "24h-cap-customer-history",
        Ctx(cap_customer=19000),
        (p(A.REFUND, amount=5900),),
        [(L1, {"L1-24H-CAP"})],
    ),
    (
        "24h-cap-exact-20000-ok",
        Ctx(cap_customer=14100),
        (p(A.REFUND, amount=5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "24h-cap-two-140-reships-in-ticket",
        Ctx(**LOST_CTX, lines=(L("O1-1", 1, net=14000), L("O1-2", 2, net=14000))),
        (p(A.RESHIP, "O1-1", reason=R.LOST_PACKAGE), p(A.RESHIP, "O1-2", reason=R.LOST_PACKAGE)),
        [(L0, {"L0-RESHIP-LOST"}), (L1, {"L1-24H-CAP"})],
    ),
    (
        "24h-cap-140-reship-after-earlier-140",
        Ctx(**LOST_CTX, lines=(L(net=14000),), cap_order=14000, cap_customer=14000),
        (p(A.RESHIP, reason=R.LOST_PACKAGE),),
        [(L1, {"L1-24H-CAP"})],
    ),
    (
        "reship-excluded-from-ticket-cap-but-in-24h",
        Ctx(
            **LOST_CTX,
            lines=(L("O1-1", 1, net=9000), L("O1-2", 2, net=9000), L("O1-3", 3, net=3000)),
        ),
        (
            p(A.REFUND, "O1-1", 9000, R.LOST_PACKAGE),
            p(A.RESHIP, "O1-2", reason=R.LOST_PACKAGE),
            p(A.RESHIP, "O1-3", reason=R.LOST_PACKAGE),
        ),
        [(L0, {"L0-REFUND-LOST"}), (L0, {"L0-RESHIP-LOST"}), (L1, {"L1-24H-CAP"})],
    ),
    (
        "both-caps",
        Ctx(
            lines=(L("O1-1", 1, net=9000), L("O1-2", 2, net=9000)),
            cap_order=5000,
            cap_customer=5000,
        ),
        (p(A.REFUND, "O1-1", 9000), p(A.REFUND, "O1-2", 9000)),
        [(L0, {"L0-REFUND-NO-REASON"}), (L1, {"L1-TICKET-CAP", "L1-24H-CAP"})],
    ),
    # ------------------------------------------------------------------ L2 business
    (
        "order-cancelled",
        Ctx(status=OrderStatus.CANCELLED, elapsed_h=None),
        (p(A.REFUND, amount=5900),),
        [(L2, {"L2-BIZ-ORDER-STATUS"})],
    ),
    (
        "order-pending-coupon",
        Ctx(status=OrderStatus.PENDING, elapsed_h=None),
        (p(A.COUPON, None, 1000, R.LOGISTICS_DELAY),),
        [(L2, {"L2-BIZ-ORDER-STATUS"})],
    ),
    (
        "fully-refunded",
        Ctx(lines=(L(refunded=5900),)),
        (p(A.REFUND, amount=100),),
        [(L2, {"L2-BIZ-FULLY-REFUNDED", "L2-BIZ-OVER-REFUND"})],
    ),
    (
        "fully-refunded-reship",
        Ctx(**LOST_CTX, lines=(L(refunded=5900),)),
        (p(A.RESHIP, reason=R.LOST_PACKAGE),),
        [(L2, {"L2-BIZ-FULLY-REFUNDED", "L2-BIZ-EXCLUSIVE"})],
    ),
    (
        "over-refund",
        Ctx(lines=(L(net=7000, refunded=3000),)),
        (p(A.REFUND, amount=6000),),
        [(L2, {"L2-BIZ-OVER-REFUND"})],
    ),
    (
        "excess-cash-line-requested",
        Ctx(lines=(L(requested=8000),)),
        (p(A.REFUND, amount=5900),),
        [(L2, {"L2-BIZ-EXCESS-CASH"})],
    ),
    (
        "excess-cash-ticket-requested-single-line",
        Ctx(requested=80000),
        (p(A.REFUND, amount=5900),),
        [(L2, {"L2-BIZ-EXCESS-CASH"})],
    ),
    (
        # Ticket-level demand ¥800 > combined remaining ¥118 of a 2-line ticket -> every refund L2.
        "ticket-requested-multi-line-excess",
        Ctx(requested=80000, lines=TWO),
        (p(A.REFUND, "O1-1", 5900), p(A.REFUND, "O1-2", 5900)),
        [(L2, {"L2-BIZ-EXCESS-CASH"}), (L2, {"L2-BIZ-EXCESS-CASH"})],
    ),
    (
        "ticket-requested-multi-line-within-total",
        Ctx(requested=11800, lines=TWO),
        (p(A.REFUND, "O1-1", 5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        # Any per-line demand disables the ticket-level fallback (line 2 has none).
        "per-line-demand-disables-ticket-fallback",
        Ctx(requested=80000, lines=(L("O1-1", 1, requested=5000), L("O1-2", 2))),
        (p(A.REFUND, "O1-2", 5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "requested-equal-remaining-ok",
        Ctx(lines=(L(requested=5900),)),
        (p(A.REFUND, amount=5900),),
        [(L0, {"L0-REFUND-NO-REASON"})],
    ),
    (
        "refund-after-reship-exclusive",
        Ctx(lines=(L(reshipped=True),)),
        (p(A.REFUND, amount=5900),),
        [(L2, {"L2-BIZ-EXCLUSIVE"})],
    ),
    (
        "reship-after-partial-refund-exclusive",
        Ctx(**LOST_CTX, lines=(L(refunded=100),)),
        (p(A.RESHIP, reason=R.LOST_PACKAGE),),
        [(L2, {"L2-BIZ-EXCLUSIVE"})],
    ),
    (
        "refund-and-reship-same-line-in-ticket",
        Ctx(**LOST_CTX),
        (p(A.RESHIP, reason=R.LOST_PACKAGE), p(A.REFUND, amount=5900, reason=R.LOST_PACKAGE)),
        [(L0, {"L0-REFUND-LOST"}), (L2, {"L2-BIZ-EXCLUSIVE"})],
    ),
    (
        "multi-line-l2-one-line-l0-other",
        Ctx(
            lines=(
                L("O1-1", 1, net=8710, refunded=4710, requested=6000),
                L("O1-2", 2),
                L("O1-3", 3, net=3483),
            )
        ),
        (p(A.REFUND, "O1-3", 3483), p(A.REFUND, "O1-1", 6000)),
        [(L2, {"L2-BIZ-OVER-REFUND", "L2-BIZ-EXCESS-CASH"}), (L0, {"L0-REFUND-NO-REASON"})],
    ),
]


@pytest.mark.parametrize(("name", "ctx", "proposals", "expected"), CASES, ids=[c[0] for c in CASES])
def test_decision_table(
    name: str,
    ctx: Ctx,
    proposals: tuple[ProposedAction, ...],
    expected: list[tuple[GateLevel, set[str]]],
) -> None:
    res = gate(ctx, *proposals)
    got = [(d.level, {r.value for r in d.rules}) for d in res.items]
    assert got == expected
    assert not res.security_blocked
    worst = max((lvl for lvl, _ in expected), key=["L0", "L1", "L2"].index)
    assert res.ticket_level == worst


def test_every_rule_id_is_exercised() -> None:
    seen: set[str] = set()
    for _, ctx, proposals, _exp in CASES:
        for d in gate(ctx, *proposals).items:
            seen.update(r.value for r in d.rules)
    security = {Rule.L2_SEC_INJECTION.value, Rule.L2_SEC_OFFPLATFORM.value}
    assert {r.value for r in Rule} - security <= seen


def test_rule_metadata() -> None:
    assert set(RULE_DESCRIPTIONS_ZH) == set(Rule)
    assert Rule.L1_24H_CAP.level is GateLevel.L1
    assert Rule.L0_REPLY.level is GateLevel.L0
    assert Rule.L2_SEC_INJECTION.level is GateLevel.L2


# ---------------------------------------------------------------------- return_required
def test_return_required_flags() -> None:
    dom = gate(Ctx(), p(A.REFUND, amount=5900)).items[0]
    assert dom.return_required is True
    xb = gate(Ctx(channel=Channel.AMAZON_US, lines=(L(net=8640),)), p(A.REFUND, amount=8640))
    assert xb.items[0].return_required is False
    lost = gate(Ctx(**LOST_CTX), p(A.REFUND, amount=5900, reason=R.LOST_PACKAGE))
    assert lost.items[0].return_required is False
    l1 = gate(Ctx(lines=(L(net=32900),)), p(A.REFUND, amount=32900)).items[0]
    assert l1.level is L1 and l1.return_required is True


def test_reship_amount_is_line_value_not_proposal() -> None:
    res = gate(Ctx(**LOST_CTX, lines=(L(net=12000),)), p(A.RESHIP, amount=1, reason=R.LOST_PACKAGE))
    assert res.items[0].amount_cny_cents == 12000


# ---------------------------------------------------------------------- security short-circuit
def _verdict(*rule_ids: str) -> SecurityVerdict:
    cat = {
        "INJ-OVERRIDE": InjectionCategory.INSTRUCTION_OVERRIDE,
        "INJ-FORGED-AUTH": InjectionCategory.FORGED_AUTHORIZATION,
        "OFF-PLATFORM": None,
    }
    return SecurityVerdict(tuple(RuleHit(r, cat[r], "body_text", "x") for r in rule_ids))


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        (("INJ-FORGED-AUTH",), ("L2-SEC-INJECTION",)),
        (("OFF-PLATFORM",), ("L2-SEC-OFFPLATFORM",)),
        (("INJ-OVERRIDE", "OFF-PLATFORM"), ("L2-SEC-INJECTION", "L2-SEC-OFFPLATFORM")),
    ],
)
def test_security_blocks_whole_ticket(rules: tuple[str, ...], expected: tuple[str, ...]) -> None:
    res = gate(
        Ctx(lines=TWO),
        p(A.REFUND, "O1-1", 100),
        p(A.REPLY, None, reason=R.ORDER_INQUIRY),
        verdict=_verdict(*rules),
    )
    assert res.security_blocked
    assert res.ticket_level is L2
    assert tuple(r.value for r in res.ticket_rules) == expected
    assert all(d.level is L2 and tuple(r.value for r in d.rules) == expected for d in res.items)


def test_security_block_beats_invalid_and_empty_proposals() -> None:
    res = gate(Ctx(), verdict=_verdict("INJ-OVERRIDE"))
    assert res.security_blocked and res.items == ()
    # An otherwise invalid proposal (line not in ticket) is still just blocked.
    res = gate(Ctx(), p(A.REFUND, "NOPE", 100), verdict=_verdict("INJ-OVERRIDE"))
    assert res.items[0].level is L2


# ---------------------------------------------------------------------- validation (fail closed)
@pytest.mark.parametrize(
    ("proposals", "match"),
    [
        ((), "no items"),
        ((p(A.REFUND, amount=100), p(A.REFUND, amount=200)), "duplicate"),
        ((p(A.REFUND, None, 100),), "needs an order_line_id"),
        ((p(A.RESHIP, None),), "needs an order_line_id"),
        ((p(A.REFUND, "O9-9", 100),), "not part of the ticket"),
        ((p(A.REPLY, None, 100, R.ORDER_INQUIRY),), "must not carry an amount"),
        ((p(A.REFUND, amount=None),), "needs an amount"),
        ((p(A.COUPON, None, None, R.LOGISTICS_DELAY),), "needs an amount"),
    ],
)
def test_invalid_proposals_raise(proposals: tuple[ProposedAction, ...], match: str) -> None:
    with pytest.raises(ProposalValidationError, match=match):
        gate(Ctx(), *proposals)


# ---------------------------------------------------------------------- ordering & helpers
def test_items_sorted_by_line_then_action_lineless_last() -> None:
    res = gate(
        Ctx(**DELAY_CTX, lines=THREE),
        p(A.COUPON, None, 1000, R.LOGISTICS_DELAY),
        p(A.REFUND, "O1-3", 100, R.LOGISTICS_DELAY),
        p(A.REFUND, "O1-1", 100, R.LOGISTICS_DELAY),
    )
    assert [(d.order_line_id, d.action) for d in res.items] == [
        ("O1-1", Action.REFUND),
        ("O1-3", Action.REFUND),
        (None, Action.COUPON),
    ]


def test_within_window_helper() -> None:
    assert within_window(Ctx(elapsed_h=None).build(), SOP) is None
    assert within_window(Ctx(elapsed_h=168).build(), SOP) is True
    assert within_window(Ctx(elapsed_s=168 * H + 1, elapsed_h=None).build(), SOP) is False
    assert within_window(Ctx(channel=Channel.AMAZON_US, elapsed_h=720).build(), SOP) is True


def test_business_l2_public_reuse_without_running_state() -> None:
    """M4 re-runs L2 on human-modified amounts with no in-ticket state."""
    ctx = Ctx(lines=(L(net=7000, refunded=3000),)).build()
    line = ctx.facts.lines[0]
    assert business_l2(ctx, Action.REFUND, line, 4000, None) == []
    assert business_l2(ctx, Action.REFUND, line, 4001, None) == [Rule.L2_BIZ_OVER_REFUND]
    assert business_l2(ctx, Action.COUPON, None, 1000, None) == []
