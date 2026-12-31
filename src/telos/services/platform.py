"""Platform assembly: builds the bus, state, services and back ends for either mode and runs them."""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telos.bus.local import LocalBus
from telos.bus.mqtt import MqttBridge
from telos.bus.topics import T
from telos.clock import SIM_EPOCH, Clock, SimClock, WallClock
from telos.config import Config, Mode
from telos.hal.base import SdrDevice
from telos.hal.factory import create_sdr
from telos.log import get_logger
from telos.net.capture import AfPacketSource
from telos.net.traffic import TrafficSource, load_pcap_timeline, synthetic_timeline
from telos.ran.core5g import Core5gAdapter
from telos.ran.orbital import LeoPass
from telos.safety import TxInterlock
from telos.services.ai import AiService
from telos.services.base import Ctx, Service
from telos.services.fabric import FabricService
from telos.services.faults import FaultService
from telos.services.nodes import NodesService
from telos.services.phy import PhyService
from telos.services.ran import RanService
from telos.sim.datasets import beacon_frequency, ensure_data
from telos.sim.nodes import SyntheticFleet
from telos.sim.scenario import ScenarioEngine
from telos.state import StateStore
from telos.telemetry.metrics import MetricsHub
from telos.transport.fabric import SimFabric
from telos.transport.linuxtc import LinuxFabric

log = get_logger("platform")
ORDER = ("nodes", "phy", "ran", "fabric", "faults", "ai")

# topics each service consumes - used to wire a service that runs alone (microservice mode) to the MQTT broker
SERVICE_INPUTS: dict[str, list[str]] = {
    "nodes": [T.NETKPI],
    "phy": [T.action("phy"), T.LINK],
    "ran": [T.SPECTRUM, T.PROBE, T.TRUTH, T.action("ran")],
    "fabric": [T.LINK, T.action("fabric"), T.CORE5G],
    "faults": ["telos/v1/#"],
    "ai": ["telos/v1/#"],
}


