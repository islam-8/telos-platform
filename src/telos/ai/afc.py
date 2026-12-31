"""Automatic frequency control: closes the loop on the oscillator error measured from a reference beacon."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class AfcProposal:
    ppm: float
    rationale: str


class AfcAgent:
    def __init__(self, threshold_ppm: float = 1.0, confirm_ticks: int = 2, max_ppm: float = 60.0, gain: float = 0.8) -> None:
        self.threshold = threshold_ppm
        self.confirm = confirm_ticks
        self.max_ppm = max_ppm
        self.gain = gain
        self._streak = 0
        self._ewma: float | None = None

    def decide(self, ppm_residual: float | None, applied_ppm: float) -> AfcProposal | None:
        if ppm_residual is None:
            return None
        self._ewma = ppm_residual if self._ewma is None else self._ewma + 0.5 * (ppm_residual - self._ewma)
        if abs(self._ewma) < self.threshold:
            self._streak = 0
            return None
        self._streak += 1
        if self._streak < self.confirm:
            return None
        self._streak = 0
        new = max(-self.max_ppm, min(self.max_ppm, applied_ppm + self.gain * self._ewma))
        self._ewma = None
        return AfcProposal(
            round(new, 2), f"reference beacon shows {ppm_residual:+.2f} ppm residual error; correcting oscillator from {applied_ppm:+.2f} to {new:+.2f} ppm"
        )
