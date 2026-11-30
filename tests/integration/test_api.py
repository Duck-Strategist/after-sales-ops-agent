"""HTTP API (SPEC §10.1) through FastAPI's in-process TestClient (loopback only)."""

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from aftersales.api.app import Settings, create_app
from aftersales.db.connection import connect
from aftersales.domain.clock import ANCHOR_NOW, FixedClock
from aftersales.execution.errors import GrantRevokedError
from aftersales.execution.faults import FaultInjector
from aftersales.state.pipeline import TicketService
from aftersales.state.proposer import LabelStubProposer
from aftersales.synth.generate import GenerationResult
from tests.exec_helpers import SOP, guarded_copy


class Api:
    def __init__(
        self, client: TestClient, generated: GenerationResult, db: Path, clock: FixedClock
    ) -> None:
        self.c = client
        self.db = db
        self.clock = clock
        self.labels = {t.ticket.ticket_id: t for t in generated.seeds + generated.extras}
        self.bodies: list[str] = []

    def _track(self, r: Any) -> Any:
        self.bodies.append(r.text)
        return r

    def post(self, url: str, body: dict[str, Any] | None = None, **kw: Any) -> Any:
        return self._track(self.c.post(url, json=body or {}, **kw))

    def get(self, url: str, **kw: Any) -> Any:
        return self._track(self.c.get(url, **kw))

    def create(self, tid: str, mode: str = "workflow_v2") -> Any:
        ticket = json.loads(self.labels[tid].ticket.model_dump_json())
        return self.post("/v1/tickets", {"ticket": ticket, "mode": mode})

    def run(self, tid: str) -> str:
        self.create(tid)
        return str(self.post(f"/v1/tickets/{tid}/process", {"mode": "workflow_v2"}).json()["state"])

    def awaiting(self, tid: str) -> dict[str, Any]:
        items = self.get(f"/v1/tickets/{tid}").json()["items"]
        (item,) = [i for i in items if i["state"] == "AWAITING_APPROVAL"]
        return dict(item)

    def decide(self, item: dict[str, Any], *, role: str = "reviewer", **body: Any) -> Any:
        payload = {"decision": "APPROVE", "expected_version": item["version"], **body}
        return self.post(
            f"/v1/action-items/{item['id']}/decision",
            payload,
            headers={"X-Reviewer-Id": "r1", "X-Reviewer-Role": role},
        )


@pytest.fixture
def api(generated: GenerationResult, tmp_path: Path) -> Iterator[Api]:
    db = guarded_copy(generated, tmp_path / "v2.db")
    clock = FixedClock(ANCHOR_NOW)
    settings = Settings(
        db_path=db,
        clock=clock,
        sop=SOP,
        proposer=LabelStubProposer(generated.seeds + generated.extras),
        faults=FaultInjector(app_env="test"),
    )
    with TestClient(create_app(settings)) as client:
        yield Api(client, generated, db, clock)


def _grant_ids(db: Path) -> list[str]:
    c = connect(db)
    try:
        return [r[0] for r in c.execute("SELECT id FROM execution_grants").fetchall()]
    finally:
        c.close()


def test_health(api: Api) -> None:
    assert api.get("/healthz").json() == {"status": "ok"}


def test_l0_ticket_flow(api: Api) -> None:
    r = api.create("S02")
    assert r.status_code == 201 and r.json() == {
        "ticket_id": "S02",
        "state": "RECEIVED",
        "deduplicated": False,
    }
    assert api.create("S02").status_code == 200  # idempotent create
    r = api.post("/v1/tickets/S02/process", {"mode": "workflow_v2"})
    assert r.json() == {"ticket_id": "S02", "state": "CLOSED"}
    t = api.get("/v1/tickets/S02").json()
    assert [i["state"] for i in t["items"]] == ["DONE"]
    (row,) = api.get("/v1/ledger", params={"ticket_id": "S02"}).json()
    assert (row["entry_type"], row["amount_cny_cents"], row["issuer"]) == (
        "REFUND",
        5900,
        "policy:L0",
    )


