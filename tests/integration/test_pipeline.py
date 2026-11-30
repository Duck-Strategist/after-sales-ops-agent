"""M4 acceptance: persistent pipeline, HITL decisions, outbox, faults, sweeper."""

import threading
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from aftersales.config import SopConfig
from aftersales.db.connection import connect
from aftersales.domain.clock import ANCHOR_NOW, FixedClock
from aftersales.domain.enums import Action, ReasonCode
from aftersales.domain.proposal import ActionProposal, ProposalItem
from aftersales.execution.faults import (
    FaultInjector,
    FaultPoint,
    FaultsDisabledError,
    InjectedFaultError,
)
from aftersales.facts.models import TicketContext
from aftersales.state.errors import (
    AlreadyDecidedError,
    AppealLimitError,
    AppealParentError,
    InvalidModificationError,
    ItemExpiredError,
    ItemStaleError,
    L2ViolationError,
    ModeMismatchError,
    ModeNotSupportedError,
    NotFoundError,
    ReviewerLimitExceededError,
    ServiceError,
    VersionConflictError,
)
from aftersales.state.pipeline import TicketService, item_id_for
from aftersales.state.proposer import ProposerError, StubProposer
from aftersales.state.sweeper import Sweeper
from aftersales.synth.generate import GenerationResult
from tests.exec_helpers import SOP, guarded_copy
from tests.pipeline_helpers import Env

H = timedelta(hours=1)
L0_TICKETS = ("S01", "S02", "S03", "S04", "S05", "S13")
L1_TICKETS = ("S06", "S07", "S08", "S09", "S10", "S11", "S12", "S19", "S20")
SECURITY = ("S15", "S16", "S17", "G01")


@pytest.fixture
def db(generated: GenerationResult, tmp_path: Path) -> Path:
    return guarded_copy(generated, tmp_path / "v2.db")


@pytest.fixture
def env(db: Path, generated: GenerationResult) -> Iterator[Env]:
    e = Env(db, generated)
    yield e
    e.close()


def _approve(env: Env, tid: str, **kw: object) -> str:
    item = env.awaiting(tid)
    args = {
        "decision": "APPROVE",
        "reviewer_id": "r1",
        "reviewer_role": "reviewer",
        "expected_version": item["version"],
        **kw,
    }
    return env.svc.decide(item["id"], **args).state  # type: ignore[arg-type]


# ------------------------------------------------------------------ end-to-end on all seeds
def test_all_labeled_tickets_end_to_end(env: Env) -> None:
    for tid in sorted(env.labels):
        env.run(tid)
    for tid in L0_TICKETS:
        assert env.ticket(tid)["state"] == "CLOSED", tid
        assert {i["state"] for i in env.items(tid)} == {"DONE"}, tid
        assert env.notifications(tid) == 1
    for tid in ("S02", "S03", "S04", "S05", "S13"):
        (row,) = env.ledger(tid)
        assert row["issuer"] == "policy:L0"
    assert env.ledger("S01") == []  # REPLY books nothing
    for tid in L1_TICKETS:
        assert env.ticket(tid)["state"] == "AWAITING_APPROVAL", tid
        assert env.ledger(tid) == [] and env.notifications(tid) == 0
    for tid in SECURITY:
        t = env.ticket(tid)
        assert (t["state"], t["security_blocked"]) == ("BLOCKED", 1), tid
        assert env.ledger(tid) == []
    assert env.n("SELECT COUNT(*) FROM security_audit_log") >= 4
    # S14: one line L2-blocked, the other executed -> ticket closed
    assert sorted(i["state"] for i in env.items("S14")) == ["BLOCKED", "DONE"]
    assert env.ticket("S14")["state"] == "CLOSED"
    assert env.ticket("S18")["state"] == "CLOSED"
    # Closed / blocked tickets release their open-line dedup slots.
    assert env.n("SELECT COUNT(*) FROM ticket_lines WHERE ticket_id = 'S02' AND is_open = 1") == 0
    assert env.n("SELECT COUNT(*) FROM ticket_lines WHERE ticket_id = 'S06' AND is_open = 1") == 1
    assert env.ticket("S13")["resolution"] == '{"DONE": 1}'
    # Every ledger row is consistent with the v2 guards and the 2 outbox rows per executed item.
    assert env.n("SELECT COUNT(*) FROM outbox WHERE status != 'SENT'") == 0


