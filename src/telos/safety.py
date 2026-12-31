"""Transmit interlock: every TX burst must pass explicit, auditable safety checks.

TELOS is receive-only by default. Transmission needs (1) ``tx.enabled`` in the config,
(2) ``TELOS_ALLOW_TX=1`` in the environment, (3) the burst fully inside an operator
allow-list, (4) gain at or below an operator ceiling, (5) a declared conducted (cabled,
attenuated) set-up or a licence acknowledgement, and (6) burst length / duty-cycle limits.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from telos.config import TxCfg
from telos.log import get_logger

log = get_logger("safety")
DUTY_WINDOW_S = 10.0


class TxDenied(Exception):
    """Raised when a transmission request violates the interlock policy."""


@dataclass(frozen=True)
class TxPermit:
    center_hz: float
    bandwidth_hz: float
    gain_db: float
    duration_s: float
    granted_at: float


class TxInterlock:
    def __init__(
        self,
        cfg: TxCfg,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self._env = os.environ if env is None else env
        self._clock = clock
        self._lock = threading.Lock()
        self._bursts: deque[tuple[float, float]] = deque()
        self._killed = False
        self.granted = 0
        self.denied = 0
        self.last_denial = ""

    # ------------------------------------------------------------------ state
    @property
    def armed(self) -> bool:
        if not self.cfg.enabled or self._killed:
            return False
        return not (self.cfg.require_env_key and self._env.get("TELOS_ALLOW_TX") != "1")

    def kill(self) -> None:
        """Latch the interlock open until the process restarts."""
        self._killed = True
        log.error("TX kill switch engaged")

    def status(self) -> dict[str, Any]:
        return {
            "configured": self.cfg.enabled,
            "armed": self.armed,
            "killed": self._killed,
            "env_key_present": self._env.get("TELOS_ALLOW_TX") == "1",
            "conducted_only": self.cfg.conducted_only,
            "declared_attenuation_db": self.cfg.attenuation_db,
            "allowlist_hz": [list(r) for r in self.cfg.allowlist_hz],
            "granted": self.granted,
            "denied": self.denied,
            "last_denial": self.last_denial,
        }

    # ------------------------------------------------------------------ policy
    def check(self, center_hz: float, bandwidth_hz: float, gain_db: float, duration_s: float) -> TxPermit:
        try:
            permit = self._evaluate(center_hz, bandwidth_hz, gain_db, duration_s)
        except TxDenied as exc:
            with self._lock:
                self.denied += 1
                self.last_denial = str(exc)
            self._audit("denied", center_hz, bandwidth_hz, gain_db, duration_s, str(exc))
            raise
        with self._lock:
            self.granted += 1
        self._audit("granted", center_hz, bandwidth_hz, gain_db, duration_s, "")
        return permit

    def _evaluate(self, center_hz: float, bandwidth_hz: float, gain_db: float, duration_s: float) -> TxPermit:
        cfg = self.cfg
        if self._killed:
            raise TxDenied("TX kill switch is engaged")
        if not cfg.enabled:
            raise TxDenied("transmission is disabled in the configuration (tx.enabled=false)")
        if cfg.require_env_key and self._env.get("TELOS_ALLOW_TX") != "1":
            raise TxDenied("environment gate missing: set TELOS_ALLOW_TX=1 to arm the transmitter")
        if not all(math.isfinite(v) for v in (center_hz, bandwidth_hz, gain_db, duration_s)) or center_hz <= 0 or bandwidth_hz <= 0:
            raise TxDenied("burst parameters must be finite, with a positive centre frequency and bandwidth")
        lo, hi = center_hz - bandwidth_hz / 2.0, center_hz + bandwidth_hz / 2.0
        if not any(a <= lo and hi <= b for a, b in cfg.allowlist_hz):
            raise TxDenied(
                f"emission {lo / 1e6:.4f}-{hi / 1e6:.4f} MHz is not fully inside the TX allow-list"
            )
        if cfg.max_gain_db is None or gain_db > cfg.max_gain_db:
            raise TxDenied(f"gain {gain_db} dB exceeds the configured ceiling {cfg.max_gain_db}")
        if not cfg.licensed_ack and (not cfg.conducted_only or cfg.attenuation_db < cfg.min_attenuation_db):
            raise TxDenied(
                f"unlicensed TX requires a conducted set-up with >= {cfg.min_attenuation_db:g} dB declared attenuation"
            )
        if duration_s <= 0 or duration_s > cfg.max_burst_s:
            raise TxDenied(f"burst length {duration_s * 1e3:.1f} ms outside 0..{cfg.max_burst_s * 1e3:.0f} ms")
        now = self._clock()
        with self._lock:
            while self._bursts and now - self._bursts[0][0] > DUTY_WINDOW_S:
                self._bursts.popleft()
            on_time = sum(d for _, d in self._bursts) + duration_s
            if on_time / DUTY_WINDOW_S > cfg.max_duty_cycle:
                raise TxDenied(f"duty cycle would exceed {cfg.max_duty_cycle:.0%} over {DUTY_WINDOW_S:.0f} s")
            self._bursts.append((now, duration_s))
        return TxPermit(center_hz, bandwidth_hz, gain_db, duration_s, now)

    def _audit(self, outcome: str, center_hz: float, bw: float, gain: float, dur: float, reason: str) -> None:
        record = {
            "ts": round(self._clock(), 3),
            "outcome": outcome,
            "center_hz": center_hz,
            "bandwidth_hz": bw,
            "gain_db": gain,
            "duration_s": dur,
            "reason": reason,
            "licensed_ack": self.cfg.licensed_ack,
        }
        path = Path(self.cfg.audit_log)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, separators=(",", ":")) + "\n")
        except OSError as exc:
            log.warning("could not write TX audit log %s: %s", path, exc)
