from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    """Abstraction over wall-clock time so reminder timing tests can inject a clock."""

    def now(self) -> datetime:
        """Return a timezone-aware UTC datetime."""


class SystemClock:
    """Real UTC wall clock."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FrozenClock:
    """Deterministic clock for tests and simulations."""

    def __init__(self, current: datetime) -> None:
        if current.tzinfo is None:
            raise ValueError("FrozenClock datetime must be timezone-aware")
        self._current = current.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._current

    def set(self, new_time: datetime) -> None:
        if new_time.tzinfo is None:
            raise ValueError("FrozenClock datetime must be timezone-aware")
        self._current = new_time.astimezone(timezone.utc)
