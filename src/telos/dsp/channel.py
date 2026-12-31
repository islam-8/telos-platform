"""Radio-channel models for the emulated link: AWGN, CFO, tapped-delay-line fading, impairments."""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

C128 = NDArray[np.complex128]

# 3GPP TS 36.101 Annex B extended pedestrian / vehicular / typical-urban delay profiles
TDL_PROFILES: dict[str, tuple[list[float], list[float]]] = {
    "flat": ([0.0], [0.0]),
    "epa": ([0, 30, 70, 90, 110, 190, 410], [0, -1.0, -2.0, -3.0, -8.0, -17.2, -20.8]),
    "eva": ([0, 30, 150, 310, 370, 710, 1090, 1730, 2510], [0, -1.5, -1.4, -3.6, -0.6, -9.1, -7.0, -12.0, -16.9]),
    "etu": ([0, 50, 120, 200, 230, 500, 1600, 2300, 5000], [-1, -1, -1, 0, 0, 0, -3, -5, -7]),
}


def noise_var_for_snr(snr_db: float) -> float:
    """Complex noise variance per time sample for a given per-sub-carrier SNR (sub-carrier power = 1)."""
    return float(10.0 ** (-snr_db / 10.0))


def add_noise(x: NDArray, noise_var: float, rng: np.random.Generator) -> C128:
    s = np.sqrt(noise_var / 2.0)
    n = s * (rng.standard_normal(len(x)) + 1j * rng.standard_normal(len(x)))
    return np.asarray(x, dtype=np.complex128) + n


def apply_cfo(x: NDArray, cfo_hz: float, fs: float, n0: int = 0) -> C128:
    k = np.arange(n0, n0 + len(x), dtype=np.float64)
    return np.asarray(x, dtype=np.complex128) * np.exp(2j * np.pi * cfo_hz / fs * k)


def iq_imbalance(x: NDArray, gain_db: float, phase_deg: float) -> C128:
    g = 10.0 ** (gain_db / 20.0)
    ph = np.deg2rad(phase_deg)
    xi, xq = np.real(x), np.imag(x)
    return xi + 1j * g * (xq * np.cos(ph) + xi * np.sin(ph))


def phase_noise(x: NDArray, linewidth_hz: float, fs: float, rng: np.random.Generator) -> C128:
    step = np.sqrt(2.0 * np.pi * linewidth_hz / fs)
    return np.asarray(x, dtype=np.complex128) * np.exp(1j * np.cumsum(rng.normal(0.0, step, len(x))))


def quantize(x: NDArray, bits: int, full_scale: float = 1.0) -> C128:
    levels = 2 ** (bits - 1)
    q = lambda v: np.clip(np.round(v / full_scale * levels), -levels, levels - 1) * full_scale / levels  # noqa: E731
    return q(np.real(x)) + 1j * q(np.imag(x))


class FadingChannel:
    """Time-varying tapped-delay line (sum-of-sinusoids Rayleigh taps, Rician first tap)."""

    def __init__(
        self,
        fs: float,
        profile: str = "epa",
        doppler_hz: float = 5.0,
        k_db: float = 10.0,
        rng: np.random.Generator | None = None,
        n_osc: int = 16,
    ) -> None:
        rng = rng or np.random.default_rng(0)
        delays_ns, powers_db = TDL_PROFILES[profile]
        dly = np.round(np.array(delays_ns) * 1e-9 * fs).astype(int)
        lin = 10.0 ** (np.array(powers_db) / 10.0)
        uniq = sorted({int(d) for d in dly})
        pw = np.array([lin[dly == u].sum() for u in uniq])
        self.delays = uniq
        self.powers = pw / pw.sum()
        self.fd = doppler_hz
        self.k = 10.0 ** (k_db / 10.0)
        n_taps = len(uniq)
        self._alpha = rng.uniform(0, 2 * np.pi, (n_taps, n_osc))
        self._phi = rng.uniform(0, 2 * np.pi, (n_taps, n_osc))
        self._los_alpha = rng.uniform(0, 2 * np.pi)
        self._los_phi = rng.uniform(0, 2 * np.pi)
        self._n_osc = n_osc

    def taps(self, t: NDArray[np.float64]) -> C128:
        """Complex tap gains, shape (n_taps, len(t))."""
        out = np.empty((len(self.delays), len(t)), dtype=np.complex128)
        for i in range(len(self.delays)):
            arg = 2 * np.pi * self.fd * np.cos(self._alpha[i])[:, None] * t[None, :] + self._phi[i][:, None]
            diffuse = np.exp(1j * arg).sum(axis=0) / np.sqrt(self._n_osc)
            if i == 0 and self.k > 0:
                los = np.exp(1j * (2 * np.pi * self.fd * np.cos(self._los_alpha) * t + self._los_phi))
                gain = np.sqrt(self.k / (self.k + 1)) * los + np.sqrt(1 / (self.k + 1)) * diffuse
            else:
                gain = diffuse
            out[i] = np.sqrt(self.powers[i]) * gain
        return out

    def power_gain_db(self, t0: float, duration: float = 0.05, points: int = 16) -> float:
        t = t0 + np.linspace(0.0, duration, points)
        g = np.sum(np.abs(self.taps(t)) ** 2, axis=0)
        return float(10.0 * np.log10(max(float(np.mean(g)), 1e-12)))

    def apply(self, x: NDArray, fs: float, t0: float = 0.0, stride: int = 8) -> C128:
        x = np.asarray(x, dtype=np.complex128)
        n = len(x)
        coarse = np.arange(0, n + stride, stride)
        t_coarse = t0 + coarse / fs
        h_coarse = self.taps(t_coarse)
        grid = np.arange(n)
        y = np.zeros(n, dtype=np.complex128)
        for i, d in enumerate(self.delays):
            hr = np.interp(grid, coarse, h_coarse[i].real)
            hi = np.interp(grid, coarse, h_coarse[i].imag)
            h = hr + 1j * hi
            if d == 0:
                y += h * x
            elif d < n:
                y[d:] += h[d:] * x[:-d]
        return y