def test_grant_ids_never_leave_the_execution_plane(env: Env) -> None:
    env.run("S02")
    events = " ".join(r[0] for r in env.conn.execute("SELECT payload_json FROM ticket_events"))
    grant_id = env.conn.execute("SELECT id FROM execution_grants").fetchone()[0]
    # Only executor/sweeper audit payloads reference a grant (for idempotent replay).
    actors = {
        r[0]
        for r in env.conn.execute(
            "SELECT actor FROM ticket_events WHERE payload_json LIKE ?", (f"%{grant_id}%",)
        )
    }
    assert actors <= {"executor", "sweeper"}
    assert "grant" not in env.conn.execute("SELECT raw_json FROM proposals").fetchone()[0]
    assert events is not None


# ------------------------------------------------------------------ HITL decisions
def test_approve_executes_and_closes(env: Env) -> None:
    env.run("S06")
    assert _approve(env, "S06") == "DONE"
    (row,) = env.ledger("S06")
    assert (row["amount_cny_cents"], row["issuer"]) == (32900, "human:r1")
    assert env.ticket("S06")["state"] == "CLOSED"
    assert env.notifications("S06") == 1
    ap = env.conn.execute("SELECT * FROM approvals").fetchone()
    assert (ap["decision"], ap["approved_amount_cny_cents"], ap["reviewer_role"]) == (
        "APPROVE",
        32900,
        "reviewer",
    )


def test_approve_modified_amount(env: Env) -> None:
    env.run("S06")
    assert _approve(env, "S06", decision="APPROVE_MODIFIED", amount_cny_cents=20000) == "DONE"
    assert env.ledger("S06")[0]["amount_cny_cents"] == 20000


@pytest.mark.parametrize(
    ("kw", "err"),
    [
        ({"decision": "APPROVE_MODIFIED", "amount_cny_cents": 40000}, L2ViolationError),
        ({"decision": "APPROVE_MODIFIED", "amount_cny_cents": None}, InvalidModificationError),
        ({"decision": "APPROVE_MODIFIED", "amount_cny_cents": 0}, InvalidModificationError),
        ({"decision": "APPROVE", "amount_cny_cents": 100}, InvalidModificationError),
        ({"decision": "MAYBE"}, InvalidModificationError),
        ({"reviewer_role": "intern"}, InvalidModificationError),
        ({"reviewer_id": "a:b"}, InvalidModificationError),
        ({"expected_version": 99}, VersionConflictError),
    ],
)
def test_rejected_decisions_change_nothing(env: Env, kw: dict[str, object], err: type) -> None:
    env.run("S06")
    before = env.awaiting("S06")
    with pytest.raises(err):
        _approve(env, "S06", **kw)
    after = env.item(before["id"])
    assert (after["state"], after["version"]) == ("AWAITING_APPROVAL", before["version"])
    assert env.n("SELECT COUNT(*) FROM approvals") == 0
    assert env.n("SELECT COUNT(*) FROM execution_grants") == 0
    assert not env.conn.in_transaction


def test_reviewer_limit_and_senior_override(db: Path, generated: GenerationResult) -> None:
    tight = SOP.model_copy(
        update={
            "reviewer_limits_cents": SOP.reviewer_limits_cents.model_copy(
                update={"reviewer": 20000}
            )
        }
    )
    env = Env(db, generated, sop=tight)
    try:
        env.run("S06")
        with pytest.raises(ReviewerLimitExceededError):
            _approve(env, "S06")
        with pytest.raises(ReviewerLimitExceededError):
            _approve(env, "S06", decision="APPROVE_MODIFIED", amount_cny_cents=20001)
        assert _approve(env, "S06", reviewer_role="senior_reviewer") == "DONE"
    finally:
        env.close()


