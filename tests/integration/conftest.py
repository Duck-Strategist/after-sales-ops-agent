"""Shared integration fixtures: the real API app under uvicorn on loopback (mock LLMs)."""

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn

from aftersales.api.app import Settings, create_app
from aftersales.db.connection import clone_database
from aftersales.domain.clock import ANCHOR_NOW, FixedClock
from aftersales.eval.runner import free_port
from aftersales.state.proposer import LabelStubProposer
from aftersales.synth.generate import GenerationResult
from tests.baseline_helpers import agent, naive_policy
from tests.exec_helpers import SOP


@pytest.fixture
def server(generated: GenerationResult, tmp_path: Path) -> Iterator[tuple[str, Path]]:
    runs = tmp_path / "runs"
    main = tmp_path / "main.db"
    clone_database(generated.db_path, main, with_guards=True)
    settings = Settings(
        db_path=main,
        clock=FixedClock(ANCHOR_NOW),
        sop=SOP,
        proposer=LabelStubProposer(generated.seeds),
        baseline_agent=agent(naive_policy),
        app_env="eval",
        runs_root=runs,
    )
    port = free_port()
    srv = uvicorn.Server(
        uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning")
    )
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 20
    while not srv.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", runs
    srv.should_exit = True
    t.join(timeout=10)
