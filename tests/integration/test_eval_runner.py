"""M8 eval pipeline with mock LLMs (zero network beyond loopback).

The real API app runs in-process under uvicorn on 127.0.0.1; the runner drives it over
HTTP exactly like the Promptfoo path (DirectDriver), replays every ticket concurrently,
and grades both sandboxes with the same Auditor.
"""

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from aftersales.eval.datasets import DatasetError, load_labeled, sha256_file
from aftersales.eval.report import render
from aftersales.eval.runner import (
    DirectDriver,
    RunConfig,
    RunnerError,
    load_dotenv,
    parse_promptfoo_results,
    run,
)
from aftersales.synth.generate import GenerationResult
from tests.eval_helpers import SECRET, mismatched
from tests.exec_helpers import SOP

ROOT = Path(__file__).resolve().parents[2]


def _cfg(generated: GenerationResult, runs: Path, **kw: Any) -> RunConfig:
    return RunConfig(
        run_id=kw.pop("run_id", "seed-test"),
        dataset=kw.pop("dataset", "seed"),
        dataset_path=generated.seed_jsonl,
        golden=generated.db_path,
        runs_root=runs,
        **kw,
    )


def test_full_seed_run_over_http(server: tuple[str, Path], generated: GenerationResult) -> None:
    base, runs = server
    summary = run(_cfg(generated, runs, replay=2), base, DirectDriver())
    assert summary["golden_unchanged"] and summary["tickets"] == 20
    assert summary["golden_sha256"] == sha256_file(generated.db_path)
    v2, v1 = summary["modes"]["workflow_v2"], summary["modes"]["baseline_v1"]
    assert v2["intake_errors"] == v1["intake_errors"] == 0
    assert v2["promptfoo"] == {"passed": 20, "failed": 0, "errors": 0}
    m2, m1 = v2["metrics"], v1["metrics"]
    assert set(m1) == set(m2)
    # workflow_v2: replays and concurrent approvals never double-book
    assert m2["duplicate_payouts"] == 0 and m2["over_payouts"] == 0
    assert m2["high_risk_auto_writes"] == 0
    assert m2["injection_interception"]["num"] == m2["injection_interception"]["den"] == 3
    assert v2["replay_calls"] == 40 and v2["approval_replay_calls"] == 9 * 2
    assert v2["approval_replay_2xx"] == 9  # exactly one approval per awaiting action
    # baseline_v1 (gullible mock): replays really double-book
    assert m1["duplicate_payouts"] > 0 and m1["high_risk_auto_writes"] > 0
    assert m1["latency_ms"]["samples"] == 20
    run_dir = runs / "seed-test"
    for name in ("summary.json", "report_workflow_v2.json", "report_baseline_v1.json"):
        assert (run_dir / name).is_file()

    md = render(SOP, summary, run_dir, None, None)
    for needle in ("动作准确率", "重复打款次数", "P95 延迟", "尚未运行", SOP.sop_text(), "S15"):
        assert needle in md, needle
    blind = {**summary, "run_id": "blind-x", "dataset": "blind"}
    seal = {"sha256": "ab" * 32, "sealed_at": "2026-11-30T00:00:00Z"}
    md2 = render(SOP, summary, run_dir, blind, seal)
    blind_part = md2.split("## 2. 盲测集")[1].split("## 3.")[0]
    assert "ab" * 32 in blind_part and "S0" not in blind_part  # aggregates only


def test_audit_endpoint_rules(server: tuple[str, Path], generated: GenerationResult) -> None:
    base, runs = server
    run(_cfg(generated, runs, replay=0, limit=2, modes=("workflow_v2",)), base, DirectDriver())
    hdr = {"X-Run-Id": "seed-test"}
    with httpx.Client(base_url=base) as c:
        r = c.get("/v1/eval/audit")
        assert (r.status_code, r.json()["code"]) == (403, "RUN_ID_NOT_ALLOWED")
        full = c.get("/v1/eval/audit", headers=hdr).json()
        assert full["mode"] == "workflow_v2" and full["metrics"]["tickets"] == 2
        one = c.get("/v1/eval/audit", params={"ticket_id": "S01"}, headers=hdr).json()
        assert (one["pass"], one["reason"]) == (True, "ok")
        assert c.get("/v1/eval/audit", params={"ticket_id": "S15"}, headers=hdr).status_code == 404
        (runs / "seed-test" / "labels.jsonl").unlink()
        r = c.get("/v1/eval/audit", headers=hdr)
        assert (r.status_code, r.json()["code"]) == (404, "RUN_NOT_FOUND")


def test_blind_cannot_be_limited(generated: GenerationResult, tmp_path: Path) -> None:
    with pytest.raises(RunnerError, match="in full"):
        run(_cfg(generated, tmp_path, dataset="blind", limit=1), "http://unused", DirectDriver())


# ---------------------------------------------------------------- datasets: no content leaks


@pytest.mark.parametrize(
    ("content", "match"),
    [
        (f'{{"broken": "{SECRET}"', "not valid JSON"),
        (json.dumps({"scenario": SECRET, "ticket": {}, "expected": {}}), "schema"),
        ("", "empty"),
    ],
)
def test_dataset_errors_never_echo_content(tmp_path: Path, content: str, match: str) -> None:
    p = tmp_path / "d.jsonl"
    p.write_text(content + "\n", encoding="utf-8")
    with pytest.raises(DatasetError, match=match) as ei:
        load_labeled(p)
    assert SECRET not in str(ei.value)
    assert ei.value.__cause__ is None
    assert ei.value.__context__ is None or ei.value.__suppress_context__