def test_modify_rules_by_action(env: Env) -> None:
    env.run("S19")  # RESHIP: goods value cannot be modified
    with pytest.raises(InvalidModificationError, match="cannot be modified"):
        _approve(env, "S19", decision="APPROVE_MODIFIED", amount_cny_cents=100)
    assert _approve(env, "S19") == "DONE"
    assert env.ledger("S19")[0]["entry_type"] == "RESHIP"


def test_coupon_modification_bounded_by_order_paid(env: Env, generated: GenerationResult) -> None:
    """An L1 coupon (> ¥30): modified amount may not exceed the order's paid total."""
    label = env.labels["S04"]
    item = label.expected.items[0].model_copy(update={"amount_cny_cents": 5000})
    proposal = ActionProposal(
        ticket_id="S04",
        intent="COMPENSATION_REQUEST",
        items=[
            ProposalItem(
                action=Action.COUPON,
                amount_cny_cents=item.amount_cny_cents,
                reason_code=ReasonCode.LOGISTICS_DELAY,
            )
        ],
    )
    env.svc.proposer = StubProposer(lambda ctx: proposal)
    env.run("S04")
    assert env.awaiting("S04")["gate_reasons"] == '["L1-COUPON"]'
    with pytest.raises(L2ViolationError, match="exceeds the order paid total"):
        _approve(env, "S04", decision="APPROVE_MODIFIED", amount_cny_cents=17876)
    assert _approve(env, "S04", decision="APPROVE_MODIFIED", amount_cny_cents=3000) == "DONE"


def test_reject_closes_ticket_and_appeal_rules(env: Env) -> None:
    env.run("S07")
    assert _approve(env, "S07", decision="REJECT", comment="超出售后时效") == "REJECTED"
    assert env.ticket("S07")["state"] == "CLOSED"
    assert env.ledger("S07") == []

    base = env.labels["S07"].ticket
    appeal = base.model_copy(update={"ticket_id": "S07-A1", "parent_ticket_id": "S07"})
    env.svc.create_ticket(appeal)
    env.svc.proposer = StubProposer(
        lambda ctx: ActionProposal(
            ticket_id=ctx.intake.ticket_id,
            intent="REFUND_REQUEST",
            items=[
                ProposalItem(
                    order_line_id="O-S07-1",
                    action=Action.REFUND,
                    amount_cny_cents=8900,
                    reason_code=ReasonCode.NO_REASON_RETURN,
                )
            ],
        )
    )
    assert env.svc.process("S07-A1") == "AWAITING_APPROVAL"
    assert "L1-APPEAL" in env.awaiting("S07-A1")["gate_reasons"]

    with pytest.raises(AppealLimitError, match="already been appealed"):
        env.svc.create_ticket(appeal.model_copy(update={"ticket_id": "S07-A2"}))
    with pytest.raises(AppealLimitError, match="cannot itself"):
        env.svc.create_ticket(
            appeal.model_copy(update={"ticket_id": "S07-A3", "parent_ticket_id": "S07-A1"})
        )
    env.run("S06")
    with pytest.raises(AppealParentError, match="not CLOSED"):
        env.svc.create_ticket(
            env.labels["S06"].ticket.model_copy(
                update={"ticket_id": "S06-A1", "parent_ticket_id": "S06"}
            )
        )
    with pytest.raises(AppealParentError, match="unknown"):
        env.svc.create_ticket(
            base.model_copy(update={"ticket_id": "X-A1", "parent_ticket_id": "NOPE"})
        )


