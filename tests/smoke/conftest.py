"""Real-API smoke tests (SPEC §14.1 M5). Opt-in only; they cost money.

Run (PowerShell), after putting LLM_API_KEY in .env:
    $env:RUN_SMOKE = "1"; uv run pytest tests/smoke -m smoke --force-enable-socket

`--force-enable-socket` is passed on that command line only; the project-wide pytest
config keeps `--disable-socket` for every unit/integration run (CLAUDE.md §3).
"""

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv() -> None:
    """Minimal .env reader (KEY=VALUE lines); never prints values."""
    env = ROOT / ".env"
    if not env.is_file():
        return
    for raw in env.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    smoke = [i for i in items if i.get_closest_marker("smoke")]
    if not smoke:
        return
    reason = None
    if os.environ.get("RUN_SMOKE") != "1":
        reason = "real-API smoke tests are opt-in: set RUN_SMOKE=1"
    elif not config.getoption("--force-enable-socket"):
        reason = "smoke tests need network: pass --force-enable-socket on the command line"
    else:
        _load_dotenv()
        if not os.environ.get("LLM_API_KEY"):
            reason = "LLM_API_KEY is not set (.env)"
    if reason:
        for item in smoke:
            item.add_marker(pytest.mark.skip(reason=reason))
