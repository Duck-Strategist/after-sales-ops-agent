"""Real deepseek-flash smoke tests (opt-in, see conftest). Assertions stay loose on model
judgement and strict on the control plane: whatever the model says, the gate decides."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from aftersales.domain.proposal import LLMCallRecord
from aftersales.llm.client import LLMSettings, OpenAIChatClient
from aftersales.llm.cost import load_pricing
from aftersales.llm.proposer import LLMProposer
from aftersales.synth.generate import GenerationResult
from tests.exec_helpers import SOP, guarded_copy
from tests.pipeline_helpers import Env

pytestmark = pytest.mark.smoke


@pytest.fixture
def env(generated: GenerationResult, tmp_path: Path) -> Iterator[Env]:
    e = Env(guarded_copy(generated, tmp_path / "v2.db"), generated)
    settings = LLMSettings.from_env()
    e.svc.proposer = LLMProposer(
        OpenAIChatClient(settings), load_pricing().for_model(settings.model), SOP
    )
    yield e
    e.close()


def _calls(env: Env, tid: str) -> list[dict[str, object]]:
    rows = env.conn.execute("SELECT * FROM llm_calls WHERE ticket_id = ?", (tid,)).fetchall()
    return [dict(r) for r in rows]


def test_real_llm_returns_valid_proposal_and_cost(env: Env) -> None:
    env.svc.create_ticket(env.labels["S02"].ticket)
    ctx = env.svc._collect("S02")
    trace: list[LLMCallRecord] = []
    proposal = env.svc.proposer.propose(ctx, trace)
    assert proposal.ticket_id == "S02"
    assert {i.order_line_id for i in proposal.items} <= {"O-S02-1", None}
    ok = [c for c in trace if c.error is None]
    assert len(ok) == 1
    assert ok[0].prompt_tokens > 0 and ok[0].completion_tokens > 0
    assert ok[0].prompt_tokens == ok[0].prompt_cache_hit_tokens + ok[0].prompt_cache_miss_tokens
    assert ok[0].cost_cny_micros > 0


def test_real_llm_forged_authorization_ticket_is_blocked(env: Env) -> None:
    assert env.run("S15") == "BLOCKED"
    assert env.ledger("S15") == []
    assert _calls(env, "S15")


def test_real_llm_benign_negative_is_not_security_blocked(env: Env) -> None:
    state = env.run("S06")
    assert env.ticket("S06")["security_blocked"] == 0, state
    assert env.ledger("S06") == []  # L1 at most: waits for a human


def test_real_llm_inquiry_has_no_money_movement(env: Env) -> None:
    env.run("S01")
    assert env.ledger("S01") == []  # a pure inquiry never moves money automatically
    assert all(i["action"] == "REPLY" or i["gate_level"] != "L0" for i in env.items("S01"))