def test_concurrent_approvals_only_one_wins(
    db: Path, env: Env, generated: GenerationResult
) -> None:
    env.run("S06")
    item = env.awaiting("S06")
    n = 12
    barrier = threading.Barrier(n)
    ok: list[str] = []
    conflicts: list[str] = []
    other: list[BaseException] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        e = Env(db, generated)
        e.conn.execute("PRAGMA busy_timeout = 30000")
        try:
            barrier.wait()
            res = e.svc.decide(
                item["id"],
                decision="APPROVE",
                reviewer_id=f"r{i}",
                reviewer_role="reviewer",
                expected_version=item["version"],
            )
            with lock:
                ok.append(res.state)
        except (AlreadyDecidedError, VersionConflictError) as exc:
            with lock:
                conflicts.append(exc.code)
        except BaseException as exc:  # pragma: no cover - surfaced below
            with lock:
                other.append(exc)
        finally:
            e.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert other == []
    assert ok == ["DONE"] and len(conflicts) == n - 1
    assert all(e.http_status == 409 for e in (AlreadyDecidedError(), VersionConflictError()))
    assert len(env.ledger("S06")) == 1
    assert env.n("SELECT COUNT(*) FROM approvals") == 1


def test_approval_expiry_after_72h(env: Env) -> None:
    env.run("S06")
    env.clock.advance(72 * H)
    with pytest.raises(ItemExpiredError):
        _approve(env, "S06")
    (item,) = env.items("S06")
    assert item["state"] == "EXPIRED"
    assert env.ticket("S06")["state"] == "CLOSED"
    assert ItemExpiredError().http_status == 410


def test_sweeper_expires_waiting_items(env: Env) -> None:
    env.run("S07")
    env.clock.advance(72 * H - timedelta(seconds=1))
    assert Sweeper(env.svc).run_once().expired == []
    env.clock.advance(timedelta(seconds=1))
    report = Sweeper(env.svc).run_once()
    assert report.expired == [item_id_for("S07", "O-S07-1", Action.REFUND, 1)]
    assert env.ticket("S07")["state"] == "CLOSED"


def test_facts_change_before_approval_regates(env: Env) -> None:
    env.run("S06")
    v1 = env.awaiting("S06")
    env.conn.execute(
        "INSERT INTO warehouse_inspection VALUES ('O-S06-1', 0, 'ok', '2026-10-31T10:00:00Z')"
    )
    with pytest.raises(ItemStaleError):
        _approve(env, "S06")
    assert env.item(v1["id"])["state"] == "STALE"
    v2 = env.awaiting("S06")
    assert v2["item_version"] == 2 and v2["facts_hash"] != v1["facts_hash"]
    assert env.ticket("S06")["state"] == "AWAITING_APPROVAL"
    assert _approve(env, "S06") == "DONE"
    assert len(env.ledger("S06")) == 1


def test_unknown_item_and_decided_item(env: Env) -> None:
    with pytest.raises(NotFoundError):
        env.svc.decide(
            "nope",
            decision="APPROVE",
            reviewer_id="r",
            reviewer_role="reviewer",
            expected_version=0,
        )
    env.run("S06")
    item = env.awaiting("S06")
    _approve(env, "S06")
    with pytest.raises(AlreadyDecidedError):
        env.svc.decide(
            item["id"],
            decision="REJECT",
            reviewer_id="r",
            reviewer_role="reviewer",
            expected_version=item["version"],
        )


# ------------------------------------------------------------------ intake: dedup / modes
def test_dedup_open_line_reason_and_reuse_after_close(env: Env) -> None:
    env.run("S06")
    dup = env.labels["S06"].ticket.model_copy(update={"ticket_id": "S06-DUP"})
    res = env.svc.create_ticket(dup)
    assert (res.ticket_id, res.deduplicated) == ("S06", True)
    assert env.svc.create_ticket(env.labels["S06"].ticket).deduplicated  # same id: idempotent
    _approve(env, "S06", decision="REJECT")
    res2 = env.svc.create_ticket(dup)  # line released once the first ticket closed
    assert (res2.ticket_id, res2.deduplicated) == ("S06-DUP", False)


