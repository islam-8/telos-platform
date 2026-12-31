"""Traffic sources for the data plane: PCAP replay and a protocol-correct synthetic generator.

Both produce :class:`PacketBatch` arrays (arrival time, size, flow id, class) for any time window and loop
seamlessly. The synthetic generator can also write a real PCAP (Ethernet/IPv4/UDP/TCP with RTP headers) so the
emulation path exercises the same file-replay code as a recorded capture.

Replay is open loop: recorded packets are re-offered to the emulated network at their original timing; TCP
congestion response is not modelled. The offered load can be scaled to a target rate by replicating the capture
(preserving micro-timing) and a final time scale.
"""

from __future__ import annotations

import socket
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from telos.net import pcap
from telos.net.packets import BULK, INTERACTIVE, VOICE, classify_flows, parse_frame

F64 = NDArray[np.float64]


@dataclass
class PacketBatch:
    t: F64
    size: NDArray[np.int32]
    flow: NDArray[np.int64]
    cls: NDArray[np.int8]

    def __len__(self) -> int:
        return len(self.t)

    @staticmethod
    def empty() -> PacketBatch:
        return PacketBatch(np.empty(0), np.empty(0, np.int32), np.empty(0, np.int64), np.empty(0, np.int8))

    @staticmethod
    def concat(parts: list[PacketBatch]) -> PacketBatch:
        parts = [p for p in parts if len(p)]
        if not parts:
            return PacketBatch.empty()
        return PacketBatch(
            np.concatenate([p.t for p in parts]),
            np.concatenate([p.size for p in parts]),
            np.concatenate([p.flow for p in parts]),
            np.concatenate([p.cls for p in parts]),
        )


class TrafficSource(Protocol):
    duration_s: float
    mean_rate_bps: float

    def packets(self, t0: float, t1: float) -> PacketBatch:
        """Return the packets whose timestamps fall in ``[t0, t1)`` (seconds since the start of the source)."""


class LoopedTimeline:
    """Immutable packet timeline replayed cyclically."""

    def __init__(self, t: F64, size: NDArray, flow: NDArray, cls: NDArray, duration_s: float, loop: bool = True) -> None:
        order = np.argsort(t, kind="stable")
        self.t = np.asarray(t, dtype=np.float64)[order]
        self.size = np.asarray(size, dtype=np.int32)[order]
        self.flow = np.asarray(flow, dtype=np.int64)[order]
        self.cls = np.asarray(cls, dtype=np.int8)[order]
        self.duration_s = float(duration_s)
        self.loop = loop
        self.mean_rate_bps = float(self.size.sum() * 8 / max(duration_s, 1e-9))

    def packets(self, t0: float, t1: float) -> PacketBatch:
        d = self.duration_s
        parts: list[PacketBatch] = []
        k0 = int(np.floor(t0 / d))
        k1 = int(np.floor((t1 - 1e-12) / d))
        for k in range(k0, k1 + 1):
            if not self.loop and k > 0:
                break
            base = k * d
            lo, hi = max(t0 - base, 0.0), min(t1 - base, d)
            i0 = int(np.searchsorted(self.t, lo, "left"))
            i1 = int(np.searchsorted(self.t, hi, "left"))
            if i1 > i0:
                parts.append(PacketBatch(self.t[i0:i1] + base, self.size[i0:i1], self.flow[i0:i1], self.cls[i0:i1]))
        return PacketBatch.concat(parts)

    def class_rates_bps(self) -> dict[int, float]:
        return {c: float(self.size[self.cls == c].sum() * 8 / self.duration_s) for c in (VOICE, INTERACTIVE, BULK)}


def scale_timeline(
    t: F64, size: NDArray, flow: NDArray, cls: NDArray, duration: float, target_bps: float | None, seed: int = 0
) -> tuple[F64, NDArray, NDArray, NDArray, float]:
    """Replicate (preserving micro-timing) and time-scale a capture so its mean rate equals ``target_bps``."""
    native = float(np.sum(size) * 8 / max(duration, 1e-9))
    if not target_bps or native <= 0:
        return t, size, flow, cls, duration
    reps = max(1, round(target_bps / native))
    rng = np.random.default_rng(seed)
    ts, ss, fs, cs = [t], [size], [flow], [cls]
    for r in range(1, reps):
        shift = rng.uniform(0, duration)
        ts.append((t + shift) % duration)
        ss.append(size)
        fs.append(flow + r * 7919)
        cs.append(cls)
    t_all, s_all, f_all, c_all = np.concatenate(ts), np.concatenate(ss), np.concatenate(fs), np.concatenate(cs)
    factor = (native * reps) / target_bps  # >1 stretches time (lower rate)
    return t_all * factor, s_all, f_all, c_all, duration * factor


