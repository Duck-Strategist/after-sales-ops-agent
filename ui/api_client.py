"""Thin HTTP client for the approval console (SPEC §10.3).

Pure HTTP: only httpx; never imports the `aftersales` package (AST-tested). Any
httpx.Client works as transport, so tests can pass FastAPI's TestClient.
"""

import os
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://localhost:8000"
TIMEOUT_SECONDS = 30


@dataclass
class ApiError(Exception):
    status: int
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.status} {self.code}: {self.message}"


class ApiClient:
    def __init__(self, http: httpx.Client) -> None:
        self.http = http

    @classmethod
    def from_env(cls) -> "ApiClient":
        base = os.environ.get("API_BASE_URL", DEFAULT_BASE_URL)
        return cls(httpx.Client(base_url=base, timeout=TIMEOUT_SECONDS))

    # ------------------------------------------------------------------ plumbing
    def _call(self, method: str, url: str, **kw: Any) -> Any:
        r = self.http.request(method, url, **kw)
        if r.status_code >= 400:
            try:
                body = r.json()
                code = str(body.get("code", "ERROR"))
                message = str(body.get("message", body.get("detail", r.text)))
            except ValueError:
                code, message = "ERROR", r.text
            raise ApiError(r.status_code, code, message)
        return r.json()

    # ------------------------------------------------------------------ endpoints
    def health(self) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", "/healthz")
        return result

    def approvals(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self._call(
            "GET", "/v1/approvals", params={"state": "AWAITING_APPROVAL"}
        )
        return result

    def ticket(self, ticket_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", f"/v1/tickets/{ticket_id}")
        return result

    def evidence(self, ticket_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", f"/v1/tickets/{ticket_id}/evidence")
        return result

    def decide(
        self,
        item_id: str,
        *,
        decision: str,
        expected_version: int,
        reviewer_id: str,
        reviewer_role: str,
        amount_cny_cents: int | None = None,
        comment: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"decision": decision, "expected_version": expected_version}
        if amount_cny_cents is not None:
            body["amount_cny_cents"] = amount_cny_cents
        if comment:
            body["comment"] = comment
        result: dict[str, Any] = self._call(
            "POST",
            f"/v1/action-items/{item_id}/decision",
            json=body,
            headers={"X-Reviewer-Id": reviewer_id, "X-Reviewer-Role": reviewer_role},
        )
        return result

    def ledger(self, ticket_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if ticket_id:
            params["ticket_id"] = ticket_id
        result: list[dict[str, Any]] = self._call("GET", "/v1/ledger", params=params)
        return result

    def outbox(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        result: list[dict[str, Any]] = self._call("GET", "/v1/outbox", params=params)
        return result


def yuan(cents: int | None) -> str:
    """Integer cents -> '¥12.34' without floats."""
    if cents is None:
        return "—"
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{sign}¥{c // 100}.{c % 100:02d}"


def money(cents: int, currency: str) -> str:
    """Original-currency integer cents -> 'USD 24.99' (no floats)."""
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{currency} {sign}{c // 100}.{c % 100:02d}"


def window_text(win: dict[str, Any]) -> str:
    """After-sales window status; the in/out decision comes from `within_window`
    (hours_left truncates toward zero, so it is 0 for the first hour either side)."""
    if "seconds_left" not in win:
        return "未签收"
    hours = abs(int(win["hours_left"]))
    span = f"{hours} 小时" if hours >= 1 else "不足 1 小时"
    return f"剩余 {span}" if win["within_window"] else f"已超出 {span}"


def parse_yuan(text: str) -> int:
    """'12.3' / '12.34' / '12' -> integer cents; rejects more than 2 decimals."""
    t = text.strip().replace("¥", "").replace(",", "")
    if not t:
        raise ValueError("请输入金额")
    whole, _, frac = t.partition(".")
    if not whole.isdigit() or (frac and not frac.isdigit()) or len(frac) > 2:
        raise ValueError(f"无效金额：{text}")
    return int(whole) * 100 + int(frac.ljust(2, "0") or "0")