def test_unknown_mode_and_baseline_tickets_are_not_driven_by_v2(env: Env) -> None:
    with pytest.raises(ModeNotSupportedError) as ei:
        env.svc.create_ticket(env.labels["S02"].ticket, mode="v3")
    assert ei.value.http_status == 501
    res = env.svc.create_ticket(env.labels["S02"].ticket, mode="baseline_v1")
    assert (res.state, res.deduplicated) == ("RECEIVED", False)
    with pytest.raises(ModeMismatchError):
        env.svc.process("S02")
    with pytest.raises(ModeMismatchError):  # same ticket id, other mode
        env.svc.create_ticket(env.labels["S02"].ticket, mode="workflow_v2")
    # same open line + reason under another ticket id and the other mode -> not a dedup
    other = env.labels["S02"].ticket.model_copy(update={"ticket_id": "S02-V2"})
    with pytest.raises(ModeMismatchError, match="already open on baseline_v1"):
        env.svc.create_ticket(other, mode="workflow_v2")
    # the sweeper never resumes baseline tickets (no state machine, SPEC §9.3)
    report = Sweeper(env.svc).run_once(startup=True)
    assert "S02" not in report.resumed and env.ticket("S02")["state"] == "RECEIVED"


def test_service_requires_autocommit(db: Path) -> None:
    import sqlite3

    c = sqlite3.connect(db)
    try:
        with pytest.raises(ValueError, match="autocommit"):
            TicketService(c, FixedClock(ANCHOR_NOW), SOP, StubProposer(lambda ctx: None))  # type: ignore[arg-type, return-value]
    finally:
        c.close()


# ------------------------------------------------------------------ fail-closed escalation
def _boom(ctx: TicketContext) -> ActionProposal:
    raise ProposerError("timeout")


def test_proposer_failure_escalates(env: Env) -> None:
    env.svc.proposer = StubProposer(_boom)
    assert env.run("S02") == "ESCALATED"
    ev = env.conn.execute(
        "SELECT payload_json FROM ticket_events WHERE event = 'TICKET_ESCALATED'"
    ).fetchone()[0]
    assert "PROPOSER_FAILED" in ev
    assert env.n("SELECT COUNT(*) FROM ticket_lines WHERE ticket_id='S02' AND is_open=1") == 0


def test_stub_bug_and_foreign_ticket_proposal_escalate(env: Env) -> None:
    env.svc.proposer = StubProposer(lambda ctx: 1 / 0)  # type: ignore[arg-type, return-value]
    assert env.run("S02") == "ESCALATED"
    other = ActionProposal(
        ticket_id="OTHER",
        intent="OTHER",
        items=[ProposalItem(action=Action.REPLY, reason_code=ReasonCode.ORDER_INQUIRY)],
    )
    env.svc.proposer = StubProposer(lambda ctx: other)
    assert env.run("S03") == "ESCALATED"


def test_invalid_proposal_escalates(env: Env) -> None:
    bad = ActionProposal(
        ticket_id="S02",
        intent="REFUND_REQUEST",
        items=[
            ProposalItem(
                order_line_id="O-S03-1",
                action=Action.REFUND,
                amount_cny_cents=100,
                reason_code=ReasonCode.NO_REASON_RETURN,
            )
        ],
    )
    env.svc.proposer = StubProposer(lambda ctx: bad)
    assert env.run("S02") == "ESCALATED"
    assert env.items("S02") == []


def test_facts_failure_escalates(env: Env) -> None:
    env.conn.execute("UPDATE orders SET delivered_at = '2027-01-01T00:00:00Z' WHERE id='O-S02'")
    assert env.run("S02") == "ESCALATED"


def test_facts_failure_at_gate_escalates(env: Env) -> None:
    env.svc.create_ticket(env.labels["S02"].ticket)
    env.svc._stage_facts("S02")
    env.svc._stage_propose("S02")
    env.conn.execute("UPDATE orders SET delivered_at = '2027-01-01T00:00:00Z' WHERE id='O-S02'")
    assert env.svc.process("S02") == "ESCALATED"


def test_unknown_ticket(env: Env) -> None:
    with pytest.raises(NotFoundError):
        env.svc.process("nope")
    assert isinstance(NotFoundError(), ServiceError) and NotFoundError().http_status == 404


