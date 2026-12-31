"""Packet-level emulated data plane.

Each path is a single-server queue with low-latency queueing (policed strict priority for voice, weighted fair
queueing 3:1 between interactive and bulk) whose rate, delay, loss and HARQ behaviour are driven by the RAN link state. Offered load comes from replayed PCAP traffic; the fabric returns
measured per-path / per-class KPIs (throughput, loss, one-way delay, jitter) and an E-model voice MOS.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

import numpy as np

from telos.config import PathCfg, TransportCfg
from telos.models import ClassKpi, NetKpi, PathKpi
from telos.net.packets import CLASS_NAMES, VOICE
from telos.net.traffic import PacketBatch, TrafficSource
from telos.net.voice import mos_from_network
from telos.ran.abstraction import HarqProfile
from telos.transport.controller import NullBackend, SdnController

BUF_FRACTION = (0.25, 1.0, 1.0)
MIN_BUFFER_BYTES = 6000
LLQ_SHARE = 0.7  # policer for the priority (voice) queue: share of link capacity
LLQ_BURST_BITS = float(8 * 200 * 20)
WFQ_WEIGHTS = (3.0, 1.0)  # interactive : bulk


@dataclass
class PathState:
    up: bool = True
    capacity_bps: float = 1e6
    delay_ms: float = 10.0
    jitter_ms: float = 1.0
    loss: float = 0.0
    buffer_ms: float = 300.0
    harq: HarqProfile | None = None
    harq_rtt_ms: float = 8.0
    tb_bytes: int = 100

    @staticmethod
    def from_cfg(p: PathCfg) -> PathState:
        return PathState(True, p.capacity_bps, p.delay_ms, p.jitter_ms, p.loss, p.buffer_ms)


@dataclass
class _Acc:
    offered_p: int = 0
    offered_b: int = 0
    delivered_p: int = 0
    delivered_b: int = 0
    dropped_p: int = 0
    delays: list[float] = field(default_factory=list)


class PathSim:
    def __init__(self, name: str, state: PathState, seed: int = 0) -> None:
        self.name = name
        self.state = state
        self._rng = np.random.default_rng(seed)
        self._q: list[deque[tuple]] = [deque(), deque(), deque()]
        self._qbytes = [0, 0, 0]
        self._busy_until = 0.0
        self._vt = [0.0, 0.0]
        self._tok_bits = LLQ_BURST_BITS
        self._tok_t = 0.0

    # ------------------------------------------------------------------ helpers
    def _sample_harq(self, sizes: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Per packet: service-time multiplier, residual-failure flag, extra HARQ delay (s)."""
        st = self.state
        n = len(sizes)
        if st.harq is None or n == 0:
            return np.ones(n), np.zeros(n, bool), np.zeros(n)
        thr = st.harq.thresholds()
        n_tb = np.maximum(1, -(-sizes // st.tb_bytes))
        u = self._rng.random(int(n_tb.sum()))
        attempts = 1 + sum((u < thr[k]).astype(np.int64) for k in range(len(thr) - 1))
        failed = u < thr[-1]
        starts = np.concatenate([[0], np.cumsum(n_tb)[:-1]])
        total_attempts = np.add.reduceat(attempts, starts)
        worst = np.maximum.reduceat(attempts, starts)
        any_fail = np.add.reduceat(failed.astype(np.int64), starts) > 0
        return total_attempts / n_tb, any_fail, (worst - 1) * st.harq_rtt_ms / 1000.0

    def _flush(self, acc: list[_Acc]) -> None:
        for c in range(3):
            acc[c].dropped_p += len(self._q[c])
            self._q[c].clear()
            self._qbytes[c] = 0

    # ------------------------------------------------------------------ simulation step
    def step(self, batch: PacketBatch, t0: float, t1: float) -> PathKpi:
        st = self.state
        dt = t1 - t0
        acc = [_Acc() for _ in range(3)]
        n = len(batch)
        for c in range(3):
            sel = batch.cls == c
            acc[c].offered_p = int(sel.sum())
            acc[c].offered_b = int(batch.size[sel].sum())
        if not st.up or st.capacity_bps <= 0:
            self._flush(acc)
            for c in range(3):
                acc[c].dropped_p += acc[c].offered_p
            self._busy_until = t1
            return self._kpi(acc, dt, 0.0)

        mult, fail, extra = self._sample_harq(batch.size)
        rloss = self._rng.random(n) < st.loss if n else np.zeros(0, bool)
        jit = self._rng.uniform(0.0, 2.0 * st.jitter_ms / 1000.0, n) if n else np.zeros(0)
        cap = st.capacity_bps
        buf_bytes = max(MIN_BUFFER_BYTES, int(st.buffer_ms / 1000.0 * cap / 8.0))
        limits = [int(f * buf_bytes) for f in BUF_FRACTION]
        prop = st.delay_ms / 1000.0
        busy_time = 0.0
        tarr, sz, cl = batch.t, batch.size, batch.cls
        i = 0
        now = max(self._busy_until, t0)

        def admit(j: int) -> None:
            c = int(cl[j])
            s = int(sz[j])
            if c == 0:  # priority queue is policed to LLQ_SHARE of the capacity
                ta = float(tarr[j])
                self._tok_bits = min(LLQ_BURST_BITS, self._tok_bits + LLQ_SHARE * cap * max(ta - self._tok_t, 0.0))
                self._tok_t = max(self._tok_t, ta)
                if self._tok_bits < s * 8:
                    acc[c].dropped_p += 1
                    return
                self._tok_bits -= s * 8
            if self._qbytes[c] + s > limits[c]:
                acc[c].dropped_p += 1
                return
            if c > 0 and not self._q[c]:  # newly backlogged: no credit for idle time
                other = self._q[3 - c]
                if other:
                    self._vt[c - 1] = max(self._vt[c - 1], self._vt[2 - c])
                else:
                    self._vt = [0.0, 0.0]
            self._q[c].append((float(tarr[j]), s, float(mult[j]), bool(fail[j]), bool(rloss[j]), float(jit[j]), float(extra[j])))
            self._qbytes[c] += s

        while True:
            while i < n and tarr[i] <= now:
                admit(i)
                i += 1
            if self._q[0]:
                c = 0
            elif self._q[1] and self._q[2]:
                c = 1 if self._vt[0] <= self._vt[1] else 2
            else:
                c = 1 if self._q[1] else (2 if self._q[2] else -1)
            if c < 0:
                if i >= n:
                    break
                now = float(tarr[i])
                continue
            if now >= t1:
                break
            t_arr, s, m, f, rl, jt, ex = self._q[c].popleft()
            self._qbytes[c] -= s
            if c > 0:
                self._vt[c - 1] += s / WFQ_WEIGHTS[c - 1]
            svc = s * 8.0 / cap * m
            now += svc
            busy_time += min(svc, max(t1 - (now - svc), 0.0))
            if f or rl:
                acc[c].dropped_p += 1
            else:
                acc[c].delivered_p += 1
                acc[c].delivered_b += s
                acc[c].delays.append((now - t_arr + prop + jt + ex) * 1000.0)
        for j in range(i, n):
            admit(j)
        self._busy_until = max(now, t0)
        return self._kpi(acc, dt, busy_time / dt if dt > 0 else 0.0)

    def _kpi(self, acc: list[_Acc], dt: float, util: float) -> PathKpi:
        classes: dict[str, ClassKpi] = {}
        all_delays: list[float] = []
        jitters: list[float] = []
        for c, a in enumerate(acc):
            d = np.array(a.delays) if a.delays else np.zeros(0)
            jit = float(np.mean(np.abs(np.diff(d)))) if len(d) > 1 else 0.0
            all_delays.extend(a.delays)
            if len(d) > 1:
                jitters.append(jit)
            classes[CLASS_NAMES[c]] = ClassKpi(
                offered_bps=a.offered_b * 8 / dt,
                delivered_bps=a.delivered_b * 8 / dt,
                loss_ratio=a.dropped_p / max(a.offered_p, 1) if a.offered_p else 0.0,
                mean_delay_ms=float(d.mean()) if len(d) else 0.0,
                p95_delay_ms=float(np.percentile(d, 95)) if len(d) else 0.0,
                jitter_ms=jit,
                packets=a.offered_p,
            )
        offered_p = sum(a.offered_p for a in acc)
        dropped = sum(a.dropped_p for a in acc)
        ad = np.array(all_delays) if all_delays else np.zeros(0)
        return PathKpi(
            path=self.name,
            up=self.state.up,
            capacity_bps=self.state.capacity_bps if self.state.up else 0.0,
            offered_bps=sum(a.offered_b for a in acc) * 8 / dt,
            delivered_bps=sum(a.delivered_b for a in acc) * 8 / dt,
            loss_ratio=min(dropped / offered_p, 1.0) if offered_p else 0.0,
            mean_delay_ms=float(ad.mean()) if len(ad) else 0.0,
            p95_delay_ms=float(np.percentile(ad, 95)) if len(ad) else 0.0,
            jitter_ms=float(np.mean(jitters)) if jitters else 0.0,
            queue_bytes=int(sum(self._qbytes)),
            utilization=float(min(util, 1.0)),
            classes=classes,
        )


class SimFabric:
    backend_name = "sim"

    def __init__(self, cfg: TransportCfg, traffic: TrafficSource | None, seed: int = 0, min_dwell_s: float | None = None) -> None:
        self.cfg = cfg
        self.traffic = traffic
        names = [p.name for p in cfg.paths]
        self.paths = {p.name: PathSim(p.name, PathState.from_cfg(p), seed + i) for i, p in enumerate(cfg.paths)}
        self.controller = SdnController(
            names, cfg.primary, NullBackend(), cfg.min_dwell_s if min_dwell_s is None else min_dwell_s
        )
        self._names = names

    def set_state(self, path: str, **fields: object) -> None:
        st = self.paths[path].state
        for k, v in fields.items():
            if not hasattr(st, k):
                raise AttributeError(k)
            setattr(st, k, v)

    def _assign(self, batch: PacketBatch) -> dict[str, PacketBatch]:
        n = len(batch)
        out = {name: PacketBatch.empty() for name in self._names}
        if n == 0:
            return out
        u = ((batch.flow.astype(np.uint64) * np.uint64(2654435761)) & np.uint64(0xFFFFFFFF)).astype(np.float64) / 2**32
        idx = np.zeros(n, dtype=np.int64)
        for c, cname in enumerate(CLASS_NAMES):
            w = np.array([self.controller.weights[cname][p] for p in self._names])
            cum = np.cumsum(w)
            sel = batch.cls == c
            idx[sel] = np.minimum(np.searchsorted(cum, u[sel], side="right"), len(self._names) - 1)
        for k, name in enumerate(self._names):
            m = idx == k
            if m.any():
                out[name] = PacketBatch(batch.t[m], batch.size[m], batch.flow[m], batch.cls[m])
        return out

    def step(self, t0: float, t1: float, ts: float | None = None) -> NetKpi:
        batch = self.traffic.packets(t0, t1) if self.traffic is not None else PacketBatch.empty()
        split = self._assign(batch)
        kpis = {name: self.paths[name].step(split[name], t0, t1) for name in self._names}
        return self._summarise(kpis, ts if ts is not None else t1)

    def _summarise(self, kpis: dict[str, PathKpi], ts: float) -> NetKpi:
        offered = sum(k.offered_bps for k in kpis.values())
        delivered = sum(k.delivered_bps for k in kpis.values())
        v_pk = [(k.classes["voice"], k.classes["voice"].packets) for k in kpis.values() if k.classes["voice"].packets]
        mos = None
        if v_pk:
            tot = sum(p for _, p in v_pk)
            delay = sum(c.mean_delay_ms * p for c, p in v_pk) / tot
            jit = sum(c.jitter_ms * p for c, p in v_pk) / tot
            loss = sum(c.loss_ratio * p for c, p in v_pk) / tot
            mos = mos_from_network(delay, jit, loss)
        tot_pk = sum(c.packets for k in kpis.values() for c in k.classes.values())
        loss_all = sum(k.loss_ratio * sum(c.packets for c in k.classes.values()) for k in kpis.values()) / tot_pk if tot_pk else 0.0
        return NetKpi(
            ts=ts, paths=kpis, weights={c: dict(w) for c, w in self.controller.weights.items()},
            voice_mos=mos, goodput_bps=delivered, offered_bps=offered, loss_ratio=loss_all, backend=self.backend_name,
        )


__all__ = ["VOICE", "PathSim", "PathState", "SimFabric"]
