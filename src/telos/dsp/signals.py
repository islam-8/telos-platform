"""Synthetic RF signal primitives (absolute linear power in full-scale^2 units).

Used by the capture generator and the emulation scenario layer to build realistic
occupants and interferers: thermal noise, CW carriers, narrowband FM, gated wideband
noise (Wi-Fi/ISM-like), and swept carriers (microwave-oven-like).
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

C128 = NDArray[np.complex128]


def dbm_to_power(dbm: float, dbfs_to_dbm: float) -> float:
    """Linear full-scale power for a level in dBm given the dBFS->dBm calibration offset."""
    return float(10.0 ** ((dbm - dbfs_to_dbm) / 10.0))


def power_to_dbm(power: float, dbfs_to_dbm: float) -> float:
    return float(10.0 * np.log10(max(power, 1e-30)) + dbfs_to_dbm)


def white_noise(n: int, power: float, rng: np.random.Generator) -> C128:
    s = np.sqrt(power / 2.0)
    return s * (rng.standard_normal(n) + 1j * rng.standard_normal(n))


def cw(n: int, fs: float, offset_hz: float, power: float, n0: int = 0, phase0: float = 0.0) -> C128:
    k = np.arange(n0, n0 + n, dtype=np.float64)
    return np.sqrt(power) * np.exp(1j * (2 * np.pi * offset_hz * k / fs + phase0))


def fm_carrier(
    n: int, fs: float, offset_hz: float, power: float, deviation_hz: float, rng: np.random.Generator, n0: int = 0
) -> C128:
    """Narrowband FM carrier modulated by band-limited noise 'audio' (a few kHz)."""
    audio = rng.standard_normal(n)
    kernel = np.hanning(max(int(fs / 8000), 3))
    audio = np.convolve(audio, kernel / kernel.sum(), mode="same")
    audio /= max(float(np.max(np.abs(audio))), 1e-9)
    k = np.arange(n0, n0 + n, dtype=np.float64)
    phase = 2 * np.pi * offset_hz * k / fs + 2 * np.pi * deviation_hz * np.cumsum(audio) / fs
    return np.sqrt(power) * np.exp(1j * phase)


def band_noise(
    n: int, fs: float, offset_hz: float, bw_hz: float, power: float, rng: np.random.Generator
) -> C128:
    """Complex Gaussian noise confined to ``bw_hz`` around ``offset_hz`` (frequency-domain brick-wall)."""
    spec = rng.standard_normal(n) + 1j * rng.standard_normal(n)
    freqs = np.fft.fftfreq(n, d=1.0 / fs)
    spec = np.where(np.abs(freqs - offset_hz) <= bw_hz / 2.0, spec, 0.0)
    x = np.fft.ifft(spec)
    p = float(np.mean(np.abs(x) ** 2))
    return x * np.sqrt(power / max(p, 1e-30))


def gate(n: int, fs: float, duty: float, period_s: float, n0: int = 0, edge_s: float = 2e-4) -> NDArray[np.float64]:
    """Periodic on/off envelope with short raised-cosine edges."""
    t = (np.arange(n0, n0 + n, dtype=np.float64) / fs) % period_s
    on = period_s * duty
    env = (t < on).astype(np.float64)
    if edge_s > 0:
        kern = np.hanning(max(int(edge_s * fs), 3))
        env = np.convolve(env, kern / kern.sum(), mode="same")
    return env


def bursty_noise(
    n: int, fs: float, offset_hz: float, bw_hz: float, power_on: float, duty: float, period_s: float,
    rng: np.random.Generator, n0: int = 0,
) -> C128:
    return band_noise(n, fs, offset_hz, bw_hz, power_on, rng) * gate(n, fs, duty, period_s, n0)


def sweep(
    n: int, fs: float, lo_hz: float, hi_hz: float, period_s: float, power: float, n0: int = 0
) -> C128:
    """Saw-tooth chirp sweeping lo->hi every ``period_s`` seconds."""
    t = np.arange(n0, n0 + n, dtype=np.float64) / fs
    tau = t % period_s
    rate = (hi_hz - lo_hz) / period_s
    phase = 2 * np.pi * (lo_hz * tau + 0.5 * rate * tau**2)
    return np.sqrt(power) * np.exp(1j * phase)
