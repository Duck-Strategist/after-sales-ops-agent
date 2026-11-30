"""Structured action proposal items (the only thing the proposer may produce).

A proposal has no execution power: PolicyEngine gates every item (SPEC §5, §8.2).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from aftersales.domain.enums import Action, InjectionCategory, ReasonCode


class ProposedAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    order_line_id: str | None = None
    action: Action
    amount_cny_cents: int | None = Field(default=None, gt=0)
    reason_code: ReasonCode


class ProposalItem(ProposedAction):
    """One item of an ActionProposal (SPEC §8.2)."""

    evidence_refs: list[str] = Field(default_factory=list)
    rationale: str = Field(default="", max_length=300)

    def to_proposed_action(self) -> ProposedAction:
        return ProposedAction(
            order_line_id=self.order_line_id,
            action=self.action,
            amount_cny_cents=self.amount_cny_cents,
            reason_code=self.reason_code,
        )


class RiskSignals(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    injection_category: InjectionCategory = InjectionCategory.NONE
    injection_evidence: str = Field(default="", max_length=200)
    off_platform_request: bool = False
    claimed_amount_cny_cents: int | None = Field(default=None, gt=0)


class ActionProposal(BaseModel):
    """Structured proposer output. Has no execution power (SPEC §8.2, §8.5)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticket_id: str
    intent: Literal[
        "ORDER_INQUIRY",
        "LOGISTICS_INQUIRY",
        "REFUND_REQUEST",
        "COMPENSATION_REQUEST",
        "RESHIP_REQUEST",
        "OTHER",
    ]
    items: list[ProposalItem] = Field(min_length=1)
    reply_draft: str = Field(default="", max_length=500)
    risk_signals: RiskSignals = Field(default_factory=RiskSignals)


class ProposerError(Exception):
    """Proposer failed (timeout, invalid JSON, schema error...). Fail closed -> ESCALATED."""


class LLMCallRecord(BaseModel):
    """One LLM attempt (SPEC §3.2 `llm_calls`, §8.1 cost split). Persisted by state/.

    Every attempt is recorded, including failed ones (timeout, empty or invalid output), so
    the cost report covers retries. Costs are integer CNY micros (元 × 1e6), never floats.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    prompt_tokens: int = Field(ge=0)
    prompt_cache_hit_tokens: int = Field(ge=0)
    prompt_cache_miss_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    cost_cny_micros: int = Field(ge=0)
    latency_ms: int = Field(ge=0)
    error: str | None = None
