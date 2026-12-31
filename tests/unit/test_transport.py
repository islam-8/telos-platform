from __future__ import annotations

import json

import numpy as np
import pytest

from telos.config import PathCfg, TransportCfg
from telos.net import traffic
from telos.net.packets import BULK, INTERACTIVE, VOICE
from telos.net.traffic import PacketBatch
from telos.ran import abstraction as ab
from telos.transport import runner as runner_mod
from telos.transport.controller import BackendError, SdnController
from telos.transport.fabric import PathSim, PathState, SimFabric
from telos.transport.linuxtc import LinuxFabric, LinuxRouteBackend, LinuxShaper, netem_args
from telos.transport.ovs import OvsBackend
from telos.transport.runner import CommandError, Result, Runner


def _batch(n, size, cls, span=1.0, flow=1):
    t = np.linspace(0, span, n, endpoint=False)
    return PacketBatch(t, np.full(n, size, np.int32), np.full(n, flow, np.int64), np.full(n, cls, np.int8))


# ----------------------------------------------------------------------------- queueing model
def test_path_never_delivers_more_than_capacity_and_queues_the_rest():
    sim = PathSim("A", PathState(capacity_bps=400e3, delay_ms=5, jitter_ms=0, buffer_ms=500), seed=1)
    kpi = sim.step(_batch(300, 1000, INTERACTIVE), 0.0, 1.0)  # 2.4 Mb/s offered
    assert kpi.delivered_bps <= 400e3 * 1.01 and kpi.delivered_bps > 300e3
    assert kpi.queue_bytes > 0 and kpi.utilization > 0.9
    kpi2 = sim.step(PacketBatch.empty(), 1.0, 2.0)  # backlog drains
    assert kpi2.delivered_bps > 100e3


def test_delay_includes_serialisation_propagation_and_buffer_overflow_drops():
    sim = PathSim("A", PathState(capacity_bps=1e6, delay_ms=20, jitter_ms=0, buffer_ms=100), seed=1)
    kpi = sim.step(_batch(1, 1250, INTERACTIVE), 0.0, 1.0)
    assert kpi.mean_delay_ms == pytest.approx(10.0 + 20.0, abs=0.5)  # 1250 B at 1 Mb/s = 10 ms + 20 ms
    kpi = sim.step(_batch(200, 1500, BULK, span=0.05), 1.0, 2.0)  # 48 Mb/s burst into a 12.5 kB buffer
    assert kpi.classes["bulk"].loss_ratio > 0.5


def test_voice_has_priority_and_is_policed_to_its_share():
    sim = PathSim("A", PathState(capacity_bps=1e6, delay_ms=5, jitter_ms=0, buffer_ms=400), seed=1)
    mix = PacketBatch.concat([_batch(250, 200, VOICE), _batch(300, 1500, BULK)])  # voice 400 kb/s, bulk 3.6 Mb/s
    order = np.argsort(mix.t, kind="stable")
    mix = PacketBatch(mix.t[order], mix.size[order], mix.flow[order], mix.cls[order])
    kpi = sim.step(mix, 0.0, 1.0)
    v, b = kpi.classes["voice"], kpi.classes["bulk"]
    assert v.loss_ratio < 0.02 and v.mean_delay_ms < 40
    assert b.mean_delay_ms > v.mean_delay_ms and b.delivered_bps > 100e3  # bulk is slowed but not starved
    over = sim.step(_batch(500, 200, VOICE, flow=9), 1.0, 2.0)  # 800 kb/s of voice exceeds the 70% policer
    assert over.classes["voice"].loss_ratio > 0.1


def test_down_path_drops_everything_and_harq_adds_delay_and_loss():
    sim = PathSim("A", PathState(up=False), seed=1)
    kpi = sim.step(_batch(50, 500, INTERACTIVE), 0.0, 1.0)
    assert kpi.loss_ratio == 1.0 and kpi.delivered_bps == 0 and not kpi.up
    m = ab.default_model()
    good = PathSim("A", PathState(capacity_bps=2e6, delay_ms=5, jitter_ms=0, harq=m.harq(25, 4, 4, 100)), seed=2)
    bad = PathSim("A", PathState(capacity_bps=2e6, delay_ms=5, jitter_ms=0, harq=m.harq(m.snr_for_bler(4, 0.5), 4, 4, 100), harq_rtt_ms=8), seed=2)
    kg, kb = good.step(_batch(200, 600, INTERACTIVE), 0.0, 1.0), bad.step(_batch(200, 600, INTERACTIVE), 0.0, 1.0)
    assert kb.mean_delay_ms > kg.mean_delay_ms + 5 and kb.delivered_bps <= kg.delivered_bps


