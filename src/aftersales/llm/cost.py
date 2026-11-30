"""LLM pricing and cost split (SPEC §8.1). Integer CNY micros only, never floats.

cost = hit_tokens × price_hit + miss_tokens × price_miss + completion_tokens × price_out,
with prices in cny_micros per 1M tokens; the division by 1M rounds UP so a cost is never
under-reported.
"""

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from aftersales.config import find_project_root

PRICING_PATH_ENV = "AFTERSALES_PRICING_PATH"
PER_MILLION = 1_000_000


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PriceTier(_Strict):
    """cny_micros per 1M tokens."""

    input_cache_hit: int = Field(ge=0)
    input_cache_miss: int = Field(ge=0)
    output: int = Field(ge=0)


class ModelPricing(_Strict):
    billing_period: Literal["peak", "off_peak"]
    peak: PriceTier
    off_peak: PriceTier

    @property
    def billed(self) -> PriceTier:
        return self.peak if self.billing_period == "peak" else self.off_peak

    def cost_cny_micros(self, hit_tokens: int, miss_tokens: int, completion_tokens: int) -> int:
        if min(hit_tokens, miss_tokens, completion_tokens) < 0:
            raise ValueError("token counts must be >= 0")
        p = self.billed
        numerator = (
            hit_tokens * p.input_cache_hit
            + miss_tokens * p.input_cache_miss
            + completion_tokens * p.output
        )
        return -(-numerator // PER_MILLION)  # ceil


class PricingTable(_Strict):
    models: dict[str, ModelPricing]

    def for_model(self, model: str) -> ModelPricing:
        try:
            return self.models[model]
        except KeyError:
            raise KeyError(f"no pricing for model {model!r} in pricing.toml") from None


def default_pricing_path() -> Path:
    env = os.environ.get(PRICING_PATH_ENV)
    if env:
        return Path(env).resolve()
    return find_project_root().joinpath("config", "pricing.toml")


def load_pricing(path: Path | None = None) -> PricingTable:
    path = path or default_pricing_path()
    with path.open("rb") as f:
        return PricingTable.model_validate(tomllib.load(f))
