"""Shared helpers for M8 eval tests (synthetic data only; never the real blind set)."""

import json
from pathlib import Path

from aftersales.synth.generate import GenerationResult

SECRET = "SECRET-CONTENT-123"  # marker that must never appear in any output


def mismatched(generated: GenerationResult, tmp_path: Path) -> Path:
    """Seed tickets rewired to ids that do not exist in golden.db."""
    rows = [json.loads(x) for x in generated.seed_jsonl.read_text(encoding="utf-8").splitlines()]
    for r in rows[:3]:
        r["ticket"]["order_id"] = "O-" + SECRET
    p = tmp_path / "mismatch.jsonl"
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", "utf-8")
    return p
