"""Link abstraction: BLER(SNR, MCS) calibrated on the real OFDM modem, HARQ statistics and rate/goodput maths."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
from scipy.special import expit

from telos.dsp import ofdm

REF_BYTES = 100
SYMBOL_SAMPLES = ofdm.SYM_LEN


@dataclass(frozen=True)
class HarqProfile:
    p_fail: tuple[float, ...]  # failure probability of attempt k (chase combining), k = 1..max_tx

    @property
    def max_tx(self) -> int:
        return len(self.p_fail)

    @property
    def mean_tx(self) -> float:
        occ, total = 1.0, 0.0
        for p in self.p_fail:
            total += occ
            occ *= p
        return total

    @property
    def residual_loss(self) -> float:
        return float(np.prod(self.p_fail))

    def thresholds(self) -> np.ndarray:
        """Cumulative probabilities P(first k attempts all fail), k = 1..max_tx."""
        return np.cumprod(np.array(self.p_fail))


class BlerModel:
    def __init__(self, doc: dict[str, Any]) -> None:
        self.ref_bytes = int(doc.get("payload_bytes", REF_BYTES))
        rows = sorted(doc["mcs"], key=lambda r: r["mcs"])
        self.snr50 = np.array([r["snr50_db"] for r in rows])
        self.width = np.array([r["width_db"] for r in rows])
        self.n_mcs = len(rows)
        self.doc = doc

    @classmethod
    def from_file(cls, path: str | Path) -> BlerModel:
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def bler(self, snr_db: float | np.ndarray, mcs: int, nbytes: int | None = None) -> float | np.ndarray:
        fer_ref = expit(-(np.asarray(snr_db, dtype=float) - self.snr50[mcs]) / self.width[mcs])
        if nbytes is None or nbytes == self.ref_bytes:
            out = fer_ref
        else:
            out = 1.0 - (1.0 - fer_ref) ** (max(nbytes, 1) / self.ref_bytes)
        return float(out) if np.ndim(out) == 0 else out

    def snr_for_bler(self, mcs: int, target: float, nbytes: int | None = None) -> float:
        target = float(np.clip(target, 1e-9, 1 - 1e-9))
        if nbytes is not None and nbytes != self.ref_bytes:
            target = 1.0 - (1.0 - target) ** (self.ref_bytes / max(nbytes, 1))
        return float(self.snr50[mcs] + self.width[mcs] * np.log(1.0 / target - 1.0))

    def best_mcs(self, snr_db: float, target: float = 0.1, nbytes: int | None = None) -> int:
        best = 0
        for m in range(self.n_mcs):
            if self.bler(snr_db, m, nbytes) <= target:
                best = m
        return best

    def harq(self, snr_db: float, mcs: int, max_tx: int, nbytes: int | None = None) -> HarqProfile:
        return HarqProfile(
            tuple(float(self.bler(snr_db + 10.0 * np.log10(k), mcs, nbytes)) for k in range(1, max_tx + 1))
        )

    def harq_from_bler(self, bler_first: float, mcs: int, max_tx: int, nbytes: int | None = None) -> HarqProfile:
        """HARQ profile consistent with an observed/estimated first-transmission BLER."""
        snr_equiv = self.snr_for_bler(mcs, max(bler_first, 1e-9), nbytes)
        return self.harq(snr_equiv, mcs, max_tx, nbytes)


@lru_cache(maxsize=1)
def default_model() -> BlerModel:
    return BlerModel.from_file(Path(__file__).with_name("bler_params.json"))


def phy_rate_bps(mcs: int, link_fs: float) -> float:
    return ofdm.phy_rate_bps(mcs, link_fs)


def goodput_bps(model: BlerModel, snr_db: float, mcs: int, link_fs: float, overhead: float, max_tx: int = 4, nbytes: int = REF_BYTES) -> float:
    prof = model.harq(snr_db, mcs, max_tx, nbytes)
    return phy_rate_bps(mcs, link_fs) * overhead * (1.0 - prof.residual_loss) / prof.mean_tx
