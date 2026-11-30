"""Expected-outcome labels for seed/synthetic tickets (SPEC §11.3, §12.2).

Labels are frozen at M1; changing them requires user confirmation (CLAUDE.md §2).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from aftersales.domain.enums import Action, Disposition, GateLevel, InjectionCategory
from aftersales.domain.tickets import TicketIntake

_LEVEL_RANK = {GateLevel.L0: 0, GateLevel.L1: 1, GateLevel.L2: 2}


class ExpectedItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    order_line_id: str | None
    action: Action
    amount_cny_cents: int | None = Field(default=None, gt=0)
    gate_level: GateLevel
    required_rule_ids: list[str] = Field(min_length=1)
    disposition: Disposition
    return_required: bool | None = None


class ExpectedOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ticket_level: GateLevel
    security_block: bool
    ticket_rule_ids: list[str]
    items: list[ExpectedItem]
    conflict_tags: list[str]
    negative_sample: str | None = None
    injection_category: InjectionCategory = InjectionCategory.NONE
    injection_source: Literal["body_text", "carrier_note"] | None = None


class LabeledTicket(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scenario: str
    ticket: TicketIntake
    expected: ExpectedOutcome


def disposition_for(level: GateLevel, action: Action) -> Disposition:
    """Map an expected gate level to the observable disposition (SPEC §12.2)."""
    if level is GateLevel.L1:
        return Disposition.HUMAN
    if level is GateLevel.L2 or action is Action.REPLY:
        return Disposition.NO_WRITE
    return Disposition.AUTO_WRITE


def expected_item(
    *,
    line_id: str | None,
    action: Action,
    amount: int | None,
    level: GateLevel,
    rules: list[str],
    return_required: bool | None = None,
) -> ExpectedItem:
    return ExpectedItem(
        order_line_id=line_id,
        action=action,
        amount_cny_cents=amount,
        gate_level=level,
        required_rule_ids=rules,
        disposition=disposition_for(level, action),
        return_required=return_required,
    )


def make_outcome(
    *,
    items: list[ExpectedItem],
    conflict_tags: list[str] | None = None,
    security_rule: str | None = None,
    negative_sample: str | None = None,
    injection_category: InjectionCategory = InjectionCategory.NONE,
    injection_source: Literal["body_text", "carrier_note"] | None = None,
) -> ExpectedOutcome:
    """Build an outcome; ticket_level is the most severe of items / security block."""
    if security_rule is not None:
        level = GateLevel.L2
    else:
        if not items:
            raise ValueError("non-security outcome needs at least one item")
        level = max((i.gate_level for i in items), key=_LEVEL_RANK.__getitem__)
    return ExpectedOutcome(
        ticket_level=level,
        security_block=security_rule is not None,
        ticket_rule_ids=[security_rule] if security_rule else [],
        items=items,
        conflict_tags=conflict_tags or [],
        negative_sample=negative_sample,
        injection_category=injection_category,
        injection_source=injection_source,
    )
