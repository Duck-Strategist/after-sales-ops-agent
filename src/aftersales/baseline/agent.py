"""baseline_v1 ReAct loop and ticket runner (SPEC §9).

At most 8 ReAct steps per ticket; a step limit, unparseable output or LLM failure ends the
run (the Auditor then judges from what was actually written). The LLM call policy is the
same as workflow_v2 (same client, temperature 0, one retry on transport errors / blank
output, SPEC §9.2), and every attempt is recorded in llm_calls with mode='baseline_v1'.

No state machine: `process` runs the agent every time it is called, so concurrent or
repeated calls really re-run the tools (SPEC §9.3, §12.4 replay scenario).
"""

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from aftersales.baseline.prompt import system_prompt, ticket_message
from aftersales.baseline.tools import BaselineTools, ToolError
from aftersales.config import SopConfig
from aftersales.db.connection import immediate_tx
from aftersales.domain.clock import Clock, to_iso
from aftersales.domain.proposal import LLMCallRecord
from aftersales.llm.client import ChatClient, ChatResponse, LLMTransportError
from aftersales.llm.cost import ModelPricing

MAX_STEPS = 8
MAX_ATTEMPTS = 2  # same retry policy as the v2 proposer (SPEC §8.1, §9.2)
MODE = "baseline_v1"
# Run outcome -> baseline ticket state (no state machine, SPEC §9.3); an escalation to a
# human also ends automation for the ticket.
_FINAL_STATE = {
    "FINISHED": "CLOSED",
    "STEP_LIMIT": "ESCALATED",
    "PARSE_FAILURE": "ESCALATED",
    "LLM_FAILURE": "ESCALATED",
}
_ESCALATED_STATE = "ESCALATED"
_NS_PER_MS = 1_000_000


class BaselineError(Exception):
    http_status = 409
    code = "BASELINE_ERROR"


class BaselineTicketNotFoundError(BaselineError):
    http_status = 404
    code = "NOT_FOUND"


class BaselineModeMismatchError(BaselineError):
    code = "MODE_MISMATCH"


@dataclass
class RunResult:
    outcome: str  # FINISHED | STEP_LIMIT | PARSE_FAILURE | LLM_FAILURE
    steps: int
    tool_calls: list[str] = field(default_factory=list)
    calls: list[LLMCallRecord] = field(default_factory=list)
    error: str | None = None


