"""Live packet capture on a real NIC (Linux AF_PACKET). Requires CAP_NET_RAW (root or setcap)."""

from __future__ import annotations

import select
import socket
import struct
import time
from collections.abc import Iterator

from telos.net import pcap
from telos.net.packets import Pkt, parse_frame

ETH_P_ALL = 0x0003
SOL_PACKET, PACKET_ADD_MEMBERSHIP, PACKET_MR_PROMISC = 263, 1, 1


class CaptureError(RuntimeError):
    """The raw packet socket could not be opened or read."""


class AfPacketSource:
    def __init__(self, iface: str, promisc: bool = True, rcvbuf: int = 8 << 20) -> None:
        if not hasattr(socket, "AF_PACKET"):
            raise CaptureError("AF_PACKET is only available on Linux")
        try:
            self._sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
        except PermissionError as exc:
            raise CaptureError(
                "raw socket denied: run as root or grant the capability "
                "(sudo setcap cap_net_raw,cap_net_admin+eip $(readlink -f $(which python3)))"
            ) from exc
        self.iface = iface
        try:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
            self._sock.bind((iface, 0))
            if promisc:
                mreq = struct.pack("iHH8s", socket.if_nametoindex(iface), PACKET_MR_PROMISC, 0, b"")
                self._sock.setsockopt(SOL_PACKET, PACKET_ADD_MEMBERSHIP, mreq)
        except OSError as exc:
            self._sock.close()
            raise CaptureError(f"cannot capture on {iface!r}: {exc}") from exc
        self._sock.setblocking(False)
        self.captured = 0

    def read(self, max_seconds: float = 0.2, max_packets: int = 100_000) -> list[Pkt]:
        """Collect packets for up to ``max_seconds`` (returns early when the socket is idle)."""
        out: list[Pkt] = []
        deadline = time.monotonic() + max_seconds
        while len(out) < max_packets:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready, _, _ = select.select([self._sock], [], [], remaining)
            if not ready:
                break
            try:
                while len(out) < max_packets:
                    data, _addr = self._sock.recvfrom(65535)
                    p = parse_frame(data, pcap.LINKTYPE_ETHERNET, time.time(), len(data))
                    self.captured += 1
                    if p is not None:
                        out.append(p)
            except BlockingIOError:
                continue
        return out

    def stream(self, max_seconds: float = 0.2) -> Iterator[Pkt]:
        while True:
            yield from self.read(max_seconds)

    def close(self) -> None:
        self._sock.close()
