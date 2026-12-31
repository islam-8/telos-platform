"""PCAP (classic, micro/nano-second) and PCAPNG readers plus a classic PCAP writer."""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

LINKTYPE_NULL = 0
LINKTYPE_ETHERNET = 1
LINKTYPE_RAW = 101
LINKTYPE_LINUX_SLL = 113
LINKTYPE_RAW_IPV4 = 228
LINKTYPE_RAW_IPV6 = 229

_MAGIC = {
    b"\xd4\xc3\xb2\xa1": ("<", 1e-6),
    b"\xa1\xb2\xc3\xd4": (">", 1e-6),
    b"\x4d\x3c\xb2\xa1": ("<", 1e-9),
    b"\xa1\xb2\x3c\x4d": (">", 1e-9),
}
_PCAPNG_SHB = 0x0A0D0D0A


class PcapError(ValueError):
    """Malformed or unsupported capture file."""


@dataclass(frozen=True)
class PcapRecord:
    ts: float
    data: bytes
    orig_len: int
    linktype: int


def _read_classic(buf: bytes) -> Iterator[PcapRecord]:
    endian, res = _MAGIC[buf[:4]]
    if len(buf) < 24:
        raise PcapError("truncated PCAP global header")
    linktype = struct.unpack(endian + "I", buf[20:24])[0] & 0x0FFFFFFF
    off = 24
    hdr = struct.Struct(endian + "IIII")
    while off + 16 <= len(buf):
        sec, frac, incl, orig = hdr.unpack_from(buf, off)
        off += 16
        if off + incl > len(buf):
            break  # truncated final record
        yield PcapRecord(sec + frac * res, buf[off : off + incl], orig, linktype)
        off += incl


def _read_pcapng(buf: bytes) -> Iterator[PcapRecord]:
    off = 0
    endian = "<"
    ifaces: list[tuple[int, float]] = []  # (linktype, seconds per tick)
    n = len(buf)
    while off + 12 <= n:
        btype = struct.unpack_from("<I", buf, off)[0]
        if btype == _PCAPNG_SHB:
            magic = struct.unpack_from("<I", buf, off + 8)[0]
            endian = "<" if magic == 0x1A2B3C4D else ">"
            ifaces = []
        btype = struct.unpack_from(endian + "I", buf, off)[0]
        blen = struct.unpack_from(endian + "I", buf, off + 4)[0]
        if blen < 12 or off + blen > n:
            break
        body = buf[off + 8 : off + blen - 4]
        if btype == 1 and len(body) >= 8:  # interface description
            linktype = struct.unpack_from(endian + "H", body, 0)[0]
            res = 1e-6
            opts = body[8:]
            o = 0
            while o + 4 <= len(opts):
                code, ln = struct.unpack_from(endian + "HH", opts, o)
                if code == 0:
                    break
                if code == 9 and ln >= 1:
                    v = opts[o + 4]
                    res = 2.0 ** -(v & 0x7F) if v & 0x80 else 10.0 ** -(v & 0x7F)
                o += 4 + ((ln + 3) & ~3)
            ifaces.append((linktype, res))
        elif btype == 6 and len(body) >= 20:  # enhanced packet block
            iface, ts_hi, ts_lo, caplen, orig = struct.unpack_from(endian + "IIIII", body, 0)
            if iface < len(ifaces):
                linktype, res = ifaces[iface]
                yield PcapRecord(((ts_hi << 32) | ts_lo) * res, bytes(body[20 : 20 + caplen]), orig, linktype)
        off += blen


def read_pcap(path: str | Path) -> Iterator[PcapRecord]:
    buf = Path(path).read_bytes()
    if len(buf) < 12:
        raise PcapError(f"{path}: file too short")
    if buf[:4] in _MAGIC:
        return _read_classic(buf)
    if struct.unpack_from("<I", buf, 0)[0] == _PCAPNG_SHB:
        return _read_pcapng(buf)
    raise PcapError(f"{path}: not a PCAP/PCAPNG file")


class PcapWriter:
    """Classic little-endian PCAP with microsecond timestamps."""

    def __init__(self, path: str | Path, linktype: int = LINKTYPE_ETHERNET, snaplen: int = 65535) -> None:
        self._fh = Path(path).open("wb")  # noqa: SIM115 - lifetime managed by close()/context manager
        self._fh.write(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, snaplen, linktype))
        self.count = 0

    def write(self, ts: float, data: bytes, orig_len: int | None = None) -> None:
        sec = int(ts)
        usec = round((ts - sec) * 1e6)
        if usec >= 1_000_000:
            sec, usec = sec + 1, usec - 1_000_000
        self._fh.write(struct.pack("<IIII", sec, usec, len(data), orig_len or len(data)))
        self._fh.write(data)
        self.count += 1

    def close(self) -> None:
        self._fh.close()

    def __enter__(self) -> PcapWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
