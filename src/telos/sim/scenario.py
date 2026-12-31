"""Emulation scenario engine: timed environment events and the IQ layer that renders interferers into the capture.

Event kinds
* ``interferer``  channel, style (wideband|bursty|cw|swept), excess_db above in-channel noise; ``channel: active`` follows the link
* ``blockage``    attenuation_db on the link received level (deep fade / obstruction)
* ``path_outage`` path name taken down (backhaul failure)
* ``fan_failure`` heat-up of the RF front-end node (drives oscillator drift and over-temperature alarms)
"""

from __future__ import annotations

import itertools
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray

from telos.config import ScenarioCfg
from telos.dsp import signals as sig
from telos.plan import ChannelPlan

KINDS = ("interferer", "blockage", "path_outage", "fan_failure")
STYLES = ("wideband", "bursty", "cw", "swept")
NOISE_DENSITY_DBM_HZ = -168.0
ALLOWED_PARAMS: dict[str, frozenset[str]] = {
    "interferer": frozenset({"channel", "style", "excess_db"}),
    "blockage": frozenset({"attenuation_db"}),
    "path_outage": frozenset({"path"}),
    "fan_failure": frozenset({"node", "delta_c", "ramp_s"}),
}


def _bounded(params: dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    value = params.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or not lo <= float(value) <= hi:
        raise ValueError(f"{key} must be a number between {lo:g} and {hi:g}, got {value!r}")
    return float(value)


@dataclass
class ScenarioEvent:
    id: str
    kind: str
    t_start: float
    duration: float | None
    params: dict[str, Any] = field(default_factory=dict)
    cleared: bool = False

    def active(self, t: float) -> bool:
        if self.cleared or t < self.t_start:
            return False
        return self.duration is None or t < self.t_start + self.duration

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "t_start": self.t_start, "duration": self.duration, "params": dict(self.params)}


Timeline = list[tuple[str, float, float | None, dict[str, Any]]]


def builtin_timeline(name: str, initial_channel: int, n_channels: int) -> Timeline:
    other = (initial_channel + 2) % n_channels
    interference: Timeline = [
        ("interferer", 15.0, 45.0, {"channel": initial_channel, "style": "wideband", "excess_db": 26.0}),
        ("interferer", 70.0, 30.0, {"channel": "active", "style": "bursty", "excess_db": 24.0}),
        ("interferer", 105.0, 15.0, {"channel": other, "style": "swept", "excess_db": 20.0}),
    ]
    outage: Timeline = [
        ("blockage", 20.0, 18.0, {"attenuation_db": 32.0}),
        ("path_outage", 62.0, 12.0, {"path": "B"}),
        ("blockage", 90.0, 10.0, {"attenuation_db": 30.0}),
    ]
    thermal: Timeline = [("fan_failure", 15.0, 85.0, {"node": "stm32-rf", "delta_c": 30.0, "ramp_s": 40.0})]
    ntn: Timeline = [("blockage", 40.0, 20.0, {"attenuation_db": 14.0})]
    tables: dict[str, Timeline] = {
        "quiet": [],
        "interference-hop": interference,
        "link-outage": outage,
        "thermal-drift": thermal,
        "ntn-pass": ntn,
        "storm": [
            ("interferer", 10.0, 30.0, {"channel": initial_channel, "style": "wideband", "excess_db": 26.0}),
            ("blockage", 55.0, 12.0, {"attenuation_db": 32.0}),
            ("fan_failure", 25.0, 80.0, {"node": "stm32-rf", "delta_c": 28.0, "ramp_s": 40.0}),
            ("path_outage", 80.0, 10.0, {"path": "B"}),
        ],
    }
    return tables[name]


