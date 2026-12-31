"""Serial telemetry for MCU nodes (STM32, Arduino, Pico, ESP32 UART).

Frame format (NMEA-style, one ASCII line):  ``$TLM,<node>,<seq>,<uptime_s>,<temp_c>,<vbat_v>,<rssi_dbm>*HH``
where ``HH`` is the XOR of all characters between ``$`` and ``*`` in upper-case hex. Empty fields mean "not available".
"""

from __future__ import annotations

import contextlib
import math
import threading
import time
from collections.abc import Callable
from typing import Any

from telos.log import get_logger
from telos.models import NodeStatus, NodeTelemetry

log = get_logger("hal.serial")


class FrameError(ValueError):
    """A serial telemetry frame failed validation (syntax, field count or checksum)."""


def checksum(body: str) -> str:
    c = 0
    for ch in body.encode("ascii"):
        c ^= ch
    return f"{c:02X}"


def encode_tlm(
    node: str, seq: int, uptime_s: float, temp_c: float | None, vbat_v: float | None, rssi_dbm: float | None
) -> str:
    def f(v: float | None, fmt: str) -> str:
        return "" if v is None else format(v, fmt)

    body = f"TLM,{node},{seq},{uptime_s:.0f},{f(temp_c, '.2f')},{f(vbat_v, '.3f')},{f(rssi_dbm, '.0f')}"
    return f"${body}*{checksum(body)}"


def parse_tlm(line: str, default_node: str | None = None, ts: float = 0.0) -> NodeTelemetry:
    line = line.strip()
    if not line.startswith("$") or "*" not in line:
        raise FrameError("missing $ or * delimiter")
    body, _, given = line[1:].rpartition("*")
    try:
        expected = checksum(body)
    except UnicodeEncodeError as exc:
        raise FrameError("non-ASCII data") from exc
    if given.strip().upper() != expected:
        raise FrameError(f"checksum mismatch (got {given.strip()}, expected {expected})")
    parts = body.split(",")
    if parts[0] != "TLM" or len(parts) != 7:
        raise FrameError(f"unexpected field layout: {len(parts)} fields")

    def num(s: str) -> float | None:
        if s == "":
            return None
        value = float(s)
        if not math.isfinite(value):
            raise ValueError(f"non-finite value {s!r}")
        return value

    try:
        node = parts[1] or default_node or "serial-node"
        uptime = num(parts[3])
        if uptime is None:
            raise ValueError("uptime is required")
        return NodeTelemetry(
            ts=ts,
            node_id=node,
            kind="serial-mcu",
            seq=int(parts[2]),
            uptime_s=uptime,
            temp_c=num(parts[4]),
            vbat_v=num(parts[5]),
            rssi_dbm=num(parts[6]),
        )
    except ValueError as exc:
        raise FrameError(f"bad numeric field: {exc}") from exc


class SerialNodeReader:
    """Reads TLM frames from a serial port in a thread, reconnecting with back-off."""

    def __init__(
        self,
        port: str,
        baud: int,
        on_telemetry: Callable[[NodeTelemetry], None],
        on_status: Callable[[NodeStatus], None] | None = None,
        node_id: str | None = None,
        clock: Callable[[], float] = time.time,
        serial_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.port, self.baud = port, baud
        self.node_id = node_id
        self._on_tlm = on_telemetry
        self._on_status = on_status
        self._clock = clock
        self._factory = serial_factory
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.frames_ok = 0
        self.frames_bad = 0
        self.connected = False

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"serial-{self.port}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3.0)

    def _open(self) -> Any:
        if self._factory is not None:
            return self._factory(self.port, self.baud, timeout=1.0)
        import serial

        return serial.Serial(self.port, self.baud, timeout=1.0)

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                ser = self._open()
            except Exception as exc:
                log.warning("cannot open %s: %s (retry in %.0fs)", self.port, exc, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            self.connected = True
            log.info("serial node port %s open at %d baud", self.port, self.baud)
            try:
                while not self._stop.is_set():
                    raw = ser.readline()
                    if not raw:
                        continue
                    if self.handle_line(raw.decode("ascii", errors="replace")) is not None:
                        backoff = 1.0  # only a good frame proves the link is healthy again
            except Exception as exc:
                log.warning("serial %s failed: %s", self.port, exc)
            finally:
                self.connected = False
                with contextlib.suppress(Exception):
                    ser.close()
            # A port that opens but immediately fails must not turn into a busy reconnect loop.
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 30.0)

    def handle_line(self, line: str) -> NodeTelemetry | None:
        if not line.strip():
            return None
        try:
            tlm = parse_tlm(line, self.node_id, self._clock())
        except FrameError as exc:
            self.frames_bad += 1
            log.debug("bad frame on %s: %s", self.port, exc)
            return None
        self.frames_ok += 1
        self._on_tlm(tlm)
        return tlm
