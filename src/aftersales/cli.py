"""Operator CLI over a SQLite file (also drives the kill -9 recovery tests).

  python -m aftersales.cli run      --db X --labels L --ticket S06 [--hold]
  python -m aftersales.cli approve  --db X --labels L --ticket S06 [--fault-exit]
  python -m aftersales.cli sweep    --db X --labels L
  python -m aftersales.cli init-db  --golden data/golden.db --db var/aftersales.db

Every command starts with a startup sweep (SPEC §6.5), like the API process does.
Uses the M4 label stub proposer (no LLM). Prints one JSON line per result.
"""

import argparse
import json
import sys
import time
from pathlib import Path

from aftersales.config import load_sop
from aftersales.db.connection import clone_database, connect
from aftersales.domain.clock import ANCHOR_NOW, FixedClock, parse_iso
from aftersales.eval.labels import LabeledTicket
from aftersales.execution.faults import FaultInjector, FaultPoint
from aftersales.state.pipeline import TicketService
from aftersales.state.proposer import LabelStubProposer
from aftersales.state.sweeper import Sweeper
from aftersales.synth.generate import load_jsonl


def _service(
    args: argparse.Namespace, faults: FaultInjector
) -> tuple[TicketService, dict[str, LabeledTicket]]:
    labels = {t.ticket.ticket_id: t for path in args.labels for t in load_jsonl(Path(path))}
    clock = FixedClock(parse_iso(args.now) if args.now else ANCHOR_NOW)
    proposer = LabelStubProposer(labels.values())
    return TicketService(connect(args.db), clock, load_sop(), proposer, faults), labels


def _init_db(golden: Path, db: Path) -> int:
    """Idempotent: an existing runtime DB (with its pending approvals) is never replaced."""
    if db.exists():
        print(json.dumps({"init_db": "exists", "db": str(db)}), flush=True)
        return 0
    if not golden.is_file():
        print(json.dumps({"init_db": "error", "error": f"golden not found: {golden}"}))
        return 2
    clone_database(golden, db, with_guards=True)
    print(json.dumps({"init_db": "created", "db": str(db)}), flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="aftersales")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("run", "approve", "sweep"):
        sp = sub.add_parser(name)
        sp.add_argument("--db", required=True)
        sp.add_argument("--labels", action="append", required=True)
        sp.add_argument("--now", default=None)
        if name != "sweep":
            sp.add_argument("--ticket", required=True)
        if name == "run":
            sp.add_argument("--hold", action="store_true", help="print READY then block")
        if name == "approve":
            sp.add_argument("--reviewer", default="cli")
            sp.add_argument("--role", default="reviewer")
            sp.add_argument(
                "--fault-exit",
                action="store_true",
                help="os._exit(137) right after the ledger commit (APP_ENV=test)",
            )
    init = sub.add_parser("init-db", help="create the runtime DB from golden.db if missing")
    init.add_argument("--golden", required=True)
    init.add_argument("--db", required=True)
    args = p.parse_args(argv)
    if args.cmd == "init-db":
        return _init_db(Path(args.golden), Path(args.db))

    faults = FaultInjector()
    if getattr(args, "fault_exit", False):
        faults.arm(FaultPoint.AFTER_LEDGER_COMMIT, mode="exit")
    svc, labels = _service(args, faults)
    sweep = Sweeper(svc).run_once(startup=True)
    out: dict[str, object] = {"sweep_errors": sweep.errors, "outbox_sent": sweep.outbox_sent}

    if args.cmd == "run":
        svc.create_ticket(labels[args.ticket].ticket)
        out["state"] = svc.process(args.ticket)
    elif args.cmd == "approve":
        item = svc.conn.execute(
            "SELECT id, version FROM action_items WHERE ticket_id = ?"
            " AND state = 'AWAITING_APPROVAL'",
            (args.ticket,),
        ).fetchone()
        if item is None:
            out["error"] = "NO_ITEM_AWAITING_APPROVAL"
            print(json.dumps(out, ensure_ascii=False), flush=True)
            svc.conn.close()
            return 2
        res = svc.decide(
            item["id"],
            decision="APPROVE",
            reviewer_id=args.reviewer,
            reviewer_role=args.role,
            expected_version=item["version"],
        )
        out["state"] = res.state
    out["ticket_state"] = (
        svc.conn.execute("SELECT state FROM tickets WHERE id = ?", (args.ticket,)).fetchone()[0]
        if args.cmd != "sweep"
        else None
    )
    print(json.dumps(out, ensure_ascii=False), flush=True)
    if getattr(args, "hold", False):
        print("READY", flush=True)
        while True:  # pragma: no cover - killed by the test
            time.sleep(1)
    svc.conn.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
