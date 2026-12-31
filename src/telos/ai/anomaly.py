"""Streaming anomaly detection: robust z-scores per feature plus a periodically refit Isolation Forest."""

from __future__ import annotations

import math
from collections import deque

import numpy as np
from sklearn.ensemble import IsolationForest

from telos.models import AnomalyReport

FEATURES = ("sinr_db", "snr_probe_db", "excess_db", "fer", "loss_a", "delay_a_ms", "voice_mos", "util_a")


class RobustZ:
    def __init__(self, window: int = 120, min_samples: int = 20) -> None:
        self._w: deque[float] = deque(maxlen=window)
        self.min_samples = min_samples

    def score(self, x: float) -> float:
        if len(self._w) < self.min_samples:
            return 0.0
        arr = np.fromiter(self._w, dtype=float)
        med = float(np.median(arr))
        mad = float(np.median(np.abs(arr - med))) * 1.4826
        return abs(x - med) / max(mad, 0.05 * max(abs(med), 1.0), 1e-6)

    def push(self, x: float) -> None:
        self._w.append(x)


class AnomalyEnsemble:
    def __init__(self, seed: int = 0, window: int = 300, min_fit: int = 90, refit_every: int = 30, flag_at: float = 0.8) -> None:
        self.seed = seed
        self.z = {f: RobustZ() for f in FEATURES}
        self._rows: deque[np.ndarray] = deque(maxlen=window)
        self._last: dict[str, float] = {}
        self.min_fit, self.refit_every, self.flag_at = min_fit, refit_every, flag_at
        self._forest: IsolationForest | None = None
        self._scale: tuple[np.ndarray, np.ndarray] | None = None
        self._n = 0

    def _fill(self, feats: dict[str, float | None]) -> np.ndarray:
        for f in FEATURES:
            v = feats.get(f)
            if v is not None and np.isfinite(v):
                self._last[f] = float(v)
        return np.array([self._last.get(f, 0.0) for f in FEATURES])

    def _fit(self) -> None:
        data = np.vstack(self._rows)
        med = np.median(data, axis=0)
        mad = np.median(np.abs(data - med), axis=0) * 1.4826
        mad = np.maximum(mad, 0.05 * np.maximum(np.abs(med), 1.0))
        self._scale = (med, mad)
        self._forest = IsolationForest(n_estimators=60, contamination="auto", random_state=self.seed).fit((data - med) / mad)

    def update(self, feats: dict[str, float | None], ts: float) -> AnomalyReport:
        x = self._fill({k: (v if v is None or math.isfinite(v) else None) for k, v in feats.items()})
        zs = {f: self.z[f].score(float(v)) for f, v in zip(FEATURES, x, strict=True)}
        z_max = max(zs.values())
        s_z = 1.0 - float(np.exp(-max(0.0, z_max - 3.0) / 4.0))
        s_if = 0.0
        if self._forest is not None and self._scale is not None:
            med, mad = self._scale
            a = -float(self._forest.score_samples(((x - med) / mad).reshape(1, -1))[0])
            s_if = float(np.clip((a - 0.5) / 0.2, 0.0, 1.0))
        for f, v in zip(FEATURES, x, strict=True):
            self.z[f].push(float(v))
        # keep suspected anomalies out of the training window so the model does not learn them
        if max(s_z, s_if) < self.flag_at:
            self._rows.append(x)
        self._n += 1
        if len(self._rows) >= self.min_fit and (self._forest is None or self._n % self.refit_every == 0):
            self._fit()
        score = max(s_z, s_if)
        top = sorted(zs.items(), key=lambda kv: -kv[1])[:3]
        return AnomalyReport(
            ts=ts, score=score, flagged=score >= self.flag_at,
            contributors={k: round(v, 2) for k, v in top if v > 3.0}, model="robust-z+isolation-forest",
        )
