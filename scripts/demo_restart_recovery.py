"""Container restart-recovery demo (SPEC §13.2), cross-platform (no bash).

  uv run python scripts/demo_restart_recovery.py              # both variants
  uv run python scripts/demo_restart_recovery.py --variant kill
  uv run python scripts/demo_restart_recovery.py --variant fault-exit

Variant "kill": an L1 ticket waits for approval -> `docker compose kill api` ->
`docker compose up -d api` -> approve -> item DONE, ledger 1 row, 1 notification.

Variant "fault-exit": arm AFTER_LEDGER_COMMIT in exit mode -> approve -> the API process
dies with os._exit(137) right after the money commit -> restart -> the startup sweeper
only re-sends the notification and finalizes: ledger still 1 row, 1 notification.

Each run uses its own compose project and a fresh data directory under var/demo-*, so the
regular ./var database is never touched. The stack is taken down at the end
(`--keep` leaves it running). Exit code 0 only if every assertion holds.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "eval" / "seed" / "tickets.jsonl"
REVIEWER = {"X-Reviewer-Id": "demo", "X-Reviewer-Role": "senior_reviewer"}


class DemoError(AssertionError):
    pass


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise DemoError(msg)
    print(f"  OK {msg}", flush=True)


class Stack:
    def __init__(self, project: str, var_dir: Path, port: int) -> None:
        self.project = project
        self.env = {
            **os.environ,
            "COMPOSE_PROJECT_NAME": project,
            "VAR_DIR": str(var_dir),
            "API_PORT": str(port),
            "APP_ENV": "demo",
            "PROPOSER": "stub",
        }
        self.base = f"http://127.0.0.1:{port}"

    def compose(self, *args: str, check_rc: bool = True) -> None:
        cmd = ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"), *args]
        print(f"$ {' '.join(cmd[2:])}", flush=True)
        rc = subprocess.run(cmd, cwd=ROOT, env=self.env, check=False).returncode  # noqa: S603
        if check_rc and rc != 0:
            raise DemoError(f"docker compose {' '.join(args)} failed ({rc})")

    def wait_healthy(self, timeout_s: int = 120) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.base}/healthz", timeout=3).status_code == 200:
                    print("  OK API healthy", flush=True)
                    return
            except httpx.HTTPError:
                pass
            time.sleep(1)
        raise DemoError(f"API not healthy after {timeout_s}s")


class Api:
    def __init__(self, base: str) -> None:
        self.c = httpx.Client(base_url=base, timeout=30)

    def call(self, method: str, url: str, **kw: Any) -> Any:
        r = self.c.request(method, url, **kw)
        if r.status_code >= 400:
            raise DemoError(f"{method} {url} -> {r.status_code} {r.text}")
        return r.json()

    def ticket(self, tid: str) -> dict[str, Any]:
        data: dict[str, Any] = self.call("GET", f"/v1/tickets/{tid}")
        return data

    def counts(self, tid: str) -> tuple[int, int]:
        ledger = self.call("GET", "/v1/ledger", params={"ticket_id": tid})
        notes = self.call("GET", "/v1/notifications", params={"ticket_id": tid})
        return len(ledger), len(notes)


def seed_ticket(tid: str) -> dict[str, Any]:
    for line in SEED.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["ticket"]["ticket_id"] == tid:
            ticket: dict[str, Any] = row["ticket"]
            return ticket
    raise DemoError(f"seed ticket {tid} not found")


def to_awaiting(api: Api, tid: str) -> dict[str, Any]:
    api.call("POST", "/v1/tickets", json={"ticket": seed_ticket(tid), "mode": "workflow_v2"})
    state = api.call("POST", f"/v1/tickets/{tid}/process", json={"mode": "workflow_v2"})["state"]
    check(state == "AWAITING_APPROVAL", f"{tid} is AWAITING_APPROVAL")
    (item,) = [i for i in api.ticket(tid)["items"] if i["state"] == "AWAITING_APPROVAL"]
    return dict(item)


def approve(api: Api, item: dict[str, Any]) -> Any:
    return api.call(
        "POST",
        f"/v1/action-items/{item['id']}/decision",
        json={"decision": "APPROVE", "expected_version": item["version"]},
        headers=REVIEWER,
    )


def assert_done(api: Api, tid: str, item_id: str) -> None:
    items = {i["id"]: i for i in api.ticket(tid)["items"]}
    check(items[item_id]["state"] == "DONE", f"{item_id} is DONE")
    ledger, notes = api.counts(tid)
    check(ledger == 1, f"{tid}: ledger has exactly 1 row (got {ledger})")
    check(notes == 1, f"{tid}: exactly 1 notification (got {notes})")
    check(api.ticket(tid)["state"] == "CLOSED", f"{tid} is CLOSED")


def variant_kill(stack: Stack, api: Api) -> None:
    print("\n== variant kill: AWAITING_APPROVAL survives a hard kill ==", flush=True)
    item = to_awaiting(api, "S06")
    stack.compose("kill", "api")
    stack.compose("up", "-d", "api")
    stack.wait_healthy()
    check(api.ticket("S06")["state"] == "AWAITING_APPROVAL", "S06 still AWAITING_APPROVAL")
    res = approve(api, item)
    check(res["execution"]["outcome"] == "EXECUTED", "approval executed in the same request")
    assert_done(api, "S06", item["id"])


def variant_fault_exit(stack: Stack, api: Api) -> None:
    print("\n== variant fault-exit: crash right after the ledger commit ==", flush=True)
    item = to_awaiting(api, "S07")
    api.call("POST", "/v1/admin/faults", json={"point": "AFTER_LEDGER_COMMIT", "mode": "exit"})
    try:  # only a dropped connection counts as the crash; an HTTP error response fails
        approve(api, item)
    except httpx.TransportError as exc:
        print(f"  OK API process died during approval ({type(exc).__name__})", flush=True)
    else:
        raise DemoError("the API should have crashed during the approval")
    time.sleep(2)
    stack.compose("up", "-d", "api")  # no-op if the restart policy already restarted it
    stack.wait_healthy()
    assert_done(api, "S07", item["id"])  # startup sweep re-sent the notification only


VARIANTS: dict[str, Callable[[Stack, Api], None]] = {
    "kill": variant_kill,
    "fault-exit": variant_fault_exit,
}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--variant", choices=[*VARIANTS, "all"], default="all")
    p.add_argument("--port", type=int, default=18000)
    p.add_argument("--keep", action="store_true", help="leave the demo stack running")
    p.add_argument("--no-build", action="store_true")
    args = p.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may not be UTF-8
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    var_dir = ROOT / "var" / f"demo-{stamp}"
    var_dir.mkdir(parents=True)
    stack = Stack(f"aftersales-demo-{stamp.replace('-', '')}", var_dir, args.port)
    print(f"demo data dir: {var_dir}", flush=True)
    ok = False
    try:
        up = ["up", "-d", "api"] if args.no_build else ["up", "-d", "--build", "api"]
        stack.compose(*up)
        stack.wait_healthy()
        api = Api(stack.base)
        names = list(VARIANTS) if args.variant == "all" else [args.variant]
        for name in names:
            VARIANTS[name](stack, api)
        ok = True
    except DemoError as exc:
        print(f"\nDEMO FAILED: {exc}", file=sys.stderr, flush=True)
    finally:
        if not args.keep:
            stack.compose("down", check_rc=False)
    print("\nDEMO PASSED" if ok else "\nDEMO FAILED", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
