"""Non-terrestrial (LEO) link geometry for the satellite path scenario.

Circular orbit, spherical Earth, zenith pass. Provides elevation, slant range, range-rate (Doppler), delay and a
capacity/loss profile. ``time_scale`` accelerates passes so a pass fits a demo timeline.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import acos, atan2, cos, degrees, log2, log10, pi, radians, sin, sqrt

R_EARTH_KM = 6371.0
MU_KM3_S2 = 398_600.4418
C_KM_S = 299_792.458


@dataclass(frozen=True)
class NtnState:
    visible: bool
    elevation_deg: float
    slant_km: float
    range_rate_km_s: float
    delay_ms: float
    doppler_hz: float
    capacity_bps: float
    loss: float


class LeoPass:
    def __init__(
        self,
        altitude_km: float = 550.0,
        min_elevation_deg: float = 10.0,
        revisit_s: float = 5400.0,
        time_scale: float = 1.0,
        carrier_hz: float = 12.0e9,
        peak_capacity_bps: float = 40e6,
        bandwidth_hz: float = 20e6,
        zenith_snr_db: float = 22.0,
        ground_delay_ms: float = 10.0,
    ) -> None:
        self.h = altitude_km
        self.min_el = min_elevation_deg
        self.revisit = revisit_s / time_scale
        self.scale = time_scale
        self.f0 = carrier_hz
        self.peak = peak_capacity_bps
        self.bw = bandwidth_hz
        self.zenith_snr_db = zenith_snr_db
        self.ground_delay_ms = ground_delay_ms
        a = R_EARTH_KM + self.h
        self.omega = sqrt(MU_KM3_S2 / a**3) * time_scale  # rad/s of simulated time
        # central angle at which the satellite reaches the minimum elevation
        el = radians(self.min_el)
        self.gamma_max = acos(R_EARTH_KM * cos(el) / a) - el
        self.pass_s = 2 * self.gamma_max / self.omega

    def state(self, t: float) -> NtnState:
        phase = t % self.revisit
        centre = self.revisit / 2.0
        gamma = (phase - centre) * self.omega
        a = R_EARTH_KM + self.h
        d = sqrt(R_EARTH_KM**2 + a**2 - 2 * R_EARTH_KM * a * cos(gamma))
        elev = degrees(atan2(a * cos(gamma) - R_EARTH_KM, a * abs(sin(gamma)) + 1e-12))
        rr = R_EARTH_KM * a * sin(gamma) * self.omega / d / self.scale  # km per real second
        visible = abs(gamma) <= self.gamma_max
        if not visible:
            return NtnState(False, elev, d, rr, 0.0, 0.0, 0.0, 1.0)
        snr_db = self.zenith_snr_db - 20 * log10(d / self.h)
        capacity = min(self.peak, 0.75 * self.bw * log2(1 + 10 ** (snr_db / 10)))
        loss = 0.001 + (0.05 * max(0.0, (15.0 - elev) / 15.0) if elev < 15.0 else 0.0)
        return NtnState(
            True, elev, d, rr, 2 * d / C_KM_S * 1000 + self.ground_delay_ms, -self.f0 * rr / C_KM_S, capacity, loss
        )


__all__ = ["LeoPass", "NtnState", "pi"]
