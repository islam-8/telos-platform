"""Fault management: X.733-style alarms with hysteresis, flap damping, de-duplication and root-cause correlation."""

from __future__ import annotations

import fnmatch
import itertools
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from telos import models as m
from telos.bus.topics import T
from telos.state import StateStore

DEFAULT_RULES = Path(__file__).with_name("default_rules.yaml")
Op = Literal[">", "<"]


@dataclass(frozen=True)
class AlarmRule:
    id: str
    cause: str
    event_type: str
    severity: str
    metric: str
    op: Op
    threshold: float
    text: str
    entity: str = "system"
    clear_threshold: float | None = None
    for_s: float = 0.0
    clear_for_s: float = 0.0
    min_hold_s: float = 4.0
    caused_by: tuple[str, ...] = ()

    @property
    def clear_at(self) -> float:
        return self.threshold if self.clear_threshold is None else self.clear_threshold

    def violated(self, v: float) -> bool:
        return v > self.threshold if self.op == ">" else v < self.threshold

    def recovered(self, v: float) -> bool:
        return v <= self.clear_at if self.op == ">" else v >= self.clear_at


def load_rules(path: str | Path | None = None) -> list[AlarmRule]:
    doc = yaml.safe_load(Path(path or DEFAULT_RULES).read_text(encoding="utf-8"))
    rules: list[AlarmRule] = []
    seen: set[str] = set()
    for raw in doc["rules"]:
        fields = dict(raw)
        fields["caused_by"] = tuple(fields.get("caused_by", ()))
        rule = AlarmRule(**fields)
        if rule.id in seen:
            raise ValueError(f"duplicate alarm rule id {rule.id!r}")
        if rule.op not in (">", "<"):
            raise ValueError(f"rule {rule.id}: op must be '>' or '<'")
        seen.add(rule.id)
        rules.append(rule)
    ids = {r.id for r in rules}
    for rule in rules:
        missing = set(rule.caused_by) - ids
        if missing:
            raise ValueError(f"rule {rule.id}: caused_by references unknown rule(s) {sorted(missing)}")
    return rules


class _Context(dict[str, Any]):
    """Template values for alarm entity/text strings; a value the caller did not provide renders as ``?``."""

    def __missing__(self, key: str) -> str:
        return "?"


@dataclass
class _Track:
    pending_since: float | None = None
    recovering_since: float | None = None
    active: m.Alarm | None = None
    rule_id: str = ""
    metric_key: str = ""
    raise_count: int = 0


@dataclass
class Incident:
    id: str
    root_alarm_id: str
    opened_at: float
    closed_at: float | None = None
    alarm_ids: set[str] = field(default_factory=set)

    @property
    def duration_s(self) -> float | None:
        return None if self.closed_at is None else self.closed_at - self.opened_at


MAX_INCIDENTS = 500


