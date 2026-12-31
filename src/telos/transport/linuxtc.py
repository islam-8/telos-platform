"""Linux kernel data plane: RF-driven tc/netem shaping, DSCP-class policy routing and live KPI measurement.

* :class:`LinuxShaper` programs ``tc netem`` (rate, delay, jitter, loss) on each path interface from the RAN link state
* :class:`LinuxRouteBackend` marks traffic classes by DSCP with nftables and steers them with weighted multipath routes
* :class:`LinuxFabric` measures per-path throughput/drops from tc counters and RTT/loss/jitter with ``ping``
Requires CAP_NET_ADMIN (use ``deploy/netns/setup-lab-netns.sh`` to build a safe veth lab).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from telos.config import LinuxCfg, PathCfg, TransportCfg
from telos.log import get_logger
from telos.models import ClassKpi, NetKpi, PathKpi
from telos.net.packets import CLASS_NAMES
from telos.net.voice import mos_from_network
from telos.transport.controller import BackendError, SdnController, Weights
from telos.transport.fabric import PathState
from telos.transport.runner import CommandError, Runner, check_iface

log = get_logger("transport.linux")

DSCP_BY_CLASS = {"voice": 46, "interactive": 18}  # EF, AF21; everything else is bulk
_PING_SUMMARY = re.compile(r"(\d+) packets transmitted, (\d+) (?:packets )?received")
_PING_RTT = re.compile(r"= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms")


def netem_args(iface: str, st: PathState) -> list[str]:
    rate_kbit = max(int(st.capacity_bps / 1000), 8)
    limit = max(int(st.buffer_ms / 1000.0 * st.capacity_bps / 8.0 / 1000.0), 20)
    delay = f"{max(st.delay_ms, 0.0):.3f}ms"
    args = ["tc", "qdisc", "replace", "dev", check_iface(iface), "root", "netem", "delay", delay]
    if st.jitter_ms > 0:
        args.append(f"{st.jitter_ms:.3f}ms")
    loss = min(max(st.loss, 0.0), 1.0) * 100.0
    if loss > 0:
        args += ["loss", f"{loss:.4f}%"]
    args += ["rate", f"{rate_kbit}kbit", "limit", str(limit)]
    return args


class LinuxShaper:
    def __init__(self, cfg: TransportCfg, runner: Runner) -> None:
        self.runner = runner
        self.ifaces = {p.name: p.iface for p in cfg.paths if p.iface}
        self._prev_counters: dict[str, tuple[int, int, int]] = {}

    def apply(self, path: str, st: PathState) -> None:
        iface = self.ifaces.get(path)
        if iface is None:
            raise BackendError(f"path {path!r} has no interface configured")
        if not st.up:
            self.runner.run(["ip", "link", "set", "dev", check_iface(iface), "down"])
            return
        self.runner.run(["ip", "link", "set", "dev", check_iface(iface), "up"], check=False)
        self.runner.run(netem_args(iface, st))

    def read_counters(self, path: str) -> tuple[int, int, int]:
        """(bytes, packets, drops) of the root qdisc."""
        iface = self.ifaces[path]
        res = self.runner.run(["tc", "-s", "-j", "qdisc", "show", "dev", check_iface(iface)], check=False)
        try:
            doc = json.loads(res.out)[0]
            return int(doc.get("bytes", 0)), int(doc.get("packets", 0)), int(doc.get("drops", 0))
        except (ValueError, IndexError, KeyError, TypeError):
            return 0, 0, 0


class LinuxRouteBackend:
    """Class-based weighted multipath routing: nftables marks by DSCP, ip rules select a table per class."""

    name = "linux-route"

    def __init__(self, cfg: TransportCfg, runner: Runner) -> None:
        self.cfg = cfg
        self.runner = runner
        self.paths = {p.name: p for p in cfg.paths}
        lc: LinuxCfg = cfg.linux
        self.marks = {c: lc.mark_base + 1 + i for i, c in enumerate(CLASS_NAMES)}
        self.tables = {c: lc.table_base + 1 + i for i, c in enumerate(CLASS_NAMES)}
        self._bootstrapped = False

    def bootstrap(self) -> None:
        r = self.runner
        r.run(["sysctl", "-w", "net.ipv4.fib_multipath_hash_policy=1"])
        r.run(["nft", "add", "table", "inet", "telos"])
        for chain, hook in (("mark_pre", "prerouting"), ("mark_out", "output")):
            typ = "filter" if hook == "prerouting" else "route"
            r.run(["nft", "add", "chain", "inet", "telos", chain, f"{{ type {typ} hook {hook} priority -150 ; }}"])
            r.run(["nft", "flush", "chain", "inet", "telos", chain])
            for cls, dscp in DSCP_BY_CLASS.items():
                r.run(["nft", "add", "rule", "inet", "telos", chain, "ip", "dscp", str(dscp), "meta", "mark", "set", hex(self.marks[cls])])
            r.run(["nft", "add", "rule", "inet", "telos", chain, "meta", "mark", "0x0", "meta", "mark", "set", hex(self.marks["bulk"])])
        existing = r.run(["ip", "rule", "show"], check=False).out
        for cls in CLASS_NAMES:
            if f"fwmark {hex(self.marks[cls])}" not in existing:
                r.run(["ip", "rule", "add", "fwmark", hex(self.marks[cls]), "table", str(self.tables[cls]), "priority", str(1000 + self.tables[cls])])
        self._bootstrapped = True

    def route_args(self, cls: str, weights: dict[str, float]) -> list[str]:
        live = [(n, w) for n, w in weights.items() if w > 1e-6]
        if not live:
            raise BackendError(f"no path with positive weight for class {cls!r}")
        args = ["ip", "route", "replace", "default", "table", str(self.tables[cls])]
        if len(live) == 1:
            p = self.paths[live[0][0]]
            if p.nexthop:
                args += ["via", p.nexthop]
            return [*args, "dev", check_iface(p.iface or "")]
        args += ["scope", "global"]
        for name, w in live:
            pc: PathCfg = self.paths[name]
            args += ["nexthop"]
            if pc.nexthop:
                args += ["via", pc.nexthop]
            args += ["dev", check_iface(pc.iface or ""), "weight", str(max(1, min(255, round(w * 100))))]
        return args

    def apply_weights(self, weights: Weights) -> None:
        try:
            if not self._bootstrapped:
                self.bootstrap()
            for cls, row in weights.items():
                self.runner.run(self.route_args(cls, row))
            self.runner.run(["ip", "route", "flush", "cache"], check=False)
        except (CommandError, ValueError) as exc:
            raise BackendError(str(exc)) from exc


@dataclass
class _PingResult:
    loss: float
    rtt_ms: float
    jitter_ms: float


class LinuxFabric:
    """Kernel data plane with measured KPIs (hardware mode)."""

    backend_name = "linux"

    def __init__(self, cfg: TransportCfg, runner: Runner | None = None, sdn_backend=None, min_dwell_s: float | None = None) -> None:
        self.cfg = cfg
        ns = cfg.linux.netns
        self.runner = runner or Runner(dry_run=cfg.linux.dry_run, prefix=["ip", "netns", "exec", ns] if ns else [])
        self.shaper = LinuxShaper(cfg, self.runner)
        names = [p.name for p in cfg.paths]
        backend = sdn_backend or LinuxRouteBackend(cfg, self.runner)
        self.controller = SdnController(names, cfg.primary, backend, cfg.min_dwell_s if min_dwell_s is None else min_dwell_s)
        self.states = {p.name: PathState.from_cfg(p) for p in cfg.paths}
        self._names = names
        self._last_ts: float | None = None
        self.traffic = None

    def set_state(self, path: str, **fields: object) -> None:
        st = self.states[path]
        changed = False
        for k, v in fields.items():
            if not hasattr(st, k):
                raise AttributeError(k)
            if getattr(st, k) != v and k in ("up", "capacity_bps", "delay_ms", "jitter_ms", "loss", "buffer_ms"):
                changed = True
            setattr(st, k, v)
        if changed and self.cfg.linux.use_netem and self.shaper.ifaces.get(path):
            self.shaper.apply(path, st)

    def _ping(self, path: str) -> _PingResult | None:
        target = self.cfg.linux.ping_targets.get(path)
        iface = self.shaper.ifaces.get(path)
        if not target or not iface:
            return None
        lc = self.cfg.linux
        argv = ["ping", "-n", "-c", str(lc.ping_count), "-i", f"{lc.ping_interval_s:g}", "-W", "1", "-I", check_iface(iface), target]
        res = self.runner.run(argv, check=False)
        text = res.out + res.err
        m = _PING_SUMMARY.search(text)
        if not m:
            return _PingResult(1.0, 0.0, 0.0)
        sent, got = int(m.group(1)), int(m.group(2))
        r = _PING_RTT.search(text)
        rtt = float(r.group(2)) if r else 0.0
        mdev = float(r.group(4)) if r else 0.0
        return _PingResult(1.0 - got / sent if sent else 1.0, rtt, mdev)

    def step(self, t0: float, t1: float, ts: float | None = None) -> NetKpi:
        dt = max(t1 - t0, 1e-6)
        kpis: dict[str, PathKpi] = {}
        for name in self._names:
            st = self.states[name]
            b, p, d = self.shaper.read_counters(name) if self.shaper.ifaces.get(name) else (0, 0, 0)
            pb, pp, pd = self.shaper._prev_counters.get(name, (b, p, d))
            self.shaper._prev_counters[name] = (b, p, d)
            db, dp, dd = max(b - pb, 0), max(p - pp, 0), max(d - pd, 0)
            ping = self._ping(name) if st.up else _PingResult(1.0, 0.0, 0.0)
            loss = ping.loss if ping else (dd / max(dp + dd, 1))
            delay = ping.rtt_ms / 2.0 if ping and ping.loss < 1.0 else 0.0
            jitter = ping.jitter_ms if ping else 0.0
            ck = ClassKpi(delivered_bps=db * 8 / dt, loss_ratio=loss, mean_delay_ms=delay, p95_delay_ms=delay + 2 * jitter, jitter_ms=jitter, packets=dp)
            kpis[name] = PathKpi(
                path=name, up=st.up, capacity_bps=st.capacity_bps if st.up else 0.0, offered_bps=(db + dd * 1000) * 8 / dt,
                delivered_bps=db * 8 / dt, loss_ratio=loss, mean_delay_ms=delay, p95_delay_ms=delay + 2 * jitter,
                jitter_ms=jitter, queue_bytes=0, utilization=min(db * 8 / dt / max(st.capacity_bps, 1.0), 1.0),
                classes=dict.fromkeys(CLASS_NAMES, ck),
            )
        voice_path = max(self._names, key=lambda n: self.controller.weights["voice"][n])
        v = kpis[voice_path]
        mos = mos_from_network(v.mean_delay_ms, v.jitter_ms, v.loss_ratio) if v.up and v.loss_ratio < 1.0 else 1.0
        deliv = sum(k.delivered_bps for k in kpis.values())
        return NetKpi(
            ts=ts if ts is not None else t1, paths=kpis, weights={c: dict(w) for c, w in self.controller.weights.items()},
            voice_mos=mos, goodput_bps=deliv, offered_bps=sum(k.offered_bps for k in kpis.values()),
            loss_ratio=max((k.loss_ratio for k in kpis.values() if k.up), default=0.0), backend=self.backend_name,
        )
