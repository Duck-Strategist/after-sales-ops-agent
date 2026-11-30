"""Idempotent money ledger (SPEC §7.2).

Keys are derived deterministically from the action item, never from the caller, so every
replay of the same item maps to the same key and at most one row is ever booked.
"""

import hashlib
import sqlite3
from dataclasses import dataclass

from aftersales.domain.enums import Action, EntryType
from aftersales.execution.errors import (
    IdempotencyConflictError,
    LedgerConflictError,
    LedgerGuardViolationError,
)

_GUARD_MESSAGES = ("OVER_REFUND", "REFUND_RESHIP_EXCLUSIVE", "DUPLICATE_RESHIP")


def idempotency_key(ticket_id: str, action_item_id: str, action: Action, item_version: int) -> str:
    raw = f"{ticket_id}|{action_item_id}|{action.value}|{item_version}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def request_fingerprint(order_line_id: str | None, action: Action, amount: int | None) -> str:
    raw = f"{order_line_id or ''}|{action.value}|{amount if amount is not None else ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def txn_no_for(key: str) -> str:
    return "TXN-" + key[:16].upper()


@dataclass(frozen=True)
class LedgerEntry:
    idempotency_key: str
    request_fingerprint: str
    ticket_id: str
    action_item_id: str
    grant_id: str
    order_id: str
    customer_id: str
    order_line_id: str | None
    entry_type: EntryType
    amount_cny_cents: int
    issuer: str
    created_at: str


@dataclass(frozen=True)
class BookingResult:
    txn_no: str
    replayed: bool


def find_by_key(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM ledger WHERE idempotency_key = ?", (key,)
    ).fetchone()
    return row


def check_replay(row: sqlite3.Row, fingerprint: str) -> BookingResult:
    if row["request_fingerprint"] != fingerprint:
        raise IdempotencyConflictError(
            f"idempotency key {row['idempotency_key'][:12]}… reused with a different request"
        )
    return BookingResult(txn_no=row["txn_no"], replayed=True)


def book(conn: sqlite3.Connection, entry: LedgerEntry) -> BookingResult:
    """Insert one ledger row inside the caller's transaction.

    UNIQUE(idempotency_key) collision -> return the original txn_no (fingerprint must match).
    Guard-trigger abort -> LedgerGuardViolationError.
    """
    if not conn.in_transaction:
        raise RuntimeError("ledger.book must run inside the caller's transaction")
    txn_no = txn_no_for(entry.idempotency_key)
    try:
        conn.execute(
            "INSERT INTO ledger (txn_no, idempotency_key, request_fingerprint, ticket_id,"
            " action_item_id, grant_id, order_id, customer_id, order_line_id, entry_type,"
            " amount_cny_cents, issuer, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                txn_no,
                entry.idempotency_key,
                entry.request_fingerprint,
                entry.ticket_id,
                entry.action_item_id,
                entry.grant_id,
                entry.order_id,
                entry.customer_id,
                entry.order_line_id,
                entry.entry_type.value,
                entry.amount_cny_cents,
                entry.issuer,
                entry.created_at,
            ),
        )
    except sqlite3.IntegrityError as exc:
        msg = str(exc)
        if any(m in msg for m in _GUARD_MESSAGES):
            raise LedgerGuardViolationError(msg) from exc
        existing = find_by_key(conn, entry.idempotency_key)
        if existing is None:  # e.g. txn_no prefix collision with a different key
            raise LedgerConflictError(msg) from exc
        return check_replay(existing, entry.request_fingerprint)
    return BookingResult(txn_no=txn_no, replayed=False)
