"""FM broadcast helpers used by the live-signal validation checklist.

FM stations are the most accessible real over-the-air signals: finding stations, demodulating one
and verifying its 19 kHz stereo pilot proves antenna, tuner, driver and sample path end to end.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import gcd

import numpy as np
from numpy.typing import NDArray
from scipy.signal import resample_poly

from telos.dsp.channelizer import mix


@dataclass(frozen=True)
class FmStation:
    freq_hz: float
    power_dbm: float
    snr_db: float


def scan_fm(
    iq: NDArray,
    fs: float,
    center_hz: float,
    dbfs_to_dbm: float = -70.0,
    min_snr_db: float = 10.0,
    grid_hz: float = 100e3,
    chan_bw_hz: float = 120e3,
) -> list[FmStation]:
    """Find FM stations in a wideband capture (candidate carriers on a 100 kHz grid)."""
    x = np.asarray(iq, dtype=np.complex64)
    nfft = 8192
    n_slices = len(x) // nfft
    if n_slices < 2:
        raise ValueError("capture too short for an FM scan")
    win = np.hanning(nfft).astype(np.float32)
    u = float(np.sum(win.astype(np.float64) ** 2))
    spec = np.fft.fftshift(np.fft.fft(x[: n_slices * nfft].reshape(n_slices, nfft) * win, axis=1), axes=1)
    p = (np.abs(spec).astype(np.float64) ** 2 / (u * nfft)).mean(axis=0)
    freqs = (np.arange(nfft) - nfft // 2) * fs / nfft
    lo = max(88e6, center_hz - fs / 2 + chan_bw_hz)
    hi = min(108e6, center_hz + fs / 2 - chan_bw_hz)
    first = np.ceil(lo / grid_hz) * grid_hz
    cands = np.arange(first, hi + 1, grid_hz)
    if len(cands) == 0:
        return []
    powers = np.array([p[np.abs(freqs - (f - center_hz)) <= chan_bw_hz / 2].sum() for f in cands])
    floor = float(np.percentile(powers, 20))
    snr = 10 * np.log10(np.maximum(powers, 1e-30) / max(floor, 1e-30))
    out: list[FmStation] = []
    for i, f in enumerate(cands):
        left = powers[max(i - 2, 0) : i].max(initial=0.0)
        right = powers[i + 1 : i + 3].max(initial=0.0)
        if snr[i] >= min_snr_db and powers[i] >= left and powers[i] >= right:
            out.append(FmStation(float(f), float(10 * np.log10(powers[i]) + dbfs_to_dbm), float(snr[i])))
    return sorted(out, key=lambda s: -s.power_dbm)


def fm_demod_mpx(iq: NDArray, fs: float, station_offset_hz: float, mpx_rate: float = 240e3) -> tuple[NDArray, float]:
    """FM discriminator output (composite 'MPX' signal) for the station at ``station_offset_hz``."""
    x = mix(iq, -station_offset_hz, fs)
    up, down = int(mpx_rate), int(fs)
    g = gcd(up, down)
    x = resample_poly(x, up // g, down // g)
    mpx = np.angle(x[1:] * np.conj(x[:-1])) * mpx_rate / (2 * np.pi * 75e3)
    return mpx.astype(np.float64), mpx_rate


def pilot_snr_db(mpx: NDArray, fs: float) -> float:
    """SNR of the 19 kHz stereo pilot against adjacent MPX noise (valid FM stereo: > 15 dB)."""
    n = 1 << int(np.floor(np.log2(len(mpx))))
    spec = np.abs(np.fft.rfft(mpx[:n] * np.hanning(n))) ** 2
    f = np.fft.rfftfreq(n, 1.0 / fs)
    pilot = spec[np.abs(f - 19e3) <= 150].sum()
    noise = spec[((f > 16.5e3) & (f < 18e3)) | ((f > 20e3) & (f < 21.5e3))].mean() * (
        np.count_nonzero(np.abs(f - 19e3) <= 150)
    )
    return float(10 * np.log10(max(pilot, 1e-30) / max(noise, 1e-30)))