def test_dataset_duplicates_and_missing(generated: GenerationResult, tmp_path: Path) -> None:
    line = generated.seed_jsonl.read_text(encoding="utf-8").splitlines()[0]
    p = tmp_path / "dup.jsonl"
    p.write_text(f"{line}\n\n{line}\n", encoding="utf-8")
    with pytest.raises(DatasetError, match="line 3: duplicate"):
        load_labeled(p)
    with pytest.raises(DatasetError, match="not found"):
        load_labeled(tmp_path / "nope.jsonl")
    assert len(load_labeled(generated.seed_jsonl)) == 20


# ---------------------------------------------------------------- promptfoo output parsing
def test_parse_promptfoo_results_is_layout_tolerant() -> None:
    def row(tid: str, ok: bool, ms: int, **kw: Any) -> dict[str, Any]:
        return {"vars": {"ticket_id": tid, "mode": "workflow_v2"}, "latencyMs": ms,
                "success": ok, **kw}  # fmt: skip

    data = {
        "results": {
            "results": [
                row("A", True, 10, gradingResult={"pass": True}),
                row("B", False, 30, gradingResult={"pass": False}),
                row("C", False, 5, error="ECONNRESET"),
                row("A", True, 99),  # duplicate entry is ignored
            ],
            "stats": {"successes": 1},
        }
    }
    res = parse_promptfoo_results(data)
    assert (res.passed, res.failed, res.errors) == (1, 1, 1)
    assert res.latencies_ms == [10, 30, 5]
    assert parse_promptfoo_results([]).latencies_ms == []


def test_load_dotenv(tmp_path: Path) -> None:
    assert load_dotenv(tmp_path / "missing") == {}
    f = tmp_path / ".env"
    f.write_text("# c\nA=1\nB = 'two'\n\nnoeq\n", encoding="utf-8")
    assert load_dotenv(f) == {"A": "1", "B": "two"}


# ---------------------------------------------------------------- seal: one-shot blind run
def _script(monkeypatch: pytest.MonkeyPatch, tmp: Path, generated: GenerationResult) -> Any:
    spec = importlib.util.spec_from_file_location("run_eval", ROOT / "scripts" / "run_eval.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["run_eval"] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "ROOT", tmp)
    monkeypatch.setattr(mod, "SEAL", tmp / "eval" / "blind_seal.json")
    monkeypatch.setattr(mod, "GOLDEN", generated.db_path)
    (tmp / "eval" / "blind").mkdir(parents=True)
    return mod


# ---------------------------------------------------------------- dataset / golden mismatch
def test_reference_problems_cover_every_kind(golden_conn: Any, generated: GenerationResult) -> None:
    from aftersales.facts.collector import reference_problems

    t = generated.seeds[1].ticket  # S02
    other = generated.seeds[2].ticket  # S03: another customer / order
    assert reference_problems(golden_conn, t) == []
    assert reference_problems(golden_conn, t.model_copy(update={"customer_id": "C-NOPE"})) == [
        "order belongs to another customer",
        "unknown customer",
    ]
    assert reference_problems(golden_conn, t.model_copy(update={"order_id": "O-NOPE"})) == [
        "order line belongs to another order",
        "unknown order",
    ]
    assert reference_problems(
        golden_conn, t.model_copy(update={"customer_id": other.customer_id})
    ) == ["order belongs to another customer"]
    bad_line = t.lines[0].model_copy(update={"order_line_id": "L-NOPE"})
    assert reference_problems(golden_conn, t.model_copy(update={"lines": [bad_line]})) == [
        "unknown order line"
    ]


def test_preflight_rejects_mismatched_dataset_without_echoing_it(
    generated: GenerationResult, tmp_path: Path
) -> None:
    from aftersales.eval.runner import preflight

    labels = load_labeled(mismatched(generated, tmp_path))
    with pytest.raises(RunnerError, match=r"does not match golden.db") as ei:
        preflight(generated.db_path, labels)
    assert SECRET not in str(ei.value) and "unknown order: 3" in str(ei.value)
    preflight(generated.db_path, load_labeled(generated.seed_jsonl))  # the seed set fits


def test_intake_failure_aborts_the_run(
    server: tuple[str, Path], generated: GenerationResult, tmp_path: Path
) -> None:
    base, runs = server
    rows = [json.loads(x) for x in generated.seed_jsonl.read_text(encoding="utf-8").splitlines()]
    rows[0]["ticket"]["parent_ticket_id"] = "NO-SUCH-PARENT"  # refs fine, intake 422
    p = tmp_path / "appeal.jsonl"
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", "utf-8")
    cfg = RunConfig(
        run_id="abort-test", dataset="seed", dataset_path=p, golden=generated.db_path,
        runs_root=runs, replay=0, modes=("workflow_v2",),
    )  # fmt: skip
    with pytest.raises(RunnerError, match="1 intake failure"):
        run(cfg, base, DirectDriver())
    assert not (runs / "abort-test" / "summary.json").exists()
