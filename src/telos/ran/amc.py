"""Deterministic local link adaptation (fail-safe fallback when the AI control plane is silent).

Outer-loop link adaptation (OLLA): the SINR estimate is biased by an offset driven by ACK/NACK feedback so that the
long-run first-transmission BLER converges to the target regardless of estimation error.
"""

from __future__ import annotations

import math

from telos.ran.abstraction import BlerModel


class OllaAmc:
    def __init__(
        self,
        model: BlerModel,
        bler_target: float = 0.1,
        step_db: float = 0.4,
        initial_mcs: int = 2,
        hysteresis_db: float = 0.3,
        max_offset_db: float = 12.0,
    ) -> None:
        self.model = model
        self.target = bler_target
        self.step_down = step_db  # applied on NACK
        self.step_up = step_db * bler_target / (1.0 - bler_target)  # applied on ACK
        self.hyst = hysteresis_db
        self.max_offset = max_offset_db
        self.offset_db = 0.0
        self.mcs = initial_mcs

    def feedback(self, ack: bool) -> None:
        self.offset_db += self.step_up if ack else -self.step_down
        self.offset_db = max(-self.max_offset, min(self.max_offset, self.offset_db))

    def select(self, sinr_db: float) -> int:
        if math.isnan(sinr_db):  # no measurement: hold the current choice
            return self.mcs
        eff = sinr_db + self.offset_db
        wanted = self.model.best_mcs(eff, self.target)
        if wanted > self.mcs:  # step up only when comfortably above the threshold of the next MCS
            if self.model.bler(eff - self.hyst, wanted) <= self.target:
                self.mcs = wanted
        else:
            self.mcs = wanted
        return self.mcs
