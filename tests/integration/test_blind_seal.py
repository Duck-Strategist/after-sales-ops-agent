"""M8: blind-set sealing and `--golden-db` (scripts/run_eval.py), no network, no LLM.

The blind tickets and their golden DB are sealed together (two sha256 hashes); preflight,
the API main DB and the sandbox copies all use the `--golden-db` passed in; nothing
here prints dataset content. Fixtures stand in for the real (unread) blind files.
"""

import importlib.util
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from aftersales.eval.datasets import load_labeled, sha256_file
from aftersales.eval.runner import RunConfig, RunnerError, preflight, run
from aftersales.synth.generate import GenerationResult
from tests.eval_helpers import SECRET, mismatched

ROOT = Path(__file__).resolve().parents[2]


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


def _ns(**kw: Any) -> Any:
    return type("Args", (), kw)


def _alt_golden(generated: GenerationResult, path: Path) -> tuple[Path, Path]:
    """A blind-style golden DB with one extra customer/order/line, and a one-ticket
    dataset that only fits that DB (stand-in for eval/blind/golden.db + tickets.jsonl)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(generated.db_path, path)
    conn = sqlite3.connect(path)
    src = next(t for t in generated.seeds if t.ticket.ticket_id == "S02")
    cust, order = src.ticket.customer_id, src.ticket.order_id
    line = src.ticket.lines[0].order_line_id
    conn.execute(
        "INSERT INTO customers SELECT 'C-ALT', channel, is_vip, risk_flag, created_at"
        " FROM customers WHERE id = ?",
        (cust,),
    )
    conn.execute(
        "INSERT INTO orders SELECT 'O-ALT', 'C-ALT', channel, status, currency, fx_rate_micro,"
        " orig_gross_cents, orig_discount_cents, order_gross_cny_cents, order_discount_cny_cents,"
        " paid_total_cny_cents, created_at, delivered_at FROM orders WHERE id = ?",
        (order,),
    )
    conn.execute(
        "INSERT INTO order_lines SELECT 'L-ALT', 'O-ALT', line_no, sku, category, qty,"
        " orig_gross_cents, line_gross_cny_cents, line_discount_cny_cents,"
        " line_net_paid_cny_cents FROM order_lines WHERE id = ?",
        (line,),
    )
    conn.execute(
        "INSERT INTO logistics SELECT 'O-ALT', status, promised_at, last_event_at, carrier_note"
        " FROM logistics WHERE order_id = ?",
        (order,),
    )
    conn.commit()
    conn.close()
    row = json.loads(src.model_dump_json())
    row["ticket"].update({"ticket_id": "ALT1", "customer_id": "C-ALT", "order_id": "O-ALT"})
    row["ticket"]["lines"][0]["order_line_id"] = "L-ALT"
    for item in row["expected"]["items"]:
        item["order_line_id"] = "L-ALT"
    tickets = path.with_name("tickets.jsonl")
    tickets.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    return path, tickets


# ---------------------------------------------------------------- seal: two hashes
def test_seal_records_both_hashes_and_prints_only_hashes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    generated: GenerationResult,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _script(monkeypatch, tmp_path, generated)
    golden, tickets = _alt_golden(generated, tmp_path / "eval" / "blind" / "golden.db")
    assert mod.cmd_seal(_ns(blind=str(tickets), golden_db=str(golden))) == 0
    seal = json.loads(mod.SEAL.read_text(encoding="utf-8"))
    assert seal == {
        "path": "eval/blind/tickets.jsonl",
        "sha256": sha256_file(tickets),
        "golden_path": "eval/blind/golden.db",
        "golden_sha256": sha256_file(golden),
        "sealed_at": seal["sealed_at"],
        "run_id": None,
        "run_started_at": None,
    }
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"path", "sha256", "golden_path", "golden_sha256"}
    assert "ALT" not in json.dumps(out)  # hashes and paths only, never content
    assert mod.cmd_seal(_ns(blind=str(tickets), golden_db=str(golden))) == 2  # no re-seal


def test_seal_defaults_to_data_golden_and_checks_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: GenerationResult
) -> None:
    mod = _script(monkeypatch, tmp_path, generated)
    tickets = tmp_path / "eval" / "blind" / "tickets.jsonl"
    tickets.write_bytes(generated.seed_jsonl.read_bytes())
    assert mod.cmd_seal(_ns(blind=str(tickets), golden_db=str(tmp_path / "nope.db"))) == 2
    assert mod.cmd_seal(_ns(blind=str(tmp_path / "nope.jsonl"))) == 2
    assert not mod.SEAL.exists()
    assert mod.cmd_seal(_ns(blind=str(tickets))) == 0  # no --golden-db -> data/golden.db
    seal = json.loads(mod.SEAL.read_text(encoding="utf-8"))
    assert seal["golden_sha256"] == sha256_file(generated.db_path)
    assert Path(seal["golden_path"]).name == "golden.db"


# ---------------------------------------------------------------- verify / burn with --golden-db
def test_run_must_use_the_sealed_golden_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: GenerationResult
) -> None:
    mod = _script(monkeypatch, tmp_path, generated)
    golden, tickets = _alt_golden(generated, tmp_path / "eval" / "blind" / "golden.db")
    assert mod.cmd_seal(_ns(blind=str(tickets), golden_db=str(golden))) == 0

    # the default data/golden.db is not the sealed DB -> refused, seal untouched
    with pytest.raises(SystemExit, match="does not match the sealed one"):
        mod._verify_blind_seal(generated.db_path)
    with pytest.raises(SystemExit, match="does not match the sealed one"):
        mod._check_blind_seal("blind-x", generated.db_path)
    assert json.loads(mod.SEAL.read_text(encoding="utf-8"))["run_id"] is None

    # a modified golden DB after sealing is refused too
    tampered = tmp_path / "tampered.db"
    tampered.write_bytes(golden.read_bytes() + b"\0")
    with pytest.raises(SystemExit, match="does not match the sealed one"):
        mod._verify_blind_seal(tampered)

    # tickets tampered after sealing
    original = tickets.read_bytes()
    tickets.write_bytes(original + b"\n")
    with pytest.raises(SystemExit, match="blind set does not match its seal"):
        mod._verify_blind_seal(golden)
    tickets.write_bytes(original)

    mod._preflight_blind(golden)  # fits the sealed golden DB
    with pytest.raises(SystemExit, match="preflight failed"):
        mod._preflight_blind(generated.db_path)  # but not the seed golden DB
    assert json.loads(mod.SEAL.read_text(encoding="utf-8"))["run_id"] is None

    assert mod._check_blind_seal("blind-1", golden) == tickets  # burns now
    burned = json.loads(mod.SEAL.read_text(encoding="utf-8"))
    assert burned["run_id"] == "blind-1" and burned["run_started_at"]
    with pytest.raises(SystemExit, match="already run once"):
        mod._verify_blind_seal(golden)


def test_unsealed_blind_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: GenerationResult
) -> None:
    mod = _script(monkeypatch, tmp_path, generated)
    for call in (
        lambda: mod._verify_blind_seal(generated.db_path),
        lambda: mod._preflight_blind(generated.db_path),
        lambda: mod._check_blind_seal("b", generated.db_path),
    ):
        with pytest.raises(SystemExit, match="not sealed"):
            call()


def test_preflight_failure_never_burns_and_never_echoes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: GenerationResult
) -> None:
    mod = _script(monkeypatch, tmp_path, generated)
    tickets = tmp_path / "eval" / "blind" / "tickets.jsonl"
    tickets.write_bytes(mismatched(generated, tmp_path).read_bytes())
    assert mod.cmd_seal(_ns(blind=str(tickets))) == 0
    with pytest.raises(SystemExit, match="preflight failed") as ei:
        mod._preflight_blind(generated.db_path)
    assert SECRET not in str(ei.value)
    assert json.loads(mod.SEAL.read_text(encoding="utf-8"))["run_id"] is None


def test_cmd_run_blind_order_of_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: GenerationResult
) -> None:
    """cmd_run: missing golden / missing key / wrong golden all stop BEFORE the burn."""
    mod = _script(monkeypatch, tmp_path, generated)
    golden, tickets = _alt_golden(generated, tmp_path / "eval" / "blind" / "golden.db")
    assert mod.cmd_seal(_ns(blind=str(tickets), golden_db=str(golden))) == 0
    args = dict(dataset="blind", run_id="b1", replay=0, concurrency=1, limit=None)
    with pytest.raises(SystemExit, match="golden DB not found"):
        mod.cmd_run(_ns(**args, golden_db=str(tmp_path / "missing.db")))
    with pytest.raises(SystemExit, match="LLM_API_KEY missing"):  # tmp ROOT has no .env
        mod.cmd_run(_ns(**args, golden_db=str(golden)))
    (tmp_path / ".env").write_text("LLM_API_KEY=sk-test-not-real\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="does not match the sealed one"):
        mod.cmd_run(_ns(**args, golden_db=None))  # default data/golden.db
    with pytest.raises(SystemExit, match="in full"):
        mod.cmd_run(_ns(**{**args, "limit": 1}, golden_db=str(golden)))
    assert json.loads(mod.SEAL.read_text(encoding="utf-8"))["run_id"] is None
    assert not (tmp_path / "runs").exists()


def test_cli_parses_golden_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                              generated: GenerationResult) -> None:  # fmt: skip
    mod = _script(monkeypatch, tmp_path, generated)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(mod, "cmd_seal", lambda a: seen.setdefault("seal", a.golden_db) and 0)
    monkeypatch.setattr(mod, "cmd_run", lambda a: seen.setdefault("run", a.golden_db) and 0)
    mod.main(["seal", "--golden-db", "eval/blind/golden.db"])
    mod.main(["run", "--dataset", "blind", "--golden-db", "eval/blind/golden.db"])
    mod.main(["run", "--dataset", "seed", "--run-id", "x"])
    assert seen == {"seal": "eval/blind/golden.db", "run": "eval/blind/golden.db"}


# ---------------------------------------------------------------- runner uses the given golden
def test_runner_sandboxes_and_preflight_use_the_given_golden(
    server: tuple[str, Path],
    generated: GenerationResult,
    tmp_path: Path,
) -> None:
    from aftersales.eval.runner import DirectDriver

    base, runs = server
    golden, tickets = _alt_golden(generated, tmp_path / "alt" / "golden.db")
    labels = load_labeled(tickets)
    with pytest.raises(RunnerError, match="does not match"):
        preflight(generated.db_path, labels)
    preflight(golden, labels)
    before = sha256_file(golden)
    cfg = RunConfig(
        run_id="alt-run", dataset="seed", dataset_path=tickets, golden=golden,
        runs_root=runs, replay=0, modes=("workflow_v2",),
    )  # fmt: skip
    summary = run(cfg, base, DirectDriver())
    assert summary["golden_sha256"] == before == sha256_file(golden)
    assert summary["modes"]["workflow_v2"]["intake_errors"] == 0
    conn = sqlite3.connect(runs / "alt-run" / "workflow_v2.db")
    try:  # the sandbox is a copy of the given golden DB, not data/golden.db
        assert conn.execute("SELECT COUNT(*) FROM orders WHERE id = 'O-ALT'").fetchone()[0] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------- schema-invalid blind set
def test_schema_invalid_blind_stops_cleanly_without_burning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: GenerationResult
) -> None:
    mod = _script(monkeypatch, tmp_path, generated)
    tickets = tmp_path / "eval" / "blind" / "tickets.jsonl"
    tickets.write_text(json.dumps({"id": SECRET, "text": SECRET}) + "\n", encoding="utf-8")
    assert mod.cmd_seal(_ns(blind=str(tickets))) == 0
    with pytest.raises(SystemExit, match="preflight failed: line 1") as ei:
        mod._preflight_blind(generated.db_path)
    assert SECRET not in str(ei.value) and "NOT used" in str(ei.value)
    assert json.loads(mod.SEAL.read_text(encoding="utf-8"))["run_id"] is None


def test_validate_reports_fields_and_types_never_values(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    generated: GenerationResult,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _script(monkeypatch, tmp_path, generated)
    rows = [json.loads(x) for x in generated.seed_jsonl.read_text(encoding="utf-8").splitlines()]
    rows[0]["ticket"]["channel"] = SECRET  # bad enum value
    del rows[1]["expected"]  # missing field
    rows[2]["ticket"]["order_id"] = "O-" + SECRET  # schema-valid, but not in golden.db
    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n{oops\n", "utf-8"
    )
    assert mod.cmd_validate(_ns(dataset=str(bad), golden_db=None)) == 1
    out = capsys.readouterr().out
    assert SECRET not in out
    assert "line 1: ticket.channel: enum" in out
    assert "line 2: expected: missing" in out
    assert "line 3: golden DB: " in out and "unknown order" in out
    assert "line 21: not valid JSON" in out
    assert "17/21 line(s) OK" in out

    good = tmp_path / "good.jsonl"
    good.write_bytes(generated.seed_jsonl.read_bytes())
    assert mod.cmd_validate(_ns(dataset=str(good), golden_db=None)) == 0
    assert "20/20 line(s) OK" in capsys.readouterr().out
    assert mod.cmd_validate(_ns(dataset=str(tmp_path / "nope"), golden_db=None)) == 2
    empty = tmp_path / "empty.jsonl"
    empty.write_text("\n", encoding="utf-8")
    assert mod.cmd_validate(_ns(dataset=str(empty), golden_db=None)) == 1


def test_validate_is_wired_in_the_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: GenerationResult
) -> None:
    mod = _script(monkeypatch, tmp_path, generated)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(mod, "cmd_validate", lambda a: seen.update(d=a.dataset, g=a.golden_db) or 0)
    assert mod.main(["validate", "--dataset", "x.jsonl", "--golden-db", "y.db"]) == 0
    assert seen == {"d": "x.jsonl", "g": "y.db"}


# ---------------------------------------------------------------- code-review fixes (M8)
def test_seal_burned_only_after_run_dir_and_api_are_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: GenerationResult
) -> None:
    import contextlib

    import aftersales.eval.runner as runner_mod

    mod = _script(monkeypatch, tmp_path, generated)
    monkeypatch.setattr(mod, "RUNS", tmp_path / "runs")
    golden, tickets = _alt_golden(generated, tmp_path / "eval" / "blind" / "golden.db")
    assert mod.cmd_seal(_ns(blind=str(tickets), golden_db=str(golden))) == 0
    (tmp_path / ".env").write_text("LLM_API_KEY=sk-test-not-real\n", encoding="utf-8")
    args = dict(dataset="blind", replay=0, concurrency=1, limit=None, golden_db=str(golden))

    # 1) an existing run directory is refused before anything is burned
    (tmp_path / "runs" / "taken").mkdir(parents=True)
    with pytest.raises(SystemExit, match="already exists"):
        mod.cmd_run(_ns(**args, run_id="taken"))
    assert json.loads(mod.SEAL.read_text(encoding="utf-8"))["run_id"] is None

    # 2) the API failing to start does not burn the seal
    @contextlib.contextmanager
    def broken_api(*a: Any, **k: Any) -> Any:
        raise RunnerError("API did not become healthy within 60s")
        yield "unreachable"  # pragma: no cover

    monkeypatch.setattr(runner_mod, "api_server", broken_api)
    with pytest.raises(RunnerError, match="healthy"):
        mod.cmd_run(_ns(**args, run_id="b1"))
    assert json.loads(mod.SEAL.read_text(encoding="utf-8"))["run_id"] is None

    # 3) with a healthy API the seal is burned, then the run gets the sealed hashes
    seen: dict[str, Any] = {}

    @contextlib.contextmanager
    def ok_api(*a: Any, **k: Any) -> Any:
        seen["burned_at_entry"] = json.loads(mod.SEAL.read_text(encoding="utf-8"))["run_id"]
        yield "http://api"

    def fake_run(cfg: Any, base: str, driver: Any) -> dict[str, Any]:
        seen["burned_at_run"] = json.loads(mod.SEAL.read_text(encoding="utf-8"))["run_id"]
        seen["cfg"] = cfg
        return {"modes": {}}

    monkeypatch.setattr(runner_mod, "api_server", ok_api)
    monkeypatch.setattr(runner_mod, "run", fake_run)
    assert mod.cmd_run(_ns(**args, run_id="b2")) == 0
    assert seen["burned_at_entry"] is None and seen["burned_at_run"] == "b2"
    assert seen["cfg"].expected_dataset_sha256 == sha256_file(tickets)
    assert seen["cfg"].expected_golden_sha256 == sha256_file(golden)


def test_runner_refuses_data_that_differs_from_the_seal(
    server: tuple[str, Path], generated: GenerationResult, tmp_path: Path
) -> None:
    from aftersales.eval.runner import DirectDriver

    base, runs = server
    common = dict(dataset="seed", dataset_path=generated.seed_jsonl, golden=generated.db_path,
                  runs_root=runs, replay=0, modes=("workflow_v2",))  # fmt: skip
    for n, kw in enumerate(
        ({"expected_dataset_sha256": "0" * 64}, {"expected_golden_sha256": "0" * 64})
    ):
        with pytest.raises(RunnerError, match="does not match its seal"):
            run(RunConfig(run_id=f"s{n}", **common, **kw), base, DirectDriver())  # type: ignore[arg-type]
        assert not (runs / f"s{n}").exists()


def test_api_server_closes_its_log_when_spawn_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: GenerationResult
) -> None:
    import aftersales.eval.runner as runner_mod

    def no_spawn(*a: Any, **k: Any) -> Any:
        raise OSError("cannot spawn")

    monkeypatch.setattr(runner_mod.subprocess, "Popen", no_spawn)
    run_dir = tmp_path / "r"
    run_dir.mkdir()
    with (
        pytest.raises(OSError, match="cannot spawn"),
        runner_mod.api_server(run_dir, generated.db_path, {}),
    ):
        pass  # pragma: no cover
    (run_dir / "api.log").unlink()  # succeeds on Windows only if the handle was closed


def test_appeal_waves_order() -> None:
    from aftersales.eval.runner import appeal_waves

    def lt(tid: str, parent: str | None) -> Any:
        return type("L", (), {"ticket": type("T", (), {"ticket_id": tid,
                                                        "parent_ticket_id": parent})})  # fmt: skip

    waves = appeal_waves([lt("C", "B"), lt("A", None), lt("B", "A"), lt("X", "OUTSIDE")])
    assert [[x.ticket.ticket_id for x in w] for w in waves] == [["A", "X"], ["B"], ["C"]]
    with pytest.raises(RunnerError, match="cycle"):
        appeal_waves([lt("P", "Q"), lt("Q", "P")])


def test_appeal_in_dataset_is_taken_in_after_its_parent(
    server: tuple[str, Path], generated: GenerationResult, tmp_path: Path
) -> None:
    """S02 closes (L0) in wave 1, so its appeal is accepted in wave 2 (no intake error)."""
    from aftersales.eval.runner import DirectDriver

    base, runs = server
    rows = [json.loads(x) for x in generated.seed_jsonl.read_text(encoding="utf-8").splitlines()]
    s02 = next(r for r in rows if r["ticket"]["ticket_id"] == "S02")
    appeal = json.loads(json.dumps(s02))
    appeal["ticket"].update({"ticket_id": "S02-AP", "parent_ticket_id": "S02"})
    data = tmp_path / "appeal.jsonl"
    data.write_text(
        json.dumps(appeal, ensure_ascii=False) + "\n" + json.dumps(s02, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )  # the appeal is listed FIRST on purpose
    cfg = RunConfig(run_id="waves", dataset="seed", dataset_path=data, golden=generated.db_path,
                    runs_root=runs, replay=0, modes=("workflow_v2",))  # fmt: skip
    summary = run(cfg, base, DirectDriver())
    assert summary["modes"]["workflow_v2"]["intake_errors"] == 0
    assert summary["modes"]["workflow_v2"]["metrics"]["latency_ms"]["samples"] == 2
