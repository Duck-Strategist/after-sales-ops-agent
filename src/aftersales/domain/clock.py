"""Injectable clock. Business code must never call datetime.now() directly (CLAUDE.md §3)."""

from datetime import UTC, datetime, timedelta
from typing import Protocol

ANCHOR_NOW = datetime(2026, 10, 31, 23, 59, 59, tzinfo=UTC)


def to_iso(dt: datetime) -> str:
    """Serialize a UTC datetime as 'YYYY-MM-DDTHH:MM:SSZ'."""
    if dt.tzinfo is None:
        raise ValueError("naive datetime is not allowed")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    """Parse a 'YYYY-MM-DDTHH:MM:SSZ' string into an aware UTC datetime."""
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


class Clock(Protocol):
    def now(self) -> datetime: ...


class FixedClock:
    """Deterministic clock for data generation, tests and eval. Can be advanced."""

    def __init__(self, now: datetime = ANCHOR_NOW) -> None:
        if now.tzinfo is None:
            raise ValueError("naive datetime is not allowed")
        self._now = now

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now = self._now + delta


class SystemClock:
    """Wall clock (UTC). Only for demo/production wiring."""

    def now(self) -> datetime:
        return datetime.now(UTC)
