"""Passive flow analysis for live or replayed packets: throughput by class, RTP loss/jitter, TCP retransmissions/RTT."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from telos.net.packets import CLASS_NAMES, INTERACTIVE, VOICE, Pkt

SYN, ACK_F = 0x02, 0x10


class RtpStream:
    """RFC 3550 appendix A.1 / A.8 sequence tracking and interarrival jitter."""

    def __init__(self, clock_rate: int = 8000) -> None:
        self.clock_rate = clock_rate
        self.base_seq = 0
        self.max_seq = 0
        self.cycles = 0
        self.received = 0
        self.jitter = 0.0
        self._last_transit: float | None = None

    def update(self, seq: int, rtp_ts: int, arrival_s: float) -> None:
        if self.received == 0:
            self.base_seq = self.max_seq = seq
        else:
            delta = (seq - self.max_seq) & 0xFFFF
            if delta < 0x8000:
                if seq < self.max_seq:
                    self.cycles += 0x10000
                self.max_seq = seq
        self.received += 1
        transit = arrival_s * self.clock_rate - rtp_ts
        if self._last_transit is not None:
            self.jitter += (abs(transit - self._last_transit) - self.jitter) / 16.0
        self._last_transit = transit

    @property
    def expected(self) -> int:
        return self.cycles + self.max_seq - self.base_seq + 1

    @property
    def lost(self) -> int:
        return max(self.expected - self.received, 0)

    @property
    def jitter_ms(self) -> float:
        return self.jitter / self.clock_rate * 1000.0


@dataclass
class FlowStats:
    first: float
    last: float
    bytes: int = 0
    packets: int = 0
    tcp_retrans: int = 0
    tcp_max_end: int = -1


@dataclass
class LiveStats:
    window_s: float
    throughput_bps: dict[str, float]
    packets: dict[str, int]
    active_flows: int
    rtp_streams: int
    rtp_loss_ratio: float
    rtp_jitter_ms: float
    tcp_retrans_ratio: float
    tcp_rtt_ms: float | None
    top_flows: list[dict] = field(default_factory=list)


class FlowTracker:
    def __init__(self, window_s: float = 10.0, classify=None) -> None:
        self.window_s = window_s
        self._classify = classify or self._default_class
        self._recent: deque[tuple[float, int, int]] = deque()
        self.flows: dict[tuple, FlowStats] = {}
        self.rtp: dict[tuple, RtpStream] = {}
        self._syn: dict[tuple, float] = {}
        self.rtt_samples: deque[float] = deque(maxlen=256)
        self.tcp_data_pkts = 0
        self.tcp_retrans = 0

    @staticmethod
    def _default_class(p: Pkt) -> int:
        if p.rtp is not None or p.dscp == 46:
            return VOICE
        return INTERACTIVE

    def update(self, p: Pkt) -> None:
        key = p.flow_key
        fs = self.flows.get(key)
        if fs is None:
            fs = self.flows[key] = FlowStats(p.ts, p.ts)
        fs.last = p.ts
        fs.bytes += p.size
        fs.packets += 1
        self._recent.append((p.ts, p.size, self._classify(p)))
        if p.rtp is not None:
            pt, seq, ts, ssrc = p.rtp
            self.rtp.setdefault((key, ssrc), RtpStream(8000 if pt in (0, 8, 9, 18) else 90000)).update(seq, ts, p.ts)
        if p.proto == 6:
            if p.tcp_flags & SYN and not p.tcp_flags & ACK_F:
                self._syn[(p.src, p.dst, p.sport, p.dport)] = p.ts
            elif p.tcp_flags & SYN and p.tcp_flags & ACK_F:
                t0 = self._syn.pop((p.dst, p.src, p.dport, p.sport), None)
                if t0 is not None:
                    self.rtt_samples.append((p.ts - t0) * 1000.0)
            if p.payload_len > 0:
                self.tcp_data_pkts += 1
                if p.tcp_seq < fs.tcp_max_end:
                    fs.tcp_retrans += 1
                    self.tcp_retrans += 1
                fs.tcp_max_end = max(fs.tcp_max_end, p.tcp_seq + p.payload_len)

    def snapshot(self, now: float) -> LiveStats:
        while self._recent and now - self._recent[0][0] > self.window_s:
            self._recent.popleft()
        by_bytes = dict.fromkeys(range(3), 0)
        by_pkts = dict.fromkeys(range(3), 0)
        for _, size, cls in self._recent:
            by_bytes[cls] += size
            by_pkts[cls] += 1
        horizon = now - self.window_s
        self.flows = {k: v for k, v in self.flows.items() if v.last >= horizon}
        expected = sum(s.expected for s in self.rtp.values())
        lost = sum(s.lost for s in self.rtp.values())
        jit = [s.jitter_ms for s in self.rtp.values() if s.received > 10]
        top = sorted(self.flows.items(), key=lambda kv: -kv[1].bytes)[:5]
        return LiveStats(
            window_s=self.window_s,
            throughput_bps={CLASS_NAMES[c]: by_bytes[c] * 8 / self.window_s for c in range(3)},
            packets={CLASS_NAMES[c]: by_pkts[c] for c in range(3)},
            active_flows=len(self.flows),
            rtp_streams=len(self.rtp),
            rtp_loss_ratio=lost / expected if expected else 0.0,
            rtp_jitter_ms=sum(jit) / len(jit) if jit else 0.0,
            tcp_retrans_ratio=self.tcp_retrans / self.tcp_data_pkts if self.tcp_data_pkts else 0.0,
            tcp_rtt_ms=sum(self.rtt_samples) / len(self.rtt_samples) if self.rtt_samples else None,
            top_flows=[
                {"flow": f"{k[0]}:{k[3]}>{k[1]}:{k[4]}/{k[2]}", "bytes": v.bytes, "packets": v.packets} for k, v in top
            ],
        )
