"""Named fault-injection points (SPEC §7.5). Active only when APP_ENV is test or demo.

Arm a point for the next `times` hits; each hit then raises InjectedFaultError, or for
AFTER_LEDGER_COMMIT in "exit" mode terminates the process with os._exit(137) to emulate
a hard crash (kill -9) right after the money transaction committed.
"""

import os
import threading
from enum import StrEnum
from typing import Literal

ENABLED_ENVS = frozenset({"test", "demo"})


class FaultPoint(StrEnum):
    AFTER_LEDGER_COMMIT = "AFTER_LEDGER_COMMIT"
    NOTIFY_RAISE = "NOTIFY_RAISE"
    FINALIZE_RAISE = "FINALIZE_RAISE"


class InjectedFaultError(RuntimeError):
    """Raised by an armed fault point (never in production)."""


class FaultsDisabledError(RuntimeError):
    pass


class FaultInjector:
    def __init__(self, app_env: str | None = None) -> None:
        self._env = app_env if app_env is not None else os.environ.get("APP_ENV", "prod")
        self._lock = threading.Lock()
        self._armed: dict[FaultPoint, int] = {}
        self._modes: dict[FaultPoint, Literal["raise", "exit"]] = {}

    @property
    def enabled(self) -> bool:
        return self._env in ENABLED_ENVS

    def arm(
        self, point: FaultPoint, times: int = 1, mode: Literal["raise", "exit"] = "raise"
    ) -> None:
        if not self.enabled:
            raise FaultsDisabledError(f"fault injection is disabled in APP_ENV={self._env}")
        if times < 1:
            raise ValueError("times must be >= 1")
        if mode == "exit" and point is not FaultPoint.AFTER_LEDGER_COMMIT:
            raise ValueError("exit mode is only supported for AFTER_LEDGER_COMMIT")
        with self._lock:
            self._armed[point] = times
            self._modes[point] = mode

    def clear(self) -> None:
        with self._lock:
            self._armed.clear()
            self._modes.clear()

    def armed(self) -> dict[str, int]:
        with self._lock:
            return {p.value: n for p, n in self._armed.items()}

    def hit(self, point: FaultPoint) -> None:
        """No-op unless enabled and armed; otherwise consume one shot and fail."""
        if not self.enabled:
            return
        with self._lock:
            left = self._armed.get(point, 0)
            if left <= 0:
                return
            if left == 1:
                self._armed.pop(point)
            else:
                self._armed[point] = left - 1
            mode = self._modes.get(point, "raise")
        if mode == "exit":  # pragma: no cover - exercised in a subprocess (kill-9 test)
            os._exit(137)
        raise InjectedFaultError(f"injected fault at {point.value}")


NO_FAULTS = FaultInjector(app_env="prod")
