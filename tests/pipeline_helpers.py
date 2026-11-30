"""Fixtures for M4 pipeline tests."""

import sqlite3
from pathlib import Path

from aftersales.config import SopConfig
from aftersales.db.connection import connect
from aftersales.domain.clock import ANCHOR_NOW, FixedClock
from aftersales.execution.faults import FaultInjector
from aftersales.state.pipeline import TicketService
from aftersales.state.proposer import LabelStubProposer, Proposer
from aftersales.synth.generate import GenerationResult
from tests.exec_helpers import SOP


class Env:
    """One 'process': connection + clock + faults + service over a v2 DB file."""

    def __init__(
        self,
        db: Path,
        generated: GenerationResult,
        *,
        clock: FixedClock | None = None,
        faults: FaultInjector | None = None,
        proposer: Proposer | None = None,
        sop: SopConfig = SOP,
    ) -> None:
        self.db = db
        self.conn = connect(db)
        self.clock = clock or FixedClock(ANCHOR_NOW)
        self.faults = faults or FaultInjector(app_env="test")
        self.labels = {t.ticket.ticket_id: t for t in generated.seeds + generated.extras}
        self.svc = TicketService(
            self.conn,
            self.clock,
            sop,
            proposer or LabelStubProposer(self.labels.values()),
            self.faults,
        )

    def close(self) -> None:
        self.conn.close()

    def run(self, tid: str) -> str:
        self.svc.create_ticket(self.labels[tid].ticket)
        return self.svc.process(tid)

    def ticket(self, tid: str) -> sqlite3.Row:
        row: sqlite3.Row = self.conn.execute(
            "SELECT * FROM tickets WHERE id = ?", (tid,)
        ).fetchone()
        return row

    def items(self, tid: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM action_items WHERE ticket_id = ? ORDER BY id", (tid,)
            ).fetchall()
        )

    def item(self, iid: str) -> sqlite3.Row:
        row: sqlite3.Row = self.conn.execute(
            "SELECT * FROM action_items WHERE id = ?", (iid,)
        ).fetchone()
        return row

    def awaiting(self, tid: str) -> sqlite3.Row:
        (row,) = [i for i in self.items(tid) if i["state"] == "AWAITING_APPROVAL"]
        return row

    def n(self, sql: str, *args: object) -> int:
        return int(self.conn.execute(sql, args).fetchone()[0])

    def ledger(self, tid: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute("SELECT * FROM ledger WHERE ticket_id = ?", (tid,)).fetchall()
        )

    def notifications(self, tid: str) -> int:
        return self.n("SELECT COUNT(*) FROM notifications WHERE ticket_id = ?", tid)
