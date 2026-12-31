"""Constant-velocity Kalman filter for short-horizon forecasting of link quality."""

from __future__ import annotations

import math
from math import sqrt


class KalmanTrend:
    """State = (level, slope per second). ``update`` ingests a measurement, ``forecast`` extrapolates with uncertainty."""

    def __init__(self, q_level: float = 0.08, q_slope: float = 0.02, r: float = 2.0) -> None:
        self.q_level, self.q_slope, self.r = q_level, q_slope, r
        self.x = [0.0, 0.0]
        self.p = [[100.0, 0.0], [0.0, 10.0]]
        self.initialised = False
        self.residual_ewma = 0.0

    def update(self, z: float, dt: float = 1.0) -> float:
        if not math.isfinite(z):  # a broken sensor reading must not poison the state for ever
            return self.x[0]
        if not self.initialised:
            self.x = [z, 0.0]
            self.p = [[self.r, 0.0], [0.0, 1.0]]
            self.initialised = True
            return z
        # predict
        x0 = self.x[0] + self.x[1] * dt
        x1 = self.x[1]
        p = self.p
        p00 = p[0][0] + dt * (p[1][0] + p[0][1]) + dt * dt * p[1][1] + self.q_level * dt
        p01 = p[0][1] + dt * p[1][1]
        p10 = p[1][0] + dt * p[1][1]
        p11 = p[1][1] + self.q_slope * dt
        # correct
        y = z - x0
        s = p00 + self.r
        k0, k1 = p00 / s, p10 / s
        self.x = [x0 + k0 * y, x1 + k1 * y]
        self.p = [[(1 - k0) * p00, (1 - k0) * p01], [p10 - k1 * p00, p11 - k1 * p01]]
        self.residual_ewma += 0.1 * (abs(y) - self.residual_ewma)
        return self.x[0]

    def forecast(self, horizon_s: float) -> tuple[float, float]:
        mean = self.x[0] + self.x[1] * horizon_s
        var = self.p[0][0] + horizon_s**2 * self.p[1][1] + 2 * horizon_s * self.p[0][1] + self.q_level * horizon_s
        return mean, sqrt(max(var, 0.0))