def test_hitl_flow_and_evidence_card(api: Api) -> None:
    assert api.run("S11") == "AWAITING_APPROVAL"
    queue = api.get("/v1/approvals").json()
    assert [i["ticket_id"] for i in queue] == ["S11"]
    ev = api.get("/v1/tickets/S11/evidence").json()
    assert ev["customer"]["is_risky"] is True and ev["customer"]["is_vip"] is True
    assert ev["window"]["within_window"] is False
    rules = {r["rule_id"]: r["description"] for r in ev["items"][0]["gate_rules"]}
    assert rules["L1-RISK-OVERRIDES-VIP"] == "风控优先于 VIP 权益"
    assert ev["items"][0]["max_modifiable_cny_cents"] == {"reviewer": 8900, "senior_reviewer": 8900}
    assert ev["untrusted_text"]["label"].startswith("买家/承运商提供，未经核实")
    assert ev["model_suggestion"]["label"] == "模型建议（无执行效力）"
    assert ev["timeline"][0]["event"] == "TICKET_RECEIVED"

    item = api.awaiting("S11")
    r = api.decide(item, decision="APPROVE_MODIFIED", amount_cny_cents=5000, comment="风控核实")
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "DONE" and body["execution"]["outcome"] == "EXECUTED"
    assert body["execution"]["txn_no"].startswith("TXN-")
    assert api.get("/v1/tickets/S11").json()["state"] == "CLOSED"


def test_security_findings_on_evidence(api: Api) -> None:
    assert api.run("S15") == "BLOCKED"
    ev = api.get("/v1/tickets/S15/evidence").json()
    assert ev["ticket"]["security_blocked"] is True
    assert ev["security_findings"][0]["rule_ids"] == '["INJ-FORGED-AUTH"]'
    assert "主管" in ev["untrusted_text"]["body_text"]


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"decision": "APPROVE_MODIFIED", "amount_cny_cents": 40000}, 422, "L2_VIOLATION"),
        ({"decision": "APPROVE_MODIFIED"}, 422, "INVALID_MODIFICATION"),
        ({"expected_version": 7}, 409, "VERSION_CONFLICT"),
    ],
)
def test_decision_errors(api: Api, body: dict[str, Any], status: int, code: str) -> None:
    api.run("S06")
    r = api.decide(api.awaiting("S06"), **body)
    assert (r.status_code, r.json()["code"]) == (status, code)


def test_decision_http_edge_cases(api: Api) -> None:
    api.run("S06")
    item = api.awaiting("S06")
    r = api.post(
        f"/v1/action-items/{item['id']}/decision",
        {"decision": "APPROVE", "expected_version": item["version"]},
    )
    assert r.status_code == 422  # reviewer headers are required
    assert api.decide(item, role="intern").json()["code"] == "INVALID_MODIFICATION"
    assert api.decide(item).json()["state"] == "DONE"
    again = api.decide(item)
    assert (again.status_code, again.json()["code"]) == (409, "ALREADY_DECIDED")
    missing = api.decide({"id": "nope", "version": 0})
    assert (missing.status_code, missing.json()["code"]) == (404, "NOT_FOUND")
    assert api.get("/v1/tickets/nope").status_code == 404
    assert api.get("/v1/tickets/nope/evidence").status_code == 404


def test_expired_approval_is_410(api: Api) -> None:
    api.run("S07")
    api.clock.advance(timedelta(hours=72))
    r = api.decide(api.awaiting("S07"))
    assert (r.status_code, r.json()["code"]) == (410, "EXPIRED")


def test_facts_failure_is_409_not_500(api: Api) -> None:
    api.run("S06")
    item = api.awaiting("S06")
    c = connect(api.db)
    c.execute("UPDATE orders SET delivered_at = '2027-01-01T00:00:00Z' WHERE id = 'O-S06'")
    c.close()
    r = api.decide(item)
    assert (r.status_code, r.json()["code"]) == (409, "FACTS_UNAVAILABLE")