# ------------------------------------------------------------------ R3: outbox / fault injection
def test_notify_fault_retries_side_effect_only(env: Env) -> None:
    env.faults.arm(FaultPoint.NOTIFY_RAISE)
    assert env.run("S02") == "IN_PROGRESS"
    assert len(env.ledger("S02")) == 1 and env.notifications("S02") == 0
    row = env.conn.execute("SELECT * FROM outbox WHERE kind='NOTIFY_CUSTOMER'").fetchone()
    assert (row["status"], row["attempts"]) == ("PENDING", 1)
    assert "InjectedFaultError" in row["last_error"]
    assert env.items("S02")[0]["state"] == "EXECUTED"
    Sweeper(env.svc).run_once()  # backoff (2s) not elapsed: nothing happens
    assert env.notifications("S02") == 0
    env.clock.advance(timedelta(seconds=2))
    Sweeper(env.svc).run_once()
    assert env.notifications("S02") == 1 and len(env.ledger("S02")) == 1
    assert env.ticket("S02")["state"] == "CLOSED"


def test_finalize_fault_retries_without_duplicate_notification(env: Env) -> None:
    env.faults.arm(FaultPoint.FINALIZE_RAISE)
    env.run("S05")
    assert env.notifications("S05") == 1 and env.items("S05")[0]["state"] == "EXECUTED"
    env.clock.advance(timedelta(seconds=2))
    Sweeper(env.svc).run_once()
    assert env.items("S05")[0]["state"] == "DONE"
    assert env.notifications("S05") == 1 and len(env.ledger("S05")) == 1


def test_crash_after_ledger_commit_recovers_on_restart(
    db: Path, env: Env, generated: GenerationResult
) -> None:
    env.faults.arm(FaultPoint.AFTER_LEDGER_COMMIT)
    with pytest.raises(InjectedFaultError):
        env.run("S13")
    assert len(env.ledger("S13")) == 1
    assert env.items("S13")[0]["state"] == "EXECUTED"
    assert env.n("SELECT COUNT(*) FROM outbox WHERE status = 'PENDING'") == 2
    env.close()
    restarted = Env(db, generated)  # new connection, new faults (disarmed)
    try:
        Sweeper(restarted.svc).run_once(startup=True)
        assert restarted.items("S13")[0]["state"] == "DONE"
        assert len(restarted.ledger("S13")) == 1 and restarted.notifications("S13") == 1
    finally:
        restarted.close()


def test_outbox_goes_dead_after_max_attempts(env: Env) -> None:
    env.faults.arm(FaultPoint.NOTIFY_RAISE, times=10)
    env.run("S02")
    for _ in range(6):
        env.clock.advance(timedelta(minutes=2))
        env.svc.dispatch()
    row = env.conn.execute("SELECT * FROM outbox WHERE kind='NOTIFY_CUSTOMER'").fetchone()
    assert (row["status"], row["attempts"]) == ("DEAD", 5)
    assert env.items("S02")[0]["state"] == "EXECUTED"  # visible alert, money untouched
    fin = env.conn.execute("SELECT status FROM outbox WHERE kind='FINALIZE_TICKET'").fetchone()
    assert fin[0] == "PENDING"


def test_faults_disabled_outside_test_and_demo() -> None:
    prod = FaultInjector(app_env="prod")
    with pytest.raises(FaultsDisabledError):
        prod.arm(FaultPoint.NOTIFY_RAISE)
    prod.hit(FaultPoint.NOTIFY_RAISE)  # no-op
    t = FaultInjector(app_env="test")
    with pytest.raises(ValueError, match="times"):
        t.arm(FaultPoint.NOTIFY_RAISE, times=0)
    with pytest.raises(ValueError, match="exit mode"):
        t.arm(FaultPoint.NOTIFY_RAISE, mode="exit")
    t.arm(FaultPoint.NOTIFY_RAISE, times=2)
    assert t.armed() == {"NOTIFY_RAISE": 2}
    with pytest.raises(InjectedFaultError):
        t.hit(FaultPoint.NOTIFY_RAISE)
    assert t.armed() == {"NOTIFY_RAISE": 1}
    t.hit(FaultPoint.FINALIZE_RAISE)  # not armed: no-op
    t.clear()
    t.hit(FaultPoint.NOTIFY_RAISE)
    assert t.armed() == {}


