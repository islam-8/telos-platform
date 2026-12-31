"""Frame parser: Ethernet/VLAN/SLL/raw -> IPv4/IPv6 -> TCP/UDP, with GTP-U and RTP awareness."""

from __future__ import annotations

import socket
import struct
import zlib
from dataclasses import dataclass

from telos.net import pcap

ETH_IPV4, ETH_IPV6, ETH_VLAN, ETH_QINQ = 0x0800, 0x86DD, 0x8100, 0x88A8
PROTO_TCP, PROTO_UDP, PROTO_ICMP, PROTO_SCTP = 6, 17, 1, 132
GTPU_PORT = 2152
VOICE, INTERACTIVE, BULK = 0, 1, 2
CLASS_NAMES = ("voice", "interactive", "bulk")
RTP_STATIC_VOICE_PT = {0, 8, 9, 18}


@dataclass(slots=True)
class Pkt:
    ts: float
    wire_len: int
    l3_len: int = 0
    ip_version: int = 0
    src: str = ""
    dst: str = ""
    proto: int = 0
    sport: int = 0
    dport: int = 0
    dscp: int = 0
    tcp_flags: int = 0
    tcp_seq: int = 0
    tcp_ack: int = 0
    payload_len: int = 0
    teid: int | None = None
    rtp: tuple[int, int, int, int] | None = None  # payload type, sequence, timestamp, ssrc

    @property
    def flow_key(self) -> tuple:
        return (self.src, self.dst, self.proto, self.sport, self.dport, self.teid)

    @property
    def flow_id(self) -> int:
        return zlib.crc32("|".join(map(str, self.flow_key)).encode())

    @property
    def size(self) -> int:
        return self.l3_len or max(self.wire_len - 14, 0)


def _looks_like_rtp(payload: bytes, sport: int, dport: int, dscp: int) -> tuple[int, int, int, int] | None:
    if len(payload) < 12 or (payload[0] >> 6) != 2:
        return None
    pt = payload[1] & 0x7F
    ports_ok = any(10000 <= p <= 40000 or 5004 <= p <= 5099 for p in (sport, dport)) or dscp == 46
    if not ports_ok or not (pt in RTP_STATIC_VOICE_PT or 96 <= pt <= 127):
        return None
    seq, ts, ssrc = struct.unpack(">HII", payload[2:12])
    return pt, seq, ts, ssrc


def _parse_ip(data: bytes, off: int, ts: float, wire_len: int, allow_gtp: bool = True) -> Pkt | None:
    if off >= len(data):
        return None
    version = data[off] >> 4
    pkt = Pkt(ts=ts, wire_len=wire_len, ip_version=version)
    if version == 4:
        if len(data) < off + 20:
            return None
        ihl = (data[off] & 0x0F) * 4
        pkt.dscp = data[off + 1] >> 2
        pkt.l3_len = struct.unpack_from(">H", data, off + 2)[0]
        frag = struct.unpack_from(">H", data, off + 6)[0] & 0x1FFF
        pkt.proto = data[off + 9]
        pkt.src = socket.inet_ntoa(data[off + 12 : off + 16])
        pkt.dst = socket.inet_ntoa(data[off + 16 : off + 20])
        l4 = off + ihl
        if frag:
            return pkt
    elif version == 6:
        if len(data) < off + 40:
            return None
        pkt.dscp = ((data[off] & 0x0F) << 2) | (data[off + 1] >> 6)
        pkt.l3_len = 40 + struct.unpack_from(">H", data, off + 4)[0]
        nh = data[off + 6]
        pkt.src = socket.inet_ntop(socket.AF_INET6, data[off + 8 : off + 24])
        pkt.dst = socket.inet_ntop(socket.AF_INET6, data[off + 24 : off + 40])
        l4 = off + 40
        for _ in range(6):  # hop-by-hop, routing, destination options
            if nh in (0, 43, 60) and l4 + 2 <= len(data):
                nh, ext_len = data[l4], data[l4 + 1]
                l4 += 8 + 8 * ext_len
            else:
                break
        pkt.proto = nh
    else:
        return None

    if pkt.proto == PROTO_TCP and len(data) >= l4 + 20:
        pkt.sport, pkt.dport, pkt.tcp_seq, pkt.tcp_ack = struct.unpack_from(">HHII", data, l4)
        doff = (data[l4 + 12] >> 4) * 4
        pkt.tcp_flags = data[l4 + 13]
        pkt.payload_len = max(pkt.l3_len - (l4 - off) - doff, 0)
    elif pkt.proto == PROTO_UDP and len(data) >= l4 + 8:
        pkt.sport, pkt.dport, ulen = struct.unpack_from(">HHH", data, l4)
        payload = data[l4 + 8 :]
        pkt.payload_len = max(ulen - 8, 0)
        if allow_gtp and GTPU_PORT in (pkt.sport, pkt.dport) and len(payload) >= 8 and payload[1] == 0xFF:
            flags = payload[0]
            hdr = 8
            if flags & 0x07:
                hdr += 4
                if flags & 0x04:
                    nxt = payload[11] if len(payload) > 11 else 0
                    while nxt and hdr < len(payload):
                        hdr += payload[hdr] * 4
                        nxt = payload[hdr - 1]
            inner = _parse_ip(payload, hdr, ts, wire_len, allow_gtp=False)
            if inner is not None:
                inner.teid = struct.unpack_from(">I", payload, 4)[0]
                inner.l3_len = pkt.l3_len  # the tunnelled packet occupies the full outer length on this link
                return inner
        else:
            pkt.rtp = _looks_like_rtp(payload, pkt.sport, pkt.dport, pkt.dscp)
    return pkt


def parse_frame(data: bytes, linktype: int, ts: float = 0.0, orig_len: int | None = None) -> Pkt | None:
    wire = orig_len if orig_len is not None else len(data)
    if linktype == pcap.LINKTYPE_ETHERNET:
        if len(data) < 14:
            return None
        off, et = 14, struct.unpack_from(">H", data, 12)[0]
        while et in (ETH_VLAN, ETH_QINQ) and len(data) >= off + 4:
            et = struct.unpack_from(">H", data, off + 2)[0]
            off += 4
        if et not in (ETH_IPV4, ETH_IPV6):
            return None
    elif linktype == pcap.LINKTYPE_LINUX_SLL:
        if len(data) < 16:
            return None
        off = 16
    elif linktype in (pcap.LINKTYPE_RAW, pcap.LINKTYPE_RAW_IPV4, pcap.LINKTYPE_RAW_IPV6):
        off = 0
    elif linktype == pcap.LINKTYPE_NULL:
        off = 4
    else:
        return None
    return _parse_ip(data, off, ts, wire)


def classify_flows(pkts: list[Pkt], bulk_bytes: int = 120_000) -> dict[int, int]:
    """Flow id -> traffic class (voice / interactive / bulk) from RTP/DSCP markings and flow volume."""
    volume: dict[int, int] = {}
    voice: set[int] = set()
    for p in pkts:
        fid = p.flow_id
        volume[fid] = volume.get(fid, 0) + p.size
        if p.rtp is not None or p.dscp == 46:
            voice.add(fid)
    return {fid: VOICE if fid in voice else (BULK if vol >= bulk_bytes else INTERACTIVE) for fid, vol in volume.items()}
