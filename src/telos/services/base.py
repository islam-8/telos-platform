"""Service framework: tick-driven components that exchange events over the bus.

A tick reads the latest inputs (bus state / inboxes), does its work and publishes outputs. The same code runs
deterministically (stepped simulated clock, used by tests and benchmarks) or live (wall clock).
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from telos import models as m
from telos.bus.local import LocalBus
from telos.bus.topics import T
from telos.clock import Clock
from telos.config import Config
from telos.log import get_logger
from telos.state import StateStore
from telos.telemetry.metrics import MetricsHub


@dataclass
class Ctx:
    cfg: Config
    bus: LocalBus
    state: StateStore
    clock: Clock
    t0: float
    metrics: MetricsHub | None = None

    def rel(self, now: float) -> float:
        return now - self.t0


class Service(ABC):
    """A tick-driven component. Subclasses implement :meth:`tick`; failures are isolated by :meth:`run_tick`."""

    name = "service"

    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self.log = get_logger(self.name)
        self.ticks = 0
        self.errors = 0
        self.last_error = ""
        self.last_duration_s = 0.0

    def start(self) -> None:
        """Hook called once before the first tick."""
        return None

    def stop(self) -> None:
        """Hook called once when the platform shuts down."""
        return None

    @abstractmethod
    def tick(self, now: float) -> None:
        """Do one cycle of work at time ``now`` (read inputs, publish outputs)."""

    def run_tick(self, now: float) -> None:
        t = time.perf_counter()
        try:
            self.tick(now)
        except Exception as exc:  # one failing service must not stop the platform
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.log.exception("tick failed")
            if self.ctx.metrics is not None:
                self.ctx.metrics.tick_errors.labels(self.name).inc()
        finally:
            self.last_duration_s = time.perf_counter() - t
            self.ticks += 1
            if self.ctx.metrics is not None:
                self.ctx.metrics.tick_seconds.labels(self.name).observe(self.last_duration_s)

    def ack(self, action: m.Action, ok: bool, detail: str = "") -> None:
        self.ctx.bus.publish(
            T.ACK, m.Ack(ts=self.ctx.clock.now(), action_id=action.id, target=action.target, command=action.command, ok=ok, detail=detail)
        )

    @staticmethod
    def expired(action: m.Action, now: float) -> bool:
        return now - action.ts > action.ttl_s

    def health(self) -> dict[str, Any]:
        return {"ticks": self.ticks, "errors": self.errors, "last_error": self.last_error, "last_tick_ms": round(self.last_duration_s * 1e3, 2)}
