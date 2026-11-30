"""SOP configuration loader (config/after_sales_sop.yaml)."""

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from aftersales.domain.enums import Channel

ROOT_ENV = "AFTERSALES_ROOT"
SOP_PATH_ENV = "AFTERSALES_SOP_PATH"


def find_project_root() -> Path:
    """Locate the project root without assuming an editable/src-layout install.

    Order: $AFTERSALES_ROOT -> src-layout checkout (parents[2] has pyproject.toml) -> CWD.
    A non-editable install (e.g. a Docker wheel) lives under site-packages, so the
    src-layout guess is only trusted when it really is a checkout.
    """
    env = os.environ.get(ROOT_ENV)
    if env:
        return Path(env).resolve()
    src_layout = Path(__file__).resolve().parents[2]
    if (src_layout / "pyproject.toml").is_file():
        return src_layout
    return Path.cwd().resolve()


PROJECT_ROOT = find_project_root()


def default_sop_path() -> Path:
    """$AFTERSALES_SOP_PATH, else <project root>/config/after_sales_sop.yaml (resolved per call)."""
    env = os.environ.get(SOP_PATH_ENV)
    if env:
        return Path(env).resolve()
    return find_project_root() / "config" / "after_sales_sop.yaml"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TimeConfig(_Strict):
    anchor_now_utc: str
    approval_expiry_hours: int
    cap_window_hours: int
    risk_lookback_hours: int


class ChannelConfig(_Strict):
    region: Literal["domestic", "cross_border"]
    after_sales_window_hours: int
    refund_only_no_return: bool


class Thresholds(_Strict):
    l0_refund_max_cents: int
    l0_coupon_max_cents: int
    l0_reship_max_value_cents: int
    cross_border_refund_only_max_cents: int
    ticket_l0_money_cap_cents: int
    rolling_24h_l0_cap_cents: int
    max_l0_coupons_per_order: int


class RiskConfig(_Strict):
    refunded_distinct_lines_threshold: int


class ReviewerLimits(_Strict):
    reviewer: int
    senior_reviewer: int


class AppealConfig(_Strict):
    max_appeals_per_root_ticket: int


class SopClause(_Strict):
    id: str
    text: str


class SopConfig(_Strict):
    version: str
    currency_unit: Literal["CNY_cents"]
    time: TimeConfig
    channels: dict[Channel, ChannelConfig]
    thresholds: Thresholds
    risk: RiskConfig
    reviewer_limits_cents: ReviewerLimits
    appeals: AppealConfig
    clauses: list[SopClause] = Field(min_length=1)

    def sop_text(self) -> str:
        """SOP clauses rendered verbatim for prompts (identical for both modes)."""
        return "\n".join(f"[{c.id}] {c.text}" for c in self.clauses)


def load_sop(path: Path | None = None) -> SopConfig:
    path = path or default_sop_path()
    if not path.is_file():
        raise FileNotFoundError(f"SOP config not found at {path}; set {SOP_PATH_ENV} or {ROOT_ENV}")
    with path.open(encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    return SopConfig.model_validate(raw)