def load_pcap_timeline(paths: Sequence[str | Path], target_bps: float | None = None, loop: bool = True, seed: int = 0) -> LoopedTimeline:
    pkts = []
    for path in paths:
        for rec in pcap.read_pcap(path):
            p = parse_frame(rec.data, rec.linktype, rec.ts, rec.orig_len)
            if p is not None and p.size > 0:
                pkts.append(p)
    if not pkts:
        raise ValueError("no IP packets found in the supplied capture(s)")
    pkts.sort(key=lambda p: p.ts)
    t0 = pkts[0].ts
    classes = classify_flows(pkts)
    t = np.array([p.ts - t0 for p in pkts])
    duration = float(t[-1]) + 0.02
    size = np.array([p.size for p in pkts], dtype=np.int32)
    flow = np.array([p.flow_id for p in pkts], dtype=np.int64)
    cls = np.array([classes[p.flow_id] for p in pkts], dtype=np.int8)
    t, size, flow, cls, duration = scale_timeline(t, size, flow, cls, duration, target_bps, seed)
    return LoopedTimeline(t, size, flow, cls, duration, loop)


# ----------------------------------------------------------------------------- synthetic generator
@dataclass
class SynthPackets:
    """Per-packet description of the synthetic mix (enough to build real frames)."""

    t: F64
    l3_size: NDArray[np.int32]
    proto: NDArray[np.int8]
    sport: NDArray[np.int32]
    dport: NDArray[np.int32]
    src: NDArray[np.uint32]
    dst: NDArray[np.uint32]
    dscp: NDArray[np.int8]
    flow_idx: NDArray[np.int32]
    cls: NDArray[np.int8]
    rtp_seq: NDArray[np.int32]
    rtp_ts: NDArray[np.int64]
    ssrc: NDArray[np.int64]
    duration: float


def _ip(a: str) -> int:
    return struct.unpack(">I", socket.inet_aton(a))[0]


def synth_packets(duration_s: float = 30.0, seed: int = 11, voice_calls: int = 6) -> SynthPackets:
    """Voice (RTP/G.711, EF), web (bursty TCP objects), bulk (constant-rate TCP) and DNS-like background."""
    rng = np.random.default_rng(seed)
    rows: list[tuple] = []  # t, size, proto, sport, dport, src, dst, dscp, flow, cls, rtp_seq, rtp_ts, ssrc
    flow_no = 0
    gw, clients = _ip("10.20.0.1"), [_ip(f"10.20.1.{i}") for i in range(2, 40)]

    for _ in range(voice_calls):  # G.711 20 ms frames: 160 B payload + RTP 12 + UDP 8 + IP 20
        length = rng.uniform(15.0, 26.0)
        start = rng.uniform(0.0, max(duration_s - length, 0.5))
        sport, dport = int(rng.integers(10000, 20000)), int(rng.integers(20000, 30000))
        ssrc, seq0, ts0 = int(rng.integers(1, 2**31)), int(rng.integers(0, 60000)), int(rng.integers(0, 2**31))
        cl = int(rng.choice(clients))
        n = int(length / 0.020)
        for i in range(n):
            t = start + i * 0.020
            if t < duration_s:
                rows.append((t, 200, 17, sport, dport, gw, cl, 46, flow_no, VOICE, (seq0 + i) & 0xFFFF, ts0 + 160 * i, ssrc))
        flow_no += 1

    page_t = 0.0
    while True:  # web: Poisson page loads, each several TCP objects
        page_t += rng.exponential(1 / 0.12)
        if page_t >= duration_s:
            break
        cl = int(rng.choice(clients))
        for _ in range(int(rng.integers(5, 12))):
            obj = int(min(rng.lognormal(np.log(20_000), 1.0), 400_000))
            t = page_t + rng.uniform(0, 0.8)
            sport, dport = 443, int(rng.integers(32768, 60999))
            sent = 0
            seq = int(rng.integers(0, 2**31))
            while sent < obj:
                size = int(min(1500, 52 + (obj - sent)))
                rows.append((t, size, 6, sport, dport, gw, cl, 0, flow_no, INTERACTIVE, 0, seq, 0))
                sent += size - 52
                seq += size - 52
                t += size * 8 / 1.5e6  # 1.5 Mbit/s server burst (paced, TCP-like)
            flow_no += 1

    for _ in range(2):  # bulk transfers
        length = rng.uniform(7.0, 13.0)
        start = rng.uniform(0.0, max(duration_s - length, 0.5))
        cl = int(rng.choice(clients))
        sport, dport = 5201, int(rng.integers(32768, 60999))
        seq = int(rng.integers(0, 2**31))
        t = start
        while t < min(start + length, duration_s):
            rows.append((t, 1500, 6, sport, dport, gw, cl, 0, flow_no, BULK, 0, seq, 0))
            seq += 1448
            t += 1500 * 8 / 0.11e6
        flow_no += 1

    t = 0.0
    while True:  # DNS-like background
        t += rng.exponential(1 / 3.0)
        if t >= duration_s:
            break
        rows.append((t, 90, 17, 53, int(rng.integers(32768, 60999)), gw, int(rng.choice(clients)), 0, flow_no, INTERACTIVE, 0, 0, 0))
        flow_no += 1

    rows.sort(key=lambda r: r[0])
    a = list(zip(*rows, strict=True))
    return SynthPackets(
        t=np.array(a[0]), l3_size=np.array(a[1], np.int32), proto=np.array(a[2], np.int8), sport=np.array(a[3], np.int32),
        dport=np.array(a[4], np.int32), src=np.array(a[5], np.uint32), dst=np.array(a[6], np.uint32),
        dscp=np.array(a[7], np.int8), flow_idx=np.array(a[8], np.int32), cls=np.array(a[9], np.int8),
        rtp_seq=np.array(a[10], np.int32), rtp_ts=np.array(a[11], np.int64), ssrc=np.array(a[12], np.int64),
        duration=duration_s,
    )


