"""Execution grants (SPEC §7.1).

Only two issuers exist: the policy gate (L0) and a human approval. Grants are read from the
action item row, never from caller-supplied action/line/amount (except a human-approved
amount, which the approval layer validates first). grant_id is 128-bit random and never
enters the LLM context or API responses.
"""

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from aftersales.domain.clock import to_iso
from aftersales.domain.enums import Action
from aftersales.execution.errors import GrantIssueError

L0_GRANT_TTL = timedelta(hours=1)
HUMAN_GRANT_TTL = timedelta(hours=24)
L0_ISSUER = "policy:L0"


@dataclass(frozen=True)
class Grant:
    id: str
    action_item_id: str
    ticket_id: str
    order_line_id: str | None
    action: Action
    amount_cny_cents: int | None
    facts_hash: str
    issuer: str
    issued_at: str
    expires_at: str
    consumed_at: str | None
    revoked_at: str | None

    @property
    def is_l0(self) -> bool:
        return self.issuer == L0_ISSUER

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Grant":
        return cls(
            id=row["id"],
            action_item_id=row["action_item_id"],
            ticket_id=row["ticket_id"],
            order_line_id=row["order_line_id"],
            action=Action(row["action"]),
            amount_cny_cents=row["amount_cny_cents"],
            facts_hash=row["facts_hash"],
            issuer=row["issuer"],
            issued_at=row["issued_at"],
            expires_at=row["expires_at"],
            consumed_at=row["consumed_at"],
            revoked_at=row["revoked_at"],
        )


def _require_tx(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("grant operations must run inside the caller's transaction")


def _item(conn: sqlite3.Connection, action_item_id: str) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM action_items WHERE id = ?", (action_item_id,)
    ).fetchone()
    if row is None:
        raise GrantIssueError(f"unknown action item {action_item_id}")
    return row


def _insert(
    conn: sqlite3.Connection,
    item: sqlite3.Row,
    *,
    amount: int | None,
    issuer: str,
    now: datetime,
    ttl: timedelta,
) -> str:
    grant_id = secrets.token_hex(16)
    try:
        conn.execute(
            "INSERT INTO execution_grants (id, action_item_id, ticket_id, order_line_id, action,"
            " amount_cny_cents, facts_hash, issuer, issued_at, expires_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                grant_id,
                item["id"],
                item["ticket_id"],
                item["order_line_id"],
                item["action"],
                amount,
                item["facts_hash"],
                issuer,
                to_iso(now),
                to_iso(now + ttl),
            ),
        )
    except sqlite3.IntegrityError as exc:
        if "ux_live_grant_per_item" in str(exc) or "UNIQUE" in str(exc):
            raise GrantIssueError(f"item {item['id']} already has a live grant") from exc
        raise  # pragma: no cover
    return grant_id


def issue_l0_grant(conn: sqlite3.Connection, *, action_item_id: str, now: datetime) -> str:
    """Policy-gate grant for an AUTO_APPROVED L0 item; amount comes from the item row."""
    _require_tx(conn)
    item = _item(conn, action_item_id)
    if item["state"] != "AUTO_APPROVED" or item["gate_level"] != "L0":
        raise GrantIssueError(f"item {action_item_id} is not an AUTO_APPROVED L0 item")
    return _insert(
        conn, item, amount=item["amount_cny_cents"], issuer=L0_ISSUER, now=now, ttl=L0_GRANT_TTL
    )


def issue_human_grant(
    conn: sqlite3.Connection,
    *,
    action_item_id: str,
    reviewer_id: str,
    approved_amount_cny_cents: int | None,
    now: datetime,
) -> str:
    """Human-approval grant for an APPROVED item. The approval layer (M4) has already
    re-validated the amount against L2 and the reviewer limit (SPEC §5.6)."""
    _require_tx(conn)
    if not reviewer_id or ":" in reviewer_id:
        raise GrantIssueError("invalid reviewer id")
    item = _item(conn, action_item_id)
    if item["state"] != "APPROVED":
        raise GrantIssueError(f"item {action_item_id} is not APPROVED")
    if Action(item["action"]) is Action.REPLY:
        approved_amount_cny_cents = None
    elif Action(item["action"]) is Action.RESHIP:
        approved_amount_cny_cents = item["amount_cny_cents"]  # goods value is not editable
    elif approved_amount_cny_cents is None or approved_amount_cny_cents <= 0:
        raise GrantIssueError("money action needs a positive approved amount")
    return _insert(
        conn,
        item,
        amount=approved_amount_cny_cents,
        issuer=f"human:{reviewer_id}",
        now=now,
        ttl=HUMAN_GRANT_TTL,
    )


def load_grant(conn: sqlite3.Connection, grant_id: str) -> Grant | None:
    row = conn.execute("SELECT * FROM execution_grants WHERE id = ?", (grant_id,)).fetchone()
    return None if row is None else Grant.from_row(row)


def consume(conn: sqlite3.Connection, grant_id: str, now: datetime) -> bool:
    """CAS: mark consumed iff still live. Returns False if someone else consumed/revoked it."""
    _require_tx(conn)
    cur = conn.execute(
        "UPDATE execution_grants SET consumed_at = ?"
        " WHERE id = ? AND consumed_at IS NULL AND revoked_at IS NULL",
        (to_iso(now), grant_id),
    )
    return cur.rowcount == 1


def revoke(conn: sqlite3.Connection, grant_id: str, now: datetime) -> bool:
    _require_tx(conn)
    cur = conn.execute(
        "UPDATE execution_grants SET revoked_at = ?"
        " WHERE id = ? AND consumed_at IS NULL AND revoked_at IS NULL",
        (to_iso(now), grant_id),
    )
    return cur.rowcount == 1