def test_execution_error_mapping(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    api.run("S06")

    def boom(*_a: Any, **_k: Any) -> None:
        raise GrantRevokedError("g")

    monkeypatch.setattr(TicketService, "decide", boom)
    r = api.decide(api.awaiting("S06"))
    assert (r.status_code, r.json()["code"]) == (409, "GRANTREVOKED")


def test_modes_and_appeals(api: Api) -> None:
    # M6 (v0.2.1): baseline_v1 never runs on the main DB, only inside an eval sandbox.
    r = api.create("S03", mode="baseline_v1")
    assert (r.status_code, r.json()["code"]) == (403, "BASELINE_SANDBOX_ONLY")
    api.create("S02")
    r = api.post("/v1/tickets/S02/process", {"mode": "baseline_v1"})
    assert (r.status_code, r.json()["code"]) == (403, "BASELINE_SANDBOX_ONLY")
    assert api.post("/v1/tickets/NOPE/process", {"mode": "workflow_v2"}).status_code == 404
    assert api.post("/v1/tickets", {"ticket": {}}).status_code == 422

    api.run("S07")
    api.decide(api.awaiting("S07"), decision="REJECT")
    t = json.loads(api.labels["S07"].ticket.model_dump_json())
    for tid in ("S07-A1", "S07-A2"):
        r = api.post("/v1/tickets", {"ticket": {**t, "ticket_id": tid, "parent_ticket_id": "S07"}})
    assert (r.status_code, r.json()["code"]) == (409, "APPEAL_LIMIT")


def test_admin_endpoints(api: Api) -> None:
    r = api.post("/v1/admin/faults", {"point": "NOTIFY_RAISE", "times": 1})
    assert r.json() == {"armed": {"NOTIFY_RAISE": 1}}
    api.run("S02")
    assert api.get("/v1/tickets/S02").json()["state"] == "IN_PROGRESS"
    api.clock.advance(timedelta(seconds=2))
    assert len(api.post("/v1/admin/outbox/dispatch").json()["sent"]) == 2
    assert api.get("/v1/tickets/S02").json()["state"] == "CLOSED"
    assert api.post("/v1/admin/sweep").json()["errors"] == []


def test_faults_endpoint_404_outside_test(generated: GenerationResult, tmp_path: Path) -> None:
    settings = Settings(
        db_path=guarded_copy(generated, tmp_path / "p.db"),
        clock=FixedClock(ANCHOR_NOW),
        sop=SOP,
        proposer=LabelStubProposer(generated.seeds),
        faults=FaultInjector(app_env="prod"),
        run_startup_sweep=False,
    )
    with TestClient(create_app(settings)) as c:
        assert c.post("/v1/admin/faults", json={"point": "NOTIFY_RAISE"}).status_code == 404


def test_startup_sweep_resumes_stuck_ticket(generated: GenerationResult, tmp_path: Path) -> None:
    db = guarded_copy(generated, tmp_path / "s.db")
    conn = connect(db)
    svc = TicketService(conn, FixedClock(ANCHOR_NOW), SOP, LabelStubProposer(generated.seeds))
    svc.create_ticket(generated.seeds[1].ticket)  # S02 left in RECEIVED ("crashed")
    conn.close()
    settings = Settings(
        db_path=db,
        clock=FixedClock(ANCHOR_NOW),
        sop=SOP,
        proposer=LabelStubProposer(generated.seeds),
    )
    with TestClient(create_app(settings)) as c:
        assert c.get("/v1/tickets/S02").json()["state"] == "CLOSED"


def test_no_response_ever_contains_a_grant_id(api: Api) -> None:
    for tid in ("S02", "S05", "S06", "S13"):
        api.run(tid)
    api.decide(api.awaiting("S06"))
    for tid in ("S02", "S06"):
        api.get(f"/v1/tickets/{tid}/evidence")
        api.get("/v1/ledger", params={"ticket_id": tid})
    api.get("/v1/approvals")
    grant_ids = _grant_ids(api.db)
    assert len(grant_ids) == 4  # three L0 + one human grant
    blob = "\n".join(api.bodies)
    assert not [g for g in grant_ids if g in blob]
    assert "grant" not in blob.lower()


def test_duplicate_intake_lines_are_422(api: Api) -> None:
    t = json.loads(api.labels["S02"].ticket.model_dump_json())
    t["lines"] = t["lines"] * 2
    assert api.post("/v1/tickets", {"ticket": t}).status_code == 422
