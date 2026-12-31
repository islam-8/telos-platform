"""Safety supervisor for AI actions: parameter validation, dwell times, rate limits and canary rollback."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any, TypeGuard

from telos.config import GuardCfg
from telos.dsp.ofdm import N_MCS
from telos.models import NetKpi

DISRUPTIVE = {"set_channel", "set_path_weights"}  # traffic-affecting; frequency trims (set_ppm) are not
MAX_PPM = 60.0


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""


class Guardrails:
    def __init__(self, cfg: GuardCfg, n_channels: int, paths: list[str], allowed_channels: list[int] | None = None) -> None:
        self.cfg = cfg
        self.allowed = set(allowed_channels) if allowed_channels is not None else None
        self.n_channels = n_channels
        self.paths = paths
        self._recent: deque[float] = deque()
        self._last: dict[str, float] = {}
        self.rejections: dict[str, int] = {}

    def _dwell(self, kind: str) -> float:
        return {"set_channel": self.cfg.channel_dwell_s, "set_path_weights": self.cfg.path_dwell_s, "set_ppm": 2.0}.get(kind, 0.0)

    def check(self, kind: str, params: dict[str, Any], now: float, emergency: bool = False) -> Verdict:
        v = self._validate(kind, params)
        if v.ok and not emergency and self._dwell(kind) > 0:
            since = now - self._last.get(kind, float("-inf"))
            if since < self._dwell(kind):
                v = Verdict(False, f"dwell time: last {kind} {since:.1f}s ago (< {self._dwell(kind):g}s)")
            elif kind in DISRUPTIVE:
                while self._recent and now - self._recent[0] > 60.0:
                    self._recent.popleft()
                if len(self._recent) >= self.cfg.max_actions_per_min:
                    v = Verdict(False, f"rate limit: {len(self._recent)} disruptive actions in the last minute")
        if not v.ok:
            self.rejections[kind] = self.rejections.get(kind, 0) + 1
        return v

    def commit(self, kind: str, now: float) -> None:
        self._last[kind] = now
        if kind in DISRUPTIVE:
            self._recent.append(now)

    def _validate(self, kind: str, p: dict[str, Any]) -> Verdict:
        if kind == "set_mcs":
            mcs = p.get("mcs")
            ok = _is_int(mcs) and 0 <= mcs < N_MCS
            return Verdict(ok, "" if ok else f"mcs must be an integer in 0..{N_MCS - 1}")
        if kind == "set_channel":
            ch = p.get("channel")
            if not (_is_int(ch) and 0 <= ch < self.n_channels):
                return Verdict(False, f"channel must be an integer in 0..{self.n_channels - 1}")
            if self.allowed is not None and ch not in self.allowed:
                return Verdict(False, f"channel {ch} is not in the permitted set {sorted(self.allowed)}")
            return Verdict(True)
        if kind == "set_ppm":
            ppm = p.get("ppm")
            ok = _is_number(ppm) and abs(ppm) <= MAX_PPM
            return Verdict(ok, "" if ok else f"ppm must be a finite number with |ppm| <= {MAX_PPM:g}")
        if kind == "set_path_weights":
            w = p.get("weights")
            if not isinstance(w, dict) or not w:
                return Verdict(False, "weights must be a non-empty mapping")
            for cls, row in w.items():
                if (not isinstance(row, dict) or set(row) - set(self.paths)
                        or not all(_is_number(v) and v >= 0 for v in row.values()) or sum(row.values()) <= 0):
                    return Verdict(False, f"invalid weights for class {cls!r}")
            return Verdict(True)
        return Verdict(False, f"unknown action kind {kind!r}")


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def qoe(net: NetKpi) -> float:
    """Scalar quality of experience in [0, 1] combining delivery ratio and voice MOS."""
    ratio = min(net.goodput_bps / net.offered_bps, 1.0) if net.offered_bps > 0 else 1.0
    if net.voice_mos is None:
        return ratio
    return 0.5 * ratio + 0.5 * min(max((net.voice_mos - 1.0) / 3.5, 0.0), 1.0)


@dataclass
class Canary:
    decision_id: str
    kind: str
    agent: str
    applied_at: float
    baseline: float
    inverse: dict[str, Any]
    target: str
    evaluate_at: float
    channel: int | None = None
    samples: list[float] = field(default_factory=list)


class CanaryTracker:
    """After a disruptive action, compare QoE with the pre-change baseline and request a rollback if it got worse."""

    def __init__(self, canary_s: float, drop: float, settle_ticks: int = 2) -> None:
        self.canary_s, self.drop, self.settle = canary_s, drop, settle_ticks
        self.active: list[Canary] = []

    def start(self, c: Canary) -> None:
        self.active.append(c)

    def observe(self, now: float, q: float) -> list[tuple[Canary, bool, float]]:
        """Feed the latest QoE; returns finished canaries as (canary, rolled_back, post_qoe)."""
        done: list[tuple[Canary, bool, float]] = []
        for c in list(self.active):
            if now > c.applied_at:
                c.samples.append(q)
            if now >= c.evaluate_at:
                usable = c.samples[self.settle :] or c.samples
                post = sum(usable) / len(usable) if usable else q
                worse = post < c.baseline * (1.0 - self.drop) and (c.baseline - post) > 0.05
                done.append((c, worse, post))
                self.active.remove(c)
        return done
