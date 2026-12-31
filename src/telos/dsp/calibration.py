"""Receiver calibration: frequency error (ppm), DC offset, IQ imbalance, dBFS->dBm mapping, noise floor."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

C64 = NDArray[np.complex64]


class CalibrationError(ValueError):
    """A calibration file is unreadable, malformed or physically implausible."""


@dataclass
class RxCalibration:
    ppm: float = 0.0
    dc_real: float = 0.0
    dc_imag: float = 0.0
    iq_matrix: tuple[float, float, float, float] = (1.0, 0.0, 0.0, 1.0)
    gain_offsets_db: dict[str, float] = field(default_factory=dict)
    noise_floor_dbfs: dict[str, float] = field(default_factory=dict)
    device: str = ""
    created: str = ""
    notes: str = ""

    # ------------------------------------------------------------------ use
    def offset_db(self, gain_db: float | None, default: float) -> float:
        """dBFS -> dBm offset for ``gain_db`` (interpolated between calibrated gains)."""
        if not self.gain_offsets_db:
            return default
        gains = np.array(sorted(float(k) for k in self.gain_offsets_db))
        vals = np.array([self.gain_offsets_db[_key(g)] for g in gains])
        if gain_db is None:
            return float(np.mean(vals))
        return float(np.interp(gain_db, gains, vals))

    def apply(self, iq: NDArray) -> C64:
        x = np.asarray(iq, dtype=np.complex64)
        x = x - np.complex64(complex(self.dc_real, self.dc_imag))
        a, b, c, d = self.iq_matrix
        if (a, b, c, d) == (1.0, 0.0, 0.0, 1.0):
            return x
        i, q = x.real, x.imag
        return (a * i + b * q + 1j * (c * i + d * q)).astype(np.complex64)

    # ------------------------------------------------------------------ persistence
    def to_dict(self) -> dict:
        d = asdict(self)
        d["iq_matrix"] = list(self.iq_matrix)
        return d

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> RxCalibration:
        """Load and validate a calibration file; every problem is reported as :class:`CalibrationError`."""
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except OSError as exc:
            raise CalibrationError(f"cannot read calibration file {path}: {exc}") from exc
        except ValueError as exc:
            raise CalibrationError(f"calibration file {path} is not valid JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise CalibrationError(f"calibration file {path} must contain a JSON object")
        unknown = sorted(set(raw) - {f.name for f in fields(cls)})
        if unknown:
            raise CalibrationError(f"calibration file {path} has unknown field(s): {', '.join(unknown)}")
        try:
            raw["iq_matrix"] = tuple(float(v) for v in raw.get("iq_matrix", (1, 0, 0, 1)))
            cal = cls(**raw)
            numbers = [cal.ppm, cal.dc_real, cal.dc_imag, *cal.iq_matrix]
            numbers += [float(v) for v in cal.gain_offsets_db.values()] + [float(v) for v in cal.noise_floor_dbfs.values()]
        except (TypeError, ValueError, AttributeError) as exc:
            raise CalibrationError(f"calibration file {path} has malformed values: {exc}") from exc
        if len(cal.iq_matrix) != 4 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in numbers):
            raise CalibrationError(f"calibration file {path} must hold finite numbers and a 4-element iq_matrix")
        return cal

    def stamp(self, device: str, notes: str = "") -> None:
        self.device = device
        self.notes = notes
        self.created = datetime.now(timezone.utc).isoformat(timespec="seconds")


def _key(gain: float) -> str:
    return f"{float(gain):g}"


# ----------------------------------------------------------------------------- estimators
def estimate_dc(iq: NDArray) -> complex:
    return complex(np.mean(np.asarray(iq, dtype=np.complex128)))


def estimate_iq_imbalance(iq: NDArray) -> tuple[tuple[float, float, float, float], float, float]:
    """Blind IQ-imbalance estimate from second-order statistics of a circular (noise-like) input.

    Returns (correction matrix, gain imbalance in dB, phase error in degrees).
    """
    x = np.asarray(iq, dtype=np.complex128)
    x = x - x.mean()
    i, q = x.real, x.imag
    var_i, var_q = float(np.mean(i * i)), float(np.mean(q * q))
    rho = float(np.mean(i * q))
    s_q2 = var_q - rho * rho / var_i
    scale = np.sqrt((var_i + var_q) / 2.0)
    a = scale / np.sqrt(var_i)
    c = -scale * rho / (var_i * np.sqrt(s_q2))
    d = scale / np.sqrt(s_q2)
    gain_db = 10.0 * np.log10(var_q / var_i)
    phase_deg = float(np.degrees(np.arcsin(np.clip(rho / np.sqrt(var_i * var_q), -1, 1))))
    return (float(a), 0.0, float(c), float(d)), float(gain_db), phase_deg


def image_rejection_db(iq: NDArray, tone_offset_hz: float, fs: float) -> float:
    """Level of the mirror image of a tone relative to the tone itself (negative = good)."""
    x = np.asarray(iq, dtype=np.complex128)
    n = len(x)
    spec = np.abs(np.fft.fft(x * np.hanning(n))) ** 2
    k = round(tone_offset_hz / fs * n) % n
    km = (-k) % n
    tone = spec[max(k - 2, 0) : k + 3].sum()
    image = spec[max(km - 2, 0) : km + 3].sum()
    return float(10 * np.log10(float(image) / float(tone)))


def estimate_tone(
    iq: NDArray, fs: float, expected_offset_hz: float, search_hz: float
) -> tuple[float, float]:
    """Locate a CW tone near ``expected_offset_hz`` -> (frequency Hz, power dBFS).

    Hann-windowed FFT over the full block with log-parabolic peak interpolation; power is the
    Parseval-consistent sum over +-3 bins around the peak.
    """
    x = np.asarray(iq, dtype=np.complex128)
    n = len(x)
    win = np.hanning(n)
    nfft = 1 << int(np.ceil(np.log2(n)))
    spec = np.fft.fft(x * win, nfft)
    mag2 = np.abs(spec) ** 2
    freqs = np.fft.fftfreq(nfft, d=1.0 / fs)
    sel = np.flatnonzero(np.abs(freqs - expected_offset_hz) <= search_hz)
    if len(sel) < 3:
        raise ValueError("search window contains no FFT bins")
    k = int(sel[np.argmax(mag2[sel])])
    lm = np.log(mag2[[(k - 1) % nfft, k, (k + 1) % nfft]] + 1e-300)
    denom = lm[0] - 2 * lm[1] + lm[2]
    delta = 0.5 * (lm[0] - lm[2]) / denom if abs(denom) > 1e-12 else 0.0
    freq = float(freqs[k] + delta * fs / nfft)
    u = float(np.sum(win**2))
    idx = [(k + j) % nfft for j in range(-3, 4)]
    power = float(mag2[idx].sum() / (u * nfft))
    return freq, float(10 * np.log10(max(power, 1e-30)))


def estimate_ppm(iq: NDArray, fs: float, rf_center_hz: float, ref_hz: float, search_hz: float = 50e3) -> float:
    """Oscillator error in ppm from a reference tone at absolute frequency ``ref_hz``.

    Positive means the SDR oscillator runs fast; pass the value to ``phy.ppm`` to correct it.
    """
    expected = ref_hz - rf_center_hz
    f_meas, _ = estimate_tone(iq, fs, expected, search_hz)
    return float((expected - f_meas) / rf_center_hz * 1e6)


def measure_noise_floor_dbfs(iq: NDArray) -> float:
    x = np.asarray(iq, dtype=np.complex128)
    x = x - x.mean()
    return float(10 * np.log10(max(float(np.mean(np.abs(x) ** 2)), 1e-30)))


def gain_offset_from_tone(
    iq: NDArray, fs: float, tone_offset_hz: float, known_dbm: float, search_hz: float = 20e3
) -> float:
    """dBFS->dBm offset from a tone of known absolute level."""
    _, p_dbfs = estimate_tone(iq, fs, tone_offset_hz, search_hz)
    return float(known_dbm - p_dbfs)
