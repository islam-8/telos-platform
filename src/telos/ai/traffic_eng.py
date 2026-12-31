"""Explainable traffic engineering: per-class path choice from predicted service quality, with fail-back hysteresis."""

from __future__ import annotations

from dataclasses import dataclass, field

from telos.models import LinkReport, NetKpi
from telos.net.packets import CLASS_NAMES
from telos.net.voice import mos_from_network

LLQ_SHARE = 0.7  # must match the fabric's priority-queue policer


@dataclass
class PathForecast:
    path: str
    up: bool
    capacity_bps: float
    delay_ms: float
    jitter_ms: float
    loss: float


@dataclass
class TePlan:
    weights: dict[str, dict[str, float]]
    rationale: str
    expected_gain: float
    emergency: bool = False
    detail: dict[str, float] = field(default_factory=dict)


class TrafficEngineer:
    def __init__(self, paths: list[str], primary: str, failback_ticks: int = 8, mos_ok: float = 3.8, mos_good: float = 4.1) -> None:
        self.paths, self.primary = paths, primary
        self.failback_ticks = failback_ticks
        self.mos_ok, self.mos_good = mos_ok, mos_good
        self._good_streak = 0
        self._sat_streak = 0
        self._offered_ewma: float | None = None

    # ------------------------------------------------------------------ prediction
    def forecast_paths(self, net: NetKpi, link: LinkReport | None, rf_path: str, base_delay_ms: dict[str, float]) -> dict[str, PathForecast]:
        out: dict[str, PathForecast] = {}
        for name, k in net.paths.items():
            if name == rf_path and link is not None:
                out[name] = PathForecast(
                    name, link.up and k.up, link.capacity_bps, base_delay_ms.get(name, k.mean_delay_ms or 6.0) + 8.0 * link.harq_mean_tx,
                    max(k.jitter_ms, 1.0), link.residual_loss,
                )
            else:
                loss = k.loss_ratio if k.offered_bps > 0 else 0.0
                out[name] = PathForecast(
                    name, k.up, k.capacity_bps, k.mean_delay_ms or base_delay_ms.get(name, 25.0), max(k.jitter_ms, 2.0), loss
                )
        return out

    @staticmethod
    def predicted_voice_mos(f: PathForecast, voice_bps: float) -> float:
        if not f.up or f.capacity_bps <= 0:
            return 1.0
        policed = 0.0 if voice_bps <= 0 else max(0.0, 1.0 - LLQ_SHARE * f.capacity_bps / voice_bps)
        return mos_from_network(f.delay_ms, f.jitter_ms, min(1.0, f.loss + policed))

    # ------------------------------------------------------------------ decision
    def decide(self, net: NetKpi, link: LinkReport | None, rf_path: str, current: dict[str, dict[str, float]], base_delay_ms: dict[str, float]) -> TePlan | None:
        fc = self.forecast_paths(net, link, rf_path, base_delay_ms)
        voice_bps = sum(k.classes["voice"].offered_bps for k in net.paths.values())
        self._offered_ewma = net.offered_bps if self._offered_ewma is None else self._offered_ewma + 0.3 * (net.offered_bps - self._offered_ewma)
        total_bps = self._offered_ewma
        mos = {p: self.predicted_voice_mos(f, voice_bps) for p, f in fc.items()}
        best_voice = max(self.paths, key=lambda p: (mos[p], p == self.primary))
        if current["voice"].get(self.primary, 0.0) > 0.5:
            plan = self._plan_on_primary(fc, mos, best_voice, total_bps, current)
        else:
            plan = self._plan_on_backup(fc, mos, best_voice, current)
        if plan is None:
            return None
        flat, reason, emergency = plan
        flat = {c: row for c, row in flat.items() if sum(row.values()) > 0}
        if all(all(abs(flat[c].get(p, 0.0) - current[c].get(p, 0.0)) < 1e-6 for p in self.paths) for c in flat):
            return None
        gain = max(mos.values()) - mos.get(next((p for p in self.paths if current["voice"].get(p, 0.0) > 0.5), self.primary), 1.0)
        return TePlan(flat, reason, gain, emergency, {f"mos_{p}": round(v, 2) for p, v in mos.items()})

    def _empty(self) -> dict[str, dict[str, float]]:
        return {c: dict.fromkeys(self.paths, 0.0) for c in CLASS_NAMES}

    def _all_to(self, path: str) -> dict[str, dict[str, float]]:
        want = self._empty()
        for c in CLASS_NAMES:
            want[c][path] = 1.0
        return want

    def _plan_on_primary(
        self, fc: dict[str, PathForecast], mos: dict[str, float], best_voice: str, total_bps: float,
        current: dict[str, dict[str, float]],
    ) -> tuple[dict[str, dict[str, float]], str, bool] | None:
        """Voice is on the primary path: fail over on poor predicted quality, or shed bulk when persistently saturated."""
        self._good_streak = 0
        if mos[self.primary] < self.mos_ok or not fc[self.primary].up:
            target = best_voice if best_voice != self.primary else next(p for p in self.paths if p != self.primary)
            emergency = (not fc[self.primary].up) or mos[self.primary] < 2.5
            reason = (
                f"predicted voice MOS on {self.primary} is {mos[self.primary]:.2f} (< {self.mos_ok}); "
                f"{target} predicts {mos[target]:.2f} - failing over all classes"
            )
            return self._all_to(target), reason, emergency
        cap = fc[self.primary].capacity_bps
        self._sat_streak = self._sat_streak + 1 if (cap > 0 and total_bps > 0.97 * cap) else 0
        if self._sat_streak < 4:  # not persistently overloaded
            return None
        other = next((p for p in self.paths if p != self.primary and fc[p].up), None)
        if other is None or current["bulk"].get(other, 0.0) >= 0.5:
            return None
        want = self._empty()
        for c in ("voice", "interactive"):
            want[c][self.primary] = 1.0
        want["bulk"][other] = 1.0
        reason = f"{self.primary} is saturated ({total_bps / 1e3:.0f} kb/s offered vs {cap / 1e3:.0f} kb/s): offloading bulk to {other}"
        return want, reason, False

    def _plan_on_backup(
        self, fc: dict[str, PathForecast], mos: dict[str, float], best_voice: str, current: dict[str, dict[str, float]]
    ) -> tuple[dict[str, dict[str, float]], str, bool] | None:
        """Voice is on a backup path: fail back once the primary is stable, or move again if the current path dies."""
        if mos[self.primary] >= self.mos_good and fc[self.primary].up:
            self._good_streak += 1
        else:
            self._good_streak = 0
        cur_path = next((p for p in self.paths if current["voice"].get(p, 0.0) > 0.5), best_voice)
        if self._good_streak >= self.failback_ticks:
            reason = f"{self.primary} stable for {self._good_streak} ticks (predicted MOS {mos[self.primary]:.2f}) - failing back"
            self._good_streak = 0
            return self._all_to(self.primary), reason, False
        if not fc[cur_path].up and best_voice != cur_path:
            return self._all_to(best_voice), f"current path {cur_path} is down - moving all classes to {best_voice}", True
        return None
