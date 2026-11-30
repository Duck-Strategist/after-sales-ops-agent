"""Outbox dispatcher (SPEC §7.4). Recovery only ever re-runs side effects, never money.

Each outbox row is handled in its own BEGIN IMMEDIATE transaction:
- NOTIFY_CUSTOMER: render from the payload, INSERT notifications(outbox_id UNIQUE).
- FINALIZE_TICKET: waits until the item's NOTIFY row is SENT, then EXECUTED -> DONE.
Failures roll back the side effect and record attempts + exponential backoff; after
MAX_ATTEMPTS the row is DEAD and the item stays EXECUTED (visible as an alert).
"""

import contextlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta

from aftersales.domain.clock import Clock, to_iso
from aftersales.execution.faults import NO_FAULTS, FaultInjector, FaultPoint
from aftersales.state import notify
from aftersales.state.machine import ItemEvent
from aftersales.state.repo import transition_item

MAX_ATTEMPTS = 5
MAX_BACKOFF = timedelta(seconds=60)


@dataclass
class DispatchReport:
    sent: list[int] = field(default_factory=list)
    deferred: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    dead: list[int] = field(default_factory=list)


class _DeferredError(Exception):
    pass


class OutboxDispatcher:
    def __init__(
        self, conn: sqlite3.Connection, clock: Clock, faults: FaultInjector = NO_FAULTS
    ) -> None:
        self._conn = conn
        self._clock = clock
        self._faults = faults

    def dispatch_due(self, action_item_id: str | None = None) -> DispatchReport:
        now = to_iso(self._clock.now())
        sql = "SELECT id FROM outbox WHERE status = 'PENDING' AND next_attempt_at <= ?"
        args: tuple[str, ...] = (now,)
        if action_item_id is not None:
            sql += " AND action_item_id = ?"
            args = (now, action_item_id)
        # NOTIFY before FINALIZE for the same item (lower id first).
        ids = [r[0] for r in self._conn.execute(sql + " ORDER BY id", args).fetchall()]
        report = DispatchReport()
        for oid in ids:
            self._dispatch_one(oid, report)
        return report

    def _dispatch_one(self, outbox_id: int, report: DispatchReport) -> None:
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM outbox WHERE id = ? AND status = 'PENDING'", (outbox_id,)
            ).fetchone()
            if row is None:  # pragma: no cover - dispatched by a concurrent worker
                conn.execute("COMMIT")
                return
            if row["kind"] == "NOTIFY_CUSTOMER":
                self._notify(row)
            else:
                self._finalize(row)
            conn.execute(
                "UPDATE outbox SET status = 'SENT', attempts = attempts + 1, last_error = NULL"
                " WHERE id = ?",
                (outbox_id,),
            )
            conn.execute("COMMIT")
            report.sent.append(outbox_id)
        except _DeferredError:
            conn.execute("ROLLBACK")
            report.deferred.append(outbox_id)
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            self._record_failure(outbox_id, exc, report)

    def _notify(self, row: sqlite3.Row) -> None:
        self._faults.hit(FaultPoint.NOTIFY_RAISE)
        payload = json.loads(row["payload_json"])
        item = self._conn.execute(
            "SELECT t.id AS ticket_id, t.channel FROM action_items a"
            " JOIN tickets t ON t.id = a.ticket_id WHERE a.id = ?",
            (row["action_item_id"],),
        ).fetchone()
        # Already delivered -> idempotent no-op (UNIQUE outbox_id).
        with contextlib.suppress(sqlite3.IntegrityError):
            self._conn.execute(
                "INSERT INTO notifications (outbox_id, ticket_id, channel, rendered_text,"
                " created_at) VALUES (?,?,?,?,?)",
                (
                    row["id"],
                    item["ticket_id"],
                    item["channel"],
                    notify.render(payload),
                    to_iso(self._clock.now()),
                ),
            )

    def _finalize(self, row: sqlite3.Row) -> None:
        notify_status = self._conn.execute(
            "SELECT status FROM outbox WHERE action_item_id = ? AND kind = 'NOTIFY_CUSTOMER'",
            (row["action_item_id"],),
        ).fetchone()
        if notify_status is not None and notify_status[0] != "SENT":
            raise _DeferredError
        self._faults.hit(FaultPoint.FINALIZE_RAISE)
        item = self._conn.execute(
            "SELECT * FROM action_items WHERE id = ?", (row["action_item_id"],)
        ).fetchone()
        if item["state"] == "EXECUTED":
            transition_item(
                self._conn,
                item,
                ItemEvent.SIDE_EFFECTS_DONE,
                actor="outbox",
                now=self._clock.now(),
            )

    def _record_failure(self, outbox_id: int, exc: Exception, report: DispatchReport) -> None:
        conn = self._conn
        now = self._clock.now()
        conn.execute("BEGIN IMMEDIATE")
        attempts = (
            int(
                conn.execute("SELECT attempts FROM outbox WHERE id = ?", (outbox_id,)).fetchone()[0]
            )
            + 1
        )
        backoff = min(timedelta(seconds=2**attempts), MAX_BACKOFF)
        status = "DEAD" if attempts >= MAX_ATTEMPTS else "PENDING"
        conn.execute(
            "UPDATE outbox SET attempts = ?, status = ?, next_attempt_at = ?, last_error = ?"
            " WHERE id = ?",
            (
                attempts,
                status,
                to_iso(now + backoff),
                f"{type(exc).__name__}: {exc}"[:500],
                outbox_id,
            ),
        )
        conn.execute("COMMIT")
        (report.dead if status == "DEAD" else report.failed).append(outbox_id)
