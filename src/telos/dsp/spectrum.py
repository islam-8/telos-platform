"""Wideband spectrum analysis: calibrated PSD, noise-floor tracking, interference detection and typing.

One block of IQ is split into non-overlapping Hann-windowed slices; their average is a Welch PSD
and the slice-to-slice behaviour (duty cycle, peak tracking) is used to classify interferers as
``cw``, ``swept``, ``narrowband``, ``bursty`` or ``wideband``.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy.ndimage import median_filter
from scipy.signal.windows import hann

from telos.models import ChannelStat, NarrowbandDetection
from telos.plan import ChannelPlan

F64 = NDArray[np.float64]


@dataclass
class SpectrumResult:
    freqs_hz: F64
    psd_dbm: F64
    noise_density_dbm_hz: float
    channels: list[ChannelStat]
    n_slices: int
    nb_detections: list[NarrowbandDetection]


def _db(x: float | F64) -> float | F64:
    return 10.0 * np.log10(np.maximum(x, 1e-30))


class SpectrumAnalyzer:
    def __init__(
        self,
        plan: ChannelPlan,
        nfft: int = 1024,
        dbfs_to_dbm: float = -70.0,
        threshold_db: float = 6.0,
        nb_prominence_db: float = 10.0,
        nb_window: int = 65,
    ) -> None:
        self.plan = plan
        self.nfft = nfft
        self.dbfs_to_dbm = dbfs_to_dbm
        self.threshold_db = threshold_db
        self.nb_prominence_db = nb_prominence_db
        self.nb_window = nb_window | 1
        self._win = hann(nfft, sym=False)
        self._u = float(np.sum(self._win**2))
        self.df = plan.sample_rate / nfft
        self.freqs = (np.arange(nfft) - nfft // 2) * self.df
        half = plan.occupied_bw_hz / 2.0
        self._bins = [np.flatnonzero(np.abs(self.freqs - off) <= half) for off in plan.offsets_hz()]
        self._noise_bin: float | None = None

    def reset(self) -> None:
        self._noise_bin = None

    def analyze(self, iq: NDArray, offset_db: float | None = None) -> SpectrumResult:
        cal = self.dbfs_to_dbm if offset_db is None else offset_db
        n = self.nfft
        n_slices = len(iq) // n
        if n_slices < 4:
            raise ValueError(f"need at least {4 * n} samples, got {len(iq)}")
        x = np.asarray(iq[: n_slices * n], dtype=np.complex64).reshape(n_slices, n)
        spec = np.fft.fftshift(np.fft.fft(x * self._win.astype(np.float32), axis=1), axes=1)
        p = (spec.real.astype(np.float64) ** 2 + spec.imag.astype(np.float64) ** 2) / (self._u * n)
        mean_p = p.mean(axis=0)

        k = float(n_slices)
        noise_bin = float(np.median(mean_p)) / (1.0 - 1.0 / (9.0 * k)) ** 3
        if self._noise_bin is None:
            self._noise_bin = noise_bin
        else:
            a = 0.5 if noise_bin < self._noise_bin else 0.05
            self._noise_bin += a * (noise_bin - self._noise_bin)
        noise = max(self._noise_bin, 1e-30)  # an all-zero block must not divide by zero

        channels: list[ChannelStat] = []
        psd_db = np.asarray(_db(mean_p), dtype=np.float64)
        local = median_filter(psd_db, size=self.nb_window, mode="nearest")
        prom = psd_db - local
        detections = self._narrowband(mean_p, prom, cal)
        for c, bins in enumerate(self._bins):
            pc = float(mean_p[bins].sum())
            nc = noise * len(bins)
            sub = p[:, bins]
            slice_p = sub.sum(axis=1)
            duty = float(np.mean(slice_p > nc * 10.0 ** (self.threshold_db / 10.0)))
            excess = float(_db(pc / nc))
            kind = "none"
            if excess >= self.threshold_db:
                kind = self._classify(sub, duty)
            off = self.plan.offset_hz(c)
            nb = [d for d in detections if abs(d.offset_hz - off) <= self.plan.occupied_bw_hz / 2.0]
            channels.append(
                ChannelStat(
                    id=c,
                    center_hz=self.plan.channel_hz(c),
                    bw_hz=self.plan.occupied_bw_hz,
                    power_dbm=float(_db(pc)) + cal,
                    noise_dbm=float(_db(nc)) + cal,
                    excess_db=excess,
                    duty=duty,
                    interferer=kind,
                    narrowband=nb,
                )
            )
        return SpectrumResult(
            freqs_hz=np.asarray(self.freqs, dtype=np.float64),
            psd_dbm=np.asarray(psd_db + cal, dtype=np.float64),
            noise_density_dbm_hz=float(_db(noise / self.df)) + cal,
            channels=channels,
            n_slices=n_slices,
            nb_detections=detections,
        )

    def _classify(self, sub: NDArray[np.float64], duty: float) -> str:
        if 0.04 < duty < 0.92:
            return "bursty"
        peak_idx = sub.argmax(axis=1)
        peak_val = sub.max(axis=1)
        med_val = np.median(sub, axis=1)
        peakiness = float(_db(float(np.median(peak_val / (med_val + 1e-30)))))
        if peakiness >= 15.0:
            pstd = float(peak_idx.std())
            step = float(np.median(np.abs(np.diff(peak_idx)))) if len(peak_idx) > 1 else 0.0
            if pstd <= 2.5:
                return "cw"
            return "swept" if step <= 6.0 else "narrowband"
        return "wideband"

    def _narrowband(self, mean_p: F64, prom: F64, cal: float) -> list[NarrowbandDetection]:
        mask = prom > self.nb_prominence_db
        edges = np.flatnonzero(np.diff(np.concatenate([[0], mask.astype(np.int8), [0]])))
        out: list[NarrowbandDetection] = []
        for s, e in zip(edges[0::2], edges[1::2], strict=False):
            seg = slice(int(s), int(e))
            centre = int(s) + int(np.argmax(prom[seg]))
            out.append(
                NarrowbandDetection(
                    offset_hz=float(self.freqs[centre]),
                    bw_hz=float((e - s) * self.df),
                    prominence_db=float(np.max(prom[seg])),
                    power_dbm=float(_db(float(mean_p[seg].sum()))) + cal,
                )
            )
        return out


def downsample_psd(psd_dbm: F64, points: int = 256) -> F64:
    """Max-pool a PSD to ``points`` values (keeps narrow peaks visible)."""
    n = len(psd_dbm)
    if n <= points:
        return psd_dbm
    group = n // points
    return psd_dbm[: group * points].reshape(points, group).max(axis=1)
