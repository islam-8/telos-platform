"""Fault service: evaluates alarm rules, correlates root causes and tracks service-level objectives."""

from __future__ import annotations

from telos import models as m
from telos.bus.topics import T
from telos.services.base import Ctx, Service
from telos.telemetry.faults import AlarmManager, build_metric_view, load_rules
from telos.telemetry.slo import SloTracker


class FaultService(Service):
    name = "faults"

    def __init__(self, ctx: Ctx) -> None:
        super().__init__(ctx)
        self.manager = AlarmManager(load_rules(ctx.cfg.alarms.rules_file))
        self.voice_slo = SloTracker("voice", objective=0.95)
        self.external: dict[str, m.Alarm] = {}  # alarms ingested from Prometheus Alertmanager
        ctx.bus.subscribe(T.ALARM, self._on_alarm)

    def _on_alarm(self, _topic: str, a: m.Alarm) -> None:
        if a.id.startswith("PRM-"):
            if a.state == "cleared":
                self.external.pop(a.id, None)
            else:
                self.external[a.id] = a

    def active(self) -> list[m.Alarm]:
        return [*self.manager.active(), *self.external.values()]

    def tick(self, now: float) -> None:
        state = self.ctx.state
        view = build_metric_view(state, now)
        mos = view.get("net.voice_mos")
        if mos is not None:
            self.voice_slo.observe(mos >= 3.6)
        slo = self.voice_slo.report(now)
        self.ctx.bus.publish(T.SLO, slo)
        view["slo.voice.breached"] = 1.0 if slo.breached else 0.0
        ctx = {"channel": int(view.get("phy.interfered_channel", 0))}
        for alarm in self.manager.evaluate(view, now, ctx):
            self.ctx.bus.publish(T.ALARM, alarm)
