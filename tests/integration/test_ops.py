"""M7: evidence card coverage (SPEC §10.2), operator read endpoints, init-db, fault mode."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aftersales.api.app import Settings, create_app
from aftersales.db.connection import connect
from aftersales.domain.clock import ANCHOR_NOW, FixedClock
from aftersales.eval.sandbox import has_guards
from aftersales.execution.faults import FaultInjector
from aftersales.state.proposer import LabelStubProposer
from aftersales.synth.generate import GenerationResult
from tests.exec_helpers import SOP, guarded_copy


@pytest.fixture
def c(generated: GenerationResult, tmp_path: Path) -> Iterator[TestClient]:
    settings = Settings(
        db_path=guarded_copy(generated, tmp_path / "v2.db"),
        clock=FixedClock(ANCHOR_NOW),
        sop=SOP,
        proposer=LabelStubProposer(generated.seeds),
        faults=FaultInjector(app_env="test"),
    )
    with TestClient(create_app(settings)) as client:
        yield client


def _run(c: TestClient, generated: GenerationResult, tid: str) -> None:
    lt = next(t for t in generated.seeds if t.ticket.ticket_id == tid)
    c.post("/v1/tickets", json={"ticket": json.loads(lt.ticket.model_dump_json())})
    c.post(f"/v1/tickets/{tid}/process", json={"mode": "workflow_v2"})


def test_evidence_card_covers_spec_10_2(c: TestClient, generated: GenerationResult) -> None:
    _run(c, generated, "S08")  # cross-border, L1-AMOUNT
    ev = c.get("/v1/tickets/S08/evidence").json()
    # ticket basics: channel, original currency + CNY amounts, fx snapshot
    assert ev["ticket"]["channel"] == "Amazon_US"
    o = ev["order"]
    assert o["currency"] == "USD" and o["fx_rate_micro"] > 0
    for k in (
        "orig_gross_cents",
        "orig_discount_cents",
        "order_gross_cny_cents",
        "order_discount_cny_cents",
        "paid_total_cny_cents",
    ):
        assert isinstance(o[k], int)
    # lines: category, original price, allocated discount, net paid, refunded, remaining
    ln = ev["lines"][0]
    for k in (
        "category",
        "line_gross_cny_cents",
        "line_discount_cny_cents",
        "line_net_paid_cny_cents",
        "refunded_cny_cents",
        "remaining_cny_cents",
        "inspection_opened",
        "inspection_result",
    ):
        assert k in ln
    assert (
        ln["line_gross_cny_cents"] - ln["line_discount_cny_cents"] == ln["line_net_paid_cny_cents"]
    )
    # logistics timeline, customer tags, window hours
    assert {"status", "promised_at", "last_event_at"} <= set(ev["logistics"])
    assert {"is_vip", "risk_flag", "refunded_distinct_lines_lookback", "is_risky"} <= set(
        ev["customer"]
    )
    w = ev["window"]
    assert w["hours_left"] == w["seconds_left"] // 3600 and w["hours_left"] >= 0
    # model suggestion (labelled), gate conclusion with ALL rules + zh descriptions
    assert "模型建议" in ev["model_suggestion"]["label"]
    assert ev["model_suggestion"]["proposal"]["items"]
    (item,) = ev["items"]
    assert [r["rule_id"] for r in item["gate_rules"]] == ["L1-AMOUNT"]
    assert all(r["description"] != r["rule_id"] for r in item["gate_rules"])
    assert ev["gate_conclusion"] == {"security_blocked": False, "ticket_rules": []}
    # untrusted text shown separately + labelled; modifiable caps; event timeline
    assert "未经核实" in ev["untrusted_text"]["label"]
    assert ev["untrusted_text"]["body_text"]
    assert set(item["max_modifiable_cny_cents"]) == {"reviewer", "senior_reviewer"}
    assert [e["to_state"] for e in ev["timeline"]][:2] == ["RECEIVED", "FACTS_READY"]
    assert "grant" not in json.dumps(ev).lower()


def test_evidence_out_of_window_and_security_conclusion(
    c: TestClient, generated: GenerationResult
) -> None:
    _run(c, generated, "S07")  # day 9, domestic 7-day window
    w = c.get("/v1/tickets/S07/evidence").json()["window"]
    assert w["within_window"] is False and w["hours_left"] < 0
    assert w["hours_left"] == -((-w["seconds_left"]) // 3600)
    _run(c, generated, "S15")
    gc = c.get("/v1/tickets/S15/evidence").json()["gate_conclusion"]
    assert gc["security_blocked"] is True
    assert [r["rule_id"] for r in gc["ticket_rules"]] == ["L2-SEC-INJECTION"]


def test_outbox_notifications_and_ledger_views(c: TestClient, generated: GenerationResult) -> None:
    _run(c, generated, "S02")
    _run(c, generated, "S03")
    out = c.get("/v1/outbox", params={"ticket_id": "S02"}).json()
    assert {(o["kind"], o["status"]) for o in out} == {
        ("NOTIFY_CUSTOMER", "SENT"),
        ("FINALIZE_TICKET", "SENT"),
    }
    assert "payload_json" not in out[0]
    assert c.get("/v1/outbox", params={"status": "DEAD"}).json() == []
    assert len(c.get("/v1/outbox", params={"limit": 1}).json()) == 1
    assert c.get("/v1/outbox", params={"status": "NOPE"}).status_code == 422
    (note,) = c.get("/v1/notifications", params={"ticket_id": "S02"}).json()
    assert note["ticket_id"] == "S02" and note["rendered_text"]
    recent = c.get("/v1/ledger").json()
    assert [r["ticket_id"] for r in recent[:2]] == ["S03", "S02"]  # newest first
    assert len(c.get("/v1/ledger", params={"limit": 1}).json()) == 1
    assert c.get("/v1/ledger", params={"limit": 0}).status_code == 422


def test_fault_exit_mode_only_for_after_ledger_commit(c: TestClient) -> None:
    r = c.post("/v1/admin/faults", json={"point": "NOTIFY_RAISE", "mode": "exit"})
    assert (r.status_code, r.json()["code"]) == (422, "INVALID_FAULT")
    r = c.post("/v1/admin/faults", json={"point": "AFTER_LEDGER_COMMIT", "mode": "exit"})
    assert r.json() == {"armed": {"AFTER_LEDGER_COMMIT": 1}}


def test_init_db_is_idempotent(
    generated: GenerationResult, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from aftersales import cli

    db = tmp_path / "var" / "aftersales.db"
    assert cli.main(["init-db", "--golden", str(generated.db_path), "--db", str(db)]) == 0
    assert '"created"' in capsys.readouterr().out
    conn = connect(db)
    try:
        assert has_guards(conn)
        conn.execute(
            "INSERT INTO ticket_events (ticket_id, event, actor, created_at)"
            " VALUES ('X', 'MARK', 't', 'now')"
        )
    finally:
        conn.close()
    assert cli.main(["init-db", "--golden", str(generated.db_path), "--db", str(db)]) == 0
    assert '"exists"' in capsys.readouterr().out
    conn = connect(db)
    try:  # the existing DB (with its data) was kept, not replaced
        assert conn.execute("SELECT COUNT(*) FROM ticket_events").fetchone()[0] == 1
    finally:
        conn.close()
    missing = tmp_path / "nope.db"
    assert cli.main(["init-db", "--golden", str(missing), "--db", str(tmp_path / "x.db")]) == 2
    assert not (tmp_path / "x.db").exists()


def test_queue_excludes_items_of_terminal_tickets(
    c: TestClient, generated: GenerationResult, tmp_path: Path
) -> None:
    _run(c, generated, "S06")
    _run(c, generated, "S07")
    assert {i["ticket_id"] for i in c.get("/v1/approvals").json()} == {"S06", "S07"}
    db = tmp_path / "v2.db"
    conn = connect(db)
    conn.execute("UPDATE tickets SET state = 'ESCALATED' WHERE id = 'S07'")
    conn.close()
    assert {i["ticket_id"] for i in c.get("/v1/approvals").json()} == {"S06"}


def test_clone_never_overwrites_and_leaves_no_temp(
    generated: GenerationResult, tmp_path: Path
) -> None:
    from aftersales.db.connection import _publish_no_overwrite, clone_database

    dst = tmp_path / "d" / "x.db"
    clone_database(generated.db_path, dst, with_guards=False)
    with pytest.raises(FileExistsError):
        clone_database(generated.db_path, dst, with_guards=False)
    assert [p.name for p in dst.parent.iterdir()] == ["x.db"]
    # a competitor publishing first wins; the late one fails instead of replacing it
    late = tmp_path / "late.db"
    late.write_bytes(b"late")
    dst.write_bytes(b"first")
    with pytest.raises(FileExistsError):
        _publish_no_overwrite(late, dst)
    assert dst.read_bytes() == b"first"


def test_intake_with_unknown_references_is_422(c: TestClient, generated: GenerationResult) -> None:
    t = json.loads(generated.seeds[1].ticket.model_dump_json())
    t["order_id"] = "O-NOPE"
    r = c.post("/v1/tickets", json={"ticket": t})
    assert (r.status_code, r.json()["code"]) == (422, "UNKNOWN_REFERENCE")
    assert "unknown order" in r.json()["message"]
    assert c.get(f"/v1/tickets/{t['ticket_id']}").status_code == 404  # nothing written
