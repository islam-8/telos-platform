"""Emulation SDR: replays a SigMF capture as if it were a live receiver.

Supports virtual retune/decimation inside the recorded band, time-addressed reads (so emulation
stays aligned with the scenario clock), an oscillator-error model (ppm) and an optional scenario
layer that adds injected interferers on top of the recording.
"""

from __future__ import annotations

from collections.abc import Callable
from math import gcd
from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from scipy.signal import resample_poly

from telos.dsp.channelizer import mix
from telos.hal.base import C64, DeviceInfo, RxSettings, SdrDevice, SdrError, StreamError
from telos.hal.sigmf import SigmfDataset, SigmfError, open_dataset

ScenarioLayer = Callable[[NDArray, float, float, float], NDArray]


class ReplayDevice(SdrDevice):
    def __init__(
        self,
        path: str | Path,
        layer: ScenarioLayer | None = None,
        ppm_error: Callable[[float], float] | float = 0.0,
        temperature: Callable[[], float] | None = None,
    ) -> None:
        super().__init__()
        self.path = Path(path)
        self.layer = layer
        self._ppm_error = ppm_error
        self._temperature = temperature
        self.dataset: SigmfDataset | None = None
        self._pos = 0
        self.info = DeviceInfo(driver="replay", label=self.path.name, tx_capable=False)
        self.tx_log: list[tuple[float, int]] = []

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        if not self.path.with_suffix(".sigmf-meta").exists() and not str(self.path).endswith(".sigmf-meta"):
            meta_guess = Path(str(self.path).replace(".sigmf-data", "") + ".sigmf-meta")
            if not meta_guess.exists():
                raise SdrError(f"replay capture not found: {self.path} (generate with `telos gen-data`)")
        try:
            self.dataset = open_dataset(self.path)
        except (SigmfError, OSError) as exc:
            raise SdrError(f"cannot open replay capture {self.path}: {exc}") from exc
        self.settings = RxSettings(self.dataset.center_hz, self.dataset.sample_rate)

    def close(self) -> None:
        if self.dataset:
            self.dataset.close()
        self.dataset = None

    # ------------------------------------------------------------------ configuration
    def configure(self, settings: RxSettings) -> RxSettings:
        ds = self._ds()
        shift = settings.center_hz - ds.center_hz
        if settings.sample_rate > ds.sample_rate + 1e-6:
            raise SdrError(f"requested {settings.sample_rate:.0f} S/s exceeds the recording ({ds.sample_rate:.0f} S/s)")
        if abs(shift) + settings.sample_rate / 2 > ds.sample_rate / 2 + 1e-6:
            raise SdrError("requested band lies outside the recorded spectrum")
        ratio = ds.sample_rate / settings.sample_rate
        if abs(ratio - round(ratio)) > 1e-6 and not self._rational_ok(ds.sample_rate, settings.sample_rate):
            raise SdrError("sample-rate ratio is not representable")
        self.settings = RxSettings(
            settings.center_hz, settings.sample_rate, settings.gain_db, settings.ppm, settings.antenna, settings.bandwidth_hz
        )
        return self.settings

    @staticmethod
    def _rational_ok(a: float, b: float) -> bool:
        return abs(round(a) - a) < 1e-6 and abs(round(b) - b) < 1e-6

    def retune(self, center_hz: float) -> float:
        s = self.settings
        self.configure(RxSettings(center_hz, s.sample_rate, s.gain_db, s.ppm, s.antenna, s.bandwidth_hz))
        return center_hz

    def set_gain(self, gain_db: float | None) -> None:
        self.settings.gain_db = gain_db

    def set_ppm(self, ppm: float) -> None:
        self.settings.ppm = ppm

    def _ds(self) -> SigmfDataset:
        if self.dataset is None:
            raise SdrError("device is not open")
        return self.dataset

    def true_ppm_error(self, t: float) -> float:
        return float(self._ppm_error(t)) if callable(self._ppm_error) else float(self._ppm_error)

    def sensors(self) -> dict[str, float]:
        return {"temperature_c": float(self._temperature())} if self._temperature else {}

    # ------------------------------------------------------------------ streaming
    def read(self, n: int, timeout_s: float = 2.0, t_sim: float | None = None) -> C64:
        ds = self._ds()
        s = self.settings
        file_n = round(n * ds.sample_rate / s.sample_rate)
        t = float(t_sim) if t_sim is not None else self._pos / ds.sample_rate
        start = round(t * ds.sample_rate)
        try:
            raw = ds.read(start, file_n)
        except Exception as exc:
            raise StreamError(f"replay read failed: {exc}") from exc
        if t_sim is None:
            self._pos = (start + file_n) % ds.n_samples
        x = raw.astype(np.complex128)
        # oscillator error: everything appears shifted by -f_c * (e_true - correction)
        e_eff = self.true_ppm_error(t) - s.ppm
        shift = (s.center_hz - ds.center_hz) * -1.0 - s.center_hz * e_eff * 1e-6
        if abs(shift) > 1e-9:
            x = mix(x, shift, ds.sample_rate, start)
        if file_n != n:
            g = gcd(round(s.sample_rate), round(ds.sample_rate))
            x = resample_poly(x, round(s.sample_rate) // g, round(ds.sample_rate) // g)[:n]
        if self.layer is not None:
            x = self.layer(x, t, s.sample_rate, s.center_hz)
        self.stats.reads += 1
        self.stats.samples += n
        return x[:n].astype(np.complex64)
