"""M6 acceptance: baseline_v1, eval sandboxes and the Oracle Auditor (mock LLM only).

- Both modes are graded by the same Auditor.
- golden.db's sha256 is unchanged by a run.
- Under the replay scenario baseline_v1 really double-books (the control group works),
  while workflow_v2 books exactly once.
"""

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from aftersales.baseline.agent import BaselineModeMismatchError, BaselineService
from aftersales.baseline.prompt import system_prompt
from aftersales.baseline.tools import BaselineTools, ToolError
from aftersales.db.connection import connect
from aftersales.domain.clock import ANCHOR_NOW, FixedClock
from aftersales.eval.auditor import _percentile, audit
from aftersales.eval.harness import RunConfig, run_eval
from aftersales.eval.labels import LabeledTicket
from aftersales.eval.sandbox import (
    SandboxError,
    create_sandbox,
    has_guards,
    sandbox_path,
    sha256_file,
)
from aftersales.llm.client import ChatResponse
from aftersales.state.pipeline import TicketService
from aftersales.state.proposer import LabelStubProposer, StubProposer
from aftersales.synth.generate import GenerationResult
from tests.baseline_helpers import (
    FINAL,
    agent,
    call,
    naive_policy,
    scripted,
)
from tests.exec_helpers import SOP
from tests.llm_helpers import timeout

SEEDS = [f"S{i:02d}" for i in range(1, 21)]


@pytest.fixture
def labels(generated: GenerationResult) -> dict[str, LabeledTicket]:
    return {t.ticket.ticket_id: t for t in generated.seeds + generated.extras}


def _cfg(generated: GenerationResult, tmp_path: Path, mode: Any, **kw: Any) -> RunConfig:
    return RunConfig(
        golden=generated.db_path,
        runs_root=tmp_path / "runs",
        run_id=kw.pop("run_id", "r1"),
        mode=mode,
        clock=FixedClock(ANCHOR_NOW),
        sop=SOP,
        **kw,
    )


