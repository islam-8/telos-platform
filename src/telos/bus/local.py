"""In-process publish/subscribe bus with MQTT-style wildcards, retained messages and inboxes."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from telos.bus.topics import topic_matches
from telos.log import get_logger

log = get_logger("bus")
Handler = Callable[[str, Any], None]


@dataclass
class Subscription:
    pattern: str
    handler: Handler
    skip_origin: str | None = None
    active: bool = True

    def cancel(self) -> None:
        self.active = False


@dataclass
class BusStats:
    published: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    delivered: int = 0
    handler_errors: int = 0


class Inbox:
    """Thread-safe message collector; the owner drains it from its own tick."""

    def __init__(self, bus: LocalBus, patterns: list[str], maxlen: int = 2048) -> None:
        self._q: deque[tuple[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self.dropped = 0
        self._maxlen = maxlen
        self._subs = [bus.subscribe(p, self._on) for p in patterns]

    def _on(self, topic: str, event: Any) -> None:
        with self._lock:
            if len(self._q) == self._maxlen:
                self.dropped += 1
            self._q.append((topic, event))

    def drain(self) -> list[tuple[str, Any]]:
        with self._lock:
            items = list(self._q)
            self._q.clear()
        return items

    def close(self) -> None:
        for s in self._subs:
            s.cancel()


class LocalBus:
    """Synchronous dispatch: handlers run in the publisher's thread, errors never propagate."""

    def __init__(self, name: str = "telos") -> None:
        self.name = name
        self._lock = threading.RLock()
        self._subs: list[Subscription] = []
        self._retained: dict[str, Any] = {}
        self.stats = BusStats()

    def subscribe(
        self, pattern: str, handler: Handler, *, replay_retained: bool = True, skip_origin: str | None = None
    ) -> Subscription:
        sub = Subscription(pattern, handler, skip_origin)
        with self._lock:
            self._subs.append(sub)
            retained = [(t, e) for t, e in self._retained.items() if topic_matches(pattern, t)]
        if replay_retained:
            for topic, event in retained:
                self._deliver(sub, topic, event)
        return sub

    def publish(self, topic: str, event: Any, *, retain: bool = False, origin: str | None = None) -> int:
        with self._lock:
            self.stats.published[topic] += 1
            if retain:
                self._retained[topic] = event
            targets = [s for s in self._subs if s.active and topic_matches(s.pattern, topic)]
            self._subs = [s for s in self._subs if s.active]
        n = 0
        for sub in targets:
            if origin is not None and sub.skip_origin == origin:
                continue
            self._deliver(sub, topic, event)
            n += 1
        return n

    def _deliver(self, sub: Subscription, topic: str, event: Any) -> None:
        try:
            sub.handler(topic, event)
            self.stats.delivered += 1
        except Exception:  # a faulty consumer must never break the producer
            self.stats.handler_errors += 1
            log.exception("handler for %s failed on %s", sub.pattern, topic)

    def inbox(self, *patterns: str, maxlen: int = 2048) -> Inbox:
        return Inbox(self, list(patterns), maxlen)

    def subscribe_queue(
        self, pattern: str, loop: asyncio.AbstractEventLoop, maxsize: int = 256
    ) -> tuple[asyncio.Queue[tuple[str, Any]], Subscription]:
        """Bridge to asyncio consumers (WebSocket clients). Oldest item is dropped on overflow."""
        q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=maxsize)

        def _put(item: tuple[str, Any]) -> None:
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(item)

        def _handler(topic: str, event: Any) -> None:
            with contextlib.suppress(RuntimeError):  # event loop already closed
                loop.call_soon_threadsafe(_put, (topic, event))

        return q, self.subscribe(pattern, _handler, replay_retained=False)

    def retained(self, topic: str) -> Any | None:
        with self._lock:
            return self._retained.get(topic)

    def topics_seen(self) -> dict[str, int]:
        with self._lock:
            return dict(self.stats.published)
