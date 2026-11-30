"""OpenAI-compatible chat client for `deepseek-flash` (SPEC §8.1).

Parameters verified against the official DeepSeek API docs on 2026-11-30 (see SPEC §8.1):
- base_url `https://api.deepseek.com`, model `deepseek-flash`;
- thinking is ON by default -> disabled with `extra_body={"thinking": {"type": "disabled"}}`;
- JSON output: `response_format={"type": "json_object"}` (the prompt must contain "json");
- usage: `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens` / `completion_tokens`.

The client makes exactly one HTTP attempt per call (SDK retries off); retry policy lives in
the proposer so that every attempt is recorded in `llm_calls`.
"""

import os
from dataclasses import dataclass
from typing import Any, Protocol

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
TIMEOUT_SECONDS = 30
MAX_OUTPUT_TOKENS = 2048


class LLMTransportError(Exception):
    """Timeout, connection or API error. Retryable once by the proposer."""


@dataclass(frozen=True)
class ChatUsage:
    prompt_tokens: int
    prompt_cache_hit_tokens: int
    prompt_cache_miss_tokens: int
    completion_tokens: int


@dataclass(frozen=True)
class ChatResponse:
    content: str
    finish_reason: str | None
    usage: ChatUsage | None


class ChatClient(Protocol):
    model: str

    def complete(self, messages: list[dict[str, str]]) -> ChatResponse: ...


@dataclass(frozen=True)
class LLMSettings:
    base_url: str
    api_key: str
    model: str

    @classmethod
    def from_env(cls) -> "LLMSettings":
        key = os.environ.get("LLM_API_KEY", "")
        if not key:
            raise RuntimeError("LLM_API_KEY is not set (put it in .env, see .env.example)")
        return cls(
            base_url=os.environ.get("LLM_BASE_URL") or DEFAULT_BASE_URL,
            api_key=key,
            model=os.environ.get("LLM_MODEL") or DEFAULT_MODEL,
        )

    def __repr__(self) -> str:  # never leak the key into logs
        return f"LLMSettings(base_url={self.base_url!r}, model={self.model!r}, api_key=***)"


def usage_from_payload(usage: Any) -> ChatUsage | None:
    """Read DeepSeek usage fields; missing cache split -> all prompt tokens count as misses
    (the more expensive tier, so cost is never under-reported)."""
    if usage is None:
        return None
    data: dict[str, Any] = usage if isinstance(usage, dict) else usage.model_dump()
    prompt = int(data.get("prompt_tokens") or 0)
    hit = data.get("prompt_cache_hit_tokens")
    miss = data.get("prompt_cache_miss_tokens")
    if hit is None or miss is None:
        hit, miss = 0, prompt
    return ChatUsage(
        prompt_tokens=prompt,
        prompt_cache_hit_tokens=int(hit),
        prompt_cache_miss_tokens=int(miss),
        completion_tokens=int(data.get("completion_tokens") or 0),
    )


class OpenAIChatClient:  # pragma: no cover - real network; exercised by tests/smoke only
    def __init__(self, settings: LLMSettings, *, timeout_seconds: int = TIMEOUT_SECONDS) -> None:
        import openai

        self.model = settings.model
        self._openai = openai
        self._client = openai.OpenAI(
            base_url=settings.base_url,
            api_key=settings.api_key,
            timeout=timeout_seconds,
            max_retries=0,
        )

    def complete(self, messages: list[dict[str, str]]) -> ChatResponse:
        try:
            resp = self._client.chat.completions.create(  # type: ignore[call-overload]
                model=self.model,
                messages=messages,
                temperature=0,
                max_tokens=MAX_OUTPUT_TOKENS,
                response_format={"type": "json_object"},
                extra_body={"thinking": {"type": "disabled"}},
            )
        except self._openai.APIError as exc:  # includes timeout / connection errors
            raise LLMTransportError(f"{type(exc).__name__}: {exc}") from exc
        if not resp.choices:
            raise LLMTransportError("response has no choices")
        choice = resp.choices[0]
        return ChatResponse(
            content=choice.message.content or "",
            finish_reason=choice.finish_reason,
            usage=usage_from_payload(resp.usage),
        )
