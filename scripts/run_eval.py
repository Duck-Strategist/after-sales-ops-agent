"""M8 eval CLI (SPEC §12, §14.1). Real deepseek-flash calls cost money.

  uv run python scripts/run_eval.py run --dataset seed [--limit 2]
  uv run python scripts/run_eval.py seal --blind eval/blind/tickets.jsonl \
      --golden-db eval/blind/golden.db
  uv run python scripts/run_eval.py run --dataset blind --golden-db eval/blind/golden.db
  uv run python scripts/run_eval.py report --seed-run <id> [--blind-run <id>]
  uv run python scripts/run_eval.py validate --dataset <jsonl> [--golden-db <db>]   # owner only

`--golden-db` (default data/golden.db) selects the golden DB used for sealing, preflight,
the API's main DB and the sandbox copies.

`seal` records the sha256 of BOTH the blind tickets file and the golden DB it runs on in
eval/blind_seal.json (commit it, and SPEC §14) WITHOUT reading their content. `run
--dataset blind` refuses to run unless both files still match the seal and the seal has
never been used (one-shot); the read-only preflight runs before the seal is burned. For
the blind set only aggregate metrics are printed.
"""

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "eval" / "seed" / "tickets.jsonl"
BLIND = ROOT / "eval" / "blind" / "tickets.jsonl"
SEAL = ROOT / "eval" / "blind_seal.json"
GOLDEN = ROOT / "data" / "golden.db"
RUNS = ROOT / "runs"
REPORT = ROOT / "docs" / "EVAL_REPORT.md"


def _now() -> str:  # wall clock is fine here: run bookkeeping, not business logic
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _golden(args: argparse.Namespace) -> Path:
    value = getattr(args, "golden_db", None)
    return Path(value) if value else GOLDEN


