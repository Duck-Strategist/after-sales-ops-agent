"""M7: restart demo script logic (no Docker): crash detection must not accept HTTP errors."""

import importlib.util
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

PATH = Path(__file__).resolve().parents[2] / "scripts" / "demo_restart_recovery.py"
spec = importlib.util.spec_from_file_location("demo_restart_recovery", PATH)
assert spec and spec.loader
demo = importlib.util.module_from_spec(spec)
sys.modules["demo_restart_recovery"] = demo
spec.loader.exec_module(demo)


class FakeStack:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def compose(self, *args: str, check_rc: bool = True) -> None:
        self.calls.append(args)

    def wait_healthy(self, timeout_s: int = 120) -> None:
        self.calls.append(("healthy",))


def _api(approve_effect: Exception | None) -> Any:
    items = [{"id": "S07:i", "state": "AWAITING_APPROVAL", "version": 1}]

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p.endswith("/decision"):
            if approve_effect is not None:
                raise approve_effect
            return httpx.Response(409, json={"code": "TICKET_CLOSED"})
        if p == "/v1/tickets/S07/process":
            return httpx.Response(200, json={"state": "AWAITING_APPROVAL"})
        if p == "/v1/tickets/S07":
            return httpx.Response(200, json={"state": "AWAITING_APPROVAL", "items": items})
        return httpx.Response(200, json={"armed": {}})

    api = demo.Api("http://x")
    api.c = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://x")
    return api


def test_http_error_response_is_not_accepted_as_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(demo.time, "sleep", lambda s: None)
    stack = FakeStack()
    with pytest.raises(demo.DemoError, match="409"):
        demo.variant_fault_exit(stack, _api(None))
    assert stack.calls == []  # never proceeded to the restart


def test_dropped_connection_counts_as_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(demo.time, "sleep", lambda s: None)
    stack = FakeStack()
    api = _api(httpx.RemoteProtocolError("Server disconnected"))
    with pytest.raises(demo.DemoError, match=r"is DONE"):
        demo.variant_fault_exit(stack, api)  # fake API never reaches DONE afterwards
    assert ("up", "-d", "api") in stack.calls and ("healthy",) in stack.calls