def synthetic_timeline(duration_s: float, seed: int, voice_calls: int, target_bps: float | None, loop: bool = True) -> LoopedTimeline:
    sp = synth_packets(duration_s, seed, voice_calls)
    flow = (sp.flow_idx.astype(np.int64) * 2654435761) & 0x7FFFFFFF
    t, size, flow, cls, dur = scale_timeline(sp.t, sp.l3_size, flow, sp.cls, sp.duration, target_bps, seed)
    return LoopedTimeline(t, size, flow, cls, dur, loop)


# --------------------------------------------------------------------------- frame builders
def _csum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack(f">{len(data) // 2}H", data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return ~s & 0xFFFF


def build_frame(
    src: int, dst: int, proto: int, sport: int, dport: int, l3_size: int, dscp: int = 0, ident: int = 0,
    tcp_seq: int = 0, rtp: tuple[int, int, int] | None = None,
) -> bytes:
    """Ethernet + IPv4 + UDP/TCP frame of IP length ``l3_size`` with valid checksums."""
    l4_hdr = 8 if proto == 17 else 20
    payload_len = max(l3_size - 20 - l4_hdr, 0)
    payload = bytearray(payload_len)
    if proto == 17 and rtp is not None and payload_len >= 12:
        seq, ts, ssrc = rtp
        payload[:12] = struct.pack(">BBHII", 0x80, 0, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc & 0xFFFFFFFF)
    if proto == 17:
        l4 = struct.pack(">HHHH", sport, dport, 8 + payload_len, 0)
    else:
        l4 = struct.pack(">HHIIBBHHH", sport, dport, tcp_seq & 0xFFFFFFFF, 1, 5 << 4, 0x18, 65535, 0, 0)
    total = 20 + len(l4) + payload_len
    ip = struct.pack(">BBHHHBBHII", 0x45, dscp << 2, total, ident & 0xFFFF, 0x4000, 64, proto, 0, src, dst)
    ip = ip[:10] + struct.pack(">H", _csum(ip)) + ip[12:]
    if proto == 6:
        pseudo = struct.pack(">IIBBH", src, dst, 0, 6, len(l4) + payload_len)
        c = _csum(pseudo + l4 + bytes(payload))
        l4 = l4[:16] + struct.pack(">H", c) + l4[18:]
    eth = b"\x02\x00\x00\x00\x00\x02" + b"\x02\x00\x00\x00\x00\x01" + b"\x08\x00"
    return eth + ip + l4 + bytes(payload)


def write_synthetic_pcap(path: str | Path, duration_s: float = 30.0, seed: int = 11, voice_calls: int = 6, t0: float = 1_700_000_000.0) -> int:
    sp = synth_packets(duration_s, seed, voice_calls)
    with pcap.PcapWriter(path) as w:
        for i in range(len(sp.t)):
            rtp = (int(sp.rtp_seq[i]), int(sp.rtp_ts[i]), int(sp.ssrc[i])) if sp.cls[i] == VOICE else None
            w.write(
                t0 + float(sp.t[i]),
                build_frame(int(sp.src[i]), int(sp.dst[i]), int(sp.proto[i]), int(sp.sport[i]), int(sp.dport[i]),
                            int(sp.l3_size[i]), int(sp.dscp[i]), i, int(sp.rtp_ts[i]), rtp),
            )
        return w.count
