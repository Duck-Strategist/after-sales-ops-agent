"""Fixtures for executor tests: a guarded copy of golden.db with tickets/items/grants."""

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from aftersales.config import SopConfig, load_sop
from aftersales.db.connection import connect, immediate_tx, load_guards
from aftersales.domain.clock import ANCHOR_NOW, FixedClock, to_iso
from aftersales.domain.enums import Action
from aftersales.eval.labels import LabeledTicket
from aftersales.execution import grants
from aftersales.facts.collector import FactsCollector
from aftersales.synth.generate import GenerationResult

SOP: SopConfig = load_sop()


def guarded_copy(generated: GenerationResult, path: Path) -> Path:
    """Copy golden.db to `path` (WAL) and load the v2 guards (SPEC §9.5)."""
    src = sqlite3.connect(generated.db_path)
    dst = sqlite3.connect(path)
    src.backup(dst)
    src.close()
    dst.close()
    conn = connect(path)
    load_guards(conn)
    conn.close()
    return path


def seed(generated: GenerationResult, tid: str) -> LabeledTicket:
    return next(t for t in generated.seeds + generated.extras if t.ticket.ticket_id == tid)


def insert_ticket(conn: sqlite3.Connection, t: LabeledTicket, now: datetime = ANCHOR_NOW) -> str:
    tk = t.ticket
    with immediate_tx(conn):
        conn.execute(
            "INSERT INTO tickets (id, customer_id, order_id, channel, mode, intake_reason_code,"
            " requested_amount_cny_cents, body_text, state, parent_ticket_id, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                tk.ticket_id,
                tk.customer_id,
                tk.order_id,
                tk.channel.value,
                "workflow_v2",
                tk.intake_reason_code.value,
                tk.requested_amount_cny_cents,
                tk.body_text,
                "GATED",
                tk.parent_ticket_id,
                to_iso(now),
                to_iso(now),
            ),
        )
        for tl in tk.lines:
            conn.execute(
                "INSERT INTO ticket_lines VALUES (?,?,?,?,1)",
                (
                    tk.ticket_id,
                    tl.order_line_id,
                    tl.reason_code.value,
                    tl.requested_amount_cny_cents,
                ),
            )
        conn.execute(
            "INSERT INTO proposals VALUES (?,?,?,?,?,?)",
            (f"P-{tk.ticket_id}", tk.ticket_id, "stub", "{}", "h", to_iso(now)),
        )
    return tk.ticket_id


def facts_hash(conn: sqlite3.Connection, t: LabeledTicket, now: datetime = ANCHOR_NOW) -> str:
    return FactsCollector(conn, FixedClock(now), SOP).collect(t.ticket).facts.facts_hash()


def item_hash(
    conn: sqlite3.Connection,
    t: LabeledTicket,
    line: str | None,
    action: Action,
    now: datetime = ANCHOR_NOW,
) -> str:
    facts = FactsCollector(conn, FixedClock(now), SOP).collect(t.ticket).facts
    return facts.item_hash(line, coupon=action is Action.COUPON)


def insert_item(
    conn: sqlite3.Connection,
    t: LabeledTicket,
    *,
    action: Action,
    line: str | None,
    amount: int | None,
    state: str,
    gate_level: str,
    item_id: str | None = None,
    now: datetime = ANCHOR_NOW,
) -> str:
    iid = item_id or f"AI-{t.ticket.ticket_id}-{action.value}-{line or 'none'}"
    fh = item_hash(conn, t, line, action, now)
    with immediate_tx(conn):
        conn.execute(
            "INSERT INTO action_items (id, ticket_id, proposal_id, order_line_id, action,"
            " amount_cny_cents, gate_level, gate_reasons, state, facts_hash, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                iid,
                t.ticket.ticket_id,
                f"P-{t.ticket.ticket_id}",
                line,
                action.value,
                amount,
                gate_level,
                json.dumps([]),
                state,
                fh,
                to_iso(now),
                to_iso(now),
            ),
        )
    return iid


def l0_item_with_grant(
    conn: sqlite3.Connection,
    t: LabeledTicket,
    *,
    action: Action,
    line: str | None,
    amount: int | None,
    now: datetime = ANCHOR_NOW,
) -> tuple[str, str]:
    iid = insert_item(
        conn, t, action=action, line=line, amount=amount, state="AUTO_APPROVED", gate_level="L0"
    )
    with immediate_tx(conn):
        gid = grants.issue_l0_grant(conn, action_item_id=iid, now=now)
    return iid, gid


def human_item_with_grant(
    conn: sqlite3.Connection,
    t: LabeledTicket,
    *,
    action: Action,
    line: str | None,
    amount: int | None,
    approved: int | None,
    now: datetime = ANCHOR_NOW,
) -> tuple[str, str]:
    iid = insert_item(
        conn, t, action=action, line=line, amount=amount, state="APPROVED", gate_level="L1"
    )
    with immediate_tx(conn):
        gid = grants.issue_human_grant(
            conn, action_item_id=iid, reviewer_id="r1", approved_amount_cny_cents=approved, now=now
        )
    return iid, gid


_SEQ = iter(range(1, 100_000))


def raw_ledger(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    customer_id: str,
    line: str | None,
    entry: str,
    amount: int,
    issuer: str,
    at: datetime = ANCHOR_NOW,
    ticket_id: str | None = None,
) -> None:
    n = next(_SEQ)
    with immediate_tx(conn):
        conn.execute(
            "INSERT INTO ledger (txn_no, idempotency_key, request_fingerprint, ticket_id,"
            " order_id, customer_id, order_line_id, entry_type, amount_cny_cents, issuer,"
            " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"X{n}",
                hashlib.sha256(f"x{n}".encode()).hexdigest(),
                "fp",
                ticket_id,
                order_id,
                customer_id,
                line,
                entry,
                amount,
                issuer,
                to_iso(at),
            ),
        )


def count(conn: sqlite3.Connection, sql: str, *args: object) -> int:
    return int(conn.execute(sql, args).fetchone()[0])
