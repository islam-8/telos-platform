"""Service-level objectives with multi-window burn-rate evaluation (Google SRE workbook style)."""

from __future__ import annotations

from collections import deque

from telos.models import SloReport


class SloTracker:
    """Fraction of evaluation ticks that satisfied an SLI predicate, with fast/slow burn rates."""

    def __init__(self, name: str, objective: float, fast_ticks: int = 30, slow_ticks: int = 180,
                 fast_burn: float = 6.0, slow_burn: float = 3.0) -> None:
        if not 0.0 < objective < 1.0:
            raise ValueError("objective must be in (0, 1)")
        self.name, self.objective = name, objective
        self.fast_ticks, self.fast_burn, self.slow_burn = fast_ticks, fast_burn, slow_burn
        self._good: deque[bool] = deque(maxlen=slow_ticks)

    def observe(self, good: bool) -> None:
        self._good.append(bool(good))

    def _burn(self, n: int) -> float:
        window = list(self._good)[-n:]
        if not window:
            return 0.0
        err = 1.0 - sum(window) / len(window)
        return err / (1.0 - self.objective)

    def report(self, ts: float) -> SloReport:
        total = len(self._good)
        sli = sum(self._good) / total if total else 1.0
        budget = max(1.0 - (1.0 - sli) / (1.0 - self.objective), -1.0) if total else 1.0
        fast, slow = self._burn(self.fast_ticks), self._burn(len(self._good))
        return SloReport(
            ts=ts, name=self.name, objective=self.objective, sli=sli, error_budget_remaining=budget,
            burn_rate_fast=fast, burn_rate_slow=slow, breached=fast > self.fast_burn and slow > self.slow_burn,
        )