def test_sim_fabric_routes_flows_by_weights_and_failover_moves_traffic():
    tl = traffic.synthetic_timeline(30.0, 3, 6, 0.9e6)
    fab = SimFabric(TransportCfg(), tl, seed=4, min_dwell_s=0.0)
    k = fab.step(5.0, 6.0)
    assert k.paths["B"].offered_bps == 0 and k.paths["A"].offered_bps > 0
    assert fab.controller.apply({"voice": {"A": 0.5, "B": 0.5}}, 10.0, "split")[0]
    k = fab.step(6.0, 7.0)
    assert k.paths["A"].classes["voice"].packets > 0 and k.paths["B"].classes["voice"].packets > 0
    assert fab.controller.pin_all("B", 11.0, "failover")[0]
    k = fab.step(7.0, 8.0)
    assert k.paths["A"].offered_bps == 0 and k.paths["B"].offered_bps > 0 and k.weights["voice"]["B"] == 1.0
    assert k.voice_mos is not None and k.voice_mos > 4.0


# ----------------------------------------------------------------------------- SDN controller
def test_controller_validates_normalises_and_enforces_dwell():
    be = type("B", (), {"name": "t", "calls": [], "apply_weights": lambda s, w: s.calls.append(w)})()
    c = SdnController(["A", "B"], "A", be, min_dwell_s=5.0)
    assert not c.apply({"voice": {"Z": 1}}, 0)[0] and not c.apply({"video": {"A": 1}}, 0)[0]
    assert not c.apply({"voice": {"A": -1, "B": 2}}, 0)[0] and not c.apply({"voice": {"A": 0, "B": 0}}, 0)[0]
    ok, _ = c.apply({"voice": {"A": 1, "B": 3}}, 10.0, "shift")
    assert ok and c.weights["voice"] == {"A": 0.25, "B": 0.75} and len(be.calls) == 1
    assert c.apply({"voice": {"A": 1}}, 12.0) == (False, "dwell: class 'voice' changed 2.0s ago (< 5s)")
    assert c.apply({"voice": {"A": 1}}, 12.0, emergency=True)[0]
    assert c.apply({"voice": {"A": 1}}, 99.0) == (True, "no change")
    assert len(c.history) == 2 and c.rejected >= 5


def test_controller_surfaces_backend_failures_without_changing_state():
    class Bad:
        name = "bad"

        def apply_weights(self, w):
            raise BackendError("netlink said no")

    c = SdnController(["A", "B"], "A", Bad(), 0.0)
    ok, msg = c.pin_all("B", 1.0)
    assert not ok and "netlink said no" in msg and c.weights["voice"]["A"] == 1.0


# ----------------------------------------------------------------------------- kernel / OVS back ends (command generation)
KCFG = TransportCfg(paths=[PathCfg(name="A", kind="rf", iface="veth-a", nexthop="10.99.1.2"), PathCfg(name="B", iface="veth-b", nexthop="10.99.2.2")])


def test_netem_arguments_reflect_rf_link_state():
    args = netem_args("veth-a", PathState(capacity_bps=1.35e6, delay_ms=6.5, jitter_ms=1.0, loss=0.005, buffer_ms=300))
    line = " ".join(args)
    assert line.startswith("tc qdisc replace dev veth-a root netem delay 6.500ms 1.000ms loss 0.5000% rate 1350kbit limit ")
    with pytest.raises(ValueError):
        netem_args("bad iface; rm -rf /", PathState())


def test_route_backend_programs_marks_rules_and_weighted_routes():
    r = Runner(dry_run=True)
    be = LinuxRouteBackend(KCFG, r)
    be.apply_weights({"voice": {"A": 0.3, "B": 0.7}, "interactive": {"A": 1.0, "B": 0.0}, "bulk": {"A": 0.0, "B": 1.0}})
    cmds = [" ".join(c) for c in r.history]
    assert "sysctl -w net.ipv4.fib_multipath_hash_policy=1" in cmds
    assert any("ip dscp 46 meta mark set 0x11" in c for c in cmds) and any("ip dscp 18 meta mark set 0x12" in c for c in cmds)
    assert any(c.startswith("ip rule add fwmark 0x11 table 101") for c in cmds)
    assert "ip route replace default table 101 scope global nexthop via 10.99.1.2 dev veth-a weight 30 nexthop via 10.99.2.2 dev veth-b weight 70" in cmds
    assert "ip route replace default table 102 via 10.99.1.2 dev veth-a" in cmds
    assert "ip route replace default table 103 via 10.99.2.2 dev veth-b" in cmds
    n = len(r.history)
    be.apply_weights({"voice": {"A": 1.0, "B": 0.0}})  # second call only reprograms routes
    assert not any(c[:2] == ["nft", "add"] for c in r.history[n:])


