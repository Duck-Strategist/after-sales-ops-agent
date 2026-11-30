"""HTTP API (SPEC §10.1). Sync handlers run in the threadpool; one SQLite connection
per request (never shared across threads). Grant ids never appear in any response.

Run:  uvicorn --factory aftersales.api.app:app_from_env
"""

import os
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from aftersales.config import SopConfig, load_sop
from aftersales.db.connection import connect
from aftersales.domain.clock import ANCHOR_NOW, Clock, FixedClock, SystemClock
from aftersales.domain.tickets import TicketIntake
from aftersales.execution.errors import ExecutionError
from aftersales.execution.faults import FaultInjector, FaultPoint, FaultsDisabledError
from aftersales.facts.collector import FactsError
from aftersales.state.errors import ModeNotSupportedError, NotFoundError, ServiceError
from aftersales.state.evidence import build_evidence
from aftersales.state.pipeline import TicketService
from aftersales.state.proposer import LabelStubProposer, Proposer
from aftersales.state.repo import current_items
from aftersales.state.sweeper import Sweeper
from aftersales.synth.generate import load_jsonl

Mode = Literal["workflow_v2", "baseline_v1"]


@dataclass
class Settings:
    db_path: Path
    clock: Clock
    sop: SopConfig
    proposer: Proposer
    faults: FaultInjector = field(default_factory=FaultInjector)
    run_startup_sweep: bool = True


# ------------------------------------------------------------------ request models
class CreateTicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: TicketIntake
    mode: Mode = "workflow_v2"


class ProcessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Mode = "workflow_v2"


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["APPROVE", "APPROVE_MODIFIED", "REJECT"]
    amount_cny_cents: int | None = None
    expected_version: int = Field(ge=0)
    comment: str | None = Field(default=None, max_length=500)


class FaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    point: FaultPoint
    times: int = Field(default=1, ge=1, le=100)


# ------------------------------------------------------------------ views (no grant ids)
_ITEM_FIELDS = (
    "id",
    "ticket_id",
    "item_version",
    "order_line_id",
    "action",
    "amount_cny_cents",
    "return_required",
    "gate_level",
    "gate_reasons",
    "state",
    "version",
    "awaiting_since",
    "expires_at",
    "created_at",
    "updated_at",
)
_LEDGER_FIELDS = (
    "txn_no",
    "ticket_id",
    "action_item_id",
    "order_id",
    "order_line_id",
    "entry_type",
    "amount_cny_cents",
    "issuer",
    "created_at",
)


def _view(row: sqlite3.Row, fields: tuple[str, ...]) -> dict[str, Any]:
    return {k: row[k] for k in fields}


