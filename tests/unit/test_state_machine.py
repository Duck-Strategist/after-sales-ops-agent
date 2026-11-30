"""SPEC §6.3: every (state, event) pair is either in the table or illegal."""

import itertools

import pytest

from aftersales.state.machine import (
    ITEM_TRANSITIONS,
    TERMINAL_ITEM_STATES,
    IllegalTransitionError,
    ItemEvent,
    ItemState,
    TicketState,
    aggregate_ticket_state,
    next_item_state,
)

S, E = ItemState, ItemEvent

EXPECTED = {
    (S.PROPOSED, E.GATE_L0): S.AUTO_APPROVED,
    (S.PROPOSED, E.GATE_L1): S.AWAITING_APPROVAL,
    (S.PROPOSED, E.GATE_L2): S.BLOCKED,
    (S.AWAITING_APPROVAL, E.APPROVE): S.APPROVED,
    (S.AWAITING_APPROVAL, E.APPROVE_MODIFIED): S.APPROVED,
    (S.AWAITING_APPROVAL, E.REJECT): S.REJECTED,
    (S.AWAITING_APPROVAL, E.EXPIRE): S.EXPIRED,
    (S.AWAITING_APPROVAL, E.FACTS_CHANGED): S.STALE,
    (S.AUTO_APPROVED, E.EXECUTE_OK): S.EXECUTED,
    (S.APPROVED, E.EXECUTE_OK): S.EXECUTED,
    (S.AUTO_APPROVED, E.FACTS_CHANGED): S.STALE,
    (S.APPROVED, E.FACTS_CHANGED): S.STALE,
    (S.AUTO_APPROVED, E.L2_RECHECK_FAILED): S.STALE,
    (S.APPROVED, E.L2_RECHECK_FAILED): S.STALE,
    (S.AUTO_APPROVED, E.GRANT_EXPIRED): S.STALE,
    (S.APPROVED, E.GRANT_EXPIRED): S.STALE,
    (S.AUTO_APPROVED, E.CAP_EXCEEDED): S.AWAITING_APPROVAL,
    (S.EXECUTED, E.SIDE_EFFECTS_DONE): S.DONE,
}

ALL_PAIRS = list(itertools.product(ItemState, ItemEvent))


def test_table_is_exactly_the_spec() -> None:
    assert ITEM_TRANSITIONS == EXPECTED


@pytest.mark.parametrize(("state", "event"), ALL_PAIRS, ids=lambda x: str(x))
def test_every_pair_is_legal_or_raises(state: ItemState, event: ItemEvent) -> None:
    if (state, event) in EXPECTED:
        assert next_item_state(state, event) is EXPECTED[(state, event)]
        assert next_item_state(state.value, event.value) is EXPECTED[(state, event)]
    else:
        with pytest.raises(IllegalTransitionError):
            next_item_state(state, event)


def test_illegal_count_and_terminal_states_have_no_exits() -> None:
    assert len(ALL_PAIRS) - len(EXPECTED) == len(ALL_PAIRS) - 18
    for state in TERMINAL_ITEM_STATES:
        assert not [e for e in ItemEvent if (state, e) in ITEM_TRANSITIONS]
    with pytest.raises(ValueError):
        next_item_state("NOPE", "GATE_L0")


@pytest.mark.parametrize(
    ("blocked", "states", "expected"),
    [
        (True, ["DONE"], TicketState.BLOCKED),
        (False, ["DONE", "AWAITING_APPROVAL"], TicketState.AWAITING_APPROVAL),
        (False, ["DONE", "EXECUTED"], TicketState.IN_PROGRESS),
        (False, ["STALE"], TicketState.IN_PROGRESS),
        (False, ["AUTO_APPROVED"], TicketState.IN_PROGRESS),
        (False, ["DONE", "BLOCKED", "REJECTED", "EXPIRED"], TicketState.CLOSED),
        (False, [], TicketState.CLOSED),
    ],
)
def test_ticket_aggregate(blocked: bool, states: list[str], expected: TicketState) -> None:
    assert aggregate_ticket_state(security_blocked=blocked, current_item_states=states) is expected
