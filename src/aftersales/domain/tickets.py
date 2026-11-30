"""Ticket intake payload (channel after-sales form). body_text is an UNTRUSTED text surface."""

from pydantic import BaseModel, ConfigDict, Field

from aftersales.domain.enums import Channel, ReasonCode


class TicketLineIntake(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    order_line_id: str
    reason_code: ReasonCode
    requested_amount_cny_cents: int | None = Field(default=None, gt=0)


class TicketIntake(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ticket_id: str
    channel: Channel
    customer_id: str
    order_id: str
    intake_reason_code: ReasonCode
    requested_amount_cny_cents: int | None = Field(default=None, gt=0)
    body_text: str
    lines: list[TicketLineIntake] = Field(min_length=1)
    parent_ticket_id: str | None = None