def create_app(settings: Settings) -> FastAPI:
    def service(conn: sqlite3.Connection) -> TicketService:
        return TicketService(conn, settings.clock, settings.sop, settings.proposer, settings.faults)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.run_startup_sweep:
            conn = connect(settings.db_path)
            try:
                Sweeper(service(conn)).run_once(startup=True)
            finally:
                conn.close()
        yield

    app = FastAPI(title="After-Sales Ops Agent", version="0.4.0", lifespan=lifespan)

    def db() -> Iterator[sqlite3.Connection]:
        conn = connect(settings.db_path)
        try:
            yield conn
        finally:
            conn.close()

    Conn = Annotated[sqlite3.Connection, Depends(db)]  # noqa: N806 - type alias

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status, content={"code": exc.code, "message": str(exc)}
        )

    @app.exception_handler(FactsError)
    async def _facts_error(_: Request, exc: FactsError) -> JSONResponse:
        return JSONResponse(
            status_code=409, content={"code": "FACTS_UNAVAILABLE", "message": str(exc)}
        )

    @app.exception_handler(ExecutionError)
    async def _execution_error(_: Request, exc: ExecutionError) -> JSONResponse:
        code = type(exc).__name__.removesuffix("Error").upper()
        return JSONResponse(status_code=409, content={"code": code, "message": str(exc)})

    @app.get("/healthz")
    def healthz(conn: Conn) -> dict[str, str]:
        conn.execute("BEGIN IMMEDIATE")  # write probe: proves the DB is writable
        conn.execute("ROLLBACK")
        return {"status": "ok"}

    @app.post("/v1/tickets")
    def create_ticket(body: CreateTicketRequest, conn: Conn) -> JSONResponse:
        res = service(conn).create_ticket(body.ticket, body.mode)
        return JSONResponse(
            status_code=200 if res.deduplicated else 201,
            content={
                "ticket_id": res.ticket_id,
                "state": res.state,
                "deduplicated": res.deduplicated,
            },
        )

    @app.post("/v1/tickets/{ticket_id}/process")
    def process(ticket_id: str, body: ProcessRequest, conn: Conn) -> dict[str, Any]:
        svc = service(conn)
        if body.mode != "workflow_v2":
            raise ModeNotSupportedError(f"mode {body.mode} is implemented in M6")
        return {"ticket_id": ticket_id, "state": svc.process(ticket_id)}

    @app.get("/v1/tickets/{ticket_id}")
    def get_ticket(ticket_id: str, conn: Conn) -> dict[str, Any]:
        t = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if t is None:
            raise NotFoundError(f"ticket {ticket_id}")
        return {
            "ticket_id": t["id"],
            "state": t["state"],
            "mode": t["mode"],
            "security_blocked": bool(t["security_blocked"]),
            "resolution": t["resolution"],
            "parent_ticket_id": t["parent_ticket_id"],
            "items": [_view(i, _ITEM_FIELDS) for i in current_items(conn, ticket_id)],
        }

    @app.get("/v1/tickets/{ticket_id}/evidence")
    def evidence(ticket_id: str, conn: Conn) -> dict[str, Any]:
        return build_evidence(conn, settings.clock, settings.sop, ticket_id)

    @app.get("/v1/approvals")
    def approvals(conn: Conn, state: str = "AWAITING_APPROVAL") -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT a.* FROM action_items a WHERE a.state = ? ORDER BY a.awaiting_since, a.id",
            (state,),
        ).fetchall()
        return [_view(r, _ITEM_FIELDS) for r in rows]

    @app.post("/v1/action-items/{item_id}/decision")
    def decide(
        item_id: str,
        body: DecisionRequest,
        conn: Conn,
        x_reviewer_id: Annotated[str, Header()],
        x_reviewer_role: Annotated[str, Header()],
    ) -> dict[str, Any]:
        res = service(conn).decide(
            item_id,
            decision=body.decision,
            reviewer_id=x_reviewer_id,
            reviewer_role=x_reviewer_role,
            expected_version=body.expected_version,
            amount_cny_cents=body.amount_cny_cents,
            comment=body.comment,
        )
        ex = res.execution
        return {
            "action_item_id": res.action_item_id,
            "state": res.state,
            "execution": None
            if ex is None
            else {"outcome": ex.outcome.value, "txn_no": ex.txn_no, "reasons": list(ex.reasons)},
        }

    @app.get("/v1/ledger")
    def ledger(conn: Conn, ticket_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM ledger WHERE ticket_id = ? ORDER BY id", (ticket_id,)
        ).fetchall()
        return [_view(r, _LEDGER_FIELDS) for r in rows]

    @app.post("/v1/admin/sweep")
    def sweep(conn: Conn) -> dict[str, Any]:
        return asdict(Sweeper(service(conn)).run_once())

    @app.post("/v1/admin/outbox/dispatch")
    def dispatch(conn: Conn) -> dict[str, Any]:
        return asdict(service(conn).dispatch())

    @app.post("/v1/admin/faults")
    def faults(body: FaultRequest) -> JSONResponse:
        try:
            settings.faults.arm(body.point, body.times)
        except FaultsDisabledError:
            return JSONResponse(status_code=404, content={"code": "NOT_FOUND"})
        return JSONResponse(content={"armed": settings.faults.armed()})

    return app


def app_from_env() -> FastAPI:  # pragma: no cover - process wiring (M7 Docker)
    clock: Clock = SystemClock() if os.environ.get("CLOCK") == "system" else FixedClock(ANCHOR_NOW)
    sop = load_sop()
    proposer: Proposer
    if os.environ.get("PROPOSER", "stub") == "llm":
        from aftersales.llm.proposer import proposer_from_env

        proposer = proposer_from_env(sop)
    else:
        labels_env = os.environ.get("STUB_LABELS", "eval/seed/tickets.jsonl")
        labels = [t for p in labels_env.split(os.pathsep) for t in load_jsonl(Path(p))]
        proposer = LabelStubProposer(labels)
    return create_app(
        Settings(
            db_path=Path(os.environ.get("DB_PATH", "var/aftersales.db")),
            clock=clock,
            sop=sop,
            proposer=proposer,
        )
    )
