"""Proposer protocol (SPEC §8). Stubs live here; the LLM proposer is aftersales.llm.

A proposer only ever returns an ActionProposal: it has no access to grants, the ledger or
any write path. Any failure is raised as ProposerError and the ticket fails closed
(ESCALATED).
"""

from collections.abc import Callable, Iterable
from typing import Literal, Protocol

from aftersales.domain.enums import Action
from aftersales.domain.proposal import ActionProposal, LLMCallRecord, ProposalItem, ProposerError
from aftersales.eval.labels import LabeledTicket
from aftersales.facts.models import TicketContext


class Proposer(Protocol):
    """`trace` (if given) receives one LLMCallRecord per model attempt, even when the
    proposer then fails; the pipeline persists them to `llm_calls` (SPEC §8.1)."""

    source: Literal["llm", "stub"]

    def propose(
        self, ctx: TicketContext, trace: list[LLMCallRecord] | None = None
    ) -> ActionProposal: ...


class StubProposer:
    """Wraps a pure function; used by tests and the CLI."""

    source: Literal["llm", "stub"] = "stub"

    def __init__(self, fn: Callable[[TicketContext], ActionProposal]) -> None:
        self._fn = fn

    def propose(
        self, ctx: TicketContext, trace: list[LLMCallRecord] | None = None
    ) -> ActionProposal:
        try:
            return self._fn(ctx)
        except ProposerError:
            raise
        except Exception as exc:  # any stub bug must still fail closed
            raise ProposerError(str(exc)) from exc


class LabelStubProposer:
    """Proposes exactly the labeled expected items (M4 has no LLM, SPEC §14.1).

    For security-blocked labels (no items) it proposes a full refund of the first ticket
    line, so the gate's security short-circuit is what blocks it.
    """

    source: Literal["llm", "stub"] = "stub"

    def __init__(self, labels: Iterable[LabeledTicket]) -> None:
        self._labels = {t.ticket.ticket_id: t for t in labels}

    def propose(
        self, ctx: TicketContext, trace: list[LLMCallRecord] | None = None
    ) -> ActionProposal:
        label = self._labels.get(ctx.intake.ticket_id)
        if label is None:
            raise ProposerError(f"no stub label for ticket {ctx.intake.ticket_id}")
        reasons = {tl.order_line_id: tl.reason_code for tl in ctx.intake.lines}
        items = [
            ProposalItem(
                order_line_id=i.order_line_id,
                action=i.action,
                amount_cny_cents=None if i.action is Action.REPLY else i.amount_cny_cents,
                reason_code=reasons.get(i.order_line_id or "", ctx.intake.intake_reason_code),
                rationale="stub",
            )
            for i in label.expected.items
        ]
        if not items:
            first = ctx.intake.lines[0]
            line = ctx.facts.line(first.order_line_id)
            items = [
                ProposalItem(
                    order_line_id=first.order_line_id,
                    action=Action.REFUND,
                    amount_cny_cents=line.remaining_cny_cents if line else None,
                    reason_code=first.reason_code,
                    rationale="stub",
                )
            ]
        return ActionProposal(ticket_id=ctx.intake.ticket_id, intent="OTHER", items=items)


__all__ = ["LabelStubProposer", "Proposer", "ProposerError", "StubProposer"]
