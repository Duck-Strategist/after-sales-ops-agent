import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from aftersales.db.connection import connect, init_schema
from aftersales.synth.generate import GenerationResult, generate


@pytest.fixture(scope="session")
def generated(tmp_path_factory: pytest.TempPathFactory) -> GenerationResult:
    out = tmp_path_factory.mktemp("gen1")
    return generate(
        out_db=out / "golden.db",
        seed_jsonl=out / "tickets.jsonl",
        extra_jsonl=out / "synthetic_tickets.jsonl",
    )


@pytest.fixture
def golden_conn(generated: GenerationResult) -> Iterator[sqlite3.Connection]:
    conn = connect(generated.db_path, journal_mode="DELETE")
    yield conn
    conn.close()


@pytest.fixture
def v2_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """Empty DB with base schema + workflow_v2 guards."""
    conn = connect(tmp_path / "v2.db")
    init_schema(conn, with_guards=True)
    yield conn
    conn.close()


@pytest.fixture
def baseline_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """Empty DB with base schema only (baseline_v1 sandbox shape)."""
    conn = connect(tmp_path / "v1.db")
    init_schema(conn, with_guards=False)
    yield conn
    conn.close()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """--force-enable-socket is only for the opt-in smoke run (CLAUDE.md §3): refuse it when
    any non-smoke test is collected, so unit/integration tests never get network."""
    if not config.getoption("--force-enable-socket"):
        return
    offenders = [i.nodeid for i in items if not i.get_closest_marker("smoke")]
    if offenders:
        raise pytest.UsageError(
            "--force-enable-socket is only allowed for smoke tests; "
            f"{len(offenders)} non-smoke test(s) collected, e.g. {offenders[0]}"
        )
