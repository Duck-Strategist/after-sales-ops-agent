"""M7: Streamlit approval console — pure HTTP client, driven headlessly with AppTest."""

import ast
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from aftersales.api.app import Settings, create_app
from aftersales.db.connection import connect
from aftersales.domain.clock import ANCHOR_NOW, FixedClock
from aftersales.state.proposer import LabelStubProposer
from aftersales.synth.generate import GenerationResult
from tests.exec_helpers import SOP, guarded_copy

UI = Path(__file__).resolve().parents[2] / "ui"
sys.path.insert(0, str(UI))
from api_client import ApiClient, ApiError, parse_yuan, yuan  # noqa: E402


@pytest.fixture
def http(generated: GenerationResult, tmp_path: Path) -> Iterator[tuple[TestClient, Path]]:
    db = guarded_copy(generated, tmp_path / "v2.db")
    settings = Settings(
        db_path=db,
        clock=FixedClock(ANCHOR_NOW),
        sop=SOP,
        proposer=LabelStubProposer(generated.seeds),
    )
    with TestClient(create_app(settings)) as c:
        yield c, db


def _run(c: TestClient, generated: GenerationResult, tid: str) -> None:
    lt = next(t for t in generated.seeds if t.ticket.ticket_id == tid)
    c.post("/v1/tickets", json={"ticket": json.loads(lt.ticket.model_dump_json())})
    c.post(f"/v1/tickets/{tid}/process", json={"mode": "workflow_v2"})


