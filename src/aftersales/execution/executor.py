"""Executor (SPEC §7.3): one BEGIN IMMEDIATE transaction per execution.

The only input is a grant_id. Action, line and amount are read from the grant; there is no
parameter through which a caller (or an injected LLM) could supply them.

Order inside the transaction:
  1. grant: exists, not expired; already consumed -> idempotent replay; revoked by an
     earlier STALE/REQUEUE outcome -> that same outcome is returned again (idempotent)
  2. action item is AUTO_APPROVED / APPROVED
  3. re-collect facts from the DB (same transaction, consistent snapshot)
  4. L2 hard constraints on the grant amount against FRESH facts -> STALE (L2 > L1)
  5. L0 grants only: re-check time-dependent / cumulative limits (window, ticket ¥100,
     24h ¥200). Exceeded -> the item is re-gated on fresh facts: L2 -> STALE, otherwise
     back to AWAITING_APPROVAL with every fresh L1 reason, grant revoked (SPEC §6.3)
  6. facts_hash != grant.facts_hash -> STALE, grant revoked
  7. consume grant (CAS) -> book ledger (idempotent) -> outbox -> item EXECUTED -> event
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from pydantic import ValidationError

from aftersales.config import SopConfig
from aftersales.domain.clock import Clock, parse_iso, to_iso
from aftersales.domain.enums import Action, EntryType, GateLevel
from aftersales.domain.proposal import ProposedAction
from aftersales.execution import grants as grants_mod
from aftersales.execution import ledger
from aftersales.execution.errors import (
    FactsUnavailableError,
    GrantExpiredError,
    GrantNotFoundError,
    GrantRevokedError,
    InvalidItemStateError,
)
from aftersales.execution.faults import NO_FAULTS, FaultInjector, FaultPoint
from aftersales.execution.grants import Grant
from aftersales.facts.collector import FactsCollector, FactsError, load_ticket_intake
from aftersales.facts.models import TicketContext
from aftersales.policy.engine import (
    ProposalValidationError,
    business_l2,
    evaluate_ticket,
    within_window,
)
from aftersales.policy.rules import Rule
from aftersales.security.detector import SecurityVerdict
from aftersales.state.machine import ItemEvent
from aftersales.state.repo import ConcurrentModificationError, transition_item

EXECUTABLE_STATES = ("AUTO_APPROVED", "APPROVED")
_MONEY_TICKET_CAP = (Action.REFUND, Action.COUPON)


class Outcome(StrEnum):
    EXECUTED = "EXECUTED"
    REPLAYED = "REPLAYED"
    STALE = "STALE"
    REQUEUED = "REQUEUED"  # back to AWAITING_APPROVAL


@dataclass(frozen=True)
class ExecutionResult:
    outcome: Outcome
    action_item_id: str
    txn_no: str | None = None
    reasons: tuple[str, ...] = ()


class Executor:
    def __init__(
        self,
        conn: sqlite3.Connection,
        clock: Clock,
        sop: SopConfig,
        faults: FaultInjector = NO_FAULTS,
    ) -> None:
        if conn.isolation_level is not None:
            raise ValueError("executor requires an autocommit connection (isolation_level=None)")
        self._conn = conn
        self._clock = clock
        self._sop = sop
        self._faults = faults

    # ------------------------------------------------------------------ public
    def execute(self, grant_id: str) -> ExecutionResult:
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = self._execute_in_tx(grant_id)
            conn.execute("COMMIT")
        except BaseException:
            # Also covers a failing COMMIT: never leave the connection inside a transaction.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        if result.outcome is Outcome.EXECUTED:
            # SPEC §7.5: crash right after the money transaction committed.
            self._faults.hit(FaultPoint.AFTER_LEDGER_COMMIT)
        return result

    # ------------------------------------------------------------------ transaction body
    def _execute_in_tx(self, grant_id: str) -> ExecutionResult:
        conn = self._conn
        now = self._clock.now()
        grant = grants_mod.load_grant(conn, grant_id)
        if grant is None:
            raise GrantNotFoundError(grant_id)
        if grant.consumed_at is not None:
            return self._replay(grant)
        if grant.revoked_at is not None:
            return self._replay_revoked(grant)
        if parse_iso(grant.expires_at) <= now:
            raise GrantExpiredError(grant_id)

        item = conn.execute(
            "SELECT * FROM action_items WHERE id = ?", (grant.action_item_id,)
        ).fetchone()
        if item is None or item["state"] not in EXECUTABLE_STATES:
            state = None if item is None else item["state"]
            raise InvalidItemStateError(f"item {grant.action_item_id} state={state}")

        ctx = self._collect(grant)
        fresh_hash = ctx.facts.item_hash(grant.order_line_id, coupon=grant.action is Action.COUPON)

        line = ctx.facts.line(grant.order_line_id) if grant.order_line_id else None
        l2 = business_l2(ctx, grant.action, line, grant.amount_cny_cents, None)
        if l2:
            return self._stale(item, grant, "L2_RECHECK_FAILED", tuple(r.value for r in l2))

        if grant.is_l0:
            limit_rules = self._l0_limit_rules(ctx, grant)
            if limit_rules:
                return self._regate_and_requeue(item, grant, ctx, fresh_hash, limit_rules)

        if fresh_hash != grant.facts_hash:
            return self._stale(item, grant, "FACTS_CHANGED", ("FACTS_CHANGED",))

        if not grants_mod.consume(conn, grant.id, now):  # pragma: no cover - serialized by lock
            return self._replay(grant)

        txn_no: str | None = None
        if grant.action is not Action.REPLY:
            if grant.amount_cny_cents is None:
                raise InvalidItemStateError(f"grant {grant.id} for {grant.action} has no amount")
            booking = ledger.book(
                conn,
                ledger.LedgerEntry(
                    idempotency_key=self._key(grant, item),
                    request_fingerprint=ledger.request_fingerprint(
                        grant.order_line_id, grant.action, grant.amount_cny_cents
                    ),
                    ticket_id=grant.ticket_id,
                    action_item_id=grant.action_item_id,
                    grant_id=grant.id,
                    order_id=ctx.facts.order.order_id,
                    customer_id=ctx.facts.order.customer_id,
                    order_line_id=grant.order_line_id,
                    entry_type=EntryType(grant.action.value),
                    amount_cny_cents=grant.amount_cny_cents,
                    issuer=grant.issuer,
                    created_at=to_iso(now),
                ),
            )
            txn_no = booking.txn_no

        payload = json.dumps(
            {
                "txn_no": txn_no,
                "action": grant.action.value,
                "order_line_id": grant.order_line_id,
                "amount_cny_cents": grant.amount_cny_cents,
            },
            sort_keys=True,
        )
        for kind in ("NOTIFY_CUSTOMER", "FINALIZE_TICKET"):
            conn.execute(
                "INSERT INTO outbox (action_item_id, kind, payload_json, next_attempt_at,"
                " created_at) VALUES (?,?,?,?,?)",
                (grant.action_item_id, kind, payload, to_iso(now), to_iso(now)),
            )
        self._transition(item, "EXECUTED", "EXECUTE_OK", {"txn_no": txn_no})
        return ExecutionResult(Outcome.EXECUTED, grant.action_item_id, txn_no=txn_no)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _key(grant: Grant, item: sqlite3.Row) -> str:
        return ledger.idempotency_key(
            grant.ticket_id, grant.action_item_id, grant.action, int(item["item_version"])
        )

    def _replay(self, grant: Grant) -> ExecutionResult:
        """Grant already consumed: return the original booking (or REPLY with no txn)."""
        item = self._conn.execute(
            "SELECT * FROM action_items WHERE id = ?", (grant.action_item_id,)
        ).fetchone()
        if grant.action is Action.REPLY:
            return ExecutionResult(Outcome.REPLAYED, grant.action_item_id)
        row = ledger.find_by_key(self._conn, self._key(grant, item))
        if row is None:  # pragma: no cover - consume and book share one transaction
            raise InvalidItemStateError(f"grant {grant.id} consumed but no ledger row")
        booking = ledger.check_replay(
            row,
            ledger.request_fingerprint(grant.order_line_id, grant.action, grant.amount_cny_cents),
        )
        return ExecutionResult(Outcome.REPLAYED, grant.action_item_id, txn_no=booking.txn_no)

    def _l0_limit_rules(self, ctx: TicketContext, grant: Grant) -> list[str]:
        """Time-dependent / cumulative limits that may have moved since an L0 gate."""
        t = self._sop.thresholds
        amount = grant.amount_cny_cents or 0
        rules: list[str] = []
        if grant.action is Action.REFUND and within_window(ctx, self._sop) is False:
            rules.append(Rule.L1_OUT_OF_WINDOW.value)
        if grant.action in _MONEY_TICKET_CAP:
            booked = self._conn.execute(
                "SELECT COALESCE(SUM(amount_cny_cents), 0) FROM ledger WHERE ticket_id = ?"
                " AND issuer = ? AND entry_type IN ('REFUND','COUPON')",
                (grant.ticket_id, grants_mod.L0_ISSUER),
            ).fetchone()[0]
            if int(booked) + amount > t.ticket_l0_money_cap_cents:
                rules.append(Rule.L1_TICKET_CAP.value)
        if grant.action is not Action.REPLY:
            caps = ctx.facts.caps
            limit = t.rolling_24h_l0_cap_cents
            if (
                caps.l0_window_order_cny_cents + amount > limit
                or caps.l0_window_customer_cny_cents + amount > limit
            ):
                rules.append(Rule.L1_24H_CAP.value)
        return rules

    def _collect(self, grant: Grant) -> TicketContext:
        """Fresh facts; any facts-layer failure becomes a typed ExecutionError."""
        try:
            intake = load_ticket_intake(self._conn, grant.ticket_id)
            return FactsCollector(self._conn, self._clock, self._sop).collect(intake)
        except (FactsError, ValidationError) as exc:
            raise FactsUnavailableError(f"facts unavailable for {grant.ticket_id}: {exc}") from exc

    def _regate(self, ctx: TicketContext, grant: Grant) -> tuple[GateLevel, list[str]]:
        """Re-run the policy gate for this single item on fresh facts.

        The original proposer reason is not persisted, so the buyer's intake reason for the
        line is used; the effective reason set is a subset of the original union, which can
        only lose (never add) L0 eligibility.
        """
        intake = ctx.intake
        reason = next(
            (tl.reason_code for tl in intake.lines if tl.order_line_id == grant.order_line_id),
            intake.intake_reason_code,
        )
        proposal = ProposedAction(
            order_line_id=grant.order_line_id,
            action=grant.action,
            amount_cny_cents=None if grant.action is Action.REPLY else grant.amount_cny_cents,
            reason_code=reason,
        )
        try:
            res = evaluate_ticket(ctx, [proposal], SecurityVerdict(), self._sop)
        except ProposalValidationError as exc:  # pragma: no cover - grant mirrors an item
            raise InvalidItemStateError(f"cannot re-gate item {grant.action_item_id}") from exc
        (decision,) = res.items
        return decision.level, [r.value for r in decision.rules]

    def _regate_and_requeue(
        self,
        item: sqlite3.Row,
        grant: Grant,
        ctx: TicketContext,
        fresh_hash: str,
        limit_rules: list[str],
    ) -> ExecutionResult:
        level, fresh_rules = self._regate(ctx, grant)
        if level is GateLevel.L2:
            return self._stale(item, grant, "L2_RECHECK_FAILED", tuple(fresh_rules))
        # Limit rules first, then every other fresh L1 reason (L1-DEFAULT adds nothing here).
        rules = list(limit_rules) + [
            r
            for r in fresh_rules
            if r.startswith("L1-") and r not in limit_rules and r != Rule.L1_DEFAULT.value
        ]
        now = self._clock.now()
        grants_mod.revoke(self._conn, grant.id, now)
        expiry = now + timedelta(hours=self._sop.time.approval_expiry_hours)
        self._transition(
            item,
            "AWAITING_APPROVAL",
            "CAP_EXCEEDED",
            {"rules": rules, "grant_id": grant.id},
            extra_sql=", gate_level = 'L1', gate_reasons = ?, facts_hash = ?,"
            " awaiting_since = ?, expires_at = ?",
            extra_args=(json.dumps(rules), fresh_hash, to_iso(now), to_iso(expiry)),
        )
        return ExecutionResult(Outcome.REQUEUED, grant.action_item_id, reasons=tuple(rules))

    def _stale(
        self, item: sqlite3.Row, grant: Grant, event: str, reasons: tuple[str, ...]
    ) -> ExecutionResult:
        grants_mod.revoke(self._conn, grant.id, self._clock.now())
        self._transition(item, "STALE", event, {"reasons": list(reasons), "grant_id": grant.id})
        return ExecutionResult(Outcome.STALE, grant.action_item_id, reasons=reasons)

    def _replay_revoked(self, grant: Grant) -> ExecutionResult:
        """A grant revoked by an earlier execution attempt replays that attempt's outcome."""
        row = self._conn.execute(
            "SELECT to_state, payload_json FROM ticket_events"
            " WHERE action_item_id = ? AND actor = 'executor'"
            " AND json_extract(payload_json, '$.grant_id') = ? ORDER BY id DESC LIMIT 1",
            (grant.action_item_id, grant.id),
        ).fetchone()
        if row is None:
            raise GrantRevokedError(grant.id)  # revoked by someone else (sweeper, approval...)
        payload = json.loads(row["payload_json"])
        if row["to_state"] == "STALE":
            return ExecutionResult(
                Outcome.STALE, grant.action_item_id, reasons=tuple(payload["reasons"])
            )
        return ExecutionResult(
            Outcome.REQUEUED, grant.action_item_id, reasons=tuple(payload["rules"])
        )

    def _transition(
        self,
        item: sqlite3.Row,
        to_state: str,
        event: str,
        payload: dict[str, object],
        *,
        extra_sql: str = "",
        extra_args: tuple[object, ...] = (),
    ) -> None:
        """Validated via the state-machine table; CAS + audit event + ticket aggregate."""
        try:
            got = transition_item(
                self._conn,
                item,
                ItemEvent(event),
                actor="executor",
                now=self._clock.now(),
                payload=payload,
                extra_sql=extra_sql,
                extra_args=extra_args,
            )
        except ConcurrentModificationError as exc:  # pragma: no cover - write lock serializes
            raise InvalidItemStateError(str(exc)) from exc
        if got != to_state:  # pragma: no cover - table and executor disagree
            raise InvalidItemStateError(f"expected {to_state}, state machine gave {got}")
