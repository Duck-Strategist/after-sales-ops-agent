"""Sweeper (SPEC §6.5): run once at startup, then periodically.

1. AWAITING_APPROVAL past expires_at -> EXPIRED (and its unused grants revoked)
2. workflow_v2 tickets stuck in RECEIVED / FACTS_READY / PROPOSED -> resume `process`
   (baseline_v1 tickets have no state machine and are never resumed, SPEC §9.3)
3. current items AUTO_APPROVED / APPROVED -> execute their live grant (expired grants are
   recycled: STALE + re-gate), STALE items -> re-gate
4. due outbox rows -> dispatch (side effects only; money is never re-run)

Per-ticket failures are recorded and never stop the sweep.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial

from aftersales.domain.clock import to_iso
from aftersales.state.machine import ItemEvent, ItemState, TicketState
from aftersales.state.pipeline import TicketService
from aftersales.state.repo import transition_item

STUCK_AFTER = timedelta(minutes=5)


@dataclass
class SweepReport:
    expired: list[str] = field(default_factory=list)
    resumed: list[str] = field(default_factory=list)
    advanced: list[str] = field(default_factory=list)
    outbox_sent: int = 0
    errors: list[str] = field(default_factory=list)


class Sweeper:
    def __init__(self, service: TicketService) -> None:
        self._svc = service

    def run_once(self, *, startup: bool = False) -> SweepReport:
        """`startup=True` resumes every unfinished ticket (nothing else is running yet)."""
        svc = self._svc
        conn = svc.conn
        now = svc.clock.now()
        report = SweepReport()

        for row in conn.execute(
            "SELECT id FROM action_items WHERE state = ? AND expires_at <= ? ORDER BY id",
            (ItemState.AWAITING_APPROVAL.value, to_iso(now)),
        ).fetchall():
            self._expire(row["id"], report)

        cutoff = to_iso(now if startup else now - STUCK_AFTER)
        stages = (TicketState.RECEIVED, TicketState.FACTS_READY, TicketState.PROPOSED)
        stuck = conn.execute(
            f"SELECT id FROM tickets WHERE state IN ({','.join('?' * len(stages))})"  # noqa: S608
            " AND mode = 'workflow_v2' AND updated_at <= ? ORDER BY created_at, id",
            (*[s.value for s in stages], cutoff),
        ).fetchall()
        for row in stuck:
            self._guard(report, row["id"], partial(svc.process, row["id"]))
            report.resumed.append(row["id"])

        active = conn.execute(
            "SELECT DISTINCT ticket_id FROM action_items WHERE state IN (?,?,?) ORDER BY 1",
            (ItemState.AUTO_APPROVED.value, ItemState.APPROVED.value, ItemState.STALE.value),
        ).fetchall()
        for row in active:
            self._guard(report, row[0], partial(svc.advance, row[0]))
            report.advanced.append(row[0])

        report.outbox_sent = len(svc.dispatch().sent)
        return report

    def _expire(self, item_id: str, report: SweepReport) -> None:
        svc = self._svc
        conn = svc.conn
        now = svc.clock.now()
        conn.execute("BEGIN IMMEDIATE")
        try:
            item = conn.execute("SELECT * FROM action_items WHERE id = ?", (item_id,)).fetchone()
            if item["state"] == ItemState.AWAITING_APPROVAL.value:
                transition_item(conn, item, ItemEvent.EXPIRE, actor="sweeper", now=now)
                report.expired.append(item_id)
            conn.execute("COMMIT")
        except Exception as exc:  # pragma: no cover - defensive, keeps the sweep going
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            report.errors.append(f"{item_id}: {type(exc).__name__}: {exc}")

    @staticmethod
    def _guard(report: SweepReport, ticket_id: str, fn: Callable[[], object]) -> None:
        try:
            fn()
        except Exception as exc:
            report.errors.append(f"{ticket_id}: {type(exc).__name__}: {exc}")


__all__ = ["SweepReport", "Sweeper"]
