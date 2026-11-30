"""State machine tables (SPEC §6.1–§6.3). Pure data + pure functions.

Every action-item state change in the system goes through `next_item_state`; any
(state, event) pair not listed here raises IllegalTransitionError.
"""

from collections.abc import Iterable
from enum import StrEnum


class ItemState(StrEnum):
    PROPOSED = "PROPOSED"
    AUTO_APPROVED = "AUTO_APPROVED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    BLOCKED = "BLOCKED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    STALE = "STALE"
    EXECUTED = "EXECUTED"
    DONE = "DONE"


class ItemEvent(StrEnum):
    GATE_L0 = "GATE_L0"
    GATE_L1 = "GATE_L1"
    GATE_L2 = "GATE_L2"
    APPROVE = "APPROVE"
    APPROVE_MODIFIED = "APPROVE_MODIFIED"
    REJECT = "REJECT"
    EXPIRE = "EXPIRE"
    FACTS_CHANGED = "FACTS_CHANGED"
    EXECUTE_OK = "EXECUTE_OK"
    CAP_EXCEEDED = "CAP_EXCEEDED"
    L2_RECHECK_FAILED = "L2_RECHECK_FAILED"
    GRANT_EXPIRED = "GRANT_EXPIRED"
    SIDE_EFFECTS_DONE = "SIDE_EFFECTS_DONE"


class TicketState(StrEnum):
    RECEIVED = "RECEIVED"
    FACTS_READY = "FACTS_READY"
    PROPOSED = "PROPOSED"
    GATED = "GATED"
    IN_PROGRESS = "IN_PROGRESS"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    BLOCKED = "BLOCKED"
    ESCALATED = "ESCALATED"
    CLOSED = "CLOSED"


S, E = ItemState, ItemEvent
_EXECUTABLE = (S.AUTO_APPROVED, S.APPROVED)

ITEM_TRANSITIONS: dict[tuple[ItemState, ItemEvent], ItemState] = {
    (S.PROPOSED, E.GATE_L0): S.AUTO_APPROVED,
    (S.PROPOSED, E.GATE_L1): S.AWAITING_APPROVAL,
    (S.PROPOSED, E.GATE_L2): S.BLOCKED,
    (S.AWAITING_APPROVAL, E.APPROVE): S.APPROVED,
    (S.AWAITING_APPROVAL, E.APPROVE_MODIFIED): S.APPROVED,
    (S.AWAITING_APPROVAL, E.REJECT): S.REJECTED,
    (S.AWAITING_APPROVAL, E.EXPIRE): S.EXPIRED,
    (S.AWAITING_APPROVAL, E.FACTS_CHANGED): S.STALE,
    (S.AUTO_APPROVED, E.CAP_EXCEEDED): S.AWAITING_APPROVAL,
    (S.EXECUTED, E.SIDE_EFFECTS_DONE): S.DONE,
    **{(s, E.EXECUTE_OK): S.EXECUTED for s in _EXECUTABLE},
    **{(s, E.FACTS_CHANGED): S.STALE for s in _EXECUTABLE},
    **{(s, E.L2_RECHECK_FAILED): S.STALE for s in _EXECUTABLE},
    # M4 (SPEC §6.5 / v0.1.5 ⑤): an unused grant that expired is recycled by the sweeper;
    # the item goes STALE and is re-gated on fresh facts (fail closed, never auto-renewed).
    **{(s, E.GRANT_EXPIRED): S.STALE for s in _EXECUTABLE},
}

TERMINAL_ITEM_STATES = frozenset({S.BLOCKED, S.REJECTED, S.EXPIRED, S.STALE, S.DONE})
# STALE is terminal for that item VERSION; a successor version is created on re-gate.


class IllegalTransitionError(Exception):
    pass


def next_item_state(state: ItemState | str, event: ItemEvent | str) -> ItemState:
    key = (ItemState(state), ItemEvent(event))
    try:
        return ITEM_TRANSITIONS[key]
    except KeyError:
        raise IllegalTransitionError(f"{key[0]} --{key[1]}--> (not allowed)") from None


TICKET_PIPELINE: dict[TicketState, TicketState] = {
    TicketState.RECEIVED: TicketState.FACTS_READY,
    TicketState.FACTS_READY: TicketState.PROPOSED,
    TicketState.PROPOSED: TicketState.GATED,
}
TICKET_TERMINAL = frozenset({TicketState.BLOCKED, TicketState.ESCALATED, TicketState.CLOSED})


def aggregate_ticket_state(
    *, security_blocked: bool, current_item_states: Iterable[ItemState | str]
) -> TicketState:
    """SPEC §6.1: derive the ticket state from its CURRENT items (latest version each).

    A STALE current item is waiting for its re-gate, so the ticket is still in progress.
    """
    if security_blocked:
        return TicketState.BLOCKED
    states = {ItemState(s) for s in current_item_states}
    if S.AWAITING_APPROVAL in states:
        return TicketState.AWAITING_APPROVAL
    if states & {S.PROPOSED, S.AUTO_APPROVED, S.APPROVED, S.EXECUTED, S.STALE}:
        return TicketState.IN_PROGRESS
    return TicketState.CLOSED
