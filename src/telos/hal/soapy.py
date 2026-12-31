"""SoapySDR back end: one driver for RTL-SDR, HackRF, PlutoSDR, USRP, LimeSDR, Airspy and BladeRF.

Receive uses a complex-float32 stream. Transmit is gated by :class:`telos.safety.TxInterlock`
and is only ever issued as short, power-limited bursts.
"""

from __future__ import annotations

import contextlib
import importlib
import threading
import time
from typing import Any

import numpy as np
from numpy.typing import NDArray

from telos.hal.base import (
    C64,
    DeviceInfo,
    DeviceNotFound,
    RxSettings,
    SdrDevice,
    SdrError,
    StreamError,
    TxNotSupported,
)
from telos.log import get_logger
from telos.safety import TxDenied, TxInterlock

log = get_logger("hal.soapy")

# SoapySDR/Errors.h
ERR_TIMEOUT, ERR_STREAM, ERR_CORRUPTION, ERR_OVERFLOW, ERR_NOT_SUPPORTED, ERR_TIME, ERR_UNDERFLOW = (
    -1, -2, -3, -4, -5, -6, -7,
)
PREFERRED_DRIVERS = ("rtlsdr", "hackrf", "plutosdr", "uhd", "lime", "airspy", "bladerf", "sdrplay")
IGNORED_DRIVERS = {"audio", "remote"}
TX_CAPABLE_DRIVERS = {"hackrf", "plutosdr", "uhd", "lime", "bladerf"}
FULL_DUPLEX_DRIVERS = {"plutosdr", "uhd", "lime", "bladerf"}  # HackRF is half-duplex
TX_PEAK = 0.7


