"""Structured action proposal items (the only thing the proposer may produce).

A proposal has no execution power: PolicyEngine gates every item (SPEC §5, §8.2).
"""

from pydantic import BaseModel, ConfigDict, Field

from aftersales.domain.enums import Action, ReasonCode


class ProposedAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    order_line_id: str | None = None
    action: Action
    amount_cny_cents: int | None = Field(default=None, gt=0)
    reason_code: ReasonCode