def test_route_backend_error_paths():
    r = Runner(responses={("ip", "route", "replace", "default", "table", "101", "via", "10.99.1.2", "dev", "veth-a"): Result(2, "", "RTNETLINK answers: Network is unreachable")})
    be = LinuxRouteBackend(KCFG, r)
    be._bootstrapped = True
    with pytest.raises(BackendError, match="unreachable"):
        be.apply_weights({"voice": {"A": 1.0, "B": 0.0}})
    with pytest.raises(BackendError):
        LinuxRouteBackend(KCFG, Runner(dry_run=True)).route_args("voice", {"A": 0.0, "B": 0.0})


def test_ovs_backend_uses_select_groups_then_modifies():
    r = Runner(dry_run=True)
    be = OvsBackend("br-telos", {"A": 1, "B": 2}, r)
    be.apply_weights({"voice": {"A": 0.25, "B": 0.75}})
    be.apply_weights({"voice": {"A": 0.0, "B": 1.0}})
    cmds = [" ".join(c) for c in r.history]
    assert cmds[0] == "ovs-ofctl -O OpenFlow13 add-group br-telos group_id=1,type=select,bucket=weight:25,output:1,bucket=weight:75,output:2"
    assert any(c.startswith("ovs-ofctl -O OpenFlow13 mod-group br-telos group_id=1,type=select,bucket=weight:100,output:2") for c in cmds)
    assert any("ip_dscp=46,actions=group:1" in c for c in cmds)


def test_runner_rejects_unsafe_arguments_and_reports_failures():
    r = Runner(dry_run=True)
    for bad in ("a; rm -rf /", "$(reboot)", "`id`", "x\ny", "a|b", ""):
        with pytest.raises(ValueError):
            r.run(["echo", bad])
    with pytest.raises(CommandError, match="not found"):
        Runner().run(["definitely-not-a-binary-xyz"])
    assert runner_mod.check_iface("eth0.100") == "eth0.100"
    live = Runner().run(["echo", "hello"])
    assert live.rc == 0 and live.out.strip() == "hello"
    with pytest.raises(CommandError):
        Runner().run(["false"])


def test_linux_fabric_measures_from_tc_counters_and_ping():
    tc_out = json.dumps([{"kind": "netem", "bytes": 250_000, "packets": 400, "drops": 20}])
    ping_ok = "10 packets transmitted, 10 received, 0% packet loss, time 1802ms\nrtt min/avg/max/mdev = 11.0/13.0/19.0/2.5 ms\n"
    ping_bad = "10 packets transmitted, 0 received, 100% packet loss, time 9000ms\n"
    cfg = TransportCfg(
        paths=[PathCfg(name="A", kind="rf", iface="veth-a", nexthop="1.1.1.2"), PathCfg(name="B", iface="veth-b", nexthop="2.2.2.2")],
        linux={"ping_targets": {"A": "10.99.1.2", "B": "10.99.2.2"}, "ping_count": 10, "ping_interval_s": 0.2},
    )
    r = Runner(dry_run=True, responses={
        ("tc", "-s", "-j", "qdisc", "show", "dev", "veth-a"): Result(0, tc_out), ("tc", "-s", "-j", "qdisc", "show", "dev", "veth-b"): Result(0, tc_out),
        ("ping", "-n", "-c", "10", "-i", "0.2", "-W", "1", "-I", "veth-a", "10.99.1.2"): Result(0, ping_ok),
        ("ping", "-n", "-c", "10", "-i", "0.2", "-W", "1", "-I", "veth-b", "10.99.2.2"): Result(1, ping_bad),
    })
    fab = LinuxFabric(cfg, r, sdn_backend=LinuxRouteBackend(cfg, r), min_dwell_s=0.0)
    fab.step(0.0, 1.0)  # primes the counters
    r.responses[("tc", "-s", "-j", "qdisc", "show", "dev", "veth-a")] = Result(0, json.dumps([{"bytes": 375_000, "packets": 600, "drops": 20}]))
    k = fab.step(1.0, 2.0)
    a, b = k.paths["A"], k.paths["B"]
    assert a.delivered_bps == pytest.approx(1e6) and a.mean_delay_ms == pytest.approx(6.5) and a.jitter_ms == pytest.approx(2.5) and a.loss_ratio == 0
    assert b.loss_ratio == 1.0 and k.voice_mos > 4.0 and k.backend == "linux"
    fab.set_state("A", capacity_bps=800e3, delay_ms=9.0, loss=0.01)  # RF-driven shaping pushes a netem update
    assert any(c[:4] == ["tc", "qdisc", "replace", "dev"] and "rate" in c and "800kbit" in c for c in r.history)
    fab.set_state("B", up=False)
    assert ["ip", "link", "set", "dev", "veth-b", "down"] in r.history
    assert LinuxShaper(cfg, Runner(dry_run=True)).read_counters("A") == (0, 0, 0)