class AlarmManager:
    def __init__(self, rules: list[AlarmRule]) -> None:
        self.rules = {r.id: r for r in rules}
        self._tracks: dict[tuple[str, str], _Track] = {}
        self._ids = itertools.count(1)
        self._inc_ids = itertools.count(1)
        self.incidents: dict[str, Incident] = {}
        self.raised_total = 0
        self.cleared_total = 0
        self.history: list[m.Alarm] = []

    # ------------------------------------------------------------------ evaluation
    def evaluate(self, metrics: dict[str, float], now: float, context: dict[str, Any] | None = None) -> list[m.Alarm]:
        context = context or {}
        events: list[m.Alarm] = []
        for rule in self.rules.values():
            for key, wild in self._match(rule, metrics):
                events.extend(self._step(rule, key, wild, metrics[key], now, context))
        events.extend(self._correlate(now))
        latest: dict[str, m.Alarm] = {}
        for e in events:  # one event per alarm per evaluation: the final (correlated) state
            latest[e.id] = e
        events = list(latest.values())
        self.history.extend(events)
        del self.history[:-500]
        return events

    @staticmethod
    def _match(rule: AlarmRule, metrics: dict[str, float]) -> list[tuple[str, str]]:
        if "*" not in rule.metric:
            return [(rule.metric, "")] if rule.metric in metrics else []
        out = []
        for k in metrics:
            if fnmatch.fnmatchcase(k, rule.metric):
                head, _, tail = rule.metric.partition("*")
                out.append((k, k[len(head) : len(k) - len(tail)] if tail else k[len(head) :]))
        return out

    def _step(self, rule: AlarmRule, key: str, wild: str, value: float, now: float, ctx: dict[str, Any]) -> list[m.Alarm]:
        tr = self._tracks.setdefault((rule.id, key), _Track(rule_id=rule.id, metric_key=key))
        out: list[m.Alarm] = []
        if tr.active is None:
            if rule.violated(value):
                tr.pending_since = tr.pending_since if tr.pending_since is not None else now
                if now - tr.pending_since >= rule.for_s:
                    out.append(self._raise(rule, tr, key, wild, value, now, ctx))
            else:
                tr.pending_since = None
        else:
            held = now - tr.active.raised_at >= rule.min_hold_s
            if rule.recovered(value):
                tr.recovering_since = tr.recovering_since if tr.recovering_since is not None else now
                if held and now - tr.recovering_since >= rule.clear_for_s:
                    out.append(self._clear(tr, value, now))
            else:
                tr.recovering_since = None
                tr.active = tr.active.model_copy(update={"value": value, "ts": now})
        return out

    def _raise(self, rule: AlarmRule, tr: _Track, key: str, wild: str, value: float, now: float, ctx: dict[str, Any]) -> m.Alarm:
        entity = rule.entity.format_map(_Context({k: v for k, v in ctx.items() if isinstance(v, (str, int, float))}, wild=wild))
        tr.raise_count += 1
        alarm = m.Alarm(
            ts=now,
            id=f"ALM-{next(self._ids):05d}",
            key=f"{rule.id}|{entity}",
            entity=entity,
            cause=rule.cause,
            severity=rule.severity,
            event_type=rule.event_type,
            state="raised",
            text=rule.text.format_map(_Context(value=value, wild=wild)),
            raised_at=now,
            metric=key,
            value=value,
            threshold=rule.threshold,
        )
        tr.active = alarm
        tr.pending_since = None
        tr.recovering_since = None
        self.raised_total += 1
        return alarm

    def _clear(self, tr: _Track, value: float, now: float) -> m.Alarm:
        if tr.active is None:
            raise RuntimeError("internal error: clearing an alarm that is not active")
        cleared = tr.active.model_copy(update={"state": "cleared", "severity": "cleared", "ts": now, "value": value})
        tr.active = None
        tr.recovering_since = None
        self.cleared_total += 1
        return cleared

    # ------------------------------------------------------------------ root-cause analysis
    def active(self) -> list[m.Alarm]:
        return [t.active for t in self._tracks.values() if t.active is not None]

    def _correlate(self, now: float) -> list[m.Alarm]:
        """Mark symptoms (alarms explained by an active upstream cause) and group alarms into incidents."""
        events: list[m.Alarm] = []
        by_rule: dict[str, list[_Track]] = {}
        for t in self._tracks.values():
            if t.active is not None:
                by_rule.setdefault(t.rule_id, []).append(t)
        for tr in self._tracks.values():
            a = tr.active
            if a is None:
                continue
            rule = self.rules[tr.rule_id]
            root = None
            for up in rule.caused_by:
                if by_rule.get(up):
                    root = min(by_rule[up], key=lambda x: x.active.raised_at if x.active else now)  # earliest upstream
                    break
            root_id = root.active.id if root and root.active else None
            incident = a.incident
            if root_id is None:
                if incident is None:
                    iid = f"INC-{next(self._inc_ids):04d}"
                    self.incidents[iid] = Incident(iid, a.id, a.raised_at, alarm_ids={a.id})
                    incident = iid
            else:
                if root is None or root.active is None:
                    raise RuntimeError("internal error: a root cause must refer to an active alarm")
                incident = root.active.incident
                if incident is None:
                    iid = f"INC-{next(self._inc_ids):04d}"
                    self.incidents[iid] = Incident(iid, root.active.id, root.active.raised_at, alarm_ids={root.active.id})
                    root.active = root.active.model_copy(update={"incident": iid})
                    events.append(root.active)
                    incident = iid
            if incident is not None:
                self.incidents[incident].alarm_ids.add(a.id)
            if root_id != a.root_cause_id or incident != a.incident:
                tr.active = a.model_copy(update={"root_cause_id": root_id, "incident": incident, "ts": now})
                events.append(tr.active)
        live = {t.active.id for t in self._tracks.values() if t.active is not None}
        for inc in self.incidents.values():
            if inc.closed_at is None and not (inc.alarm_ids & live):
                inc.closed_at = now
        self._prune_incidents()
        return events

    def _prune_incidents(self) -> None:
        """Keep every open incident but only the newest closed ones, so a long-running process stays bounded."""
        excess = len(self.incidents) - MAX_INCIDENTS
        if excess <= 0:
            return
        closed = sorted((i for i in self.incidents.values() if i.closed_at is not None), key=lambda i: i.closed_at or 0.0)
        for inc in closed[:excess]:
            del self.incidents[inc.id]

    def mttr_s(self) -> float | None:
        done = [i.duration_s for i in self.incidents.values() if i.duration_s is not None]
        return sum(done) / len(done) if done else None


