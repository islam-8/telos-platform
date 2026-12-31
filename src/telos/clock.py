"""Clock abstractions: wall clock for live operation, steppable clock for deterministic runs."""

from __future__ import annotations

import threading
import time
from typing import Protocol

SIM_EPOCH = 1_800_000_000.0


class Clock(Protocol):
    """Source of the current time in seconds."""

    def now(self) -> float:
        """Return the current time (Unix seconds for the wall clock, simulated seconds otherwise)."""


class WallClock:
    def now(self) -> float:
        return time.time()


class SimClock:
    def __init__(self, start: float = SIM_EPOCH) -> None:
        self._t = start
        self._start = start
        self._lock = threading.Lock()

    def now(self) -> float:
        with self._lock:
            return self._t

    def advance(self, dt: float) -> float:
        with self._lock:
            self._t += dt
            return self._t

    @property
    def elapsed(self) -> float:
        with self._lock:
            return self._t - self._start