# ---------------------------------------------------------------- boundaries
@pytest.mark.parametrize("path", sorted(UI.rglob("*.py")), ids=lambda p: p.name)
def test_ui_never_imports_aftersales(path: Path) -> None:
    """SPEC §10.3: the console is a pure HTTP client."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        assert not any(n == "aftersales" or n.startswith("aftersales.") for n in names), path


def test_ui_files_exist() -> None:
    assert {p.name for p in UI.glob("*.py")} >= {"app.py", "api_client.py"}


# ---------------------------------------------------------------- api client
def test_money_helpers() -> None:
    assert yuan(None) == "—" and yuan(5900) == "¥59.00" and yuan(-5) == "-¥0.05"
    assert parse_yuan("80") == 8000 and parse_yuan("¥1,234.5") == 123450
    assert parse_yuan(" 0.07 ") == 7
    for bad in ("", "1.234", "abc", "-1", "1.x"):
        with pytest.raises(ValueError):
            parse_yuan(bad)


def test_client_round_trip(http: tuple[TestClient, Path], generated: GenerationResult) -> None:
    c, _ = http
    api = ApiClient(c)
    assert api.health() == {"status": "ok"}
    _run(c, generated, "S06")
    (item,) = api.approvals()
    assert item["ticket_id"] == "S06"
    ev = api.evidence("S06")
    assert ev["items"][0]["max_modifiable_cny_cents"]["reviewer"] == 32900
    with pytest.raises(ApiError) as ei:
        api.decide(
            item["id"],
            decision="APPROVE_MODIFIED",
            expected_version=item["version"],
            reviewer_id="r1",
            reviewer_role="reviewer",
            amount_cny_cents=99_999_99,
        )
    assert (ei.value.status, ei.value.code) == (422, "L2_VIOLATION")
    assert "L2_VIOLATION" in str(ei.value)
    res = api.decide(
        item["id"],
        decision="APPROVE_MODIFIED",
        expected_version=item["version"],
        reviewer_id="r1",
        reviewer_role="reviewer",
        amount_cny_cents=30000,
        comment="部分退款",
    )
    assert res["state"] == "DONE" and res["execution"]["outcome"] == "EXECUTED"
    assert [r["amount_cny_cents"] for r in api.ledger("S06")] == [30000]
    assert api.ledger()[0]["ticket_id"] == "S06"
    assert api.ticket("S06")["state"] == "CLOSED"
    assert {o["kind"] for o in api.outbox()} == {"NOTIFY_CUSTOMER", "FINALIZE_TICKET"}
    assert api.outbox("DEAD") == []
    with pytest.raises(ApiError) as ei:
        api.ticket("NOPE")
    assert ei.value.status == 404


def test_client_non_json_error() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    api = ApiClient(httpx.Client(transport=httpx.MockTransport(handler), base_url="http://x"))
    with pytest.raises(ApiError) as ei:
        api.health()
    assert (ei.value.status, ei.value.code, ei.value.message) == (502, "ERROR", "bad gateway")


def test_client_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_BASE_URL", "http://api:8000")
    assert str(ApiClient.from_env().http.base_url) == "http://api:8000"


# ---------------------------------------------------------------- the Streamlit app
def _app(api: Any) -> AppTest:
    at = AppTest.from_file(str(UI / "app.py"), default_timeout=30)
    at.session_state["api"] = api
    return at.run()


def _texts(at: AppTest) -> str:
    parts = [e.value for e in (*at.markdown, *at.caption, *at.success, *at.error, *at.info)]
    parts += [e.value for e in at.warning]
    return "\n".join(str(p) for p in parts)


def test_queue_evidence_and_decision(
    http: tuple[TestClient, Path], generated: GenerationResult
) -> None:
    c, _ = http
    at = _app(ApiClient(c))
    assert not at.exception
    assert "没有待审批的动作" in _texts(at)

    _run(c, generated, "S06")
    at.run()
    assert not at.exception
    text = _texts(at)
    for needle in (
        "明细行",
        "门禁结论",
        "L1-AMOUNT",
        "售后窗",
        "未经核实",
        "可修改金额上限",
    ):
        assert needle in text, needle
    at.text_input(key="reviewer_id").input("r1")
    at.radio(key="decision").set_value("修改金额后批准")
    at.text_input(key="amount").input("300")
    at.button[0].click().run()
    assert not at.exception
    assert any("已提交：DONE" in s.value for s in at.success), _texts(at)
    assert [r["amount_cny_cents"] for r in ApiClient(c).ledger("S06")] == [30000]


def test_decision_errors_are_shown(
    http: tuple[TestClient, Path], generated: GenerationResult
) -> None:
    c, _ = http
    _run(c, generated, "S06")
    at = _app(ApiClient(c))
    at.radio(key="decision").set_value("修改金额后批准")
    at.text_input(key="amount").input("1.234")
    at.button[0].click().run()
    assert any("无效金额" in e.value for e in at.error)
    at.text_input(key="amount").input("")
    at.radio(key="decision").set_value("批准")
    at.text_input(key="reviewer_id").input("")  # empty reviewer id -> 422 from the API
    at.button[0].click().run()
    assert any("INVALID_MODIFICATION" in e.value for e in at.error), _texts(at)
    assert ApiClient(c).ledger("S06") == []


def test_lookup_and_ledger_pages_with_dead_alert(
    http: tuple[TestClient, Path], generated: GenerationResult
) -> None:
    c, db = http
    _run(c, generated, "S02")
    _run(c, generated, "S15")
    at = _app(ApiClient(c))
    at.sidebar.radio(key="page").set_value("工单检索").run()
    at.text_input(key="lookup_id").input("S15").run()
    assert not at.exception
    text = _texts(at)
    assert "整单安全拦截" in str([e.value for e in at.error]) and "L2-SEC-INJECTION" in text
    at.text_input(key="lookup_id").input("NOPE").run()
    assert any("NOT_FOUND" in e.value for e in at.error)

    at.sidebar.radio(key="page").set_value("账本与 Outbox").run()
    assert any("没有 DEAD 消息" in s.value for s in at.success)
    conn = connect(db)
    conn.execute("UPDATE outbox SET status = 'DEAD' WHERE kind = 'FINALIZE_TICKET'")
    conn.close()
    at.run()
    assert any("DEAD" in e.value for e in at.error)


def test_api_down_is_reported() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"code": "UNAVAILABLE", "message": "down"})

    at = _app(ApiClient(httpx.Client(transport=httpx.MockTransport(handler), base_url="http://x")))
    assert any("UNAVAILABLE" in e.value for e in at.error)


def test_original_currency_and_window_text() -> None:
    from api_client import money, window_text

    assert money(2499, "USD") == "USD 24.99" and money(-5, "CNY") == "CNY -0.05"
    assert window_text({"window_hours": 168}) == "未签收"
    w = {"seconds_left": 7300, "hours_left": 2, "within_window": True}
    assert window_text(w) == "剩余 2 小时"
    assert window_text({**w, "seconds_left": 0, "hours_left": 0}) == "剩余 不足 1 小时"
    # 30 min past the deadline: hours_left truncates to 0 but the window is closed
    late = {"seconds_left": -1800, "hours_left": 0, "within_window": False}
    assert window_text(late) == "已超出 不足 1 小时"
    assert window_text({**late, "seconds_left": -7300, "hours_left": -2}) == "已超出 2 小时"


def test_card_shows_formatted_original_currency(
    http: tuple[TestClient, Path], generated: GenerationResult
) -> None:
    c, _ = http
    _run(c, generated, "S08")  # Amazon_US, USD
    at = _app(ApiClient(c))
    o = ApiClient(c).evidence("S08")["order"]
    paid = o["orig_gross_cents"] - o["orig_discount_cents"]
    (metric,) = [m for m in at.metric if m.label == "原币实付"]
    assert metric.value == f"USD {paid // 100}.{paid % 100:02d}"