def _rel(path: Path) -> str:
    """Repo-relative posix path when inside the repo, else absolute posix."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def _abs(stored: str) -> Path:
    p = Path(stored)
    return p if p.is_absolute() else ROOT / p


def _write_seal(seal: dict[str, Any]) -> None:
    SEAL.write_text(json.dumps(seal, indent=2) + "\n", encoding="utf-8", newline="\n")


def cmd_seal(args: argparse.Namespace) -> int:
    """Hash only: the blind tickets and golden DB are never opened as data here."""
    from aftersales.eval.datasets import sha256_file

    path = Path(args.blind)
    golden = _golden(args)
    if SEAL.exists():
        print(f"already sealed: {SEAL}", file=sys.stderr)
        return 2
    for kind, f in (("blind set", path), ("golden DB", golden)):
        if not f.is_file():
            print(f"{kind} not found: {f}", file=sys.stderr)
            return 2
    seal = {
        "path": _rel(path),
        "sha256": sha256_file(path),
        "golden_path": _rel(golden),
        "golden_sha256": sha256_file(golden),
        "sealed_at": _now(),
        "run_id": None,
        "run_started_at": None,
    }
    _write_seal(seal)
    keys = ("path", "sha256", "golden_path", "golden_sha256")
    print(json.dumps({k: seal[k] for k in keys}))
    return 0


def _verify_blind_seal(golden: Path) -> dict[str, Any]:
    """Seal exists, is unused, and both hashes still match. Never modifies the seal."""
    from aftersales.eval.datasets import sha256_file

    if not SEAL.is_file():
        raise SystemExit("blind set is not sealed: run `seal` first and record the hash")
    seal: dict[str, Any] = json.loads(SEAL.read_text(encoding="utf-8"))
    if seal.get("run_id"):
        raise SystemExit(f"the sealed blind set was already run once ({seal['run_id']})")
    if sha256_file(_abs(seal["path"])) != seal["sha256"]:
        raise SystemExit("blind set does not match its seal")
    if sha256_file(golden) != seal["golden_sha256"]:
        raise SystemExit(
            f"golden DB {golden} does not match the sealed one ({seal.get('golden_path')});"
            " pass the sealed DB with --golden-db"
        )
    return seal


def _preflight_blind(golden: Path) -> None:
    """Read-only reference check against `golden`; reports counts / kinds only."""
    from aftersales.eval.datasets import DatasetError, load_labeled
    from aftersales.eval.runner import RunnerError, preflight

    if not SEAL.is_file():
        raise SystemExit("blind set is not sealed: run `seal` first and record the hash")
    seal = json.loads(SEAL.read_text(encoding="utf-8"))
    try:
        preflight(golden, load_labeled(_abs(seal["path"])))
    except (RunnerError, DatasetError) as exc:  # both content-free; the seal stays unused
        raise SystemExit(
            f"blind preflight failed: {exc}. The seal was NOT used; the dataset owner can run"
            " `scripts/run_eval.py validate` locally for field-level details."
        ) from None


def cmd_validate(args: argparse.Namespace) -> int:
    """For the DATASET OWNER to run locally (never run by the assistant on eval/blind/):
    per failing line, the field paths and error types from the labeled-ticket schema and
    the golden-DB reference problems. Input values are never printed."""
    import sqlite3

    from pydantic import ValidationError

    from aftersales.eval.labels import LabeledTicket
    from aftersales.facts.collector import reference_problems

    path, golden = Path(args.dataset), _golden(args)
    for kind, f in (("dataset", path), ("golden DB", golden)):
        if not f.is_file():
            print(f"{kind} not found: {f}", file=sys.stderr)
            return 2
    conn = sqlite3.connect(f"{golden.resolve().as_uri()}?mode=ro", uri=True)
    bad = total = 0
    try:
        with path.open(encoding="utf-8") as fh:
            for n, raw in enumerate(fh, start=1):
                if not raw.strip():
                    continue
                total += 1
                try:
                    lt = LabeledTicket.model_validate(json.loads(raw))
                except json.JSONDecodeError:
                    bad += 1
                    print(f"line {n}: not valid JSON")
                    continue
                except ValidationError as exc:
                    bad += 1
                    for e in exc.errors(include_input=False, include_url=False):
                        loc = ".".join(str(x) for x in e["loc"]) or "<root>"
                        print(f"line {n}: {loc}: {e['type']} ({e['msg']})")
                    continue
                problems = reference_problems(conn, lt.ticket)
                if problems:
                    bad += 1
                    print(f"line {n}: golden DB: {', '.join(problems)}")
    finally:
        conn.close()
    print(f"{total - bad}/{total} line(s) OK against {_rel(golden)}")
    return 0 if bad == 0 and total > 0 else 1


def _check_blind_seal(run_id: str, golden: Path) -> Path:
    """Verify the seal, then burn it (one-shot) and return the blind tickets path."""
    seal = _verify_blind_seal(golden)
    seal["run_id"], seal["run_started_at"] = run_id, _now()
    _write_seal(seal)
    return _abs(seal["path"])


def _print_summary(summary: dict[str, Any]) -> None:
    for mode, m in summary["modes"].items():
        print(f"\n[{mode}] promptfoo={m['promptfoo']} intake_errors={m['intake_errors']}")
        for k, v in m["metrics"].items():
            print(f"  {k}: {json.dumps(v, ensure_ascii=False)}")


def cmd_run(args: argparse.Namespace) -> int:
    from aftersales.eval.runner import (
        PromptfooDriver,
        RunConfig,
        api_server,
        load_dotenv,
        run,
    )

    run_id = args.run_id or f"{args.dataset}-{time.strftime('%Y%m%d-%H%M%S')}"
    golden = _golden(args)
    if not golden.is_file():
        raise SystemExit(f"golden DB not found: {golden}")
    env = load_dotenv(ROOT / ".env")  # checked before a blind seal can be burned
    if not env.get("LLM_API_KEY"):
        raise SystemExit("LLM_API_KEY missing in .env")
    expected: dict[str, str] = {}
    if args.dataset == "blind":
        if args.limit is not None:
            raise SystemExit("the blind set always runs in full")
        seal = _verify_blind_seal(golden)  # both hashes + unused seal
        _preflight_blind(golden)  # still before the seal is burned
        dataset = _abs(seal["path"])
        expected = {
            "expected_dataset_sha256": seal["sha256"],
            "expected_golden_sha256": seal["golden_sha256"],
        }
    else:
        dataset = SEED
    run_dir = RUNS / run_id
    if run_dir.exists():
        raise SystemExit(f"run directory already exists: {run_dir}")
    run_dir.mkdir(parents=True)
    cfg = RunConfig(
        run_id=run_id,
        dataset=args.dataset,
        dataset_path=dataset,
        golden=golden,
        runs_root=RUNS,
        replay=args.replay,
        limit=args.limit,
        **expected,
    )
    print(f"run {run_id} ({args.dataset}) -> {run_dir}", flush=True)
    with api_server(run_dir, golden, env) as base:
        if args.dataset == "blind":
            # Burn the one-shot seal only now: run dir exists and the API is healthy, so
            # nothing but the evaluation itself can fail after this point.
            _check_blind_seal(run_id, golden)
        summary = run(cfg, base, PromptfooDriver(concurrency=args.concurrency))
    _print_summary(summary)
    print(f"\nsummary: {run_dir / 'summary.json'}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from aftersales.config import load_sop
    from aftersales.eval.report import render

    seed_dir = RUNS / args.seed_run
    seed = json.loads((seed_dir / "summary.json").read_text(encoding="utf-8"))
    blind = seal = None
    if args.blind_run:  # aggregates only: summary.json, never the per-ticket reports
        blind = json.loads((RUNS / args.blind_run / "summary.json").read_text(encoding="utf-8"))
        seal = json.loads(SEAL.read_text(encoding="utf-8"))
    REPORT.write_text(
        render(load_sop(), seed, seed_dir, blind, seal), encoding="utf-8", newline="\n"
    )
    print(f"wrote {REPORT}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    default_golden = _rel(GOLDEN)
    p = argparse.ArgumentParser(description="M8 eval")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seal")
    s.add_argument("--blind", default=str(BLIND))
    s.add_argument("--golden-db", default=None, help=f"default: {default_golden}")
    r = sub.add_parser("run")
    r.add_argument("--dataset", choices=["seed", "blind"], required=True)
    r.add_argument("--golden-db", default=None, help=f"default: {default_golden}")
    r.add_argument("--run-id")
    r.add_argument("--replay", type=int, default=3)
    r.add_argument("--concurrency", type=int, default=4)
    r.add_argument("--limit", type=int, default=None)
    g = sub.add_parser("report")
    g.add_argument("--seed-run", required=True)
    g.add_argument("--blind-run")
    v = sub.add_parser("validate", help="dataset owner only: field-level schema/reference check")
    v.add_argument("--dataset", required=True)
    v.add_argument("--golden-db", default=None, help=f"default: {default_golden}")
    args = p.parse_args(argv)
    handlers = {"seal": cmd_seal, "run": cmd_run, "report": cmd_report, "validate": cmd_validate}
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