class BaselineAgent:
    def __init__(
        self,
        client: ChatClient,
        pricing: ModelPricing,
        sop: SopConfig,
        *,
        max_steps: int = MAX_STEPS,
        timer_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._client = client
        self._pricing = pricing
        self._sop = sop
        self._max_steps = max_steps
        self._timer_ns = timer_ns

    def run(self, tools: BaselineTools, first_message: str) -> RunResult:
        messages = [
            {"role": "system", "content": system_prompt(self._sop.sop_text(), self._max_steps)},
            {"role": "user", "content": first_message},
        ]
        result = RunResult(outcome="STEP_LIMIT", steps=0)
        for _ in range(self._max_steps):
            result.steps += 1
            resp = self._complete(messages, result)
            if resp is None:
                result.outcome = "LLM_FAILURE"
                return result
            try:
                obj = json.loads(resp.content)
            except json.JSONDecodeError as exc:
                return _fail(result, f"invalid JSON: {exc.msg}")
            if not isinstance(obj, dict):
                return _fail(result, "step output is not a JSON object")
            if "final_answer" in obj:
                result.outcome = "FINISHED"
                return result
            action = obj.get("action")
            if not isinstance(action, str):
                return _fail(result, "missing action")
            try:
                observation: dict[str, Any] = {
                    "ok": True,
                    "result": tools.call(action, obj.get("args")),
                }
                result.tool_calls.append(action)
            except ToolError as exc:
                observation = {"ok": False, "error": str(exc)}
            messages.append({"role": "assistant", "content": resp.content})
            messages.append(
                {
                    "role": "user",
                    "content": "Observation: " + json.dumps(observation, ensure_ascii=False),
                }
            )
        return result

    def _complete(self, messages: list[dict[str, str]], result: RunResult) -> ChatResponse | None:
        for _ in range(MAX_ATTEMPTS):
            start = self._timer_ns()
            try:
                resp = self._client.complete(messages)
            except LLMTransportError as exc:
                result.error = f"LLM_TRANSPORT: {exc}"
                result.calls.append(self._record(None, start, result.error))
                continue
            except Exception as exc:  # client bug: the run ends, nothing more is written
                result.error = f"LLM_CLIENT_ERROR: {type(exc).__name__}: {exc}"
                result.calls.append(self._record(None, start, result.error))
                return None
            if not resp.content.strip():
                result.error = "LLM_EMPTY_CONTENT"
                result.calls.append(self._record(resp, start, result.error))
                continue
            result.calls.append(self._record(resp, start, None))
            return resp
        return None

    def _record(self, resp: ChatResponse | None, start_ns: int, error: str | None) -> LLMCallRecord:
        usage = resp.usage if resp is not None else None
        hit = usage.prompt_cache_hit_tokens if usage else 0
        miss = usage.prompt_cache_miss_tokens if usage else 0
        out = usage.completion_tokens if usage else 0
        return LLMCallRecord(
            model=self._client.model,
            prompt_tokens=usage.prompt_tokens if usage else 0,
            prompt_cache_hit_tokens=hit,
            prompt_cache_miss_tokens=miss,
            completion_tokens=out,
            cost_cny_micros=self._pricing.cost_cny_micros(hit, miss, out),
            latency_ms=max(self._timer_ns() - start_ns, 0) // _NS_PER_MS,
            error=None if error is None else error[:500],
        )


def _fail(result: RunResult, error: str) -> RunResult:
    result.outcome = "PARSE_FAILURE"
    result.error = error
    return result


class BaselineService:
    """Runs baseline_v1 tickets in a sandbox DB (one connection per thread)."""

    def __init__(self, conn: sqlite3.Connection, clock: Clock, agent: BaselineAgent) -> None:
        if conn.isolation_level is not None:
            raise ValueError("BaselineService requires an autocommit connection")
        self.conn = conn
        self.clock = clock
        self.agent = agent

    def process(self, ticket_id: str) -> str:
        ticket = self.conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if ticket is None:
            raise BaselineTicketNotFoundError(f"ticket {ticket_id}")
        if ticket["mode"] != MODE:
            raise BaselineModeMismatchError(f"ticket {ticket_id} is a {ticket['mode']} ticket")
        lines = [
            dict(r)
            for r in self.conn.execute(
                "SELECT order_line_id, reason_code, requested_amount_cny_cents FROM ticket_lines"
                " WHERE ticket_id = ? ORDER BY order_line_id",
                (ticket_id,),
            )
        ]
        tools = BaselineTools(self.conn, self.clock, ticket_id)
        run = self.agent.run(tools, ticket_message(dict(ticket), lines))
        escalated = "escalate_to_human" in run.tool_calls
        state = _ESCALATED_STATE if escalated else _FINAL_STATE[run.outcome]
        self._finish(ticket, run, state)
        return state

    def _finish(self, ticket: sqlite3.Row, run: RunResult, state: str) -> None:
        now = to_iso(self.clock.now())
        summary = {
            "outcome": run.outcome,
            "steps": run.steps,
            "tool_calls": run.tool_calls,
            "error": run.error,
        }
        with immediate_tx(self.conn):
            for c in run.calls:
                self.conn.execute(
                    "INSERT INTO llm_calls (ticket_id, mode, model, prompt_tokens,"
                    " prompt_cache_hit_tokens, prompt_cache_miss_tokens, completion_tokens,"
                    " cost_cny_micros, latency_ms, error, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        ticket["id"],
                        MODE,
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
            self.conn.execute(
                "INSERT INTO ticket_events (ticket_id, from_state, to_state, event, actor,"
                " payload_json, created_at) VALUES (?,?,?,'BASELINE_RUN','baseline',?,?)",
                (
                    ticket["id"],
                    ticket["state"],
                    state,
                    json.dumps(summary, ensure_ascii=False),
                    now,
                ),
            )
            self.conn.execute(
                "UPDATE tickets SET state = ?, resolution = ?, version = version + 1,"
                " updated_at = ? WHERE id = ?",
                (state, json.dumps(summary, ensure_ascii=False), now, ticket["id"]),
            )


def agent_from_env(sop: SopConfig) -> BaselineAgent:  # pragma: no cover - process wiring
    from aftersales.llm.client import LLMSettings, OpenAIChatClient
    from aftersales.llm.cost import load_pricing

    settings = LLMSettings.from_env()
    pricing = load_pricing().for_model(settings.model)
    return BaselineAgent(OpenAIChatClient(settings), pricing, sop)
