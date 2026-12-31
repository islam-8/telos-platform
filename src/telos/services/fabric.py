"""Fabric service: turns link/backhaul state into path conditions, runs the data plane and publishes KPIs."""

from __future__ import annotations

from telos import models as m
from telos.bus.topics import T
from telos.config import PathCfg
from telos.net.capture import AfPacketSource
from telos.net.flows import FlowTracker
from telos.ran.abstraction import default_model
from telos.ran.orbital import LeoPass
from telos.services.base import Ctx, Service
from telos.sim.scenario import ScenarioEngine
from telos.transport.fabric import SimFabric
from telos.transport.linuxtc import LinuxFabric


class FabricService(Service):
    name = "fabric"

    def __init__(
        self, ctx: Ctx, fabric: SimFabric | LinuxFabric, scenario: ScenarioEngine | None = None,
        leo: LeoPass | None = None, capture: AfPacketSource | None = None,
    ) -> None:
        super().__init__(ctx)
        self.fabric, self.scenario, self.leo, self.capture = fabric, scenario, leo, capture
        self.model = default_model()
        self.inbox = ctx.bus.inbox(T.action("fabric"), T.CORE5G)
        self.tracker = FlowTracker(window_s=10.0) if capture is not None else None
        self._last_rel: float | None = None
        self._core: m.CoreKpi | None = None
        self.rf = next((p for p in ctx.cfg.transport.paths if p.kind == "rf"), None)

    def _apply_actions(self, now: float, rel: float) -> None:
        for topic, e in self.inbox.drain():
            if topic == T.CORE5G:
                self._core = e
                continue
            if not isinstance(e, m.Action):
                continue
            if self.expired(e, now):
                self.ack(e, False, "expired")
            elif e.command == "set_path_weights":
                emergency = bool(e.params.get("emergency")) or e.issued_by == "guardrails"
                ok, detail = self.fabric.controller.apply(e.params.get("weights", {}), rel, str(e.params.get("reason", e.issued_by)), emergency)
                self.ack(e, ok, detail)
            else:
                self.ack(e, False, f"unsupported command {e.command!r}")

    def _update_path(self, p: PathCfg, rel: float, link: m.LinkReport | None) -> None:
        outage = p.name in (self.scenario.outaged_paths(rel) if self.scenario else set())
        cfg = self.ctx.cfg
        if p.kind == "rf":
            if link is None:
                return
            cap = link.phy_rate_bps * cfg.ran.overhead
            if isinstance(self.fabric, SimFabric):
                harq = self.model.harq_from_bler(link.bler_eff, link.mcs, cfg.ran.harq_max_tx, 100)
                self.fabric.set_state(p.name, up=link.up and not outage, capacity_bps=cap, delay_ms=p.delay_ms, jitter_ms=p.jitter_ms,
                                      loss=p.loss, buffer_ms=p.buffer_ms, harq=harq, harq_rtt_ms=cfg.ran.harq_rtt_ms)
            else:  # kernel data plane: HARQ effects are folded into netem delay/loss
                extra = (link.harq_mean_tx - 1.0) * cfg.ran.harq_rtt_ms
                self.fabric.set_state(p.name, up=link.up and not outage, capacity_bps=cap, delay_ms=p.delay_ms + extra,
                                      jitter_ms=p.jitter_ms, loss=min(p.loss + link.residual_loss, 1.0), buffer_ms=p.buffer_ms)
        elif p.kind == "ntn" and self.leo is not None:
            s = self.leo.state(rel)
            self.fabric.set_state(p.name, up=s.visible and not outage, capacity_bps=s.capacity_bps, delay_ms=s.delay_ms or p.delay_ms,
                                  jitter_ms=max(p.jitter_ms, 3.0), loss=s.loss, buffer_ms=p.buffer_ms, harq=None)
        elif p.kind == "core5g":
            core_ok = self._core is None or (self._core.reachable and ((self._core.registered_ues or 0) >= 1 or (self._core.pdu_sessions or 0) >= 1))
            self.fabric.set_state(p.name, up=core_ok and not outage, capacity_bps=p.capacity_bps, delay_ms=p.delay_ms,
                                  jitter_ms=p.jitter_ms, loss=p.loss, buffer_ms=p.buffer_ms)
        else:
            self.fabric.set_state(p.name, up=not outage, capacity_bps=p.capacity_bps, delay_ms=p.delay_ms, jitter_ms=p.jitter_ms,
                                  loss=p.loss, buffer_ms=p.buffer_ms)

    def tick(self, now: float) -> None:
        rel = self.ctx.rel(now)
        t0 = self._last_rel if self._last_rel is not None else rel - self.ctx.cfg.tick_s
        self._last_rel = rel
        self._apply_actions(now, rel)
        link: m.LinkReport | None = self.ctx.state.latest(T.LINK)
        for p in self.ctx.cfg.transport.paths:
            self._update_path(p, rel, link)
        kpi = self.fabric.step(t0, rel, ts=now)
        self.ctx.bus.publish(T.NETKPI, kpi)
        if self.capture is not None and self.tracker is not None:
            for pkt in self.capture.read(0.1):
                self.tracker.update(pkt)
            st = self.tracker.snapshot(now)
            self.ctx.bus.publish(
                T.TRAFFIC_LIVE,
                m.TrafficLive(ts=now, iface=self.ctx.cfg.traffic.capture_iface or "", throughput_bps=st.throughput_bps,
                              active_flows=st.active_flows, rtp_streams=st.rtp_streams, rtp_loss_ratio=st.rtp_loss_ratio,
                              rtp_jitter_ms=st.rtp_jitter_ms, tcp_retrans_ratio=st.tcp_retrans_ratio, tcp_rtt_ms=st.tcp_rtt_ms),
            )

    def stop(self) -> None:
        if self.capture is not None:
            self.capture.close()