class ScenarioEngine:
    def __init__(
        self,
        cfg: ScenarioCfg,
        plan: ChannelPlan,
        dbfs_to_dbm: float,
        initial_channel: int = 1,
        active_channel_fn: Callable[[], int] | None = None,
    ) -> None:
        self.cfg = cfg
        self.plan = plan
        self.dbfs_to_dbm = dbfs_to_dbm
        self.active_channel_fn = active_channel_fn
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self.events: list[ScenarioEvent] = []
        for kind, t0, dur, params in builtin_timeline(cfg.name, initial_channel, plan.count):
            self._add(kind, t0, dur, dict(params))
        for raw in cfg.events:
            r = dict(raw)
            if "kind" not in r or "t_start" not in r:
                raise ValueError(f"scenario.events entries need 'kind' and 't_start', got {sorted(r)}")
            kind, t_start = r.pop("kind"), r.pop("t_start")
            try:
                t_start = float(t_start)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"scenario event t_start must be a number, got {t_start!r}") from exc
            self._add(kind, t_start, r.pop("duration", None), r)

    # ------------------------------------------------------------------ management
    def _add(self, kind: str, t_start: float, duration: float | None, params: dict[str, Any]) -> ScenarioEvent:
        """Validate and register an event; a bad event is refused here so it can never break a later tick."""
        if kind not in KINDS:
            raise ValueError(f"unknown scenario event kind {kind!r}")
        unknown = sorted(set(params) - ALLOWED_PARAMS[kind])
        if unknown:
            raise ValueError(f"unknown parameter(s) for {kind}: {', '.join(unknown)}")
        if isinstance(t_start, bool) or not math.isfinite(float(t_start)):
            raise ValueError("t_start must be a finite number of seconds")
        if duration is not None and (isinstance(duration, bool) or not math.isfinite(float(duration)) or float(duration) <= 0):
            raise ValueError("duration must be a positive, finite number of seconds (or omitted for an open-ended event)")
        if kind == "interferer":
            style = params.get("style", "wideband")
            if style not in STYLES:
                raise ValueError(f"unknown interferer style {style!r}")
            ch = params.get("channel", "active")
            if ch != "active" and not (isinstance(ch, int) and not isinstance(ch, bool) and 0 <= ch < self.plan.count):
                raise ValueError(f"interferer channel must be 'active' or 0..{self.plan.count - 1}")
            params["style"] = style
            params["channel"] = ch
            params["excess_db"] = _bounded(params, "excess_db", 25.0, 0.0, 60.0)
        elif kind == "blockage":
            params["attenuation_db"] = _bounded(params, "attenuation_db", 20.0, 0.0, 80.0)
        elif kind == "path_outage":
            path = params.get("path")
            if not isinstance(path, str) or not 1 <= len(path) <= 16:
                raise ValueError("path_outage needs a 'path' name of 1 to 16 characters")
        else:  # fan_failure
            node = params.get("node", "stm32-rf")
            if not isinstance(node, str) or not 1 <= len(node) <= 64:
                raise ValueError("fan_failure 'node' must be a name of 1 to 64 characters")
            params["node"] = node
            params["delta_c"] = _bounded(params, "delta_c", 25.0, -50.0, 100.0)
            params["ramp_s"] = _bounded(params, "ramp_s", 30.0, 0.001, 3600.0)
        ev = ScenarioEvent(f"EVT-{next(self._ids):03d}", kind, float(t_start), None if duration is None else float(duration), params)
        with self._lock:
            self.events.append(ev)
        return ev

    def inject(self, kind: str, t_now: float, duration_s: float | None = 30.0, **params: Any) -> ScenarioEvent:
        return self._add(kind, t_now, duration_s, params)

    def clear(self, event_id: str) -> bool:
        with self._lock:
            for e in self.events:
                if e.id == event_id:
                    e.cleared = True
                    return True
        return False

    def active(self, t: float, kind: str | None = None) -> list[ScenarioEvent]:
        with self._lock:
            return [e for e in self.events if e.active(t) and (kind is None or e.kind == kind)]

    def describe(self, t: float) -> list[dict[str, Any]]:
        with self._lock:
            return [{**e.to_dict(), "active": e.active(t)} for e in self.events]

    # ------------------------------------------------------------------ environment effects
    def blockage_db(self, t: float) -> float:
        return float(sum(e.params.get("attenuation_db", 0.0) for e in self.active(t, "blockage")))

    def outaged_paths(self, t: float) -> set[str]:
        return {str(e.params["path"]) for e in self.active(t, "path_outage") if "path" in e.params}

    def temp_offset_c(self, t: float, node: str) -> float:
        total = 0.0
        for e in self.active(t, "fan_failure"):
            if e.params.get("node", "stm32-rf") == node:
                ramp = max(float(e.params.get("ramp_s", 30.0)), 1e-3)
                total += float(e.params.get("delta_c", 25.0)) * min(1.0, (t - e.t_start) / ramp)
        return total

    # ------------------------------------------------------------------ IQ rendering
    def _resolve(self, e: ScenarioEvent) -> int:
        ch = e.params["channel"]
        if ch == "active":
            ch = int(self.active_channel_fn()) if self.active_channel_fn else 0
            e.params["channel"] = ch  # pin: the jammer stays where it started
        return int(ch)

    def iq_layer(self, x: NDArray, t: float, fs: float, center_hz: float) -> NDArray:
        evs = self.active(t, "interferer")
        if not evs:
            return x
        out = np.asarray(x, dtype=np.complex128).copy()
        n, n0 = len(out), round(t * fs)
        plan = self.plan
        noise_dbm = NOISE_DENSITY_DBM_HZ + 10 * np.log10(plan.occupied_bw_hz)
        for e in evs:
            ch = self._resolve(e)
            off = plan.offset_hz(ch)
            p_dbm = noise_dbm + float(e.params["excess_db"])
            p = sig.dbm_to_power(p_dbm, self.dbfs_to_dbm)
            rng = np.random.default_rng((self.cfg.seed, int(e.id[4:]), int(t * 1000) & 0xFFFFFF))
            style = e.params["style"]
            if style == "wideband":
                out += sig.band_noise(n, fs, off, plan.occupied_bw_hz * 0.98, p, rng)
            elif style == "bursty":
                duty = 0.5
                out += sig.bursty_noise(n, fs, off, plan.occupied_bw_hz * 0.98, p / duty, duty, 0.010, rng, n0)
            elif style == "cw":
                out += sig.cw(n, fs, off + 30e3, p, n0)
            else:
                half = plan.occupied_bw_hz * 0.45
                out += sig.sweep(n, fs, off - half, off + half, 0.5, p, n0)
        return out
