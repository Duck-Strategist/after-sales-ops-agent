"""M5: pricing config and integer cost split (SPEC §8.1)."""

import ast
from pathlib import Path

import pytest

from aftersales.llm.client import LLMSettings, usage_from_payload
from aftersales.llm.cost import ModelPricing, PriceTier, load_pricing
from tests.llm_helpers import PRICING, USAGE, USAGE_COST_MICROS

SRC = Path(__file__).resolve().parents[2] / "src" / "aftersales" / "llm"


def test_pricing_matches_verified_official_prices() -> None:
    """2026-11-30 DeepSeek CNY price page, cny_micros per 1M tokens; peak billed."""
    assert PRICING.billing_period == "peak"
    assert PRICING.peak == PriceTier(
        input_cache_hit=40_000, input_cache_miss=2_000_000, output=8_000_000
    )
    assert PRICING.off_peak == PriceTier(
        input_cache_hit=20_000, input_cache_miss=1_000_000, output=4_000_000
    )


def test_cost_split_formula() -> None:
    assert PRICING.cost_cny_micros(1000, 500, 200) == USAGE_COST_MICROS
    assert PRICING.cost_cny_micros(0, 0, 0) == 0
    # 1 cached token costs 0.04 micro -> rounded UP to 1 (never under-reported)
    assert PRICING.cost_cny_micros(1, 0, 0) == 1
    assert PRICING.cost_cny_micros(10**6, 10**6, 10**6) == 40_000 + 2_000_000 + 8_000_000
    with pytest.raises(ValueError):
        PRICING.cost_cny_micros(-1, 0, 0)


def test_off_peak_tier_is_selectable() -> None:
    p = ModelPricing(billing_period="off_peak", peak=PRICING.peak, off_peak=PRICING.off_peak)
    assert p.cost_cny_micros(1_000_000, 0, 0) == 20_000


def test_unknown_model_refuses() -> None:
    with pytest.raises(KeyError, match="no pricing"):
        load_pricing().for_model("some-other-model")


def test_pricing_path_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "p.toml"
    f.write_text(
        "[models.m]\nbilling_period = 'peak'\n"
        "[models.m.peak]\ninput_cache_hit = 1\ninput_cache_miss = 2\noutput = 3\n"
        "[models.m.off_peak]\ninput_cache_hit = 1\ninput_cache_miss = 1\noutput = 1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AFTERSALES_PRICING_PATH", str(f))
    assert load_pricing().for_model("m").peak.output == 3


def test_usage_parsing_reads_cache_split_and_falls_back_to_misses() -> None:
    assert usage_from_payload(None) is None
    u = usage_from_payload(
        {
            "prompt_tokens": 1500,
            "prompt_cache_hit_tokens": 1000,
            "prompt_cache_miss_tokens": 500,
            "completion_tokens": 200,
        }
    )
    assert u == USAGE
    # Missing cache split: count every prompt token as a (more expensive) miss.
    u2 = usage_from_payload({"prompt_tokens": 70, "completion_tokens": 5})
    assert u2 is not None
    assert (u2.prompt_cache_hit_tokens, u2.prompt_cache_miss_tokens) == (0, 70)

    class Obj:
        def model_dump(self) -> dict[str, int]:
            return {
                "prompt_tokens": 3,
                "prompt_cache_hit_tokens": 1,
                "prompt_cache_miss_tokens": 2,
                "completion_tokens": 4,
            }

    u3 = usage_from_payload(Obj())
    assert u3 is not None and u3.completion_tokens == 4


@pytest.mark.parametrize("path", sorted(SRC.rglob("*.py")), ids=lambda p: p.name)
def test_no_float_in_llm_cost_path(path: Path) -> None:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), path.name
        assert not (isinstance(node, ast.Name) and node.id == "float"), path.name
        assert not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)), path.name


def test_settings_from_env_never_leak_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="LLM_API_KEY"):
        LLMSettings.from_env()
    monkeypatch.setenv("LLM_API_KEY", "sk-test-not-real")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    s = LLMSettings.from_env()
    assert (s.model, s.base_url) == ("deepseek-flash", "https://api.deepseek.com")
    assert "sk-test" not in repr(s)
