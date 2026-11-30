"""Persistence helpers for state changes. Every helper runs inside the caller's transaction.

`transition_item` is the only way an action item changes state: it validates the move
against the state-machine table, CASes on (state, version), writes the audit event and
re-derives the ticket's aggregate state, all in the caller's transaction.
"""

import json
import sqlite3
from collections import Counter
from datetime import datetime

from aftersales.domain.clock import to_iso
from aftersales.state.machine import (
    ItemEvent,
    TicketState,
    aggregate_ticket_state,
    next_item_state,
)

POST_GATE_TICKET_STATES = (
    TicketState.GATED,
    TicketState.IN_PROGRESS,
    TicketState.AWAITING_APPROVAL,
    TicketState.CLOSED,
)


class ConcurrentModificationError(Exception):
    """CAS lost: someone changed the row since it was read."""


def _require_tx(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("state changes must run inside the caller's transaction")


def insert_event(
    conn: sqlite3.Connection,
    *,
    ticket_id: str,
    event: str,
    actor: str,
    now: datetime,
    action_item_id: str | None = None,
    from_state: str | None = None,
    to_state: str | None = None,
    payload: dict[str, object] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO ticket_events (ticket_id, action_item_id, from_state, to_state, event,"
        " actor, payload_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (
            ticket_id,
            action_item_id,
            from_state,
            to_state,
            event,
            actor,
            json.dumps(payload or {}, sort_keys=True, ensure_ascii=False),
            to_iso(now),
        ),
    )


def transition_item(
    conn: sqlite3.Connection,
    item: sqlite3.Row,
    event: ItemEvent,
    *,
    actor: str,
    now: datetime,
    payload: dict[str, object] | None = None,
    extra_sql: str = "",
    extra_args: tuple[object, ...] = (),
) -> str:
    _require_tx(conn)
    to_state = next_item_state(item["state"], event)
    cur = conn.execute(
        f"UPDATE action_items SET state = ?, version = version + 1, updated_at = ?{extra_sql}"  # noqa: S608
        " WHERE id = ? AND state = ? AND version = ?",
        (to_state.value, to_iso(now), *extra_args, item["id"], item["state"], item["version"]),
    )
    if cur.rowcount != 1:
        raise ConcurrentModificationError(f"action item {item['id']} changed concurrently")
    insert_event(
        conn,
        ticket_id=item["ticket_id"],
        action_item_id=item["id"],
        from_state=item["state"],
        to_state=to_state.value,
        event=event.value,
        actor=actor,
        now=now,
        payload=payload,
    )
    recompute_ticket(conn, item["ticket_id"], now)
    return to_state.value


def current_items(conn: sqlite3.Connection, ticket_id: str) -> list[sqlite3.Row]:
    """Latest item_version per (line, action) — earlier versions are superseded."""
    return list(
        conn.execute(
            "SELECT a.* FROM action_items a WHERE a.ticket_id = ? AND a.item_version = ("
            "  SELECT MAX(b.item_version) FROM action_items b WHERE b.ticket_id = a.ticket_id"
            "  AND COALESCE(b.order_line_id, '') = COALESCE(a.order_line_id, '')"
            "  AND b.action = a.action)"
            " ORDER BY a.created_at, a.id",
            (ticket_id,),
        ).fetchall()
    )


def set_ticket_state(
    conn: sqlite3.Connection,
    ticket: sqlite3.Row,
    to_state: TicketState,
    *,
    actor: str,
    now: datetime,
    payload: dict[str, object] | None = None,
    extra_sql: str = "",
    extra_args: tuple[object, ...] = (),
) -> None:
    _require_tx(conn)
    cur = conn.execute(
        f"UPDATE tickets SET state = ?, version = version + 1, updated_at = ?{extra_sql}"  # noqa: S608
        " WHERE id = ? AND version = ?",
        (to_state.value, to_iso(now), *extra_args, ticket["id"], ticket["version"]),
    )
    if cur.rowcount != 1:
        raise ConcurrentModificationError(f"ticket {ticket['id']} changed concurrently")
    insert_event(
        conn,
        ticket_id=ticket["id"],
        from_state=ticket["state"],
        to_state=to_state.value,
        event=f"TICKET_{to_state.value}",
        actor=actor,
        now=now,
        payload=payload,
    )
    if to_state in (TicketState.CLOSED, TicketState.BLOCKED, TicketState.ESCALATED):
        conn.execute("UPDATE ticket_lines SET is_open = 0 WHERE ticket_id = ?", (ticket["id"],))


def recompute_ticket(conn: sqlite3.Connection, ticket_id: str, now: datetime) -> None:
    """Re-derive the aggregate state of a gated ticket (SPEC §6.1)."""
    ticket = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if ticket is None or TicketState(ticket["state"]) not in POST_GATE_TICKET_STATES:
        return
    items = current_items(conn, ticket_id)
    target = aggregate_ticket_state(
        security_blocked=bool(ticket["security_blocked"]),
        current_item_states=[i["state"] for i in items],
    )
    if target.value == ticket["state"]:
        return
    resolution = None
    if target is TicketState.CLOSED:
        resolution = json.dumps(
            dict(sorted(Counter(i["state"] for i in items).items())), sort_keys=True
        )
    set_ticket_state(
        conn,
        ticket,
        target,
        actor="system",
        now=now,
        extra_sql=", resolution = COALESCE(?, resolution)",
        extra_args=(resolution,),
    )