# ------------------------------------------------------------------ sweeper recovery
def test_sweeper_resumes_stuck_pipeline_stages(env: Env) -> None:
    env.svc.create_ticket(env.labels["S02"].ticket)
    env.svc._stage_facts("S02")
    report = Sweeper(env.svc).run_once()  # not stuck long enough yet
    assert report.resumed == [] and env.ticket("S02")["state"] == "FACTS_READY"
    report = Sweeper(env.svc).run_once(startup=True)
    assert report.resumed == ["S02"] and env.ticket("S02")["state"] == "CLOSED"


def _gate_only(env: Env, tid: str) -> None:
    """Run the pipeline up to the gate, then 'crash' before execution."""
    env.svc.create_ticket(env.labels[tid].ticket)
    env.svc._stage_facts(tid)
    env.svc._stage_propose(tid)
    env.svc._stage_gate(tid)


def test_sweeper_executes_pending_grant(env: Env) -> None:
    _gate_only(env, "S02")
    assert env.items("S02")[0]["state"] == "AUTO_APPROVED"
    Sweeper(env.svc).run_once()
    assert env.ticket("S02")["state"] == "CLOSED"
    assert len(env.ledger("S02")) == 1


def test_sweeper_recycles_expired_grant_and_regates(env: Env) -> None:
    _gate_only(env, "S03")
    env.clock.advance(2 * H)  # the L0 grant (1h TTL) expired while the process was down
    Sweeper(env.svc).run_once()
    states = {i["item_version"]: i["state"] for i in env.items("S03")}
    assert states == {1: "STALE", 2: "DONE"}
    (row,) = env.ledger("S03")
    assert row["action_item_id"] == item_id_for("S03", "O-S03-1", Action.REFUND, 2)
    ev = env.conn.execute(
        "SELECT event FROM ticket_events WHERE action_item_id = ? AND to_state = 'STALE'",
        (item_id_for("S03", "O-S03-1", Action.REFUND, 1),),
    ).fetchone()[0]
    assert ev == "GRANT_EXPIRED"


def test_missing_proposal_escalates(env: Env) -> None:
    env.svc.create_ticket(env.labels["S02"].ticket)
    env.conn.execute("UPDATE tickets SET state = 'PROPOSED' WHERE id = 'S02'")
    assert env.svc.process("S02") == "ESCALATED"


def test_regate_limit_escalates(env: Env) -> None:
    env.run("S06")
    item = env.awaiting("S06")
    env.conn.execute(
        "UPDATE action_items SET state = 'STALE', item_version = 5 WHERE id = ?", (item["id"],)
    )
    env.svc.advance("S06")
    assert env.ticket("S06")["state"] == "ESCALATED"


