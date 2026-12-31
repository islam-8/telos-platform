"""Test doubles: a SoapySDR module, a software 'cable' loopback SDR and an rtl_tcp server."""

from __future__ import annotations

import json
import socket
import struct
import threading
import time
from types import SimpleNamespace
from typing import Any

import numpy as np

from telos.hal.base import DeviceInfo, RxSettings, SdrDevice
from telos.safety import TxInterlock


class FakeRange:
    def __init__(self, lo: float, hi: float) -> None:
        self._lo, self._hi = lo, hi

    def minimum(self) -> float:
        return self._lo

    def maximum(self) -> float:
        return self._hi


class FakeSoapyDevice:
    """Implements the SoapySDR.Device methods used by telos.hal.soapy with a scriptable readStream."""

    registry: list[FakeSoapyDevice] = []
    tx_capable = True
    read_script: list[int] = []

    RX, TX = 1, 0

    def __init__(self, args: Any = None) -> None:
        self.args = args
        self.freq = {1: 0.0, 0: 0.0}
        self.rate = {1: 0.0, 0: 0.0}
        self.gain = {1: 0.0, 0: 0.0}
        self.ppm = 0.0
        self.agc = None
        self.written = 0
        self.tx_started = False
        self.closed_streams = 0
        self.calls: list[str] = []
        type(self).registry.append(self)

    @staticmethod
    def enumerate(args: Any = "") -> list[dict[str, str]]:
        return [{"driver": "hackrf", "label": "Fake HackRF", "serial": "0123"}, {"driver": "audio", "label": "ignored"}]

    @staticmethod
    def unmake(dev: Any) -> None:
        dev.calls.append("unmake")

    def getNumChannels(self, d: int) -> int:
        return 1 if d == self.RX or self.tx_capable else 0

    def getFrequencyRange(self, d: int, ch: int) -> list[FakeRange]:
        return [FakeRange(1e6, 6e9)]

    def setSampleRate(self, d: int, ch: int, r: float) -> None:
        self.rate[d] = r

    def getSampleRate(self, d: int, ch: int) -> float:
        return self.rate[d]

    def setBandwidth(self, d: int, ch: int, bw: float) -> None: ...
    def listAntennas(self, d: int, ch: int) -> list[str]:
        return ["RX"]

    def setAntenna(self, d: int, ch: int, a: str) -> None: ...
    def hasFrequencyCorrection(self, d: int, ch: int) -> bool:
        return True

    def setFrequencyCorrection(self, d: int, ch: int, ppm: float) -> None:
        self.ppm = ppm

    def hasGainMode(self, d: int, ch: int) -> bool:
        return True

    def setGainMode(self, d: int, ch: int, auto: bool) -> None:
        self.agc = auto

    def getGainRange(self, d: int, ch: int) -> FakeRange:
        return FakeRange(0.0, 40.0)

    def setGain(self, d: int, ch: int, g: float) -> None:
        self.gain[d] = g

    def setFrequency(self, d: int, ch: int, f: float) -> None:
        self.freq[d] = f

    def getFrequency(self, d: int, ch: int) -> float:
        return self.freq[d]

    def hasDCOffsetMode(self, d: int, ch: int) -> bool:
        return True

    def setDCOffsetMode(self, d: int, ch: int, on: bool) -> None: ...
    def setupStream(self, d: int, fmt: str, chans: list[int]) -> str:
        return "rx" if d == self.RX else "tx"

    def activateStream(self, s: Any) -> None:
        self.calls.append(f"activate:{s}")

    def deactivateStream(self, s: Any) -> None:
        self.calls.append(f"deactivate:{s}")

    def closeStream(self, s: Any) -> None:
        self.closed_streams += 1

    def readStream(self, stream: Any, buffs: list[np.ndarray], n: int, flags: int = 0, timeoutUs: int = 0) -> Any:
        code = type(self).read_script.pop(0) if type(self).read_script else n
        if code > 0:
            take = min(code, n)
            buffs[0][:take] = (np.arange(take) % 7) * 0.01 + 0.0j
            return SimpleNamespace(ret=take, flags=0, timeNs=0)
        return SimpleNamespace(ret=code, flags=0, timeNs=0)

    def writeStream(self, stream: Any, buffs: list[np.ndarray], n: int, flags: int = 0, timeNs: int = 0, timeoutUs: int = 0) -> Any:
        self.written += n
        return SimpleNamespace(ret=n, flags=flags, timeNs=0)

    def listSensors(self) -> list[str]:
        return ["temp", "bogus"]

    def readSensor(self, name: str) -> str:
        if name == "bogus":
            raise RuntimeError("no such sensor")
        return "41.5"


