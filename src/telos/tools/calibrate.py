"""RF/system calibration routines for a receiver.

Procedures (see docs/hardware/setup-and-calibration.md for the bench set-up of each):
* ``ppm``    oscillator error from a reference tone of known absolute frequency
* ``dc-iq``  DC offset and IQ imbalance from a terminated (50 ohm) input
* ``gain``   dBFS->dBm mapping per gain setting from a tone of known level
* ``noise``  noise floor per gain setting with the input terminated
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from telos.dsp import calibration as cal
from telos.hal.base import RxSettings, SdrDevice

Log = Callable[[str], None]
N_CAL = 1 << 20  # samples per measurement


@dataclass
class CalResult:
    step: str
    ok: bool
    detail: str


def _capture(dev: SdrDevice, n: int = N_CAL, discard: int = 65536):
    dev.read(discard, timeout_s=5.0)  # let AGC/DC servo settle after (re)configuration
    return dev.read(n, timeout_s=10.0)


def calibrate_ppm(dev: SdrDevice, c: cal.RxCalibration, ref_hz: float, center_hz: float, fs: float, gain_db: float | None,
                  log: Log = print) -> CalResult:
    """Measure the reference tone (tuned ``center_hz``), apply the correction and verify the residual."""
    tune = center_hz
    dev.configure(RxSettings(tune, fs, gain_db, 0.0))
    x = _capture(dev)
    est = cal.estimate_ppm(x, fs, tune, ref_hz)
    log(f"  initial oscillator error: {est:+.3f} ppm")
    applied = est
    for _ in range(2):  # closed loop: apply, re-measure, trim
        dev.set_ppm(applied)
        resid = cal.estimate_ppm(_capture(dev), fs, tune, ref_hz)
        log(f"  with {applied:+.3f} ppm applied the residual is {resid:+.3f} ppm")
        if abs(resid) < 0.15:
            break
        applied += resid
    c.ppm = round(applied, 3)
    ok = abs(resid) < 0.5
    return CalResult("ppm", ok, f"correction {c.ppm:+.3f} ppm (residual {resid:+.3f} ppm)")


def calibrate_dc_iq(dev: SdrDevice, c: cal.RxCalibration, center_hz: float, fs: float, gain_db: float | None, log: Log = print) -> CalResult:
    dev.configure(RxSettings(center_hz, fs, gain_db, c.ppm))
    x = _capture(dev)
    dc = cal.estimate_dc(x)
    matrix, g_db, ph = cal.estimate_iq_imbalance(x)
    c.dc_real, c.dc_imag, c.iq_matrix = dc.real, dc.imag, matrix
    log(f"  DC offset {dc.real:+.5f}{dc.imag:+.5f}j, IQ gain imbalance {g_db:+.3f} dB, phase error {ph:+.2f} deg")
    ok = abs(g_db) < 3.0 and abs(ph) < 15.0
    return CalResult("dc-iq", ok, f"DC {abs(dc):.5f} FS, gain imbalance {g_db:+.2f} dB, phase {ph:+.2f} deg")


def calibrate_gain(dev: SdrDevice, c: cal.RxCalibration, center_hz: float, fs: float, gains: list[float], tone_offset_hz: float,
                   known_dbm: float, log: Log = print) -> CalResult:
    for g in gains:
        dev.configure(RxSettings(center_hz, fs, g, c.ppm))
        x = c.apply(_capture(dev, N_CAL // 2))
        off = cal.gain_offset_from_tone(x, fs, tone_offset_hz, known_dbm)
        c.gain_offsets_db[f"{g:g}"] = round(off, 2)
        log(f"  gain {g:g} dB: dBFS->dBm offset {off:+.2f} dB")
    spread = max(c.gain_offsets_db.values()) - min(c.gain_offsets_db.values()) if c.gain_offsets_db else 0.0
    return CalResult("gain", True, f"{len(gains)} gain points, spread {spread:.1f} dB")


def calibrate_noise(dev: SdrDevice, c: cal.RxCalibration, center_hz: float, fs: float, gains: list[float], log: Log = print) -> CalResult:
    for g in gains:
        dev.configure(RxSettings(center_hz, fs, g, c.ppm))
        n = cal.measure_noise_floor_dbfs(c.apply(_capture(dev, N_CAL // 2)))
        c.noise_floor_dbfs[f"{g:g}"] = round(n, 2)
        log(f"  gain {g:g} dB: noise floor {n:.1f} dBFS (terminated input)")
    return CalResult("noise", True, f"{len(gains)} noise-floor points")


def run(dev: SdrDevice, out: Path, steps: list[str], center_hz: float, fs: float, gain_db: float | None, ref_hz: float | None,
        gains: list[float], tone_offset_hz: float, known_dbm: float | None, prompt: Callable[[str], None] | None = None,
        log: Log = print, ppm_center_hz: float | None = None) -> tuple[cal.RxCalibration, list[CalResult]]:
    c = cal.RxCalibration.load(out) if out.exists() else cal.RxCalibration()
    results: list[CalResult] = []
    dev.open()
    try:
        for step in steps:
            log(f"[{step}]")
            if step == "ppm":
                if ref_hz is None:
                    results.append(CalResult(step, False, "--ref-hz is required (absolute frequency of the reference tone)"))
                    continue
                if prompt:
                    prompt("Connect the reference tone source (signal generator / GPS-disciplined source) to the antenna port.")
                results.append(calibrate_ppm(dev, c, ref_hz, ppm_center_hz if ppm_center_hz is not None else ref_hz - 100e3, fs, gain_db, log=log))
            elif step == "dc-iq":
                if prompt:
                    prompt("Terminate the RF input with a 50 ohm load (no antenna).")
                results.append(calibrate_dc_iq(dev, c, center_hz, fs, gain_db, log))
            elif step == "gain":
                if known_dbm is None:
                    results.append(CalResult(step, False, "--known-dbm is required (level at the SDR input, after attenuators)"))
                    continue
                if prompt:
                    prompt(f"Apply a CW tone at {(center_hz + tone_offset_hz) / 1e6:.4f} MHz with {known_dbm:+.1f} dBm at the SDR input.")
                results.append(calibrate_gain(dev, c, center_hz, fs, gains, tone_offset_hz, known_dbm, log))
            elif step == "noise":
                if prompt:
                    prompt("Terminate the RF input with a 50 ohm load.")
                results.append(calibrate_noise(dev, c, center_hz, fs, gains, log))
            else:
                results.append(CalResult(step, False, f"unknown step {step!r}"))
    finally:
        dev.close()
    c.stamp(dev.describe, notes="steps: " + ",".join(steps))
    c.save(out)
    log(f"calibration written to {out}")
    return c, results


__all__ = ["CalResult", "calibrate_dc_iq", "calibrate_gain", "calibrate_noise", "calibrate_ppm", "run"]