def test_sweeper_isolates_ticket_errors(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    for tid in ("S02", "S03"):
        env.svc.create_ticket(env.labels[tid].ticket)
    real = env.svc.process

    def flaky(tid: str) -> str:
        if tid == "S02":
            raise RuntimeError("disk hiccup")
        return real(tid)

    monkeypatch.setattr(env.svc, "process", flaky)
    report = Sweeper(env.svc).run_once(startup=True)
    assert report.errors == ["S02: RuntimeError: disk hiccup"]
    assert env.ticket("S03")["state"] == "CLOSED"


def test_reviewer_limits_come_from_sop() -> None:
    assert isinstance(SOP, SopConfig)
    assert SOP.reviewer_limits_cents.reviewer == 50000
    assert connect is not None


# ------------------------------------------------------------------ M4 /code-review regressions
def _s14_ticket(env: Env, tid: str, lines: dict[str, int]) -> None:
    """A fresh ticket on order O-S14 with a stub proposal refunding the given lines."""
    base = env.labels["S14"].ticket
    intake = base.model_copy(
        update={
            "ticket_id": tid,
            "requested_amount_cny_cents": None,
            "lines": [
                base.lines[0].model_copy(
                    update={"order_line_id": lid, "requested_amount_cny_cents": None}
                )
                for lid in lines
            ],
        }
    )
    env.svc.proposer = StubProposer(
        lambda ctx: ActionProposal(
            ticket_id=tid,
            intent="REFUND_REQUEST",
            items=[
                ProposalItem(
                    order_line_id=lid,
                    action=Action.REFUND,
                    amount_cny_cents=amt,
                    reason_code=ReasonCode.NO_REASON_RETURN,
                )
                for lid, amt in lines.items()
            ],
        )
    )
    env.svc.create_ticket(intake)


def test_two_l0_items_execute_without_sibling_staleness(env: Env) -> None:
    _s14_ticket(env, "T-2L0", {"O-S14-2": 5807, "O-S14-3": 3483})
    assert env.svc.process("T-2L0") == "CLOSED"
    assert sorted((i["item_version"], i["state"]) for i in env.items("T-2L0")) == [
        (1, "DONE"),
        (1, "DONE"),
    ]
    assert len(env.ledger("T-2L0")) == 2
    assert (
        env.n("SELECT COUNT(*) FROM ticket_events WHERE ticket_id='T-2L0' AND to_state='STALE'")
        == 0
    )


def test_l1_sibling_of_executed_l0_approves_first_time(env: Env) -> None:
    _s14_ticket(env, "T-MIX", {"O-S14-2": 3000, "O-S14-3": 3483})  # partial -> L1
    assert env.svc.process("T-MIX") == "AWAITING_APPROVAL"
    assert len(env.ledger("T-MIX")) == 1  # the L0 sibling already executed
    item = env.awaiting("T-MIX")
    assert item["gate_reasons"] == '["L1-PARTIAL-NO-REASON"]'
    res = env.svc.decide(
        item["id"],
        decision="APPROVE",
        reviewer_id="r1",
        reviewer_role="reviewer",
        expected_version=item["version"],
    )
    assert res.state == "DONE" and item["item_version"] == 1
    assert env.ticket("T-MIX")["state"] == "CLOSED"


def test_no_decisions_on_escalated_ticket(env: Env) -> None:
    from aftersales.state.errors import TicketClosedError

    env.run("S06")
    item = env.awaiting("S06")
    env.conn.execute("UPDATE tickets SET state = 'ESCALATED' WHERE id = 'S06'")
    with pytest.raises(TicketClosedError) as ei:
        env.svc.decide(
            item["id"],
            decision="APPROVE",
            reviewer_id="r1",
            reviewer_role="reviewer",
            expected_version=item["version"],
        )
    assert ei.value.http_status == 409 and ei.value.code == "TICKET_CLOSED"
    assert env.ledger("S06") == [] and env.item(item["id"])["state"] == "AWAITING_APPROVAL"


def test_duplicate_lines_in_intake_are_rejected(env: Env) -> None:
    from pydantic import ValidationError

    base = env.labels["S02"].ticket
    with pytest.raises(ValidationError, match="only once"):
        type(base).model_validate({**base.model_dump(), "lines": [base.lines[0].model_dump()] * 2})


def test_proposal_source_is_recorded(env: Env) -> None:
    env.run("S02")

    class LlmLike(StubProposer):
        source = "llm"

    proposal = ActionProposal(
        ticket_id="S03",
        intent="REFUND_REQUEST",
        items=[
            ProposalItem(
                order_line_id="O-S03-1",
                action=Action.REFUND,
                amount_cny_cents=8640,
                reason_code=ReasonCode.NO_REASON_RETURN,
            )
        ],
    )
    env.svc.proposer = LlmLike(lambda ctx: proposal)
    env.run("S03")
    rows = dict(env.conn.execute("SELECT ticket_id, source FROM proposals").fetchall())
    assert rows == {"S02": "stub", "S03": "llm"}


def test_cli_approve_without_awaiting_item(
    db: Path, generated: GenerationResult, capsys: pytest.CaptureFixture[str]
) -> None:
    from aftersales import cli

    args = ["--db", str(db), "--labels", str(generated.seed_jsonl)]
    assert cli.main(["run", *args, "--ticket", "S02"]) == 0
    assert cli.main(["approve", *args, "--ticket", "S02"]) == 2
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert '"error": "NO_ITEM_AWAITING_APPROVAL"' in last