def fake_soapy_module(tx_capable: bool = True) -> Any:
    """A fresh SoapySDR module per call (its Device class is a private subclass, so tests cannot leak state)."""

    class Device(FakeSoapyDevice):
        registry: list[FakeSoapyDevice] = []
        read_script: list[int] = []

    Device.tx_capable = tx_capable
    return SimpleNamespace(Device=Device, SOAPY_SDR_RX=1, SOAPY_SDR_TX=0, SOAPY_SDR_CF32="CF32", SOAPY_SDR_END_BURST=2)


class LoopbackDevice(SdrDevice):
    """Software 'RF cable': whatever is transmitted shows up (attenuated, plus noise) in the receive stream."""

    def __init__(self, fs: float, center_hz: float, interlock: TxInterlock, loss_db: float = 55.0, noise_power: float = 1e-8, tx_capable: bool = True) -> None:
        super().__init__()
        self.fs, self.center = fs, center_hz
        self.interlock = interlock
        self.gain_lin = 10 ** (-loss_db / 20)
        self.noise_power = noise_power
        self._pending: tuple[float, np.ndarray] | None = None
        self._lock = threading.Lock()
        self.info = DeviceInfo(driver="loopback", label="software cable", tx_capable=tx_capable)
        self.rng = np.random.default_rng(5)
        self.tx_calls = 0

    def open(self) -> None: ...
    def close(self) -> None: ...

    def configure(self, settings: RxSettings) -> RxSettings:
        self.settings = settings
        return settings

    def retune(self, center_hz: float) -> float:
        return center_hz

    def set_gain(self, gain_db: float | None) -> None: ...
    def set_ppm(self, ppm: float) -> None: ...

    def transmit(self, iq: np.ndarray, center_hz: float, sample_rate: float, gain_db: float, bandwidth_hz: float) -> None:
        self.interlock.check(center_hz, bandwidth_hz, gain_db, len(iq) / sample_rate)
        from telos.dsp.channelizer import mix

        # a real radio pair translates by (TX LO - RX LO); the cable does too
        shifted = mix(np.asarray(iq, dtype=np.complex128), center_hz - (self.settings.center_hz or self.center), sample_rate)
        with self._lock:
            self._pending = (time.monotonic(), shifted * self.gain_lin)
        self.stats.tx_bursts += 1
        self.tx_calls += 1

    def read(self, n: int, timeout_s: float = 2.0, t_sim: float | None = None) -> np.ndarray:
        t0 = time.monotonic()
        time.sleep(0.12)
        noise = np.sqrt(self.noise_power / 2) * (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n))
        with self._lock:
            pend, self._pending = self._pending, None
        if pend is not None:
            start = int(max(pend[0] - t0, 0.0) * self.fs)
            burst = pend[1][: max(n - start, 0)]
            noise[start : start + len(burst)] += burst
        self.stats.reads += 1
        return noise.astype(np.complex64)


class FakeRtlTcpServer:
    """Minimal rtl_tcp server: handshake, command log, continuous u8 IQ stream.

    It accepts connections one after another (``connections`` counts them), can be told to drop the current client
    (``drop_connection``) and can be restarted on the same port (``port=...``) to model a server that crashes and returns.
    """

    def __init__(self, tuner: int = 5, tone_bin: float = 0.1, port: int = 0) -> None:
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.commands: list[tuple[int, int]] = []
        self.connections = 0
        self.tuner = tuner
        self.tone = tone_bin
        self._stop = threading.Event()
        self._drop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self.sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.connections += 1
            self._drop.clear()
            self._serve_connection(conn)

    def _serve_connection(self, conn: socket.socket) -> None:
        conn.sendall(b"RTL0" + struct.pack(">II", self.tuner, 29))
        conn.settimeout(0.01)
        phase = 0
        buf = b""
        while not self._stop.is_set() and not self._drop.is_set():
            try:
                data = conn.recv(5 * 8)
                if data == b"":
                    break  # client went away
                buf += data
                while len(buf) >= 5:
                    self.commands.append((buf[0], struct.unpack(">I", buf[1:5])[0]))
                    buf = buf[5:]
            except (TimeoutError, BlockingIOError):
                pass
            except OSError:
                break
            n = np.arange(phase, phase + 8192)
            phase += 8192
            iq = np.exp(2j * np.pi * self.tone * n)
            u8 = np.empty(2 * len(n), dtype=np.uint8)
            u8[0::2] = np.clip(127.5 + 100 * iq.real, 0, 255)
            u8[1::2] = np.clip(127.5 + 100 * iq.imag, 0, 255)
            try:
                conn.sendall(u8.tobytes())
            except OSError:
                break
            time.sleep(0.005)
        conn.close()

    def drop_connection(self) -> None:
        self._drop.set()

    def close(self) -> None:
        self._stop.set()
        self.sock.close()
        self._thread.join(timeout=2)


