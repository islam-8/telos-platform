"""Bayesian link-adaptation bandit.

For every quantised SINR context and MCS the success probability has a Beta posterior whose prior comes from the BLER
model calibrated on the real modem. Thompson sampling maximises expected goodput; neighbouring contexts share
evidence through a Gaussian kernel, and old evidence decays towards the prior, so SINR-estimator bias and drift are
absorbed online without a hand-tuned correction.
"""

from __future__ import annotations

import numpy as np

from telos.ran.abstraction import BlerModel, phy_rate_bps


class BanditAmc:
    def __init__(
        self,
        model: BlerModel,
        link_fs: float,
        bler_target: float = 0.1,
        prior_strength: float = 6.0,
        seed: int = 0,
        ctx_lo: int = -4,
        ctx_hi: int = 36,
        kernel_sigma: float = 1.0,
        window: int = 2,
        decay: float = 0.995,
    ) -> None:
        self.model = model
        self.target = bler_target
        self.lo, self.hi = ctx_lo, ctx_hi
        self.sigma, self.window, self.decay = kernel_sigma, window, decay
        self.rng = np.random.default_rng(seed)
        n_mcs = model.n_mcs
        centres = np.arange(ctx_lo, ctx_hi + 1, dtype=float)
        p = np.array([[1.0 - model.bler(c, m) for m in range(n_mcs)] for c in centres])
        p = np.clip(p, 0.01, 0.99)
        self.prior_a = prior_strength * p
        self.prior_b = prior_strength * (1.0 - p)
        self.a, self.b = self.prior_a.copy(), self.prior_b.copy()
        self.rates = np.array([phy_rate_bps(m, link_fs) for m in range(n_mcs)])
        self.updates = 0

    def _ctx(self, sinr_db: float) -> int:
        return int(np.clip(round(sinr_db) - self.lo, 0, self.hi - self.lo))

    def success_prob(self, sinr_db: float) -> np.ndarray:
        i = self._ctx(sinr_db)
        return self.a[i] / (self.a[i] + self.b[i])

    def select(self, sinr_db: float, explore: bool = True) -> tuple[int, dict[str, float]]:
        i = self._ctx(sinr_db)
        mean = self.a[i] / (self.a[i] + self.b[i])
        theta = self.rng.beta(self.a[i], self.b[i]) if explore else mean
        ref = self.model.best_mcs(sinr_db, self.target)
        cand = range(max(0, ref - self.window), min(self.model.n_mcs - 1, ref + self.window) + 1)
        best, best_score = 0, -1.0
        for m in cand:
            if mean[m] < 0.5:  # never gamble on a modulation that is more likely to fail than succeed
                continue
            score = self.rates[m] * theta[m]
            if score > best_score:
                best, best_score = m, score
        return best, {"model_mcs": float(ref), "p_success": float(mean[best]), "ctx": float(i + self.lo)}

    def update(self, sinr_db: float, mcs: int, successes: float, failures: float) -> None:
        if successes + failures <= 0:
            return
        i0 = self._ctx(sinr_db)
        for j in range(max(0, i0 - 3), min(self.hi - self.lo, i0 + 3) + 1):
            w = float(np.exp(-0.5 * ((j - i0) / self.sigma) ** 2))
            self.a[j, mcs] = self.prior_a[j, mcs] + self.decay * (self.a[j, mcs] - self.prior_a[j, mcs]) + w * successes
            self.b[j, mcs] = self.prior_b[j, mcs] + self.decay * (self.b[j, mcs] - self.prior_b[j, mcs]) + w * failures
        self.updates += 1
