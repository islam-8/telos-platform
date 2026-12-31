"""SDN controller: validated per-class path weights with dwell protection, applied through a data-plane back end."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Protocol

from telos.log import get_logger
from telos.net.packets import CLASS_NAMES

log = get_logger("sdn")
Weights = dict[str, dict[str, float]]


class BackendError(RuntimeError):
    """The data-plane back end could not program the requested state."""


class DataplaneBackend(Protocol):
    name: str

    def apply_weights(self, weights: Weights) -> None:
        """Program per-class path weights into the data plane."""


class NullBackend:
    """Used by the simulated fabric: it reads the controller state directly."""

    name = "sim"

    def apply_weights(self, weights: Weights) -> None:
        return None


@dataclass(frozen=True)
class ChangeRecord:
    t: float
    reason: str
    before: Weights
    after: Weights


def _copy(w: Weights) -> Weights:
    return {c: dict(p) for c, p in w.items()}


class SdnController:
    def __init__(
        self, paths: list[str], primary: str, backend: DataplaneBackend, min_dwell_s: float = 6.0
    ) -> None:
        if primary not in paths:
            raise ValueError("primary path must be one of the configured paths")
        self.paths = list(paths)
        self.backend = backend
        self.min_dwell_s = min_dwell_s
        self.weights: Weights = {c: {p: (1.0 if p == primary else 0.0) for p in paths} for c in CLASS_NAMES}
        self._last_change: dict[str, float] = {c: float("-inf") for c in CLASS_NAMES}
        self.history: deque[ChangeRecord] = deque(maxlen=200)
        self.rejected = 0

    def validate(self, proposal: Weights) -> Weights:
        """Normalise a weight proposal; anything malformed raises ``ValueError`` and changes nothing."""
        if not isinstance(proposal, dict) or not proposal:
            raise ValueError("weights must be a non-empty mapping of traffic class to path weights")
        clean: Weights = {}
        for cls, row in proposal.items():
            if cls not in CLASS_NAMES:
                raise ValueError(f"unknown traffic class {cls!r}")
            if not isinstance(row, dict) or not row:
                raise ValueError(f"weights for class {cls!r} must be a non-empty mapping of path to weight")
            unknown = set(row) - set(self.paths)
            if unknown:
                raise ValueError(f"unknown path(s) {sorted(map(str, unknown))}")
            values: dict[str, float] = {}
            for path, weight in row.items():
                if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not math.isfinite(weight):
                    raise ValueError(f"weight for path {path!r} must be a finite number")
                if weight < 0:
                    raise ValueError("weights must be non-negative")
                values[path] = float(weight)
            total = sum(values.values())
            if total <= 0:
                raise ValueError(f"weights for class {cls!r} sum to zero")
            clean[cls] = {p: values.get(p, 0.0) / total for p in self.paths}
        return clean

    def apply(self, proposal: Weights, now: float, reason: str = "", emergency: bool = False) -> tuple[bool, str]:
        try:
            clean = self.validate(proposal)
        except ValueError as exc:
            self.rejected += 1
            return False, str(exc)
        changed = {
            c: row
            for c, row in clean.items()
            if any(abs(row[p] - self.weights[c][p]) > 1e-6 for p in self.paths)
        }
        if not changed:
            return True, "no change"
        if not emergency:
            for c in changed:
                if now - self._last_change[c] < self.min_dwell_s:
                    self.rejected += 1
                    return False, f"dwell: class {c!r} changed {now - self._last_change[c]:.1f}s ago (< {self.min_dwell_s:g}s)"
        before = _copy(self.weights)
        merged = _copy(self.weights)
        merged.update(changed)
        try:
            self.backend.apply_weights(merged)
        except BackendError as exc:
            self.rejected += 1
            log.error("back end rejected weights: %s", exc)
            return False, f"back end error: {exc}"
        self.weights = merged
        for c in changed:
            self._last_change[c] = now
        self.history.append(ChangeRecord(now, reason, before, _copy(merged)))
        return True, "applied"

    def pin(self, cls: str, path: str, now: float, reason: str = "", emergency: bool = False) -> tuple[bool, str]:
        return self.apply({cls: {p: (1.0 if p == path else 0.0) for p in self.paths}}, now, reason, emergency)

    def pin_all(self, path: str, now: float, reason: str = "", emergency: bool = False) -> tuple[bool, str]:
        row = {p: (1.0 if p == path else 0.0) for p in self.paths}
        return self.apply({c: dict(row) for c in CLASS_NAMES}, now, reason, emergency)
