"""LLMProposer: facts + untrusted text -> ActionProposal (SPEC §8).

Fail-closed: any transport error, empty/truncated output, invalid JSON or schema violation
raises ProposerError and the pipeline escalates the ticket. Transport errors and blank
content (a documented JSON-mode quirk) are retried once (SPEC §8.1); malformed output is
not retried. Every attempt yields an LLMCallRecord in `trace` for the cost split.
"""

import json
import time
from collections.abc import Callable
from typing import Literal

from pydantic import ValidationError

from aftersales.config import SopConfig
from aftersales.domain.proposal import ActionProposal, LLMCallRecord, ProposerError
from aftersales.facts.models import TicketContext
from aftersales.llm.client import ChatClient, ChatResponse, LLMTransportError
from aftersales.llm.cost import ModelPricing
from aftersales.llm.prompts import build_messages

MAX_ATTEMPTS = 2  # 1 call + 1 retry (SPEC §8.1)
_NS_PER_MS = 1_000_000


class LLMProposer:
    source: Literal["llm", "stub"] = "llm"

    def __init__(
        self,
        client: ChatClient,
        pricing: ModelPricing,
        sop: SopConfig,
        *,
        timer_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._client = client
        self._pricing = pricing
        self._sop = sop
        self._timer_ns = timer_ns

    def propose(
        self, ctx: TicketContext, trace: list[LLMCallRecord] | None = None
    ) -> ActionProposal:
        calls: list[LLMCallRecord] = [] if trace is None else trace
        messages = build_messages(ctx, self._sop.sop_text())
        last_error = "no attempt made"
        for _ in range(MAX_ATTEMPTS):
            start = self._timer_ns()
            try:
                resp = self._client.complete(messages)
            except LLMTransportError as exc:
                last_error = f"LLM_TRANSPORT: {exc}"
                calls.append(self._record(None, start, last_error))
                continue
            except Exception as exc:  # unexpected client bug: still fail closed
                err = f"LLM_CLIENT_ERROR: {type(exc).__name__}: {exc}"
                calls.append(self._record(None, start, err))
                raise ProposerError(err) from exc
            if not resp.content.strip():
                last_error = "LLM_EMPTY_CONTENT"
                calls.append(self._record(resp, start, last_error))
                continue
            try:
                proposal = self._parse(resp)
            except ProposerError as exc:
                calls.append(self._record(resp, start, str(exc)))
                raise
            calls.append(self._record(resp, start, None))
            return proposal
        raise ProposerError(f"LLM failed after {MAX_ATTEMPTS} attempts: {last_error}")

    @staticmethod
    def _parse(resp: ChatResponse) -> ActionProposal:
        if resp.finish_reason == "length":
            raise ProposerError("LLM_TRUNCATED: output hit max_tokens")
        try:
            data = json.loads(resp.content)
        except json.JSONDecodeError as exc:
            raise ProposerError(f"LLM_INVALID_JSON: {exc.msg}") from exc
        try:
            return ActionProposal.model_validate(data)
        except ValidationError as exc:
            raise ProposerError(f"LLM_SCHEMA_INVALID: {exc.error_count()} error(s)") from exc

    def _record(self, resp: ChatResponse | None, start_ns: int, error: str | None) -> LLMCallRecord:
        latency_ms = max(self._timer_ns() - start_ns, 0) // _NS_PER_MS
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
            latency_ms=latency_ms,
            error=None if error is None else error[:500],
        )


def proposer_from_env(sop: SopConfig) -> LLMProposer:  # pragma: no cover - process wiring
    """Build the real proposer from LLM_* env vars and config/pricing.toml."""
    from aftersales.llm.client import LLMSettings, OpenAIChatClient
    from aftersales.llm.cost import load_pricing

    settings = LLMSettings.from_env()
    pricing = load_pricing().for_model(settings.model)  # unknown model -> refuse to start
    return LLMProposer(OpenAIChatClient(settings), pricing, sop)
