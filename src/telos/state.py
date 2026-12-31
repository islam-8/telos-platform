"""Latest-value cache and short history of every bus topic (thread-safe)."""

from __future__ import annotations

import threading
from collections import deque
from typing import Any

from telos.bus.local import LocalBus
from telos.bus.topics import topic_matches

_HISTORY_DEFAULT = 300
_HISTORY_OVERRIDE = {"telos/v1/phy/spectrum": 40}


class StateStore:
    def __init__(self, bus: LocalBus, history: int = _HISTORY_DEFAULT) -> None:
        self._lock = threading.RLock()
        self._latest: dict[str, Any] = {}
        self._hist: dict[str, deque[Any]] = {}
        self._history = history
        self._sub = bus.subscribe("#", self._on)

    def _on(self, topic: str, event: Any) -> None:
        with self._lock:
            self._latest[topic] = event
            q = self._hist.get(topic)
            if q is None:
                q = deque(maxlen=_HISTORY_OVERRIDE.get(topic, self._history))
                self._hist[topic] = q
            q.append(event)

    def latest(self, topic: str) -> Any | None:
        with self._lock:
            return self._latest.get(topic)

    def history(self, topic: str, n: int | None = None) -> list[Any]:
        with self._lock:
            items = list(self._hist.get(topic, ()))
        return items if n is None else items[-n:]

    def match(self, pattern: str) -> dict[str, Any]:
        with self._lock:
            return {t: e for t, e in self._latest.items() if topic_matches(pattern, t)}

    def topics(self) -> list[str]:
        with self._lock:
            return sorted(self._latest)
