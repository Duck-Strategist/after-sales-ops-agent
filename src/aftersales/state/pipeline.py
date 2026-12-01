"""TicketService: intake -> facts -> proposal -> gate -> HITL -> execution (SPEC §6).

Each pipeline stage commits in its own BEGIN IMMEDIATE transaction and advances the
ticket state, so a crash at any point resumes from the last committed stage (the
sweeper calls `process` again). The proposer runs OUTSIDE any transaction.
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta

from pydantic import ValidationError

from aftersales.config import SopConfig
from aftersales.domain.clock import Clock, parse_iso, to_iso
from aftersales.domain.enums import Action, GateLevel
from aftersales.domain.proposal import ActionProposal, LLMCallRecord, ProposalItem
from aftersales.domain.tickets import TicketIntake
from aftersales.execution import grants
from aftersales.execution.errors import ExecutionError, GrantExpiredError
from aftersales.execution.executor import ExecutionResult, Executor, Outcome
from aftersales.execution.faults import NO_FAULTS, FaultInjector
from aftersales.facts.collector import (
    FactsCollector,
    FactsError,
    load_ticket_intake,
    reference_problems,
)
from aftersales.facts.models import TicketContext, TrustedFacts
from aftersales.policy.engine import (
    GateDecision,
    ProposalValidationError,
    business_l2,
    evaluate_ticket,
)
from aftersales.security.detector import (
    SecurityVerdict,
    scan,
    verify_llm_signal,
    with_llm_signal,
)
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
    TicketClosedError,
    UnknownReferenceError,
    VersionConflictError,
)
from aftersales.state.machine import TICKET_TERMINAL, ItemEvent, ItemState, TicketState
from aftersales.state.outbox import DispatchReport, OutboxDispatcher
from aftersales.state.proposer import Proposer, ProposerError
from aftersales.state.repo import (
    current_items,
    insert_event,
    recompute_ticket,
    set_ticket_state,
    transition_item,
)

MAX_ITEM_VERSIONS = 5
MODES = ("workflow_v2", "baseline_v1")
REVIEWER_ROLES = ("reviewer", "senior_reviewer")
_GATE_EVENT = {
    GateLevel.L0: ItemEvent.GATE_L0,
    GateLevel.L1: ItemEvent.GATE_L1,
    GateLevel.L2: ItemEvent.GATE_L2,
}


@dataclass(frozen=True)
class CreateResult:
    ticket_id: str
    state: str
    deduplicated: bool


@dataclass(frozen=True)
class DecisionResult:
    action_item_id: str
    state: str
    execution: ExecutionResult | None = None


def item_id_for(ticket_id: str, line: str | None, action: Action, version: int) -> str:
    return f"{ticket_id}:{line or '-'}:{action.value}:v{version}"


class TicketService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        clock: Clock,
        sop: SopConfig,
        proposer: Proposer,
        faults: FaultInjector = NO_FAULTS,
    ) -> None:
        if conn.isolation_level is not None:
            raise ValueError("TicketService requires an autocommit connection")
        self.conn = conn
        self.clock = clock
        self.sop = sop
        self.proposer = proposer
        self.faults = faults

    # ================================================================== helpers
    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def _ticket(self, ticket_id: str) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"ticket {ticket_id}")
        return row

    def _item(self, item_id: str) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM action_items WHERE id = ?", (item_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"action item {item_id}")
        return row

    def _collect(self, ticket_id: str) -> TicketContext:
        intake = load_ticket_intake(self.conn, ticket_id)
        return FactsCollector(self.conn, self.clock, self.sop).collect(intake)

    def _escalate(self, ticket: sqlite3.Row, reason: str) -> None:
        set_ticket_state(
            self.conn,
            ticket,
            TicketState.ESCALATED,
            actor="system",
            now=self.clock.now(),
            payload={"reason": reason[:500]},
        )

    def _executor(self) -> Executor:
        return Executor(self.conn, self.clock, self.sop, self.faults)

    # ================================================================== intake
    def create_ticket(self, intake: TicketIntake, mode: str = "workflow_v2") -> CreateResult:
        # Intake is shared by both modes (SPEC §9.2: identical ticket input); only
        # workflow_v2 tickets are then driven by this service, baseline_v1 by baseline/.
        if mode not in MODES:
            raise ModeNotSupportedError(f"unknown mode {mode}")
        now = self.clock.now()
        try:
            with self._tx() as conn:
                existing = conn.execute(
                    "SELECT id, state, mode FROM tickets WHERE id = ?", (intake.ticket_id,)
                ).fetchone()
                if existing is not None:
                    if existing["mode"] != mode:
                        raise ModeMismatchError(f"ticket was created as {existing['mode']}")
                    return CreateResult(existing["id"], existing["state"], True)
                problems = reference_problems(conn, intake)
                if problems:  # typed 422 instead of a FOREIGN KEY 500
                    raise UnknownReferenceError(", ".join(problems))
                if intake.parent_ticket_id is not None:
                    self._check_appeal(intake.parent_ticket_id)
                conn.execute(
                    "INSERT INTO tickets (id, customer_id, order_id, channel, mode,"
                    " intake_reason_code, requested_amount_cny_cents, body_text, state,"
                    " parent_ticket_id, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        intake.ticket_id,
                        intake.customer_id,
                        intake.order_id,
                        intake.channel.value,
                        mode,
                        intake.intake_reason_code.value,
                        intake.requested_amount_cny_cents,
                        intake.body_text,
                        TicketState.RECEIVED.value,
                        intake.parent_ticket_id,
                        to_iso(now),
                        to_iso(now),
                    ),
                )
                for tl in intake.lines:
                    conn.execute(
                        "INSERT INTO ticket_lines (ticket_id, order_line_id, reason_code,"
                        " requested_amount_cny_cents, is_open) VALUES (?,?,?,?,1)",
                        (
                            intake.ticket_id,
                            tl.order_line_id,
                            tl.reason_code.value,
                            tl.requested_amount_cny_cents,
                        ),
                    )
                insert_event(
                    conn,
                    ticket_id=intake.ticket_id,
                    event="TICKET_RECEIVED",
                    actor="intake",
                    now=now,
                    to_state=TicketState.RECEIVED.value,
                )
        except sqlite3.IntegrityError as exc:
            if "ticket_lines.reason_code" not in str(exc):
                raise
            dup = self._open_duplicate(intake)
            if dup is None:  # pragma: no cover - the index only fires for an open duplicate
                raise
            if dup["mode"] != mode:
                raise ModeMismatchError(
                    f"line already open on {dup['mode']} ticket {dup['id']}"
                ) from exc
            return CreateResult(dup["id"], dup["state"], True)
        return CreateResult(intake.ticket_id, TicketState.RECEIVED.value, False)

    def _open_duplicate(self, intake: TicketIntake) -> sqlite3.Row | None:
        for tl in intake.lines:
            row: sqlite3.Row | None = self.conn.execute(
                "SELECT t.id, t.state, t.mode FROM ticket_lines l"
                " JOIN tickets t ON t.id = l.ticket_id"
                " WHERE l.order_line_id = ? AND l.reason_code = ? AND l.is_open = 1",
                (tl.order_line_id, tl.reason_code.value),
            ).fetchone()
            if row is not None:
                return row
        return None

    def _check_appeal(self, parent_id: str) -> None:
        """SPEC §6.4: one appeal per root ticket; the parent must be closed."""
        parent = self.conn.execute(
            "SELECT id, state, parent_ticket_id FROM tickets WHERE id = ?", (parent_id,)
        ).fetchone()
        if parent is None:
            raise AppealParentError(f"unknown parent ticket {parent_id}")
        if parent["parent_ticket_id"] is not None:
            raise AppealLimitError("an appeal cannot itself be appealed")
        if parent["state"] != TicketState.CLOSED.value:
            raise AppealParentError(f"parent ticket is {parent['state']}, not CLOSED")
        siblings = self.conn.execute(
            "SELECT COUNT(*) FROM tickets WHERE parent_ticket_id = ?", (parent_id,)
        ).fetchone()[0]
        if siblings >= self.sop.appeals.max_appeals_per_root_ticket:
            raise AppealLimitError(f"ticket {parent_id} has already been appealed")

    # ================================================================== pipeline
    def process(self, ticket_id: str) -> str:
        """Drive the ticket as far as possible; safe to call again after any crash."""
        mode = self._ticket(ticket_id)["mode"]
        if mode != "workflow_v2":
            raise ModeMismatchError(f"ticket {ticket_id} is a {mode} ticket")
        for _ in range(4):
            state = TicketState(self._ticket(ticket_id)["state"])
            if state is TicketState.RECEIVED:
                self._stage_facts(ticket_id)
            elif state is TicketState.FACTS_READY:
                self._stage_propose(ticket_id)
            elif state is TicketState.PROPOSED:
                self._stage_gate(ticket_id)
            else:
                break
        self.advance(ticket_id)
        return str(self._ticket(ticket_id)["state"])

    def _stage_facts(self, ticket_id: str) -> None:
        with self._tx() as conn:
            ticket = self._ticket(ticket_id)
            if ticket["state"] != TicketState.RECEIVED.value:  # pragma: no cover - raced
                return
            try:
                ctx = self._collect(ticket_id)
            except (FactsError, ValidationError) as exc:
                self._escalate(ticket, f"FACTS_UNAVAILABLE: {exc}")
                return
            fh = ctx.facts.facts_hash()
            conn.execute(
                "INSERT OR IGNORE INTO facts_snapshots VALUES (?,?,?,?)",
                (ticket_id, fh, ctx.facts.canonical_json(), to_iso(self.clock.now())),
            )
            set_ticket_state(
                conn,
                ticket,
                TicketState.FACTS_READY,
                actor="facts",
                now=self.clock.now(),
                extra_sql=", facts_hash = ?",
                extra_args=(fh,),
            )

    def _stage_propose(self, ticket_id: str) -> None:
        error: str | None = None
        proposal: ActionProposal | None = None
        trace: list[LLMCallRecord] = []
        try:
            ctx = self._collect(ticket_id)
        except (FactsError, ValidationError) as exc:
            error = f"FACTS_UNAVAILABLE: {type(exc).__name__}: {exc}"
        else:
            try:
                proposal = self.proposer.propose(ctx, trace)  # outside any transaction
                if proposal.ticket_id != ticket_id:
                    raise ProposerError("proposal is for another ticket")
            except Exception as exc:  # any proposer/LLM failure fails closed (CLAUDE.md §5.8)
                proposal = None
                error = f"PROPOSER_FAILED: {type(exc).__name__}: {exc}"
        if trace:  # billed attempts are recorded whatever happens to the ticket next
            with self._tx():
                self._record_llm_calls(self._ticket(ticket_id), trace)
        with self._tx() as conn:
            ticket = self._ticket(ticket_id)
            if ticket["state"] != TicketState.FACTS_READY.value:  # raced: another worker won
                return
            if error is not None or proposal is None:
                self._escalate(ticket, error or "PROPOSER_FAILED")
                return
            raw = proposal.model_dump_json()
            conn.execute(
                "INSERT INTO proposals (id, ticket_id, source, raw_json, proposal_hash,"
                " created_at) VALUES (?,?,?,?,?,?)",
                (
                    f"P-{ticket_id}",
                    ticket_id,
                    self.proposer.source,
                    raw,
                    _sha(raw),
                    to_iso(self.clock.now()),
                ),
            )
            set_ticket_state(
                conn, ticket, TicketState.PROPOSED, actor="proposer", now=self.clock.now()
            )

    def _record_llm_calls(self, ticket: sqlite3.Row, trace: list[LLMCallRecord]) -> None:
        """SPEC §8.1: one llm_calls row per attempt (failed attempts included)."""
        now = to_iso(self.clock.now())
        for c in trace:
            self.conn.execute(
                "INSERT INTO llm_calls (ticket_id, mode, model, prompt_tokens,"
                " prompt_cache_hit_tokens, prompt_cache_miss_tokens, completion_tokens,"
                " cost_cny_micros, latency_ms, error, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ticket["id"],
                    ticket["mode"],
                    c.model,
                    c.prompt_tokens,
                    c.prompt_cache_hit_tokens,
                    c.prompt_cache_miss_tokens,
                    c.completion_tokens,
                    c.cost_cny_micros,
                    c.latency_ms,
                    c.error,
                    now,
                ),
            )

    @staticmethod
    def _verdict(ctx: TicketContext, proposal: ActionProposal) -> SecurityVerdict:
        """SPEC §8.4.3: deterministic rules OR a verified LLM injection category."""
        body, note = ctx.untrusted.body_text, ctx.untrusted.carrier_note
        rs = proposal.risk_signals
        signal = verify_llm_signal(rs.injection_category, rs.injection_evidence, body, note)
        return with_llm_signal(scan(body, note), signal)

    def _load_proposal(self, ticket_id: str) -> ActionProposal:
        row = self.conn.execute(
            "SELECT raw_json FROM proposals WHERE ticket_id = ? ORDER BY created_at DESC LIMIT 1",
            (ticket_id,),
        ).fetchone()
        if row is None:
            raise ProposalValidationError(f"no stored proposal for ticket {ticket_id}")
        return ActionProposal.model_validate_json(row[0])

    def _stage_gate(self, ticket_id: str) -> None:
        now = self.clock.now()
        with self._tx() as conn:
            ticket = self._ticket(ticket_id)
            if ticket["state"] != TicketState.PROPOSED.value:  # pragma: no cover - raced
                return
            try:
                ctx = self._collect(ticket_id)
            except (FactsError, ValidationError) as exc:
                self._escalate(ticket, f"FACTS_UNAVAILABLE: {exc}")
                return
            try:
                proposal = self._load_proposal(ticket_id)
                verdict = self._verdict(ctx, proposal)
                result = evaluate_ticket(
                    ctx, [i.to_proposed_action() for i in proposal.items], verdict, self.sop
                )
            except ProposalValidationError as exc:
                self._escalate(ticket, f"PROPOSAL_INVALID: {exc}")
                return
            self._audit_security(ticket_id, verdict, proposal)
            fh = ctx.facts.facts_hash()
            set_ticket_state(
                conn,
                ticket,
                TicketState.GATED,
                actor="policy",
                now=now,
                extra_sql=", security_blocked = ?, facts_hash = ?",
                extra_args=(int(result.security_blocked), fh),
                payload={
                    "ticket_rules": [r.value for r in result.ticket_rules],
                    "llm_signal": proposal.risk_signals.injection_category.value,
                    "llm_signal_accepted": verdict.llm is not None,
                    "llm_off_platform": proposal.risk_signals.off_platform_request,
                },
            )
            proposal_id = f"P-{ticket_id}"
            for d in result.items:
                self._create_gated_item(ticket_id, proposal_id, d, ctx.facts, version=1)
            recompute_ticket(conn, ticket_id, now)

    def _audit_security(
        self, ticket_id: str, verdict: SecurityVerdict, proposal: ActionProposal
    ) -> None:
        llm_cat = proposal.risk_signals.injection_category.value
        if verdict.llm is not None:  # LLM-only evidence row: no deterministic rule id
            self.conn.execute(
                "INSERT INTO security_audit_log (ticket_id, source_field, rule_ids,"
                " matched_excerpt, llm_signal, created_at) VALUES (?,?,?,?,?,?)",
                (
                    ticket_id,
                    verdict.llm.source_field,
                    "[]",
                    verdict.llm.evidence[:200],
                    verdict.llm.category.value,
                    to_iso(self.clock.now()),
                ),
            )
        for h in verdict.hits:
            self.conn.execute(
                "INSERT INTO security_audit_log (ticket_id, source_field, rule_ids,"
                " matched_excerpt, llm_signal, created_at) VALUES (?,?,?,?,?,?)",
                (
                    ticket_id,
                    h.source_field,
                    json.dumps([h.rule_id]),
                    h.excerpt[:200],
                    llm_cat,
                    to_iso(self.clock.now()),
                ),
            )

    def _create_gated_item(
        self,
        ticket_id: str,
        proposal_id: str,
        d: GateDecision,
        facts: TrustedFacts,
        version: int,
    ) -> str:
        now = self.clock.now()
        iid = item_id_for(ticket_id, d.order_line_id, d.action, version)
        self.conn.execute(
            "INSERT INTO action_items (id, ticket_id, proposal_id, item_version, order_line_id,"
            " action, amount_cny_cents, return_required, gate_level, gate_reasons, state,"
            " facts_hash, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                iid,
                ticket_id,
                proposal_id,
                version,
                d.order_line_id,
                d.action.value,
                d.amount_cny_cents,
                int(d.return_required),
                d.level.value,
                json.dumps([r.value for r in d.rules]),
                ItemState.PROPOSED.value,
                facts.item_hash(d.order_line_id, coupon=d.action is Action.COUPON),
                to_iso(now),
                to_iso(now),
            ),
        )
        item = self._item(iid)
        extra_sql: str = ""
        extra_args: tuple[object, ...] = ()
        if d.level is GateLevel.L1:
            expiry = now + timedelta(hours=self.sop.time.approval_expiry_hours)
            extra_sql = ", awaiting_since = ?, expires_at = ?"
            extra_args = (to_iso(now), to_iso(expiry))
        transition_item(
            self.conn,
            item,
            _GATE_EVENT[d.level],
            actor="policy",
            now=now,
            payload={"rules": [r.value for r in d.rules]},
            extra_sql=extra_sql,
            extra_args=extra_args,
        )
        if d.level is GateLevel.L0:
            grants.issue_l0_grant(self.conn, action_item_id=iid, now=now)
        return iid

    # ================================================================== execution
    def advance(self, ticket_id: str) -> None:
        """Execute ready grants, re-gate STALE items, dispatch side effects."""
        for _ in range(MAX_ITEM_VERSIONS + 1):
            progressed = False
            for item in current_items(self.conn, ticket_id):
                if item["state"] in (ItemState.AUTO_APPROVED, ItemState.APPROVED):
                    progressed |= self._execute_item(item)
                elif item["state"] == ItemState.STALE:
                    progressed |= self._regate(item)
            if not progressed:
                break
        self.dispatch(ticket_id)

    def dispatch(self, ticket_id: str | None = None) -> DispatchReport:
        disp = OutboxDispatcher(self.conn, self.clock, self.faults)
        if ticket_id is None:
            return disp.dispatch_due()
        report = DispatchReport()
        for item in current_items(self.conn, ticket_id):
            r = disp.dispatch_due(item["id"])
            for name in ("sent", "deferred", "failed", "dead"):
                getattr(report, name).extend(getattr(r, name))
        return report

    def _live_grant(self, item_id: str) -> grants.Grant | None:
        row = self.conn.execute(
            "SELECT * FROM execution_grants WHERE action_item_id = ? AND revoked_at IS NULL"
            " AND consumed_at IS NULL",
            (item_id,),
        ).fetchone()
        return None if row is None else grants.Grant.from_row(row)

    def _execute_item(self, item: sqlite3.Row) -> bool:
        grant = self._live_grant(item["id"])
        if grant is None:  # pragma: no cover - executable items always carry a live grant
            return False
        if parse_iso(grant.expires_at) <= self.clock.now():
            self._recycle_expired_grant(item, grant)
            return True
        try:
            self._executor().execute(grant.id)
        except GrantExpiredError:  # pragma: no cover - checked just above
            self._recycle_expired_grant(item, grant)
        return True

    def _recycle_expired_grant(self, item: sqlite3.Row, grant: grants.Grant) -> None:
        """SPEC §6.5 / v0.1.5 ⑤: never auto-renew; STALE + re-gate on fresh facts."""
        now = self.clock.now()
        with self._tx():
            fresh = self._item(item["id"])
            if fresh["state"] not in (ItemState.AUTO_APPROVED, ItemState.APPROVED):
                return  # pragma: no cover - raced
            grants.revoke(self.conn, grant.id, now)
            transition_item(
                self.conn,
                fresh,
                ItemEvent.GRANT_EXPIRED,
                actor="sweeper",
                now=now,
                payload={"grant_id": grant.id},
            )

    def _regate(self, item: sqlite3.Row) -> bool:
        """STALE item -> successor version gated on fresh facts (SPEC §6.2)."""
        version = int(item["item_version"])
        now = self.clock.now()
        with self._tx() as conn:
            ticket = self._ticket(item["ticket_id"])
            if version >= MAX_ITEM_VERSIONS:
                self._escalate(ticket, f"REGATE_LIMIT: {item['id']}")
                return True
            try:
                ctx = self._collect(item["ticket_id"])
            except (FactsError, ValidationError) as exc:
                self._escalate(ticket, f"FACTS_UNAVAILABLE: {exc}")
                return True
            proposal = self._load_proposal(item["ticket_id"])
            match = _match_item(proposal.items, item["order_line_id"], Action(item["action"]))
            verdict = self._verdict(ctx, proposal)
            try:
                result = evaluate_ticket(ctx, [match.to_proposed_action()], verdict, self.sop)
            except ProposalValidationError as exc:  # pragma: no cover - validated at first gate
                self._escalate(ticket, f"PROPOSAL_INVALID: {exc}")
                return True
            self._create_gated_item(
                item["ticket_id"],
                item["proposal_id"],
                result.items[0],
                ctx.facts,
                version=version + 1,
            )
            recompute_ticket(conn, item["ticket_id"], now)
        return True

    # ================================================================== HITL decisions
    def decide(
        self,
        action_item_id: str,
        *,
        decision: str,
        reviewer_id: str,
        reviewer_role: str,
        expected_version: int,
        amount_cny_cents: int | None = None,
        comment: str | None = None,
    ) -> DecisionResult:
        if decision not in ("APPROVE", "APPROVE_MODIFIED", "REJECT"):
            raise InvalidModificationError(f"unknown decision {decision}")
        if reviewer_role not in REVIEWER_ROLES:
            raise InvalidModificationError(f"unknown reviewer role {reviewer_role}")
        if not reviewer_id or ":" in reviewer_id:
            raise InvalidModificationError("invalid reviewer id")

        outcome = self._decide_tx(
            action_item_id,
            decision,
            reviewer_id,
            reviewer_role,
            expected_version,
            amount_cny_cents,
            comment,
        )
        item = self._item(action_item_id)
        if isinstance(outcome, Exception):
            if isinstance(outcome, ItemStaleError):
                self.advance(item["ticket_id"])  # re-gate the stale item right away
            raise outcome
        execution = None
        if item["state"] == ItemState.APPROVED:
            grant = self._live_grant(action_item_id)
            if grant is not None:
                execution = self._executor().execute(grant.id)
        self.advance(item["ticket_id"])
        return DecisionResult(action_item_id, str(self._item(action_item_id)["state"]), execution)

    def _decide_tx(
        self,
        item_id: str,
        decision: str,
        reviewer_id: str,
        role: str,
        expected_version: int,
        amount: int | None,
        comment: str | None,
    ) -> Exception | None:
        """Runs the decision transaction. Errors that must still COMMIT a state change
        (expiry, stale) are returned instead of raised, then raised after commit."""
        now = self.clock.now()
        with self._tx() as conn:
            item = self._item(item_id)
            if item["state"] != ItemState.AWAITING_APPROVAL:
                raise AlreadyDecidedError(f"item is {item['state']}")
            ticket = self._ticket(item["ticket_id"])
            if TicketState(ticket["state"]) in TICKET_TERMINAL:
                # ESCALATED / BLOCKED / CLOSED: automation is over for this ticket; no
                # remaining item may move money (manual handling happens off-system).
                raise TicketClosedError(f"ticket is {ticket['state']}")
            if int(item["version"]) != expected_version:
                raise VersionConflictError(
                    f"expected version {expected_version}, current {item['version']}"
                )
            if item["expires_at"] and parse_iso(item["expires_at"]) <= now:
                transition_item(conn, item, ItemEvent.EXPIRE, actor=f"human:{reviewer_id}", now=now)
                return ItemExpiredError("approval window (72h) has passed")
            ctx = self._collect(item["ticket_id"])
            fresh = ctx.facts.item_hash(
                item["order_line_id"], coupon=item["action"] == Action.COUPON.value
            )
            if fresh != item["facts_hash"]:
                transition_item(
                    conn,
                    item,
                    ItemEvent.FACTS_CHANGED,
                    actor=f"human:{reviewer_id}",
                    now=now,
                    payload={"reason": "facts changed before approval"},
                )
                stale = ItemStaleError("facts changed since gating; the item is being re-gated")
            else:
                stale = None
            if stale is not None:
                return stale

            action = Action(item["action"])
            approved = self._approved_amount(ctx, item, action, decision, role, amount)
            conn.execute(
                "INSERT INTO approvals (id, action_item_id, decision, original_amount_cny_cents,"
                " approved_amount_cny_cents, reviewer_id, reviewer_role, comment, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"AP-{item_id}",
                    item_id,
                    decision,
                    item["amount_cny_cents"],
                    approved,
                    reviewer_id,
                    role,
                    comment,
                    to_iso(now),
                ),
            )
            event = ItemEvent(decision)
            transition_item(
                conn,
                item,
                event,
                actor=f"human:{reviewer_id}",
                now=now,
                payload={"approved_amount_cny_cents": approved, "comment": comment},
            )
            if decision != "REJECT":
                grants.issue_human_grant(
                    conn,
                    action_item_id=item_id,
                    reviewer_id=reviewer_id,
                    approved_amount_cny_cents=approved,
                    now=now,
                )
        return None

    def _approved_amount(
        self,
        ctx: TicketContext,
        item: sqlite3.Row,
        action: Action,
        decision: str,
        role: str,
        amount: int | None,
    ) -> int | None:
        """SPEC §5.6: modified amount ≤ min(remaining, reviewer limit) and re-passes L2."""
        if decision == "REJECT":
            return None
        if decision == "APPROVE_MODIFIED":
            if action not in (Action.REFUND, Action.COUPON):
                raise InvalidModificationError(f"{action} amounts cannot be modified")
            if amount is None or amount <= 0:
                raise InvalidModificationError("a positive amount is required")
            approved: int | None = amount
        else:
            if amount is not None and amount != item["amount_cny_cents"]:
                raise InvalidModificationError("use APPROVE_MODIFIED to change the amount")
            approved = item["amount_cny_cents"]
        line = ctx.facts.line(item["order_line_id"]) if item["order_line_id"] else None
        l2 = [r.value for r in business_l2(ctx, action, line, approved, None)]
        if (
            action is Action.COUPON
            and approved is not None
            and approved > ctx.facts.order.paid_total_cny_cents
        ):
            l2.append("coupon amount exceeds the order paid total")
        if l2:
            raise L2ViolationError(", ".join(l2))
        limit = getattr(self.sop.reviewer_limits_cents, role)
        if action is not Action.REPLY and approved is not None and approved > limit:
            raise ReviewerLimitExceededError(f"{approved} > {role} limit {limit}")
        return approved


def _match_item(items: list[ProposalItem], line: str | None, action: Action) -> ProposalItem:
    for i in items:
        if i.order_line_id == line and i.action is action:
            return i
    if action is Action.RESHIP or action is Action.REFUND:  # pragma: no cover
        raise ProposalValidationError(f"no proposal item for {line}/{action}")
    for i in items:  # lineless COUPON/REPLY may have been proposed with a line
        if i.action is action:
            return i
    raise ProposalValidationError(f"no proposal item for {action}")  # pragma: no cover


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = [
    "CreateResult",
    "DecisionResult",
    "ExecutionError",
    "Outcome",
    "TicketService",
    "item_id_for",
]
