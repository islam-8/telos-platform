"""Embedded-node service: synthetic fleet (emulation), serial MCU readers, host sensors and freshness tracking."""

from __future__ import annotations

from telos import models as m
from telos.bus.topics import T
from telos.hal.hostsensors import read_host
from telos.hal.serialnode import SerialNodeReader
from telos.services.base import Ctx, Service
from telos.sim.nodes import SyntheticFleet


class NodesService(Service):
    name = "nodes"

    def __init__(self, ctx: Ctx, fleet: SyntheticFleet | None = None) -> None:
        super().__init__(ctx)
        self.fleet = fleet
        self.inbox = ctx.bus.inbox(T.NODE_TLM_ALL)
        self.last_seen: dict[str, float] = {}
        self.online: dict[str, bool] = {}
        self.readers: list[SerialNodeReader] = []
        self._seq = 0
        self._last_rel: float | None = None

    def start(self) -> None:
        for sp in self.ctx.cfg.nodes.serial_ports:
            reader = SerialNodeReader(sp.port, sp.baud, self._publish_node, node_id=sp.node_id, clock=self.ctx.clock.now)
            reader.start()
            self.readers.append(reader)

    def _publish_node(self, tlm: m.NodeTelemetry) -> None:
        self.ctx.bus.publish(T.node_telemetry(tlm.node_id), tlm)

    def stop(self) -> None:
        for r in self.readers:
            r.stop()

    def tick(self, now: float) -> None:
        cfg = self.ctx.cfg
        rel = self.ctx.rel(now)
        dt = rel - self._last_rel if self._last_rel is not None else cfg.tick_s
        self._last_rel = rel
        if self.fleet is not None:
            net: m.NetKpi | None = self.ctx.state.latest(T.NETKPI)
            rf = next((p.name for p in cfg.transport.paths if p.kind == "rf"), cfg.transport.primary)
            util = net.paths[rf].utilization if net is not None and rf in net.paths else 0.3
            for tlm in self.fleet.step(now, rel, util, dt):
                self.ctx.bus.publish(T.node_telemetry(tlm.node_id), tlm)
        if cfg.nodes.host_sensors:
            self._seq += 1
            tlm = read_host(cfg.nodes.host_node_id, now, self._seq)
            self.ctx.bus.publish(T.node_telemetry(tlm.node_id), tlm)
        for _topic, e in self.inbox.drain():
            self.last_seen[e.node_id] = now
        for node, seen in self.last_seen.items():
            online = now - seen <= cfg.nodes.stale_s
            if self.online.get(node) != online:
                self.online[node] = online
                self.ctx.bus.publish(
                    T.node_status(node), m.NodeStatus(ts=now, node_id=node, online=online, detail="" if online else "telemetry stale"),
                    retain=True,
                )
