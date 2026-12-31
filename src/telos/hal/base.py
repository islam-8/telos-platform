"""Hardware abstraction interface shared by every SDR back end (hardware, network, replay)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray

C64 = NDArray[np.complex64]


class SdrError(RuntimeError):
    """Base class for SDR driver failures."""


class DeviceNotFound(SdrError):
    """No matching device could be opened."""


class StreamError(SdrError):
    """Sample streaming failed (timeout, device error, protocol error)."""


class TxNotSupported(SdrError):
    """The device (or its configuration) cannot transmit."""


@dataclass(frozen=True)
class DeviceInfo:
    driver: str
    label: str
    serial: str | None = None
    tx_capable: bool = False
    args: dict[str, str] = field(default_factory=dict)


@dataclass
class RxSettings:
    center_hz: float
    sample_rate: float
    gain_db: float | None = None  # None -> automatic gain control
    ppm: float = 0.0
    antenna: str | None = None
    bandwidth_hz: float | None = None


@dataclass
class DeviceStats:
    reads: int = 0
    samples: int = 0
    overflows: int = 0
    timeouts: int = 0
    errors: int = 0
    tx_bursts: int = 0
    tx_denied: int = 0


class SdrDevice(ABC):
    """Common contract. All methods are blocking and thread-compatible (one caller at a time)."""

    info: DeviceInfo
    stats: DeviceStats
    settings: RxSettings

    def __init__(self) -> None:
        self.stats = DeviceStats()
        self.settings = RxSettings(center_hz=0.0, sample_rate=0.0)
        self.last_read_overflowed = False

    # ------------------------------------------------------------------ lifecycle
    @abstractmethod
    def open(self) -> None:
        """Acquire the device and prepare it for configuration."""

    @abstractmethod
    def close(self) -> None:
        """Release the device; must be safe to call more than once."""

    def __enter__(self) -> SdrDevice:
        self.open()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ configuration
    @abstractmethod
    def configure(self, settings: RxSettings) -> RxSettings:
        """Apply settings and return what the hardware actually uses."""

    @abstractmethod
    def retune(self, center_hz: float) -> float:
        """Move the centre frequency and return the frequency the hardware actually tuned."""

    @abstractmethod
    def set_gain(self, gain_db: float | None) -> None:
        """Set the overall RX gain in dB (``None`` selects the driver's automatic gain)."""

    @abstractmethod
    def set_ppm(self, ppm: float) -> None:
        """Apply an oscillator frequency correction in parts per million."""

    # ------------------------------------------------------------------ streaming
    @abstractmethod
    def read(self, n: int, timeout_s: float = 2.0, t_sim: float | None = None) -> C64:
        """Return exactly ``n`` complex samples. ``t_sim`` is honoured by replay back ends only."""

    def transmit(
        self, iq: NDArray, center_hz: float, sample_rate: float, gain_db: float, bandwidth_hz: float
    ) -> None:
        raise TxNotSupported(f"{self.info.driver} cannot transmit in this configuration")

    def sensors(self) -> dict[str, float]:
        return {}

    @property
    def describe(self) -> str:
        return f"{self.info.driver}:{self.info.label}"
