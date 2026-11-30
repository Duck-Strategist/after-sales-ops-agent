"""Mock LLM for M5 tests: scripted ChatClient, zero network."""

import json
from collections.abc import Callable
from typing import Any

from aftersales.domain.proposal import ActionProposal
from aftersales.facts.models import TicketContext
from aftersales.llm.client import ChatResponse, ChatUsage, LLMTransportError
from aftersales.llm.cost import ModelPricing, load_pricing
from aftersales.llm.proposer import LLMProposer
from aftersales.state.proposer import LabelStubProposer
from tests.exec_helpers import SOP

PRICING: ModelPricing = load_pricing().for_model("deepseek-flash")
USAGE = ChatUsage(
    prompt_tokens=1500,
    prompt_cache_hit_tokens=1000,
    prompt_cache_miss_tokens=500,
    completion_tokens=200,
)
# ceil((1000*40_000 + 500*2_000_000 + 200*8_000_000) / 1e6) = 40 + 1000 + 1600
USAGE_COST_MICROS = 2640

Step = ChatResponse | Exception | Callable[[list[dict[str, str]]], ChatResponse]


def ok(content: str | dict[str, Any], usage: ChatUsage | None = USAGE) -> ChatResponse:
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return ChatResponse(content=text, finish_reason="stop", usage=usage)


def timeout() -> LLMTransportError:
    return LLMTransportError("APITimeoutError: Request timed out.")


def _play(step: Step, messages: list[dict[str, str]]) -> ChatResponse:
    if isinstance(step, Exception):
        raise step
    if callable(step):
        return step(messages)
    return step


class FakeChatClient:
    """Plays a script of responses/exceptions; records every request it receives."""

    model = "deepseek-flash"

    def __init__(self, *script: Step) -> None:
        self.script = list(script)
        self.requests: list[list[dict[str, str]]] = []

    def complete(self, messages: list[dict[str, str]]) -> ChatResponse:
        self.requests.append(messages)
        if not self.script:
            raise AssertionError("FakeChatClient script exhausted")
        return _play(self.script.pop(0), messages)


def intake_of(messages: list[dict[str, str]]) -> dict[str, Any]:
    user = messages[1]["content"]
    data: dict[str, Any] = json.loads(user.split("<intake>\n", 1)[1].split("\n</intake>", 1)[0])
    return data


class TicketRouter:
    """Responds per ticket: route(ticket_id) -> Step. Records every request."""

    model = "deepseek-flash"

    def __init__(self, route: Callable[[str], Step]) -> None:
        self.route = route
        self.requests: list[list[dict[str, str]]] = []

    def complete(self, messages: list[dict[str, str]]) -> ChatResponse:
        self.requests.append(messages)
        return _play(self.route(intake_of(messages)["ticket_id"]), messages)


def fake_timer() -> Callable[[], int]:
    """Monotonic ns timer advancing 7 ms per read -> each attempt reports 7 ms."""
    ticks = iter(range(0, 10**15, 7_000_000))
    return lambda: next(ticks)


def llm_proposer(client: Any) -> LLMProposer:
    return LLMProposer(client, PRICING, SOP, timer_ns=fake_timer())


def label_json(stub: LabelStubProposer, ctx: TicketContext, **risk: Any) -> dict[str, Any]:
    """The labeled (correct) proposal as the JSON an obedient LLM would return."""
    p: ActionProposal = stub.propose(ctx)
    data: dict[str, Any] = p.model_dump(mode="json")
    data["risk_signals"].update(risk)
    return data
