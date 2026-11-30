"""Generation entry point: builds golden.db + labeled ticket JSONL deterministically.

Outputs are written to temp files first and only moved into place after every
assertion passes, so a failed run never leaves a half-valid golden.db behind.
"""

import hashlib
import json
import os
import random
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from aftersales.db.connection import connect, init_schema
from aftersales.domain.clock import ANCHOR_NOW
from aftersales.eval.labels import LabeledTicket
from aftersales.synth.assertions import AssertionReport, run_all
from aftersales.synth.background import populate_background
from aftersales.synth.builder import DatasetBuilder
from aftersales.synth.scenarios import build_extra_tickets, build_seed_tickets

DEFAULT_SEED = 20261031


@dataclass(frozen=True)
class GenerationResult:
    db_path: Path
    seed_jsonl: Path
    extra_jsonl: Path
    db_sha256: str
    seed_jsonl_sha256: str
    extra_jsonl_sha256: str
    report: AssertionReport
    seeds: list[LabeledTicket]
    extras: list[LabeledTicket]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _dump_jsonl(tickets: list[LabeledTicket], path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for t in tickets:
            fh.write(json.dumps(t.model_dump(mode="json"), ensure_ascii=False, sort_keys=True))
            fh.write("\n")


def load_jsonl(path: Path) -> list[LabeledTicket]:
    with path.open(encoding="utf-8") as fh:
        return [LabeledTicket.model_validate_json(line) for line in fh if line.strip()]


def build_dataset(
    seed: int, now: datetime
) -> tuple[DatasetBuilder, list[LabeledTicket], list[LabeledTicket]]:
    b = DatasetBuilder()
    seeds = build_seed_tickets(b, now)
    extras = build_extra_tickets(b, now)
    populate_background(b, random.Random(seed), now)
    return b, seeds, extras


def generate(
    *,
    seed: int = DEFAULT_SEED,
    out_db: Path,
    seed_jsonl: Path,
    extra_jsonl: Path,
    now: datetime = ANCHOR_NOW,
) -> GenerationResult:
    builder, seeds, extras = build_dataset(seed, now)

    for p in (out_db, seed_jsonl, extra_jsonl):
        p.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = out_db.with_name(out_db.name + ".tmp")
    tmp_db.unlink(missing_ok=True)

    # DELETE journal mode: golden.db is a single self-contained, byte-reproducible artifact.
    # Golden DB carries the base schema only; v2 sandboxes load guards.sql on copy (SPEC §9.5).
    conn = connect(tmp_db, journal_mode="DELETE")
    try:
        init_schema(conn, with_guards=False)
        builder.write(conn)
        report = run_all(conn, seeds, extras, now)
    except BaseException:
        conn.close()
        tmp_db.unlink(missing_ok=True)  # never leave a half-valid DB behind
        raise
    conn.close()

    tmp_seed = seed_jsonl.with_name(seed_jsonl.name + ".tmp")
    tmp_extra = extra_jsonl.with_name(extra_jsonl.name + ".tmp")
    _dump_jsonl(seeds, tmp_seed)
    _dump_jsonl(extras, tmp_extra)
    os.replace(tmp_db, out_db)
    os.replace(tmp_seed, seed_jsonl)
    os.replace(tmp_extra, extra_jsonl)

    return GenerationResult(
        db_path=out_db,
        seed_jsonl=seed_jsonl,
        extra_jsonl=extra_jsonl,
        db_sha256=sha256_file(out_db),
        seed_jsonl_sha256=sha256_file(seed_jsonl),
        extra_jsonl_sha256=sha256_file(extra_jsonl),
        report=report,
        seeds=seeds,
        extras=extras,
    )