def build_metric_view(state: StateStore, now: float) -> dict[str, float]:
    """Flatten the latest platform state into the dotted metric namespace used by alarm rules."""
    v: dict[str, float] = {}
    sp = state.latest(T.SPECTRUM)
    if sp is not None:
        # interference seen by the link in the last few ticks (so a fast mitigation still leaves an alarm record)
        recent = [
            (next((c.excess_db for c in f.channels if c.id == f.active_channel), -99.0), f.active_channel)
            for f in state.history(T.SPECTRUM, 4)
        ]
        excess, channel = max(recent)
        v["phy.active_excess_db"] = excess
        v["phy.interfered_channel"] = float(channel)
        v["phy.noise_density_dbm_hz"] = sp.noise_density_dbm_hz
    ph = state.latest(T.PHY_HEALTH)
    if ph is not None:
        v["phy.device_connected"] = 1.0 if ph.connected else 0.0
        prev = state.history(T.PHY_HEALTH, 2)
        v["phy.overflow_rate"] = float(ph.overflows_total - prev[0].overflows_total) if len(prev) == 2 else 0.0
    if sp is not None and sp.ppm_est is not None:
        v["phy.ppm_error_abs"] = abs(sp.ppm_est)
    pr = state.latest(T.PROBE)
    if pr is not None:
        v["probe.fer"] = pr.fer
        if pr.snr_db is not None:
            v["probe.snr_db"] = pr.snr_db
    lk = state.latest(T.LINK)
    if lk is not None:
        v["link.sinr_db"] = lk.sinr_db
        v["link.up"] = 1.0 if lk.up else 0.0
        v["link.mcs"] = float(lk.mcs)
        v["link.bler_eff"] = lk.bler_eff
    nk = state.latest(T.NETKPI)
    if nk is not None:
        for name, p in nk.paths.items():
            v[f"net.paths.{name}.loss_ratio"] = p.loss_ratio
            v[f"net.paths.{name}.mean_delay_ms"] = p.mean_delay_ms
            v[f"net.paths.{name}.utilization"] = p.utilization
            v[f"net.paths.{name}.up"] = 1.0 if p.up else 0.0
        if nk.voice_mos is not None:
            v["net.voice_mos"] = nk.voice_mos
        v["net.goodput_bps"] = nk.goodput_bps
        v["net.loss_ratio"] = nk.loss_ratio
    for tlm in state.match(T.NODE_TLM_ALL).values():
        nid = tlm.node_id
        if tlm.temp_c is not None:
            v[f"node.{nid}.temp_c"] = tlm.temp_c
        if tlm.vbat_v is not None:
            v[f"node.{nid}.vbat_v"] = tlm.vbat_v
        v[f"node.{nid}.age_s"] = max(now - (tlm.ts or now), 0.0)
    core = state.latest(T.CORE5G)
    if core is not None:
        v["core5g.reachable"] = 1.0 if core.reachable else 0.0
    an = state.latest(T.ANOMALY)
    if an is not None:
        v["ai.anomaly_score"] = an.score
    slo = state.latest(T.SLO)
    if slo is not None:
        v["slo.voice.breached"] = 1.0 if slo.breached else 0.0
    return v