class SoapyDevice(SdrDevice):
    def __init__(
        self,
        args: str = "",
        tx_args: str | None = None,
        rx_channel: int = 0,
        interlock: TxInterlock | None = None,
        module: Any = None,
        settle_s: float = 0.02,
    ) -> None:
        super().__init__()
        self.args = args
        self.tx_args = tx_args if tx_args and tx_args != args else None
        self.ch = rx_channel
        self.interlock = interlock
        self._mod = module
        self._settle_s = settle_s
        self._dev: Any = None
        self._tx_dev: Any = None
        self._rx_stream: Any = None
        self._lock = threading.RLock()  # RX control + streaming
        self._tx_lock = threading.Lock()
        self.info = DeviceInfo(driver="soapy", label="unopened")

    # ------------------------------------------------------------------ helpers
    def _soapy(self) -> Any:
        if self._mod is None:
            try:
                self._mod = importlib.import_module("SoapySDR")
            except ImportError as exc:
                raise DeviceNotFound(
                    "SoapySDR Python bindings are not installed "
                    "(Debian/Ubuntu: apt install python3-soapysdr soapysdr-tools soapysdr-module-rtlsdr "
                    "soapysdr-module-hackrf soapysdr-module-uhd)"
                ) from exc
        return self._mod

    def _enumerate(self, args: str) -> list[dict[str, str]]:
        mod = self._soapy()
        found = [dict(r) for r in (mod.Device.enumerate(args) if args else mod.Device.enumerate())]
        return [d for d in found if d.get("driver") not in IGNORED_DRIVERS or args]

    @staticmethod
    def _rank(entry: dict[str, str]) -> int:
        drv = entry.get("driver", "")
        return PREFERRED_DRIVERS.index(drv) if drv in PREFERRED_DRIVERS else len(PREFERRED_DRIVERS)

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        mod = self._soapy()
        with self._lock:
            found = sorted(self._enumerate(self.args), key=self._rank)
            if not found:
                raise DeviceNotFound(f"no SoapySDR device matches '{self.args or '*'}' (run `telos detect-hw`)")
            chosen = found[0]
            self._dev = mod.Device(chosen)
            tx_cap = self._dev.getNumChannels(mod.SOAPY_SDR_TX) > 0
            if self.tx_args:
                tx_found = self._enumerate(self.tx_args)
                if not tx_found:
                    raise DeviceNotFound(f"no SoapySDR TX device matches '{self.tx_args}'")
                self._tx_dev = mod.Device(tx_found[0])
                tx_cap = self._tx_dev.getNumChannels(mod.SOAPY_SDR_TX) > 0
            self.info = DeviceInfo(
                driver=chosen.get("driver", "soapy"),
                label=chosen.get("label", chosen.get("driver", "soapy")),
                serial=chosen.get("serial"),
                tx_capable=tx_cap,
                args=chosen,
            )
            log.info("opened %s (serial=%s, tx=%s)", self.info.label, self.info.serial, tx_cap)

    def close(self) -> None:
        mod = self._mod
        with self._lock:
            self._close_rx_stream()
            for dev in {id(d): d for d in (self._dev, self._tx_dev) if d is not None}.values():
                with contextlib.suppress(Exception):  # best effort: some builds do not expose unmake
                    mod.Device.unmake(dev)
            self._dev = self._tx_dev = None

    def _close_rx_stream(self) -> None:
        if self._rx_stream is not None and self._dev is not None:
            try:
                self._dev.deactivateStream(self._rx_stream)
                self._dev.closeStream(self._rx_stream)
            except Exception as exc:
                log.debug("closing RX stream: %s", exc)
        self._rx_stream = None

    def _device(self) -> Any:
        if self._dev is None:
            raise SdrError("device is not open")
        return self._dev

    # ------------------------------------------------------------------ configuration
    def configure(self, settings: RxSettings) -> RxSettings:
        mod, dev, ch = self._soapy(), self._device(), self.ch
        rx = mod.SOAPY_SDR_RX
        with self._lock:
            ranges = dev.getFrequencyRange(rx, ch)
            lo = min(r.minimum() for r in ranges)
            hi = max(r.maximum() for r in ranges)
            if not lo <= settings.center_hz <= hi:
                raise SdrError(
                    f"{self.info.label} cannot tune {settings.center_hz / 1e6:.3f} MHz "
                    f"(supported {lo / 1e6:.1f}-{hi / 1e6:.1f} MHz)"
                )
            self._close_rx_stream()
            dev.setSampleRate(rx, ch, settings.sample_rate)
            actual_rate = float(dev.getSampleRate(rx, ch))
            if abs(actual_rate - settings.sample_rate) > 0.01 * settings.sample_rate:
                raise SdrError(
                    f"{self.info.label} selected {actual_rate:.0f} S/s instead of {settings.sample_rate:.0f} S/s"
                )
            if settings.bandwidth_hz:
                dev.setBandwidth(rx, ch, settings.bandwidth_hz)
            if settings.antenna:
                if settings.antenna not in dev.listAntennas(rx, ch):
                    raise SdrError(f"antenna {settings.antenna!r} not in {list(dev.listAntennas(rx, ch))}")
                dev.setAntenna(rx, ch, settings.antenna)
            if dev.hasFrequencyCorrection(rx, ch):
                dev.setFrequencyCorrection(rx, ch, settings.ppm)
            self._apply_gain(settings.gain_db)
            dev.setFrequency(rx, ch, settings.center_hz)
            if dev.hasDCOffsetMode(rx, ch):
                dev.setDCOffsetMode(rx, ch, True)
            self._rx_stream = dev.setupStream(rx, mod.SOAPY_SDR_CF32, [ch])
            dev.activateStream(self._rx_stream)
            self.settings = RxSettings(
                center_hz=float(dev.getFrequency(rx, ch)),
                sample_rate=actual_rate,
                gain_db=settings.gain_db,
                ppm=settings.ppm,
                antenna=settings.antenna,
                bandwidth_hz=settings.bandwidth_hz,
            )
            return self.settings

    def _apply_gain(self, gain_db: float | None) -> None:
        mod, dev, ch = self._soapy(), self._device(), self.ch
        rx = mod.SOAPY_SDR_RX
        if gain_db is None:
            if dev.hasGainMode(rx, ch):
                dev.setGainMode(rx, ch, True)
            return
        if dev.hasGainMode(rx, ch):
            dev.setGainMode(rx, ch, False)
        rng = dev.getGainRange(rx, ch)
        dev.setGain(rx, ch, float(min(max(gain_db, rng.minimum()), rng.maximum())))

    def retune(self, center_hz: float) -> float:
        mod, dev, ch = self._soapy(), self._device(), self.ch
        with self._lock:
            dev.setFrequency(mod.SOAPY_SDR_RX, ch, center_hz)
            self.settings.center_hz = float(dev.getFrequency(mod.SOAPY_SDR_RX, ch))
            n = int(self._settle_s * self.settings.sample_rate)
            if n > 0 and self._rx_stream is not None:
                with contextlib.suppress(StreamError):
                    self.read(n, timeout_s=1.0)  # discard retune transient
            return self.settings.center_hz

    def set_gain(self, gain_db: float | None) -> None:
        with self._lock:
            self._apply_gain(gain_db)
            self.settings.gain_db = gain_db

    def set_ppm(self, ppm: float) -> None:
        mod, dev, ch = self._soapy(), self._device(), self.ch
        with self._lock:
            if not dev.hasFrequencyCorrection(mod.SOAPY_SDR_RX, ch):
                raise SdrError(f"{self.info.label} has no frequency-correction control")
            dev.setFrequencyCorrection(mod.SOAPY_SDR_RX, ch, ppm)
            self.settings.ppm = ppm

    # ------------------------------------------------------------------ streaming
    def read(self, n: int, timeout_s: float = 2.0, t_sim: float | None = None) -> C64:
        dev = self._device()
        stream = self._rx_stream
        if stream is None:
            raise StreamError("RX stream is not active (call configure first)")
        buf = np.empty(n, dtype=np.complex64)
        got = 0
        deadline = time.monotonic() + timeout_s
        soft_errors = 0
        self.last_read_overflowed = False
        with self._lock:
            while got < n:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.stats.timeouts += 1
                    raise StreamError(f"read timeout after {timeout_s:.1f}s ({got}/{n} samples)")
                sr = dev.readStream(stream, [buf[got:]], n - got, timeoutUs=int(min(remaining, 0.5) * 1e6))
                ret = int(sr.ret)
                if ret > 0:
                    got += ret
                elif ret == ERR_TIMEOUT:
                    continue
                elif ret == ERR_OVERFLOW:
                    self.stats.overflows += 1
                    self.last_read_overflowed = True
                elif ret in (ERR_CORRUPTION, ERR_STREAM, ERR_TIME):
                    self.stats.errors += 1
                    soft_errors += 1
                    if soft_errors > 5:
                        raise StreamError(f"stream error code {ret}")
                else:
                    self.stats.errors += 1
                    raise StreamError(f"readStream failed with code {ret}")
        self.stats.reads += 1
        self.stats.samples += n
        return buf

    # ------------------------------------------------------------------ transmit
    def transmit(
        self, iq: NDArray, center_hz: float, sample_rate: float, gain_db: float, bandwidth_hz: float
    ) -> None:
        if not self.info.tx_capable:
            raise TxNotSupported(f"{self.info.label} has no TX channel")
        if self.interlock is None:
            raise TxNotSupported("no TX interlock configured")
        duration = len(iq) / sample_rate
        try:
            self.interlock.check(center_hz, bandwidth_hz, gain_db, duration)
        except TxDenied:
            self.stats.tx_denied += 1
            raise
        mod = self._soapy()
        tx_dev = self._tx_dev or self._device()
        same_device = self._tx_dev is None
        ch = 0
        tx = mod.SOAPY_SDR_TX
        x = np.asarray(iq, dtype=np.complex64)
        peak = float(np.max(np.abs(x))) if len(x) else 0.0
        if peak > 0:
            x = (x * (TX_PEAK / peak)).astype(np.complex64)
        half_duplex = same_device and self._rx_stream is not None and self.info.driver not in FULL_DUPLEX_DRIVERS
        with self._tx_lock:
            resume = None
            if half_duplex:  # half-duplex radios cannot receive while transmitting: pause RX around the burst
                with self._lock:
                    resume = RxSettings(**vars(self.settings))
                    self._close_rx_stream()
            stream = None
            try:
                tx_dev.setSampleRate(tx, ch, sample_rate)
                tx_dev.setFrequency(tx, ch, center_hz)
                tx_dev.setGain(tx, ch, gain_db)
                stream = tx_dev.setupStream(tx, mod.SOAPY_SDR_CF32, [ch])
                tx_dev.activateStream(stream)
                chunk = 8192
                sent = 0
                while sent < len(x):
                    part = x[sent : sent + chunk]
                    flags = mod.SOAPY_SDR_END_BURST if sent + len(part) >= len(x) else 0
                    sr = tx_dev.writeStream(stream, [part], len(part), flags, 0, 1_000_000)
                    if sr.ret < 0:
                        raise StreamError(f"writeStream failed with code {sr.ret}")
                    sent += int(sr.ret)
                time.sleep(duration + 0.02)
                self.stats.tx_bursts += 1
            finally:
                if stream is not None:
                    try:
                        tx_dev.deactivateStream(stream)
                        tx_dev.closeStream(stream)
                    except Exception as exc:
                        log.debug("closing TX stream: %s", exc)
                if resume is not None:
                    with self._lock:
                        self.configure(resume)

    def sensors(self) -> dict[str, float]:
        out: dict[str, float] = {}
        dev = self._dev
        if dev is None:
            return out
        try:
            for name in dev.listSensors():
                try:
                    out[str(name)] = float(dev.readSensor(name))
                except (ValueError, RuntimeError):
                    continue
        except Exception as exc:
            log.debug("sensor read failed: %s", exc)
        return out
