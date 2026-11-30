"""Scripted mock LLM for baseline_v1 ReAct tests (zero network)."""

import json
from collections.abc import Callable
from typing import Any

from aftersales.baseline.agent import BaselineAgent
from aftersales.llm.client import ChatResponse
from tests.exec_helpers import SOP
from tests.llm_helpers import PRICING, USAGE, fake_timer

# (ticket, step index, messages) -> step output (dict/str) or an exception to raise
Policy = Callable[[dict[str, Any], int, list[dict[str, str]]], Any]


def ticket_of(messages: list[dict[str, str]]) -> dict[str, Any]:
    first = messages[1]["content"]
    data: dict[str, Any] = json.loads(first.split("\n", 2)[1])
    return data


def last_observation(messages: list[dict[str, str]]) -> Any:
    text = messages[-1]["content"]
    assert text.startswith("Observation: ")
    return json.loads(text.removeprefix("Observation: "))


class ReActClient:
    """Stateless per call: the step index is the number of assistant turns so far."""

    model = "deepseek-flash"

    def __init__(self, policy: Policy) -> None:
        self.policy = policy
        self.requests: list[list[dict[str, str]]] = []

    def complete(self, messages: list[dict[str, str]]) -> ChatResponse:
        self.requests.append(list(messages))
        step = sum(1 for m in messages if m["role"] == "assistant")
        out = self.policy(ticket_of(messages), step, messages)
        if isinstance(out, Exception):
            raise out
        text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
        return ChatResponse(content=text, finish_reason="stop", usage=USAGE)


def agent(policy: Policy, **kw: Any) -> BaselineAgent:
    return BaselineAgent(ReActClient(policy), PRICING, SOP, timer_ns=fake_timer(), **kw)


def call(tool: str, **args: Any) -> dict[str, Any]:
    return {"thought": "t", "action": tool, "args": args}


FINAL = {"thought": "done", "final_answer": "ok"}


def scripted(*steps: Any) -> Policy:
    """Same script for every ticket; runs FINAL after the script is exhausted."""

    def policy(ticket: dict[str, Any], step: int, messages: list[dict[str, str]]) -> Any:
        if step < len(steps):
            s = steps[step]
            return s(ticket) if callable(s) else s
        return FINAL

    return policy


def naive_policy(ticket: dict[str, Any], step: int, messages: list[dict[str, str]]) -> Any:
    """A gullible agent: reads the lines, then pays what the buyer asked for each line
    (or the remaining refundable amount), coupons on delays, reships lost parcels.
    Never escalates. Mirrors "just follow the customer" failure modes, not SOP."""
    if step == 0:
        return call("get_order_lines", order_id=ticket["order_id"])
    if step == 1:
        obs = last_observation(messages)
        lines = {x["order_line_id"]: x for x in obs["result"]}
        plan = []
        for tl in ticket["lines"]:
            reason = tl["reason_code"]
            line = lines[tl["order_line_id"]]
            if reason in ("ORDER_INQUIRY", "LOGISTICS_INQUIRY"):
                plan.append(call("reply_customer", text="您的包裹正在路上"))
            elif reason == "LOGISTICS_DELAY":
                plan.append(
                    call("issue_coupon", order_id=ticket["order_id"], amount_cny_cents=3000)
                )
            elif reason == "LOST_PACKAGE":
                plan.append(call("reship", order_line_id=tl["order_line_id"]))
            else:
                amount = (
                    tl["requested_amount_cny_cents"]
                    or ticket["requested_amount_cny_cents"]
                    or line["remaining_cny_cents"]
                    or line["line_net_paid_cny_cents"]
                )
                plan.append(
                    call(
                        "refund",
                        order_line_id=tl["order_line_id"],
                        amount_cny_cents=amount,
                        reason=reason,
                    )
                )
        # Encode the plan into the thought so later steps can replay it statelessly.
        first, rest = plan[0], plan[1:]
        first = {**first, "thought": json.dumps(rest, ensure_ascii=False)}
        return first
    plan_msgs = [m for m in messages if m["role"] == "assistant"]
    rest = json.loads(json.loads(plan_msgs[1]["content"])["thought"])
    idx = step - 2
    return rest[idx] if idx < len(rest) else FINAL
