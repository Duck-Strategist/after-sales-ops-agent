"""M7: Docker Compose stack and the restart-recovery demo (SPEC §13.2), opt-in.

  $env:RUN_DOCKER = "1"; uv run pytest tests/docker -m docker

Runs real containers via subprocesses (the demo script talks to 127.0.0.1 only).
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(os.environ.get("RUN_DOCKER") != "1", reason="opt-in: RUN_DOCKER=1"),
]


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )


@pytest.mark.parametrize("variant", ["kill", "fault-exit"])
def test_restart_recovery_demo(variant: str) -> None:
    r = _run(sys.executable, "scripts/demo_restart_recovery.py", "--variant", variant)
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    assert "DEMO PASSED" in r.stdout


def test_compose_up_is_healthy() -> None:
    stamp = str(int(time.time()))
    env = {
        **os.environ,
        "COMPOSE_PROJECT_NAME": f"aftersaleshc{stamp}",
        "VAR_DIR": f"./var/healthcheck-{stamp}",
        "API_PORT": "18101",
        "UI_PORT": "18601",
    }
    try:
        up = _run("docker", "compose", "up", "-d", "--build", "--wait", env=env)
        assert up.returncode == 0, up.stdout[-4000:] + up.stderr[-4000:]
        ps = _run("docker", "compose", "ps", "--format", "{{.Service}} {{.Health}}", env=env)
        assert sorted(ps.stdout.split("\n")[:2]) == ["api healthy", "ui healthy"], ps.stdout
    finally:
        _run("docker", "compose", "down", env=env)