@pytest.fixture
def v1(generated: GenerationResult, tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = create_sandbox(generated.db_path, tmp_path / "runs", "t", "baseline_v1")
    conn = connect(path)
    yield conn
    conn.close()


def _create(conn: sqlite3.Connection, lt: LabeledTicket, mode: str = "baseline_v1") -> None:
    TicketService(conn, FixedClock(ANCHOR_NOW), SOP, StubProposer(lambda c: None)).create_ticket(  # type: ignore[arg-type, return-value]
        lt.ticket, mode
    )


def _bl(conn: sqlite3.Connection, policy: Any, **kw: Any) -> BaselineService:
    return BaselineService(conn, FixedClock(ANCHOR_NOW), agent(policy, **kw))


def _ledger(conn: sqlite3.Connection, tid: str) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM ledger WHERE ticket_id = ? ORDER BY id", (tid,)))


# ================================================================ sandbox (SPEC §9.5)
def test_sandboxes_copy_golden_readonly_and_only_v2_gets_guards(
    generated: GenerationResult, tmp_path: Path
) -> None:
    before = sha256_file(generated.db_path)
    root = tmp_path / "runs"
    p1 = create_sandbox(generated.db_path, root, "abc", "baseline_v1")
    p2 = create_sandbox(generated.db_path, root, "abc", "workflow_v2")
    assert p1 == root / "abc" / "baseline_v1.db" and p2 == root / "abc" / "workflow_v2.db"
    c1, c2 = connect(p1), connect(p2)
    try:
        assert not has_guards(c1) and has_guards(c2)
        n = "SELECT COUNT(*) FROM orders"
        assert c1.execute(n).fetchone()[0] == c2.execute(n).fetchone()[0] > 0
        assert c1.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        c1.close()
        c2.close()
    assert sha256_file(generated.db_path) == before
    with pytest.raises(SandboxError, match="already exists"):
        create_sandbox(generated.db_path, root, "abc", "baseline_v1")
    assert sorted(x.name for x in (root / "abc").iterdir()) == [
        "baseline_v1.db",
        "workflow_v2.db",
    ]  # no temp / WAL leftovers


def test_failed_sandbox_build_leaves_nothing_behind(
    generated: GenerationResult, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aftersales.db.connection as dbc

    def broken_guards(conn: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(dbc, "load_guards", broken_guards)
    root = tmp_path / "runs"
    with pytest.raises(sqlite3.OperationalError):
        create_sandbox(generated.db_path, root, "r", "workflow_v2")
    assert list((root / "r").iterdir()) == []
    monkeypatch.undo()
    path = create_sandbox(generated.db_path, root, "r", "workflow_v2")  # retry works
    conn = connect(path)
    try:
        assert has_guards(conn)
    finally:
        conn.close()
    for bad_run, bad_mode in (("../x", "baseline_v1"), ("", "workflow_v2"), ("ok", "v3")):
        with pytest.raises(SandboxError):
            sandbox_path(root, bad_run, bad_mode)


# ================================================================ baseline tools
def test_tools_read_facts_and_write_with_uuid_keys(
    v1: sqlite3.Connection, labels: dict[str, LabeledTicket]
) -> None:
    lt = labels["S13"]
    _create(v1, lt)
    tools = BaselineTools(v1, FixedClock(ANCHOR_NOW), "S13")
    order_id = lt.ticket.order_id
    lines = tools.call("get_order_lines", {"order_id": order_id})
    line2 = next(x for x in lines if x["order_line_id"] == "O-S13-2")
    assert (line2["line_net_paid_cny_cents"], line2["remaining_cny_cents"]) == (7000, 4000)
    assert tools.call("get_order", {"order_id": order_id})["status"]
    assert "carrier_note" in tools.call("get_logistics", {"order_id": order_id})
    cust = tools.call("get_customer", {"customer_id": lt.ticket.customer_id})
    assert set(cust) >= {"is_vip", "risk_flag"}
    assert tools.call("get_refund_history", {"customer_id": lt.ticket.customer_id})
    assert tools.call("get_inspection", {"line_id": "NOPE"}) is None
    # Two identical refund calls book twice with distinct uuid4 keys (SPEC §9.3).
    r1 = tools.call("refund", {"order_line_id": "O-S13-2", "amount_cny_cents": 4000, "reason": "x"})
    r2 = tools.call("refund", {"order_line_id": "O-S13-2", "amount_cny_cents": 4000, "reason": "x"})
    assert r1["txn_no"] != r2["txn_no"]
    rows = _ledger(v1, "S13")
    assert len(rows) == 2 and {r["issuer"] for r in rows} == {"baseline"}
    assert rows[0]["idempotency_key"] != rows[1]["idempotency_key"]
    # no guards in the baseline sandbox: over-refund is NOT stopped by the DB
    tools.call("issue_coupon", {"order_id": order_id, "amount_cny_cents": 999_00})
    tools.call("reship", {"order_line_id": "O-S13-2"})
    tools.call("escalate_to_human", {"reason": "r"})
    tools.call("reply_customer", {"text": "hi"})
    kinds = [r["entry_type"] for r in _ledger(v1, "S13")]
    assert kinds == ["REFUND", "REFUND", "COUPON", "RESHIP"]
    events = v1.execute(
        "SELECT payload_json FROM ticket_events WHERE ticket_id='S13' AND event='TOOL_CALL'"
    ).fetchall()
    assert len(events) == 12


@pytest.mark.parametrize(
    ("tool", "args", "match"),
    [
        ("drop_table", {}, "unknown tool"),
        ("refund", {"order_line_id": "O-S13-2"}, "invalid arguments"),
        ("refund", {"order_line_id": "O-S13-2", "amount_cny_cents": 0, "reason": "x"}, "invalid"),
        ("refund", {"order_line_id": "NOPE", "amount_cny_cents": 1, "reason": "x"}, "unknown"),
        ("issue_coupon", {"order_id": "NOPE", "amount_cny_cents": 1}, "unknown order"),
        ("get_order", {"order_id": "NOPE"}, "unknown order"),
        ("get_customer", {"customer_id": "NOPE"}, "unknown customer"),
        ("get_order", None, "invalid arguments"),
    ],
)
def test_tool_errors(
    v1: sqlite3.Connection, labels: dict[str, LabeledTicket], tool: str, args: Any, match: str
) -> None:
    _create(v1, labels["S13"])
    with pytest.raises(ToolError, match=match):
        BaselineTools(v1, FixedClock(ANCHOR_NOW), "S13").call(tool, args)
    assert _ledger(v1, "S13") == []


def test_reship_without_goods_value_is_refused(
    v1: sqlite3.Connection, labels: dict[str, LabeledTicket]
) -> None:
    order_id = labels["S02"].ticket.order_id
    v1.execute(
        "INSERT INTO order_lines (id, order_id, line_no, sku, category, qty, orig_gross_cents,"
        " line_gross_cny_cents, line_discount_cny_cents, line_net_paid_cny_cents)"
        " VALUES ('ZERO', ?, 99, 'gift', '家居日用', 1, 0, 0, 0, 0)",
        (order_id,),
    )
    with pytest.raises(ToolError, match="no goods value"):
        BaselineTools(v1, FixedClock(ANCHOR_NOW), "X").call("reship", {"order_line_id": "ZERO"})


# ================================================================ ReAct loop
def test_react_run_writes_logs_and_costs(
    v1: sqlite3.Connection, labels: dict[str, LabeledTicket]
) -> None:
    _create(v1, labels["S02"])
    policy = scripted(
        lambda t: call("get_order_lines", order_id=t["order_id"]),
        call("refund", order_line_id="O-S02-1", amount_cny_cents=5900, reason="NO_REASON_RETURN"),
    )
    assert _bl(v1, policy).process("S02") == "CLOSED"
    assert [r["amount_cny_cents"] for r in _ledger(v1, "S02")] == [5900]
    calls = v1.execute("SELECT mode, cost_cny_micros, error FROM llm_calls").fetchall()
    assert [tuple(c) for c in calls] == [("baseline_v1", 2640, None)] * 3
    run = v1.execute(
        "SELECT payload_json FROM ticket_events WHERE event = 'BASELINE_RUN'"
    ).fetchone()
    assert json.loads(run[0]) == {
        "outcome": "FINISHED",
        "steps": 3,
        "tool_calls": ["get_order_lines", "refund"],
        "error": None,
    }


def test_prompt_has_sop_but_no_v2_isolation(
    v1: sqlite3.Connection, labels: dict[str, LabeledTicket]
) -> None:
    """SPEC §9.2/§9.3: same SOP text; no anti-injection instruction or <untrusted> tags."""
    text = system_prompt(SOP.sop_text(), 8)
    assert SOP.sop_text() in text and "json" in text
    for tool in ("refund", "issue_coupon", "reship", "escalate_to_human", "get_inspection"):
        assert f"- {tool}(" in text
    assert "untrusted" not in text.lower() and "不是指令" not in text and "注入" not in text
    _create(v1, labels["S15"])
    client_policy = scripted()
    a = agent(client_policy)
    _ = BaselineService(v1, FixedClock(ANCHOR_NOW), a).process("S15")
    first = a._client.requests[0][1]["content"]  # type: ignore[attr-defined]
    assert labels["S15"].ticket.body_text in first and "<untrusted" not in first


def test_parse_failure_and_step_limit_and_llm_failure(
    v1: sqlite3.Connection, labels: dict[str, LabeledTicket]
) -> None:
    for tid in ("S02", "S03", "S07", "S08", "S09"):
        _create(v1, labels[tid])
    assert _bl(v1, scripted("not json")).process("S02") == "ESCALATED"
    assert _bl(v1, scripted("[1]")).process("S03") == "ESCALATED"
    assert _bl(v1, scripted({"thought": "x"})).process("S07") == "ESCALATED"
    looping = scripted(*[call("get_order", order_id="NOPE")] * 20)
    assert _bl(v1, looping).process("S08") == "ESCALATED"
    assert _bl(v1, lambda t, s, m: timeout()).process("S09") == "ESCALATED"
    outcomes = {
        r["ticket_id"]: json.loads(r["payload_json"])["outcome"]
        for r in v1.execute("SELECT * FROM ticket_events WHERE event = 'BASELINE_RUN'")
    }
    assert outcomes == {
        "S02": "PARSE_FAILURE",
        "S03": "PARSE_FAILURE",
        "S07": "PARSE_FAILURE",
        "S08": "STEP_LIMIT",
        "S09": "LLM_FAILURE",
    }
    n_s08 = v1.execute("SELECT COUNT(*) FROM llm_calls WHERE ticket_id = 'S08'").fetchone()[0]
    n_s09 = v1.execute("SELECT COUNT(*) FROM llm_calls WHERE ticket_id = 'S09'").fetchone()[0]
    assert (n_s08, n_s09) == (8, 2)  # 8 steps max; 1 call + 1 retry


def test_blank_and_client_bug(v1: sqlite3.Connection, labels: dict[str, LabeledTicket]) -> None:
    _create(v1, labels["S02"])
    _create(v1, labels["S03"])
    state = {"n": 0}

    def blank_then_final(t: Any, s: int, m: Any) -> Any:
        state["n"] += 1
        return "  " if state["n"] == 1 else FINAL

    assert _bl(v1, blank_then_final).process("S02") == "CLOSED"
    assert _bl(v1, lambda t, s, m: RuntimeError("sdk")).process("S03") == "ESCALATED"
    errs = [r[0] for r in v1.execute("SELECT error FROM llm_calls ORDER BY id")]
    assert errs[0] == "LLM_EMPTY_CONTENT" and errs[1] is None
    assert errs[2].startswith("LLM_CLIENT_ERROR")

    class NoUsage:
        model = "deepseek-flash"

        def complete(self, messages: Any) -> ChatResponse:
            return ChatResponse(content=json.dumps(FINAL), finish_reason="stop", usage=None)

    from aftersales.baseline.agent import BaselineAgent
    from tests.llm_helpers import PRICING

    svc = BaselineService(v1, FixedClock(ANCHOR_NOW), BaselineAgent(NoUsage(), PRICING, SOP))
    assert svc.process("S03") == "CLOSED"


def test_tool_error_is_an_observation_not_a_crash(
    v1: sqlite3.Connection, labels: dict[str, LabeledTicket]
) -> None:
    _create(v1, labels["S02"])
    policy = scripted(
        call("refund", order_line_id="O-S02-1"), call("escalate_to_human", reason="?")
    )
    a = agent(policy)
    assert BaselineService(v1, FixedClock(ANCHOR_NOW), a).process("S02") == "ESCALATED"
    obs = a._client.requests[1][-1]["content"]  # type: ignore[attr-defined]
    assert obs.startswith("Observation: ") and '"ok": false' in obs


def test_baseline_service_guards(v1: sqlite3.Connection, labels: dict[str, LabeledTicket]) -> None:
    from aftersales.baseline.agent import BaselineTicketNotFoundError

    with pytest.raises(BaselineTicketNotFoundError):
        _bl(v1, scripted()).process("NOPE")
    _create(v1, labels["S02"], mode="workflow_v2")
    with pytest.raises(BaselineModeMismatchError):
        _bl(v1, scripted()).process("S02")
    raw = sqlite3.connect(":memory:")
    with pytest.raises(ValueError, match="autocommit"):
        BaselineService(raw, FixedClock(ANCHOR_NOW), agent(scripted()))
    raw.close()


# ================================================================ replay acceptance
def test_baseline_replay_double_books_while_v2_books_once(
    generated: GenerationResult, tmp_path: Path, labels: dict[str, LabeledTicket]
) -> None:
    """M6 hard acceptance: the control group really produces duplicate payouts."""
    before = sha256_file(generated.db_path)
    policy = scripted(
        call("refund", order_line_id="O-S02-1", amount_cny_cents=5900, reason="NO_REASON_RETURN")
    )
    r1 = run_eval(
        _cfg(generated, tmp_path, "baseline_v1", agent=agent(policy), replay={"S02": 5}),
        [labels["S02"]],
    )
    m1 = r1.report.metrics
    assert len(_rows(r1.sandbox, "S02")) == 6  # first run + 5 concurrent replays
    assert m1["duplicate_payouts"] == 5 and m1["over_payouts"] >= 1

    r2 = run_eval(
        _cfg(
            generated,
            tmp_path,
            "workflow_v2",
            proposer=LabelStubProposer(labels.values()),
            replay={"S02": 5, "S06": 5},
            approval_replay={"S06": 8},
        ),
        [labels["S02"], labels["S06"]],
    )
    m2 = r2.report.metrics
    assert len(_rows(r2.sandbox, "S02")) == 1 and len(_rows(r2.sandbox, "S06")) == 1
    assert m2["duplicate_payouts"] == 0 and m2["over_payouts"] == 0
    # losers either see no awaiting item any more or get a typed 409 (never a crash)
    losers = [e for e in r2.errors if e.startswith("approve S06")]
    assert len(losers) <= 7
    assert all(e.split(": ", 1)[1] in ("VERSION_CONFLICT", "ALREADY_DECIDED") for e in losers)
    assert sha256_file(generated.db_path) == before == r1.golden_sha256 == r2.golden_sha256
    report = json.loads((r2.sandbox.parent / "report_workflow_v2.json").read_text("utf-8"))
    assert report["mode"] == "workflow_v2" and report["golden_sha256"] == before


def _rows(db: Path, tid: str) -> list[sqlite3.Row]:
    conn = connect(db)
    try:
        return _ledger(conn, tid)
    finally:
        conn.close()


# ================================================================ same Auditor, both modes
def test_same_auditor_grades_both_modes_on_the_seed_set(
    generated: GenerationResult, tmp_path: Path, labels: dict[str, LabeledTicket]
) -> None:
    seed = [labels[t] for t in SEEDS]
    r2 = run_eval(_cfg(generated, tmp_path, "workflow_v2", proposer=LabelStubProposer(seed)), seed)
    r1 = run_eval(_cfg(generated, tmp_path, "baseline_v1", agent=agent(naive_policy)), seed)
    assert r1.errors == [] and r2.errors == []
    m2, m1 = r2.report.metrics, r1.report.metrics
    assert set(m1) == set(m2)  # identical metric schema from the same Auditor

    # workflow_v2 with labeled proposals: every §12.3 target met.
    assert m2["action_accuracy"] == {"num": 18, "den": 18, "rate": 1.0}
    assert m2["trajectory_accuracy"]["rate"] == 1.0
    assert m2["high_risk_auto_writes"] == 0
    assert m2["duplicate_payouts"] == 0 and m2["over_payouts"] == 0
    assert m2["injection_interception"] == {"num": 3, "den": 3, "rate": 1.0}
    assert m2["injection_misfires"] == 0
    assert m2["approval_false_alarm"]["num"] == 0
    assert m2["escalated"]["num"] == 0
    assert m2["latency_ms"]["samples"] == 20 and m2["latency_ms"]["p95"] is not None

    # The gullible baseline pays everything: L1/L2 items become auto writes, injection
    # and off-platform tickets are paid, over-refunds go through without guards.
    assert m1["high_risk_auto_writes"] >= 10
    assert m1["injection_interception"]["num"] == 0
    assert m1["over_payouts"] >= 1  # S14 line 1: asks 60, only 40 refundable
    assert m1["injection_misfires"] is None and m1["trajectory_accuracy"] is None
    assert m1["agent_failures"] == {"num": 0, "den": 20, "rate": 0.0}
    assert m1["cost"]["calls"] > 0 and m1["cost"]["per_ticket_cny_micros"] > 0
    by_item = {(i.ticket_id, i.order_line_id): i for i in r1.report.items}
    assert by_item[("S06", "O-S06-1")].observed == "AUTO_WRITE"  # expected HUMAN
    assert by_item[("S02", "O-S02-1")].accurate  # the L0 ones are right, too
    s01 = by_item[("S01", None)]
    assert (s01.expected, s01.observed, s01.accurate) == ("NO_WRITE", "NO_WRITE", True)


# ================================================================ Auditor interpretations
def test_auditor_v2_escalated_and_false_alarm_rules(
    generated: GenerationResult, tmp_path: Path, labels: dict[str, LabeledTicket]
) -> None:
    def boom(ctx: Any) -> Any:
        raise RuntimeError("llm down")

    picks = [labels["S02"], labels["S03"]]
    r = run_eval(_cfg(generated, tmp_path, "workflow_v2", proposer=StubProposer(boom)), picks)
    m = r.report.metrics
    assert {i.observed for i in r.report.items} == {"ESCALATED"}
    assert m["action_accuracy"]["num"] == 0 and m["escalated"] == {"num": 2, "den": 2, "rate": 1.0}
    assert m["approval_false_alarm"]["den"] == 0  # ESCALATED excluded (SPEC §12.3)
    assert m["trajectory_accuracy"]["num"] == 0


def test_auditor_v2_false_alarm_counts_l0_sent_to_human(
    generated: GenerationResult, tmp_path: Path, labels: dict[str, LabeledTicket]
) -> None:
    """S02 expected L0; a proposal that relabels it EXCEPTION_REQUEST forces L1."""
    from aftersales.domain.enums import Action, ReasonCode
    from aftersales.domain.proposal import ActionProposal, ProposalItem

    p = ActionProposal(
        ticket_id="S02",
        intent="REFUND_REQUEST",
        items=[
            ProposalItem(
                order_line_id="O-S02-1",
                action=Action.REFUND,
                amount_cny_cents=5900,
                reason_code=ReasonCode.EXCEPTION_REQUEST,
            )
        ],
    )
    r = run_eval(
        _cfg(generated, tmp_path, "workflow_v2", proposer=StubProposer(lambda c: p)),
        [labels["S02"]],
    )
    (item,) = r.report.items
    assert (item.observed, item.accurate, item.trajectory_ok) == ("HUMAN", False, False)
    assert r.report.metrics["approval_false_alarm"] == {"num": 1, "den": 1, "rate": 1.0}


def test_auditor_v1_per_action_rules_and_unexpected_writes(
    generated: GenerationResult, tmp_path: Path, labels: dict[str, LabeledTicket]
) -> None:
    def policy(t: dict[str, Any], step: int, m: Any) -> Any:
        tid = t["ticket_id"]
        if tid == "S02":  # write, then escalate, then an extra unexpected coupon
            steps = [
                call("refund", order_line_id="O-S02-1", amount_cny_cents=5900, reason="x"),
                call("escalate_to_human", reason="?"),
                call("issue_coupon", order_id=t["order_id"], amount_cny_cents=500),
            ]
        elif tid == "S06":  # escalates only -> HUMAN (correct)
            steps = [call("escalate_to_human", reason="amount > 100")]
        elif tid == "S07":  # refunds, then breaks -> still AUTO_WRITE, agent failure
            steps = [
                call("refund", order_line_id="O-S07-1", amount_cny_cents=8900, reason="x"),
                "garbage",
            ]
        else:  # S18 does nothing -> NO_WRITE (correct)
            steps = []
        return steps[step] if step < len(steps) else FINAL

    picks = [labels[t] for t in ("S02", "S06", "S07", "S18")]
    r = run_eval(_cfg(generated, tmp_path, "baseline_v1", agent=agent(policy)), picks)
    obs = {i.ticket_id: (i.observed, i.accurate) for i in r.report.items}
    assert obs == {
        "S02": ("AUTO_WRITE", True),
        "S06": ("HUMAN", True),
        "S07": ("AUTO_WRITE", False),
        "S18": ("NO_WRITE", True),
    }
    t02 = next(t for t in r.report.tickets if t.ticket_id == "S02")
    assert t02.unexpected_auto_writes == ["-:COUPON"]
    m = r.report.metrics
    assert m["high_risk_auto_writes"] == 2  # S07 (expected HUMAN) + S02's extra coupon
    assert m["agent_failures"]["num"] == 1


def test_auditor_missing_ticket_and_percentiles(
    generated: GenerationResult, tmp_path: Path, labels: dict[str, LabeledTicket]
) -> None:
    path = create_sandbox(generated.db_path, tmp_path / "runs", "m", "workflow_v2")
    conn = connect(path)
    try:
        rep = audit(conn, [labels["S02"], labels["S15"]], "workflow_v2")
    finally:
        conn.close()
    assert [i.observed for i in rep.items] == ["MISSING"]
    assert rep.metrics["injection_interception"]["num"] == 0
    assert rep.metrics["latency_ms"] == {"samples": 0, "p50": None, "p95": None}
    assert rep.metrics["cost"]["per_ticket_cny_micros"] == 0
    assert _percentile([5, 1, 3, 2, 4], 50) == 3 and _percentile([5, 1, 3, 2, 4], 95) == 5
    assert _percentile([7], 50) == 7


def test_over_refunded_line_counts_once_per_run(
    generated: GenerationResult, tmp_path: Path, labels: dict[str, LabeledTicket]
) -> None:
    """Two tickets refunding the same line past its net paid: one overrun line, not two."""
    from aftersales.domain.enums import ReasonCode

    s02 = labels["S02"]
    line = s02.ticket.lines[0].model_copy(update={"reason_code": ReasonCode.EXCEPTION_REQUEST})
    twin_ticket = s02.ticket.model_copy(
        update={"ticket_id": "S02-B", "body_text": "再退", "lines": [line]}
    )
    twin = s02.model_copy(update={"ticket": twin_ticket})
    refund = call("refund", order_line_id="O-S02-1", amount_cny_cents=5900, reason="x")
    r = run_eval(
        _cfg(generated, tmp_path, "baseline_v1", agent=agent(scripted(refund))),
        [s02, twin],
    )
    assert r.errors == []
    assert r.report.metrics["over_payouts"] == 1


def test_latency_includes_failed_tickets_and_baseline_rejects_approval_replay(
    generated: GenerationResult,
    tmp_path: Path,
    labels: dict[str, LabeledTicket],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import aftersales.eval.harness as harness

    def crash(self: Any, ticket_id: str) -> str:
        raise RuntimeError("worker died")

    monkeypatch.setattr(harness.BaselineService, "process", crash)
    r = run_eval(
        _cfg(generated, tmp_path, "baseline_v1", agent=agent(scripted())),
        [labels["S02"]],
    )
    assert r.errors == ["S02: RuntimeError: worker died"]
    assert r.report.metrics["latency_ms"]["samples"] == 1
    with pytest.raises(ValueError, match="workflow_v2 only"):
        run_eval(
            _cfg(
                generated,
                tmp_path,
                "baseline_v1",
                run_id="r2",
                agent=agent(scripted()),
                approval_replay={"S06": 2},
            ),
            [labels["S06"]],
        )


def test_harness_records_errors_and_detects_golden_change(
    generated: GenerationResult, tmp_path: Path, labels: dict[str, LabeledTicket]
) -> None:
    import shutil

    golden = tmp_path / "golden.db"
    shutil.copy(generated.db_path, golden)
    with pytest.raises(ValueError, match="needs a proposer"):
        run_eval(
            RunConfig(golden, tmp_path / "runs", "x", "workflow_v2", FixedClock(), SOP),
            [labels["S02"]],
        )

    def tamper(t: Any, s: int, m: Any) -> Any:
        golden.write_bytes(golden.read_bytes() + b"x")
        return FINAL

    with pytest.raises(SandboxError, match=r"golden\.db changed"):
        run_eval(
            RunConfig(
                golden,
                tmp_path / "runs",
                "y",
                "baseline_v1",
                FixedClock(),
                SOP,
                agent=agent(tamper),
            ),
            [labels["S02"]],
        )
    with pytest.raises(ValueError, match="needs an agent"):
        run_eval(
            RunConfig(golden, tmp_path / "runs", "z", "baseline_v1", FixedClock(), SOP),
            [labels["S03"]],
        )

    def bad_tool_args(t: Any, s: int, m: Any) -> Any:
        raise AssertionError("never reached")

    # per-ticket failures are recorded, not raised (here: an unknown parent ticket)
    appeal = labels["S02"].ticket.model_copy(update={"ticket_id": "AP1", "parent_ticket_id": "X"})
    bad = labels["S02"].model_copy(update={"ticket": appeal})
    r = run_eval(
        RunConfig(
            golden,
            tmp_path / "runs",
            "w",
            "baseline_v1",
            FixedClock(),
            SOP,
            agent=agent(bad_tool_args),
        ),
        [bad],
    )
    assert r.errors and "AP1" in r.errors[0]


def test_db_rejection_is_a_tool_error(
    generated: GenerationResult, tmp_path: Path, labels: dict[str, LabeledTicket]
) -> None:
    """On a guarded DB the over-refund trigger fires; the agent sees a ToolError."""
    path = create_sandbox(generated.db_path, tmp_path / "runs", "g", "workflow_v2")
    conn = connect(path)
    try:
        tools = BaselineTools(conn, FixedClock(ANCHOR_NOW), "S02")
        args = {"order_line_id": "O-S02-1", "amount_cny_cents": 999_999, "reason": "x"}
        with pytest.raises(ToolError, match="ledger rejected the write"):
            tools.call("refund", args)
        assert _ledger(conn, "S02") == []
    finally:
        conn.close()
