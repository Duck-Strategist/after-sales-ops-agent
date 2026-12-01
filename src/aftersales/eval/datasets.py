"""Labeled evaluation datasets (seed set, sealed blind set), SPEC §11.3–§11.4, §12.5.

Loading never echoes dataset content: validation errors report only the line number and
the error type/count, because the blind set must not be read or inferred during
development (CLAUDE.md §4). Pydantic's own messages include input values, so they are
deliberately not propagated.
"""

import hashlib
import json
from pathlib import Path

from pydantic import ValidationError

from aftersales.eval.labels import LabeledTicket


class DatasetError(ValueError):
    """Dataset unreadable or invalid. The message never contains dataset content."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_labeled(path: Path) -> list[LabeledTicket]:
    """Parse a labeled JSONL dataset; content-free errors; ticket ids must be unique."""
    if not path.is_file():
        raise DatasetError(f"dataset not found: {path}")
    out: list[LabeledTicket] = []
    seen: set[str] = set()
    with path.open(encoding="utf-8") as f:
        for n, raw in enumerate(f, start=1):
            if not raw.strip():
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                raise DatasetError(f"line {n}: not valid JSON") from None
            try:
                lt = LabeledTicket.model_validate(data)
            except ValidationError as exc:
                raise DatasetError(
                    f"line {n}: does not match the labeled-ticket schema "
                    f"({exc.error_count()} error(s))"
                ) from None
            if lt.ticket.ticket_id in seen:
                raise DatasetError(f"line {n}: duplicate ticket id")
            seen.add(lt.ticket.ticket_id)
            out.append(lt)
    if not out:
        raise DatasetError("dataset is empty")
    return out


def write_labeled(path: Path, labels: list[LabeledTicket]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for lt in labels:
            f.write(lt.model_dump_json() + "\n")
