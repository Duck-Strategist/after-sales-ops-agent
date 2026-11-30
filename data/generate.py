"""CLI: uv run python data/generate.py --seed 20261031 --out data/golden.db"""

import argparse
import sys
from pathlib import Path

from aftersales.config import PROJECT_ROOT
from aftersales.synth.assertions import DataAssertionError
from aftersales.synth.generate import DEFAULT_SEED, generate


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Generate golden.db and labeled seed tickets.")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--out", type=Path, default=PROJECT_ROOT / "data" / "golden.db")
    p.add_argument(
        "--seed-tickets", type=Path, default=PROJECT_ROOT / "eval" / "seed" / "tickets.jsonl"
    )
    p.add_argument(
        "--extra-tickets", type=Path, default=PROJECT_ROOT / "data" / "synthetic_tickets.jsonl"
    )
    args = p.parse_args(argv)
    try:
        res = generate(
            seed=args.seed,
            out_db=args.out,
            seed_jsonl=args.seed_tickets,
            extra_jsonl=args.extra_tickets,
        )
    except DataAssertionError as exc:
        print(f"DATA ASSERTION FAILED: {exc}", file=sys.stderr)
        return 1
    r = res.report
    print(f"golden.db        {res.db_path}  sha256={res.db_sha256}")
    print(f"seed tickets     {res.seed_jsonl}  sha256={res.seed_jsonl_sha256}")
    print(f"extra tickets    {res.extra_jsonl}  sha256={res.extra_jsonl_sha256}")
    print(
        f"customers={r.customers} orders={r.orders} lines={r.lines} "
        f"history_ledger={r.history_ledger_rows}"
    )
    print(f"seed levels={r.seed_level_counts} extras={r.extra_tickets}")
    print(f"assertions passed: {', '.join(r.passed)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
