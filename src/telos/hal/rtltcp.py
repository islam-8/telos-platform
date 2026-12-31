"""Network RTL-SDR client (``rtl_tcp`` protocol) - ingest a remote dongle (e.g. a Raspberry Pi at the mast).

A background thread drains the TCP stream into a ring so the server never backs up; ``read`` returns the
most recent contiguous block (fresh data, never a stale backlog).
"""

from __future__ import annotations

import contextlib
import socket
import struct
import threading
import time

import numpy as np

from telos.hal.base import C64, DeviceInfo, DeviceNotFound, RxSettings, SdrDevice, SdrError, StreamError
from telos.log import get_logger

log = get_logger("hal.rtltcp")

CMD_FREQ, CMD_RATE, CMD_GAIN_MODE, CMD_GAIN, CMD_PPM = 0x01, 0x02, 0x03, 0x04, 0x05
CMD_AGC_MODE, CMD_OFFSET_TUNING = 0x08, 0x0A
TUNERS = {1: "E4000", 2: "FC0012", 3: "FC0013", 4: "FC2580", 5: "R820T", 6: "R828D"}
MAX_RATE = 3.2e6
TUNER_RANGE_HZ = {"R820T": (24e6, 1766e6), "R828D": (24e6, 1766e6), "E4000": (52e6, 2200e6)}


class RtlTcpDevice(SdrDevice):
    def __init__(
        self, host: str = "127.0.0.1", port: int = 1234, ring_bytes: int = 8 << 20, connect_timeout: float = 5.0
    ) -> None:
        super().__init__()
        self.host, self.port = host, port
        self._cap = ring_bytes
        self._connect_timeout = connect_timeout
        self._sock: socket.socket | None = None
        self._ring = bytearray()
        self._total = 0  # bytes received since connect: keeps I/Q byte alignment across ring flushes
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._error: str | None = None
        self.tuner = "unknown"
        self.gain_count = 0
        self.info = DeviceInfo(driver="rtltcp", label=f"{host}:{port}")

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self._connect_timeout)
        except OSError as exc:
            raise DeviceNotFound(f"cannot reach rtl_tcp at {self.host}:{self.port}: {exc}") from exc
        try:
            sock.settimeout(self._connect_timeout)
            magic, tuner_type, gains = struct.unpack(">4sII", self._recv_exact(sock, 12))
        except (OSError, struct.error) as exc:
            sock.close()
            raise DeviceNotFound(f"rtl_tcp handshake failed: {exc}") from exc
        if magic != b"RTL0":
            sock.close()
            raise DeviceNotFound(f"{self.host}:{self.port} is not an rtl_tcp server (magic={magic!r})")
        self.tuner = TUNERS.get(tuner_type, f"type{tuner_type}")
        self.gain_count = gains
        sock.settimeout(1.0)
        self._sock = sock
        self._stop.clear()
        self._error = None
        self._ring.clear()
        self._thread = threading.Thread(target=self._drain, name="rtltcp-rx", daemon=True)
        self._thread.start()
        self.info = DeviceInfo(driver="rtltcp", label=f"{self.host}:{self.port} ({self.tuner})", tx_capable=False)
        log.info("connected to rtl_tcp %s:%s tuner=%s", self.host, self.port, self.tuner)

    def close(self) -> None:
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._thread = None

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("connection closed during handshake")
            buf += chunk
        return bytes(buf)

    def _drain(self) -> None:
        sock = self._sock
        if sock is None:  # closed before the reader thread started
            return
        while not self._stop.is_set():
            try:
                chunk = sock.recv(262144)
            except TimeoutError:
                continue
            except OSError as exc:
                if not self._stop.is_set():
                    self._fail(f"socket error: {exc}")
                return
            if not chunk:
                self._fail("rtl_tcp server closed the connection")
                return
            with self._cond:
                self._ring += chunk
                self._total += len(chunk)
                if len(self._ring) > self._cap:
                    del self._ring[: len(self._ring) - self._cap]
                self._cond.notify_all()

    def _fail(self, msg: str) -> None:
        with self._cond:
            self._error = msg
            self._cond.notify_all()
        log.warning(msg)

    # ------------------------------------------------------------------ control
    def _cmd(self, cmd: int, param: int) -> None:
        if self._sock is None:
            raise SdrError("device is not open")
        self._sock.sendall(struct.pack(">BI", cmd, param & 0xFFFFFFFF))

    def configure(self, settings: RxSettings) -> RxSettings:
        if settings.sample_rate > MAX_RATE:
            raise SdrError(f"RTL2832U cannot exceed {MAX_RATE / 1e6:.1f} MS/s (requested {settings.sample_rate / 1e6:.2f})")
        lo, hi = TUNER_RANGE_HZ.get(self.tuner, (0.0, 6e9))
        if not lo <= settings.center_hz <= hi:
            raise SdrError(f"{self.tuner} cannot tune {settings.center_hz / 1e6:.3f} MHz ({lo / 1e6:.0f}-{hi / 1e6:.0f} MHz)")
        self._cmd(CMD_RATE, round(settings.sample_rate))
        self._cmd(CMD_PPM, round(settings.ppm))
        self._cmd(CMD_AGC_MODE, 0)
        if settings.gain_db is None:
            self._cmd(CMD_GAIN_MODE, 0)
        else:
            self._cmd(CMD_GAIN_MODE, 1)
            self._cmd(CMD_GAIN, round(settings.gain_db * 10))
        self._cmd(CMD_FREQ, round(settings.center_hz))
        self.settings = RxSettings(
            settings.center_hz, settings.sample_rate, settings.gain_db, settings.ppm, settings.antenna, None
        )
        self._flush()
        return self.settings

    def _flush(self) -> None:
        with self._cond:
            self._ring.clear()

    def retune(self, center_hz: float) -> float:
        s = self.settings
        self.configure(RxSettings(center_hz, s.sample_rate, s.gain_db, s.ppm))
        return center_hz

    def set_gain(self, gain_db: float | None) -> None:
        if gain_db is None:
            self._cmd(CMD_GAIN_MODE, 0)
        else:
            self._cmd(CMD_GAIN_MODE, 1)
            self._cmd(CMD_GAIN, round(gain_db * 10))
        self.settings.gain_db = gain_db

    def set_ppm(self, ppm: float) -> None:
        self._cmd(CMD_PPM, round(ppm))
        self.settings.ppm = ppm

    # ------------------------------------------------------------------ streaming
    def read(self, n: int, timeout_s: float = 2.0, t_sim: float | None = None) -> C64:
        need = 2 * n
        deadline = time.monotonic() + timeout_s
        with self._cond:
            # the stream is u8 I,Q,I,Q...; serve a window that starts on an I byte even after a flush at an odd offset
            while len(self._ring) < need + (self._total & 1):
                if self._error:
                    self.stats.errors += 1
                    raise StreamError(self._error)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.stats.timeouts += 1
                    raise StreamError(f"rtl_tcp read timeout ({len(self._ring) // 2}/{n} samples)")
                self._cond.wait(remaining)
            end = len(self._ring) - (self._total & 1)
            raw = bytes(self._ring[end - need : end])
            self._ring.clear()
        u8 = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)
        out = ((u8[0::2] - 127.5) / 127.5 + 1j * (u8[1::2] - 127.5) / 127.5).astype(np.complex64)
        self.stats.reads += 1
        self.stats.samples += n
        return out
