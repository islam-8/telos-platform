"""Record real IQ (SigMF) and packets (PCAP) so hardware captures can be replayed in emulation mode."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from pathlib import Path

from telos.dsp.calibration import RxCalibration
from telos.hal import sigmf
from telos.hal.base import RxSettings, SdrDevice
from telos.net import pcap


def record_iq(
    dev: SdrDevice, base: Path, seconds: float, center_hz: float, fs: float, gain_db: float | None,
    datatype: str = "cu8", cal: RxCalibration | None = None, dbfs_to_dbm: float = -70.0, log: Callable[[str], None] = print,
) -> Path:
    """Stream ``seconds`` of IQ to ``base``.sigmf-data/-meta (1 s chunks, bounded memory)."""
    dev.open()
    try:
        dev.configure(RxSettings(center_hz, fs, gain_db, cal.ppm if cal else 0.0))
        offset = cal.offset_db(gain_db, dbfs_to_dbm) if cal else dbfs_to_dbm
        data, _ = sigmf._paths(base)
        data.unlink(missing_ok=True)
        chunk, total, meta = int(fs), int(seconds * fs), None
        done = 0
        while done < total:
            n = min(chunk, total - done)
            x = dev.read(n, timeout_s=5.0)
            if cal:
                x = cal.apply(x)
            meta = sigmf.write(
                base, x, fs, center_hz, datatype, append=done > 0,
                description=f"TELOS recording from {dev.describe}",
                extra_global={"telos:dbfs_to_dbm": offset, "core:hw": dev.describe, "telos:gain_db": gain_db, "telos:ppm": cal.ppm if cal else 0.0},
            )
            done += n
            log(f"  recorded {done / fs:.1f}/{seconds:.1f} s (overflows: {dev.stats.overflows})")
        if meta is None:
            raise ValueError("nothing was recorded: the duration must be positive")
        return meta
    finally:
        dev.close()


class RawRecorder:
    """Capture raw frames (not parsed) straight into a PCAP file."""

    def __init__(self, iface: str, out: Path) -> None:
        import select
        import socket

        self._select = select
        self._sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
        self._sock.bind((iface, 0))
        self._sock.setblocking(False)
        out.parent.mkdir(parents=True, exist_ok=True)
        self._w = pcap.PcapWriter(out)
        self.count = 0

    def run(self, seconds: float) -> int:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            ready, _, _ = self._select.select([self._sock], [], [], 0.2)
            if not ready:
                continue
            with contextlib.suppress(BlockingIOError):  # socket drained
                while True:
                    data, _ = self._sock.recvfrom(65535)
                    self._w.write(time.time(), data)
                    self.count += 1
        return self.count

    def close(self) -> None:
        self._sock.close()
        self._w.close()


def record_pcap_raw(iface: str, out: Path, seconds: float) -> int:
    rec = RawRecorder(iface, out)
    try:
        return rec.run(seconds)
    finally:
        rec.close()


__all__ = ["RawRecorder", "record_iq", "record_pcap_raw"]