class FaultyDevice(SdrDevice):
    """Wraps a real back end and injects scripted faults: read errors, short reads, non-finite samples, silence, clipping.

    ``fail(first, last, kind)`` arms ``kind`` for the read calls ``first..last`` (inclusive, counted from the start of the
    test); ``fail_open`` makes the next N ``open()`` calls raise ``DeviceNotFound`` (an unplugged radio).
    """

    def __init__(self, inner: SdrDevice) -> None:
        self.inner = inner  # must exist before the base class assigns the delegated attributes
        super().__init__()
        self.info = inner.info
        self.read_index = 0
        self.script: dict[int, str] = {}
        self.fail_open = 0
        self.opens = 0
        self.closes = 0

    # delegated state ------------------------------------------------------------------
    @property
    def settings(self):  # type: ignore[override]
        return self.inner.settings

    @settings.setter
    def settings(self, value) -> None:
        self.inner.settings = value

    @property
    def stats(self):  # type: ignore[override]
        return self.inner.stats

    @stats.setter
    def stats(self, value) -> None:
        self.inner.stats = value

    # scripting --------------------------------------------------------------------------
    def fail(self, first: int, last: int, kind: str = "error") -> None:
        for i in range(first, last + 1):
            self.script[i] = kind

    def fail_next(self, count: int, kind: str = "error") -> None:
        self.fail(self.read_index, self.read_index + count - 1, kind)

    # SdrDevice ----------------------------------------------------------------------------
    def open(self) -> None:
        self.opens += 1
        if self.fail_open > 0:
            self.fail_open -= 1
            from telos.hal.base import DeviceNotFound

            raise DeviceNotFound("injected: device unplugged")
        self.inner.open()

    def close(self) -> None:
        self.closes += 1
        self.inner.close()

    def configure(self, settings: RxSettings) -> RxSettings:
        return self.inner.configure(settings)

    def retune(self, center_hz: float) -> float:
        return self.inner.retune(center_hz)

    def set_gain(self, gain_db: float | None) -> None:
        self.inner.set_gain(gain_db)

    def set_ppm(self, ppm: float) -> None:
        self.inner.set_ppm(ppm)

    def read(self, n: int, timeout_s: float = 2.0, t_sim: float | None = None) -> np.ndarray:
        from telos.hal.base import SdrError, StreamError

        i = self.read_index
        self.read_index += 1
        kind = self.script.get(i)
        if kind == "error":
            raise StreamError("injected stream error")
        if kind == "sdr_error":
            raise SdrError("injected driver error")
        if kind == "oserror":
            raise OSError("injected USB failure")
        x = self.inner.read(n, timeout_s, t_sim)
        if kind == "short":
            return x[: max(n // 16, 1)]
        if kind == "nan":
            x = x.copy()
            x[::61] = np.nan
        elif kind == "inf":
            x = x.copy()
            x[::61] = np.inf + 1j * -np.inf
        elif kind == "zeros":
            x = np.zeros_like(x)
        elif kind == "clip":
            x = (np.clip(x.real * 1e4, -1, 1) + 1j * np.clip(x.imag * 1e4, -1, 1)).astype(np.complex64)
        elif kind == "empty":
            x = x[:0]
        return x

    @property
    def describe(self) -> str:
        return self.inner.describe


class FakeMqttClient:
    """Minimal paho-compatible client: records subscriptions and publications, optionally refuses the login."""

    def __init__(self, cid: str, reason: int = 0) -> None:
        self.cid, self.reason = cid, reason
        self.published: list[tuple[str, dict, bool]] = []
        self.subscribed: list[str] = []
        self.auth: tuple | None = None
        self.target: tuple | None = None

    def username_pw_set(self, user, password) -> None:
        self.auth = (user, password)

    def tls_set(self, **kw) -> None: ...
    def reconnect_delay_set(self, *a, **kw) -> None: ...
    def connect_async(self, host, port, keepalive=60) -> None:
        self.target = (host, port)

    def loop_start(self) -> None:
        self.on_connect(self, None, None, self.reason)

    def loop_stop(self) -> None: ...
    def disconnect(self) -> None: ...

    def subscribe(self, topic, qos=0) -> None:
        self.subscribed.append(topic)

    def publish(self, topic, payload, qos=0, retain=False) -> None:
        self.published.append((topic, json.loads(payload), retain))