@dataclass
class Platform:
    cfg: Config
    bus: LocalBus
    state: StateStore
    clock: Clock
    ctx: Ctx
    services: list[Service]
    interlock: TxInterlock
    metrics: MetricsHub
    device: SdrDevice | None = None
    scenario: ScenarioEngine | None = None
    fleet: SyntheticFleet | None = None
    bridge: MqttBridge | None = None
    started_wall: float = field(default_factory=time.time)
    ai_enabled: bool = True
    _started: bool = False

    # ------------------------------------------------------------------ accessors
    def service(self, name: str) -> Service | None:
        return next((s for s in self.services if s.name == name), None)

    @property
    def phy(self) -> PhyService | None:
        s = self.service("phy")
        return s if isinstance(s, PhyService) else None

    @property
    def faults(self) -> FaultService | None:
        s = self.service("faults")
        return s if isinstance(s, FaultService) else None

    @property
    def ai(self) -> AiService | None:
        s = self.service("ai")
        return s if isinstance(s, AiService) else None

    @property
    def now(self) -> float:
        return self.clock.now()

    @property
    def t_rel(self) -> float:
        return self.ctx.rel(self.clock.now())

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Start the bridge and every service; if any step fails, undo what was started and re-raise."""
        if self._started:
            return
        started: list[Service] = []
        try:
            if self.bridge is not None:
                self.bridge.start()
            for s in self.services:
                s.start()
                started.append(s)
        except BaseException:
            for s in reversed(started):
                with contextlib.suppress(Exception):
                    s.stop()
            if self.bridge is not None:
                with contextlib.suppress(Exception):
                    self.bridge.stop()
            raise
        self._started = True

    def stop(self) -> None:
        for s in reversed(self.services):
            try:
                s.stop()
            except Exception:
                log.exception("stopping %s", s.name)
        if self.bridge is not None:
            self.bridge.stop()
        self.metrics.close()
        self._started = False

    # ------------------------------------------------------------------ execution
    def _tick_all(self, now: float) -> None:
        for s in self.services:
            if s.name == "ai" and not self.ai_enabled:
                continue
            s.run_tick(now)

    def step(self, dt: float | None = None) -> float:
        """Deterministic step (stepped clock only): advance time by one tick and run every service."""
        if not isinstance(self.clock, SimClock):
            raise RuntimeError("step() requires a simulated clock; use run_realtime() for live operation")
        self.start()
        self.clock.advance(dt if dt is not None else self.cfg.tick_s)
        now = self.clock.now()
        self._tick_all(now)
        return now

    def run(self, seconds: float) -> None:
        n = round(seconds / self.cfg.tick_s)
        for _ in range(n):
            self.step()

    async def run_realtime(self, stop: asyncio.Event) -> None:
        self.start()
        period = self.cfg.tick_s
        nxt = time.monotonic()
        while not stop.is_set():
            await asyncio.to_thread(self._tick_all, self.clock.now())
            nxt += period
            delay = nxt - time.monotonic()
            if delay < 0:  # overrun: resynchronise instead of bursting to catch up
                nxt, delay = time.monotonic(), 0.0
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)

    # ------------------------------------------------------------------ introspection
    def health(self) -> dict[str, Any]:
        return {s.name: s.health() for s in self.services}


def build_traffic(cfg: Config, default_pcap: Path | None) -> TrafficSource | None:
    tc = cfg.traffic
    target = tc.target_mbps * 1e6
    if tc.source == "none":
        return None
    if tc.source == "pcap":
        paths = tc.pcap_paths or ([str(default_pcap)] if default_pcap else [])
        if not paths:
            raise ValueError("traffic.source=pcap needs traffic.pcap_paths")
        return load_pcap_timeline(paths, target, tc.loop, tc.seed)
    return synthetic_timeline(30.0, tc.seed, tc.voice_calls, target, tc.loop)


def _prepared(cfg: Config) -> Config:
    """Copy the configuration and apply the scenario and emulation defaults."""
    cfg = cfg.model_copy(deep=True)
    if cfg.scenario.name == "ntn-pass":
        for p in cfg.transport.paths:
            if p.name != cfg.transport.primary and p.kind == "static":
                p.kind = "ntn"
    if cfg.mode is Mode.EMULATION and cfg.phy.reference_beacon_hz is None:
        cfg.phy.reference_beacon_hz = beacon_frequency(cfg.phy.plan())
    return cfg


@dataclass
class _Radio:
    device: SdrDevice
    scenario: ScenarioEngine | None
    fleet: SyntheticFleet | None
    pcap_path: Path | None


def _build_radio(cfg: Config, interlock: TxInterlock, holder: dict[str, PhyService]) -> _Radio:
    """The SDR back end plus, in emulation, the scenario engine and synthetic node fleet that feed it."""
    if cfg.mode is not Mode.EMULATION:
        fleet = SyntheticFleet(cfg.scenario.seed + 3, None) if cfg.nodes.synthetic else None
        return _Radio(create_sdr(cfg, interlock), None, fleet, None)
    _, pcap_path = ensure_data(cfg)
    scenario = ScenarioEngine(
        cfg.scenario, cfg.phy.plan(), cfg.phy.dbfs_to_dbm, cfg.phy.initial_channel,
        active_channel_fn=lambda: holder["phy"].active_channel if "phy" in holder else cfg.phy.initial_channel,
    )
    fleet = SyntheticFleet(cfg.scenario.seed + 3, scenario) if cfg.nodes.synthetic else None
    device = create_sdr(
        cfg, interlock, layer=scenario.iq_layer, ppm_error=(fleet.ppm_error if fleet else 0.0),
        temperature=(lambda: fleet.sdr_temperature_c) if fleet else None,
    )
    return _Radio(device, scenario, fleet, pcap_path)


def _build_service(name: str, ctx: Ctx, radio: _Radio, interlock: TxInterlock, holder: dict[str, PhyService]) -> Service | None:
    cfg = ctx.cfg
    if name == "nodes":
        return NodesService(ctx, radio.fleet)
    if name == "phy":
        holder["phy"] = PhyService(ctx, radio.device, interlock, radio.scenario)
        return holder["phy"]
    if name == "ran":
        core = None
        if cfg.ran.core5g.enabled and cfg.ran.core5g.metrics_urls:
            core = Core5gAdapter(cfg.ran.core5g.metrics_urls, cfg.ran.core5g.timeout_s, clock=ctx.clock.now)
        return RanService(ctx, core)
    if name == "fabric":
        return _build_fabric(ctx, radio)
    if name == "faults":
        return FaultService(ctx)
    if name == "ai" and cfg.ai.enabled:
        return AiService(ctx)
    return None


def _build_fabric(ctx: Ctx, radio: _Radio) -> FabricService:
    cfg = ctx.cfg
    fabric: SimFabric | LinuxFabric
    if cfg.transport.backend == "sim":
        fabric = SimFabric(cfg.transport, build_traffic(cfg, radio.pcap_path), seed=cfg.scenario.seed)
    else:
        fabric = LinuxFabric(cfg.transport)
    leo = LeoPass(time_scale=45.0) if any(p.kind == "ntn" for p in cfg.transport.paths) else None
    capture = AfPacketSource(cfg.traffic.capture_iface) if cfg.hardware and cfg.traffic.capture_iface else None
    return FabricService(ctx, fabric, radio.scenario, leo, capture)


def _build_bridge(cfg: Config, bus: LocalBus, only: list[str] | None) -> MqttBridge | None:
    if not cfg.bus.mqtt_url:
        return None
    sub = list(cfg.bus.bridge_in)
    for name in only or []:
        sub += SERVICE_INPUTS.get(name, [])
    return MqttBridge(
        bus, cfg.bus.mqtt_url, client_id=cfg.bus.client_id, publish_patterns=cfg.bus.bridge_out,
        subscribe_patterns=sorted(set(sub)),
    )


def build_platform(cfg: Config, stepped: bool = False, only: list[str] | None = None) -> Platform:
    """Create a platform. ``only`` restricts the service set (microservice mode, needs ``bus.mqtt_url``)."""
    cfg = _prepared(cfg)
    bus = LocalBus()
    state = StateStore(bus)
    clock: Clock = SimClock(SIM_EPOCH) if stepped else WallClock()
    t0 = clock.now()
    metrics = MetricsHub(bus, cfg.mode.value)
    ctx = Ctx(cfg, bus, state, clock, t0, metrics)
    interlock = TxInterlock(cfg.tx, clock=clock.now)
    wanted = set(only) if only else set(ORDER)
    holder: dict[str, PhyService] = {}
    radio = _build_radio(cfg, interlock, holder)
    built = (_build_service(name, ctx, radio, interlock, holder) for name in ORDER if name in wanted)
    services = [s for s in built if s is not None]
    return Platform(
        cfg=cfg, bus=bus, state=state, clock=clock, ctx=ctx, services=services, interlock=interlock, metrics=metrics,
        device=radio.device, scenario=radio.scenario, fleet=radio.fleet, bridge=_build_bridge(cfg, bus, only),
    )
