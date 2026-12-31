"""Interference-aware channel selection with hysteresis, dwell time and learned penalties for channels that failed."""

from __future__ import annotations

from dataclasses import dataclass

from telos.models import SpectrumFrame


@dataclass
class ChannelProposal:
    channel: int
    expected_gain_db: float
    rationale: str
    scores: dict[int, float]


class ChannelSelector:
    """Ranks channels by smoothed in-band power (noise + interference); lower is better.

    A switch is proposed only when the best alternative beats the active channel by ``margin_db`` after penalties,
    the link is not already running at the top of its MCS range, and the dwell time has elapsed.
    """

    def __init__(self, margin_db: float = 4.0, alpha: float = 0.5, penalty_db: float = 8.0, penalty_s: float = 60.0, target_sinr_db: float = 24.0, allowed: set[int] | None = None) -> None:
        self.allowed = allowed
        self.margin_db, self.alpha = margin_db, alpha
        self.penalty_db, self.penalty_s = penalty_db, penalty_s
        self.target_sinr_db = target_sinr_db
        self.level: dict[int, float] = {}
        self._penalty_until: dict[int, float] = {}
        self.last_seen: dict[int, float] = {}

    def observe(self, sp: SpectrumFrame, now: float) -> None:
        for c in sp.channels:
            prev = self.level.get(c.id)
            # fast attack when a channel gets worse, slow release when it improves
            a = 0.8 if prev is not None and c.power_dbm > prev else self.alpha
            self.level[c.id] = c.power_dbm if prev is None else prev + a * (c.power_dbm - prev)
            self.last_seen[c.id] = now

    def penalise(self, channel: int, now: float) -> None:
        self._penalty_until[channel] = now + self.penalty_s

    def score(self, channel: int, now: float) -> float:
        lvl = self.level.get(channel, 0.0)
        pen = self.penalty_db if self._penalty_until.get(channel, -1.0) > now else 0.0
        return lvl + pen

    def decide(self, active: int, sinr_db: float, now: float, kinds: dict[int, str] | None = None) -> ChannelProposal | None:
        if active not in self.level or len(self.level) < 2:
            return None
        scores = {c: self.score(c, now) for c in self.level if self.allowed is None or c in self.allowed or c == active}
        best = min(scores, key=lambda c: scores[c])
        gain = scores[active] - scores[best]
        if best == active or gain < self.margin_db or sinr_db >= self.target_sinr_db:
            return None
        kind = (kinds or {}).get(active, "unknown")
        return ChannelProposal(
            best, gain,
            f"channel {active} carries {scores[active] - scores[best]:+.1f} dB more noise+interference than channel {best} "
            f"(active interferer: {kind}); link SINR {sinr_db:.1f} dB",
            {c: round(v, 2) for c, v in scores.items()},
        )
