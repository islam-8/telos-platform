"""End-to-end proofs: the closed loop in emulation, the hardware-mode probe path, and the real MQTT broker."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time

import numpy as np
import pytest

from fakes import LoopbackDevice
from telos.bus.local import LocalBus
from telos.bus.topics import T
from telos.clock import SimClock
from telos.config import Config
from telos.safety import TxInterlock
from telos.services.base import Ctx
from telos.services.phy import PhyService
from telos.services.platform import build_platform
from telos.services.ran import RanService
from telos.state import StateStore
from telos.telemetry.metrics import MetricsHub


@pytest.mark.slow
def test_acceptance_suite_passes_in_emulation():
    """Interference, fade/outage, fail-safe fallback and data-flow checks (see telos.tools.verify)."""
    from telos.tools import verify

    checks, _ = verify.run_all(quick=True, log=lambda *_: None)
    failed = [f"{c.name}: {c.detail}" for c in checks if not c.ok]
    assert not failed, "\n".join(failed)
    assert len(checks) >= 25


@pytest.mark.slow
def test_every_scenario_runs_clean(data_dir):
    for name in ("quiet", "interference-hop", "link-outage", "ntn-pass", "thermal-drift", "storm"):
        p = build_platform(Config(data_dir=data_dir, scenario={"name": name, "capture_s": 4.0}, phy={"probe": {"frames_per_tick": 2}}), stepped=True)
        p.run(50)
        assert all(h["errors"] == 0 for h in p.health().values()), (name, p.health())
        assert p.state.latest(T.LINK) is not None and p.state.latest(T.NETKPI).goodput_bps >= 0


def test_ntn_scenario_uses_the_satellite_model_for_the_backup_path(data_dir):
    p = build_platform(Config(data_dir=data_dir, scenario={"name": "ntn-pass", "capture_s": 4.0}), stepped=True)
    delays, ups = [], []
    for _ in range(130):
        p.step()
        b = p.state.latest(T.NETKPI).paths["B"]
        ups.append(b.up)
        if b.up and b.offered_bps > 0:
            delays.append(b.mean_delay_ms)
    assert True in ups and False in ups  # satellite passes come and go
    assert delays and 10 < np.median(delays) < 80  # LEO + ground segment latency, not the static 28 ms terrestrial default only


# ----------------------------------------------------------------------------- hardware-mode probe path over a software 'RF cable'
def _hw_ctx(tmp_path, **tx):
    cfg = Config(
        mode="hardware", data_dir=str(tmp_path), nodes={"synthetic": False},
        phy={"initial_channel": 1, "allowed_channels": [1, 2], "probe": {"frames_per_tick": 2, "payload_bytes": 32}},
        tx={"enabled": True, "gain_db": 0.0, "max_gain_db": 5.0, "attenuation_db": 60.0, "allowlist_hz": [[433.0e6, 435.0e6]], "audit_log": str(tmp_path / "tx.jsonl"), **tx},
    )
    bus = LocalBus()
    clock = SimClock()
    ctx = Ctx(cfg, bus, StateStore(bus), clock, clock.now(), MetricsHub(bus, "hardware"))
    il = TxInterlock(cfg.tx, env={"TELOS_ALLOW_TX": "1"}, clock=clock.now)
    dev = LoopbackDevice(cfg.phy.sample_rate, cfg.phy.center_hz, il, loss_db=55.0)
    return cfg, ctx, il, dev, clock


def test_hardware_probe_transmits_receives_and_decodes_through_the_interlock(tmp_path):
    cfg, ctx, il, dev, clock = _hw_ctx(tmp_path)
    phy, ran = PhyService(ctx, dev, il), RanService(ctx)
    phy.start()
    for _ in range(3):
        clock.advance(2.0)
        phy.tick(clock.now())
        ran.tick(clock.now())
    probe = ctx.state.latest(T.PROBE)
    assert probe.frames == 2 and probe.ok >= 1 and probe.snr_db > 15 and abs(probe.cfo_hz) < 2000
    link = ctx.state.latest(T.LINK)
    assert link.up and link.sinr_db > 15 and link.rsl_dbm is not None and link.control == "local"
    audit = [json.loads(x) for x in (tmp_path / "tx.jsonl").read_text().splitlines()]
    assert len(audit) >= 6 and all(a["outcome"] == "granted" for a in audit)
    assert ctx.state.latest(T.PHY_HEALTH).tx_enabled and dev.tx_calls >= 6


def test_hardware_probe_is_refused_on_channels_outside_the_allow_list_and_after_kill(tmp_path):
    cfg, ctx, il, dev, clock = _hw_ctx(tmp_path, allowlist_hz=[[433.3e6, 434.6e6]])
    phy = PhyService(ctx, dev, il)
    phy.start()
    phy.active_channel = 0  # 433.17 MHz +/- 0.24 MHz is partly outside the allow-list
    clock.advance(2.0)
    phy.tick(clock.now())
    assert ctx.state.latest(T.PROBE) is None and il.denied >= 1 and dev.tx_calls == 0
    phy.active_channel = 1
    clock.advance(2.0)
    phy.tick(clock.now())
    assert ctx.state.latest(T.PROBE) is not None and dev.tx_calls >= 1
    il.kill()
    before = dev.tx_calls
    clock.advance(2.0)
    phy.tick(clock.now())
    assert dev.tx_calls == before and not ctx.state.latest(T.PHY_HEALTH).tx_enabled


def test_receive_only_hardware_never_transmits_and_still_measures_the_spectrum(tmp_path):
    cfg = Config(mode="hardware", data_dir=str(tmp_path), nodes={"synthetic": False})
    bus = LocalBus()
    clock = SimClock()
    ctx = Ctx(cfg, bus, StateStore(bus), clock, clock.now(), None)
    il = TxInterlock(cfg.tx, env={})
    dev = LoopbackDevice(cfg.phy.sample_rate, cfg.phy.center_hz, il)
    phy = PhyService(ctx, dev, il)
    phy.start()
    clock.advance(2.0)
    phy.tick(clock.now())
    assert ctx.state.latest(T.SPECTRUM) is not None and ctx.state.latest(T.PROBE) is None and dev.tx_calls == 0


# ----------------------------------------------------------------------------- real Mosquitto broker
def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(shutil.which("mosquitto") is None, reason="mosquitto is not installed")
def test_real_broker_carries_node_telemetry_in_and_platform_events_out(tmp_path, data_dir):
    import paho.mqtt.client as mqtt

    from telos.edge import node_sim

    port = _free_port()
    conf = tmp_path / "m.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\npersistence false\n")
    broker = subprocess.Popen(["mosquitto", "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        url = f"mqtt://127.0.0.1:{port}"
        seen: list[dict] = []
        sub = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
        sub.on_connect = lambda c, u, f, rc, pr=None: c.subscribe("telos/v1/ran/link")
        sub.on_message = lambda c, u, msg: seen.append(json.loads(msg.payload))
        sub.connect("127.0.0.1", port)
        sub.loop_start()
        cfg = Config(data_dir=data_dir, scenario={"name": "quiet", "capture_s": 4.0}, nodes={"synthetic": False}, bus={"mqtt_url": url},
                     phy={"probe": {"frames_per_tick": 1}})
        p = build_platform(cfg, stepped=True)
        p.start()
        assert p.bridge.connected.wait(5.0)
        th = threading.Thread(target=node_sim.run, args=(url, 0.2, 3.0), daemon=True)
        th.start()
        for _ in range(8):
            time.sleep(0.45)
            p.step()
        th.join(timeout=5)
        nodes = {t.split("/")[-2] for t in p.state.match(T.NODE_TLM_ALL)}
        assert nodes == {"esp32-mast", "rpi-gw", "stm32-rf"}  # telemetry crossed the broker into the platform
        assert p.state.latest(T.node_telemetry("stm32-rf")).ts > 0  # MCU nodes have no RTC: stamped on receipt
        assert p.bridge.rx_count > 10 and p.bridge.tx_count > 20
        assert seen and seen[-1]["mcs"] in range(8) and seen[-1]["_o"] == p.bridge.origin  # events leave tagged with their origin
        p.stop()
        sub.loop_stop()
    finally:
        broker.terminate()
        broker.wait(timeout=5)


# ----------------------------------------------------------------------------- kernel data plane (needs root, veth and sch_netem)
def _netem_ok() -> bool:
    import os

    if os.geteuid() != 0 or not shutil.which("ip") or not shutil.which("tc"):
        return False
    r = subprocess.run("ip link add tvt0 type veth peer name tvt1 && tc qdisc add dev tvt0 root netem delay 1ms", shell=True, capture_output=True)
    subprocess.run("ip link del tvt0", shell=True, capture_output=True)
    return r.returncode == 0


@pytest.mark.netns
@pytest.mark.skipif(not _netem_ok(), reason="needs root, veth and the sch_netem kernel module")
def test_kernel_dataplane_applies_rf_derived_delay_and_reports_it():
    from telos.config import TransportCfg
    from telos.transport.linuxtc import LinuxFabric

    def sh(cmd: str) -> None:
        subprocess.run(cmd, shell=True, check=True, capture_output=True)

    ns_a, ns_b = "telos-t-a", "telos-t-b"
    try:
        sh(f"ip netns add {ns_a}; ip netns add {ns_b}")
        for tag, net in (("a", 1), ("b", 2)):
            sh(f"ip link add veth-{tag} netns {ns_a} type veth peer name veth-{tag}-p netns {ns_b}")
            sh(f"ip -n {ns_a} addr add 10.99.{net}.1/30 dev veth-{tag}; ip -n {ns_a} link set veth-{tag} up")
            sh(f"ip -n {ns_b} addr add 10.99.{net}.2/30 dev veth-{tag}-p; ip -n {ns_b} link set veth-{tag}-p up")
        sh(f"ip -n {ns_a} link set lo up; ip -n {ns_b} link set lo up")
        cfg = TransportCfg(
            paths=[{"name": "A", "kind": "rf", "iface": "veth-a", "nexthop": "10.99.1.2"}, {"name": "B", "iface": "veth-b", "nexthop": "10.99.2.2"}],
            linux={"netns": ns_a, "ping_targets": {"A": "10.99.1.2", "B": "10.99.2.2"}, "ping_count": 3, "ping_interval_s": 0.2},
        )
        fab = LinuxFabric(cfg)
        fab.set_state("A", capacity_bps=2e6, delay_ms=40.0, jitter_ms=0.0, loss=0.0, buffer_ms=300)
        fab.step(0.0, 1.0)
        k = fab.step(1.0, 2.0)
        assert k.paths["A"].loss_ratio == 0.0 and k.paths["A"].mean_delay_ms >= 38.0  # one-way delay set by netem
        assert k.paths["B"].mean_delay_ms < 5.0
        assert fab.controller.pin_all("B", 20.0, "test")[0]
    finally:
        subprocess.run(f"ip netns del {ns_a}; ip netns del {ns_b}", shell=True, capture_output=True)


def _sdn_ok() -> bool:
    import os

    return os.geteuid() == 0 and all(shutil.which(x) for x in ("ip", "nft", "sysctl"))


@pytest.mark.netns
@pytest.mark.skipif(not _sdn_ok(), reason="needs root, iproute2, nftables and sysctl")
def test_kernel_sdn_backend_programs_real_weighted_routes_and_dscp_marks():
    """Runs the route/nft back end against a real kernel inside a throw-away namespace pair (no netem needed)."""
    from telos.config import TransportCfg
    from telos.transport.linuxtc import LinuxRouteBackend
    from telos.transport.runner import Runner

    def sh(cmd: str) -> str:
        return subprocess.run(cmd, shell=True, check=True, capture_output=True, text=True).stdout

    ns = "telos-t-sdn"
    peer = "telos-t-sdn-p"
    try:
        sh(f"ip netns add {ns}; ip netns add {peer}")
        for tag, net in (("a", 1), ("b", 2)):
            sh(f"ip link add veth-{tag} netns {ns} type veth peer name veth-{tag}-p netns {peer}")
            sh(f"ip -n {ns} addr add 10.98.{net}.1/30 dev veth-{tag}; ip -n {ns} link set veth-{tag} up")
            sh(f"ip -n {peer} addr add 10.98.{net}.2/30 dev veth-{tag}-p; ip -n {peer} link set veth-{tag}-p up")
        cfg = TransportCfg(
            paths=[{"name": "A", "kind": "rf", "iface": "veth-a", "nexthop": "10.98.1.2"}, {"name": "B", "iface": "veth-b", "nexthop": "10.98.2.2"}],
            linux={"netns": ns},
        )
        be = LinuxRouteBackend(cfg, Runner(prefix=["ip", "netns", "exec", ns]))
        be.apply_weights({"voice": {"A": 0.3, "B": 0.7}, "interactive": {"A": 1.0, "B": 0.0}, "bulk": {"A": 0.0, "B": 1.0}})
        inside = lambda c: sh(f"ip netns exec {ns} {c}")
        t101 = inside("ip route show table 101")
        assert "nexthop via 10.98.1.2 dev veth-a weight 30" in t101 and "nexthop via 10.98.2.2 dev veth-b weight 70" in t101
        assert "default via 10.98.1.2 dev veth-a" in inside("ip route show table 102") and "default via 10.98.2.2 dev veth-b" in inside("ip route show table 103")
        rules = inside("ip rule show")
        assert all(f"fwmark {m} lookup {t}" in rules for m, t in (("0x11", 101), ("0x12", 102), ("0x13", 103)))
        ruleset = inside("nft list table inet telos")
        assert "ip dscp ef meta mark set 0x00000011" in ruleset and "ip dscp af21 meta mark set 0x00000012" in ruleset
        be.apply_weights({"voice": {"A": 1.0, "B": 0.0}})  # fail-back: only the route changes
        assert "nexthop" not in inside("ip route show table 101") and "via 10.98.1.2 dev veth-a" in inside("ip route show table 101")
    finally:
        subprocess.run(f"ip netns del {ns}; ip netns del {peer}", shell=True, capture_output=True)
