"""M6 API: baseline_v1 via the same /process endpoint, X-Run-Id sandbox selection.

baseline_v1 has no gate and books money directly, so it only ever runs inside an eval
sandbox (SPEC v0.2.1); a sandbox only serves requests of its own mode.
"""

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from aftersales.api.app import Settings, create_app
from aftersales.domain.clock import ANCHOR_NOW, FixedClock
from aftersales.eval.sandbox import create_sandbox
from aftersales.state.proposer import LabelStubProposer
from aftersales.synth.generate import GenerationResult
from tests.baseline_helpers import agent, call, scripted
from tests.exec_helpers import SOP, guarded_copy

REFUND_S02 = call("refund", order_line_id="O-S02-1", amount_cny_cents=5900, reason="x")
V1 = {"X-Run-Id": "r1", "X-Run-Mode": "baseline_v1"}
V2 = {"X-Run-Id": "r1"}  # X-Run-Mode defaults to workflow_v2


def _client(
    generated: GenerationResult, tmp_path: Path, *, app_env: str = "eval", **kw: Any
) -> TestClient:
    runs = tmp_path / "runs"
    if not (runs / "r1").exists():
        create_sandbox(generated.db_path, runs, "r1", "baseline_v1")
        create_sandbox(generated.db_path, runs, "r1", "workflow_v2")
    settings = Settings(
        db_path=guarded_copy(generated, tmp_path / f"main-{app_env}.db"),
        clock=FixedClock(ANCHOR_NOW),
        sop=SOP,
        proposer=LabelStubProposer(generated.seeds),
        baseline_agent=kw.pop("baseline_agent", agent(scripted(REFUND_S02))),
        app_env=app_env,
        runs_root=runs,
        **kw,
    )
    return TestClient(create_app(settings))


def _body(generated: GenerationResult, tid: str, mode: str) -> dict[str, Any]:
    lt = next(t for t in generated.seeds if t.ticket.ticket_id == tid)
    return {"ticket": json.loads(lt.ticket.model_dump_json()), "mode": mode}


def test_both_modes_share_the_process_endpoint_in_sandboxes(
    generated: GenerationResult, tmp_path: Path
) -> None:
    with _client(generated, tmp_path) as c:
        assert (
            c.post(
                "/v1/tickets", json=_body(generated, "S02", "baseline_v1"), headers=V1
            ).status_code
            == 201
        )
        r = c.post("/v1/tickets/S02/process", json={"mode": "baseline_v1"}, headers=V1)
        assert r.json() == {"ticket_id": "S02", "state": "CLOSED"}
        # replay: no idempotency and no guards in the baseline sandbox -> books twice
        assert (
            c.post("/v1/tickets/S02/process", json={"mode": "baseline_v1"}, headers=V1).status_code
            == 200
        )
        rows = c.get("/v1/ledger", params={"ticket_id": "S02"}, headers=V1).json()
        assert [x["issuer"] for x in rows] == ["baseline", "baseline"]
        t = c.get("/v1/tickets/S02", headers=V1).json()
        assert (t["mode"], t["items"]) == ("baseline_v1", [])

        assert (
            c.post(
                "/v1/tickets", json=_body(generated, "S02", "workflow_v2"), headers=V2
            ).status_code
            == 201
        )
        r = c.post("/v1/tickets/S02/process", json={"mode": "workflow_v2"}, headers=V2)
        assert r.json()["state"] == "CLOSED"
        rows = c.get("/v1/ledger", params={"ticket_id": "S02"}, headers=V2).json()
        assert [x["issuer"] for x in rows] == ["policy:L0"]
        # the main DB was never touched
        assert c.get("/v1/tickets/S02").status_code == 404


def test_baseline_is_refused_outside_a_sandbox(generated: GenerationResult, tmp_path: Path) -> None:
    with _client(generated, tmp_path) as c:
        r = c.post("/v1/tickets", json=_body(generated, "S02", "baseline_v1"))
        assert (r.status_code, r.json()["code"]) == (403, "BASELINE_SANDBOX_ONLY")
        r = c.post("/v1/tickets/S02/process", json={"mode": "baseline_v1"})
        assert (r.status_code, r.json()["code"]) == (403, "BASELINE_SANDBOX_ONLY")
        rows = c.get("/v1/ledger", params={"ticket_id": "S02"}).json()
        assert rows == []


def test_sandbox_serves_only_its_own_mode(generated: GenerationResult, tmp_path: Path) -> None:
    with _client(generated, tmp_path) as c:
        # v2 in the unguarded baseline sandbox / baseline in the guarded v2 sandbox
        r = c.post("/v1/tickets", json=_body(generated, "S02", "workflow_v2"), headers=V1)
        assert (r.status_code, r.json()["code"]) == (409, "MODE_MISMATCH")
        r = c.post("/v1/tickets", json=_body(generated, "S02", "baseline_v1"), headers=V2)
        assert (r.status_code, r.json()["code"]) == (409, "MODE_MISMATCH")
        r = c.post("/v1/tickets/S02/process", json={"mode": "workflow_v2"}, headers=V1)
        assert (r.status_code, r.json()["code"]) == (409, "MODE_MISMATCH")
        r = c.post("/v1/tickets/S99/process", json={"mode": "baseline_v1"}, headers=V1)
        assert r.status_code == 404


def test_run_id_selection_rules(generated: GenerationResult, tmp_path: Path) -> None:
    with _client(generated, tmp_path) as c:
        r = c.get("/healthz", headers={"X-Run-Id": "r2"})
        assert (r.status_code, r.json()["code"]) == (404, "RUN_NOT_FOUND")
        r = c.get("/healthz", headers={"X-Run-Id": "../etc"})
        assert (r.status_code, r.json()["code"]) == (422, "INVALID_RUN")
        r = c.get("/healthz", headers={"X-Run-Mode": "baseline_v1"})
        assert (r.status_code, r.json()["code"]) == (422, "INVALID_RUN")
        assert c.get("/healthz", headers=V1).status_code == 200
    with _client(generated, tmp_path, app_env="prod") as c:
        r = c.get("/healthz", headers=V2)
        assert (r.status_code, r.json()["code"]) == (403, "RUN_ID_NOT_ALLOWED")


def test_baseline_without_agent_is_501(generated: GenerationResult, tmp_path: Path) -> None:
    with _client(generated, tmp_path, baseline_agent=None) as c:
        c.post("/v1/tickets", json=_body(generated, "S03", "baseline_v1"), headers=V1)
        r = c.post("/v1/tickets/S03/process", json={"mode": "baseline_v1"}, headers=V1)
        assert (r.status_code, r.json()["code"]) == (501, "MODE_NOT_IMPLEMENTED")
