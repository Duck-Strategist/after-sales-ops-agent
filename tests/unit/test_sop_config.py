"""SOP yaml must mirror SPEC thresholds exactly (changing either requires user sign-off)."""

from pathlib import Path

import pytest

from aftersales.config import load_sop
from aftersales.domain.clock import ANCHOR_NOW, to_iso
from aftersales.domain.enums import Channel


def test_sop_thresholds_match_spec() -> None:
    sop = load_sop()
    t = sop.thresholds
    assert t.l0_refund_max_cents == 10000
    assert t.l0_coupon_max_cents == 3000
    assert t.l0_reship_max_value_cents == 15000
    assert t.cross_border_refund_only_max_cents == 10000
    assert t.ticket_l0_money_cap_cents == 10000
    assert t.rolling_24h_l0_cap_cents == 20000
    assert t.max_l0_coupons_per_order == 1
    assert sop.risk.refunded_distinct_lines_threshold == 3
    assert sop.reviewer_limits_cents.reviewer == 50000
    assert sop.reviewer_limits_cents.senior_reviewer == 200000
    assert sop.appeals.max_appeals_per_root_ticket == 1
    assert sop.time.approval_expiry_hours == 72
    assert sop.time.cap_window_hours == 24
    assert sop.time.risk_lookback_hours == 720
    assert sop.time.anchor_now_utc == to_iso(ANCHOR_NOW)


def test_sop_channels() -> None:
    sop = load_sop()
    assert set(sop.channels) == set(Channel)
    for ch, cfg in sop.channels.items():
        if ch.is_cross_border:
            assert cfg.region == "cross_border"
            assert cfg.after_sales_window_hours == 720
            assert cfg.refund_only_no_return
        else:
            assert cfg.region == "domestic"
            assert cfg.after_sales_window_hours == 168
            assert not cfg.refund_only_no_return


def test_sop_text_renders_all_clauses() -> None:
    sop = load_sop()
    text = sop.sop_text()
    ids = [c.id for c in sop.clauses]
    assert len(ids) == len(set(ids))
    for cid in ids:
        assert f"[{cid}]" in text


def test_sop_path_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    from aftersales.config import SOP_PATH_ENV, default_sop_path

    copy = tmp_path / "sop.yaml"
    shutil.copy(default_sop_path(), copy)
    monkeypatch.setenv(SOP_PATH_ENV, str(copy))
    assert default_sop_path() == copy.resolve()
    assert load_sop().thresholds.l0_refund_max_cents == 10000

    monkeypatch.setenv(SOP_PATH_ENV, str(tmp_path / "missing.yaml"))
    with pytest.raises(FileNotFoundError, match=SOP_PATH_ENV):
        load_sop()


def test_project_root_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aftersales.config import ROOT_ENV, default_sop_path, find_project_root

    monkeypatch.delenv("AFTERSALES_SOP_PATH", raising=False)
    monkeypatch.setenv(ROOT_ENV, str(tmp_path))
    assert find_project_root() == tmp_path.resolve()
    assert default_sop_path() == tmp_path.resolve() / "config" / "after_sales_sop.yaml"
