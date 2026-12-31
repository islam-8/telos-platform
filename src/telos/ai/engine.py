"""AI decision engine: the closed-loop controller of the platform.

Every tick it fuses PHY, RAN, transport, node and fault state, runs the agents (anomaly detection, forecasting,
Bayesian link adaptation, channel selection, traffic engineering, frequency control), vets every proposal through the
guardrails, publishes actions on the control bus, explains each decision, and rolls back changes that degrade the
measured quality of experience (canary evaluation).
"""

from __future__ import annotations

import itertools
from typing import Any

from telos import models as m
from telos.ai.afc import AfcAgent
from telos.ai.amc_agent import BanditAmc
from telos.ai.anomaly import AnomalyEnsemble
from telos.ai.channel_select import ChannelSelector
from telos.ai.forecast import KalmanTrend
from telos.ai.guardrails import Canary, CanaryTracker, Guardrails, qoe
from telos.ai.traffic_eng import TrafficEngineer
from telos.bus.local import LocalBus
from telos.bus.topics import T
from telos.config import Config
from telos.log import get_logger
from telos.ran.abstraction import default_model
from telos.state import StateStore

log = get_logger("ai")


class AiEngine:
    def __init__(self, cfg: Config, bus: LocalBus, state: StateStore) -> None:
        self.cfg, self.bus, self.state = cfg, bus, state
        self.model = default_model()
        plan = cfg.phy.plan()
        names = [p.name for p in cfg.transport.paths]
        self.rf_path = next((p.name for p in cfg.transport.paths if p.kind == "rf"), cfg.transport.primary)
        self.base_delay = {p.name: p.delay_ms for p in cfg.transport.paths}
        ai = cfg.ai
        self.anomaly = AnomalyEnsemble(seed=ai.seed)
        self.kalman = KalmanTrend()
        self.bandit = BanditAmc(self.model, plan.link_fs, cfg.ran.bler_target, seed=ai.seed)
        self.selector = ChannelSelector(allowed=set(cfg.phy.allowed_channels) if cfg.phy.allowed_channels is not None else None)
        self.te = TrafficEngineer(names, cfg.transport.primary)
        self.afc = AfcAgent()
        self.guard = Guardrails(ai.guard, plan.count, names, cfg.phy.allowed_channels)
        self.canary = CanaryTracker(ai.guard.canary_s, ai.guard.rollback_goodput_drop)
        self.inbox = bus.inbox(T.ACK)
        self._act, self._dec = itertools.count(1), itertools.count(1)
        self._pending: dict[str, m.Decision] = {}
        self._qoe: list[float] = []
        self._last_tick: float | None = None
        self._last_probe_ts = -1.0
        self._ctx_sinr: float | None = None
        self._last_mcs: int | None = None
        self._last_mcs_dec = -1e9
        self._reject_logged: dict[str, float] = {}
        self.stats = {"actions": 0, "rejected": 0, "rollbacks": 0, "confirmed": 0}

    # ------------------------------------------------------------------ publishing helpers
    def _action(self, target: str, command: str, params: dict[str, Any], ttl: float, issued_by: str) -> m.Action:
        a = m.Action(ts=self._now, id=f"ACT-{next(self._act):05d}", target=target, command=command, params=params, ttl_s=ttl, issued_by=issued_by)
        self.bus.publish(T.action(target), a)
        self.stats["actions"] += 1
        return a

    def _decision(self, agent: str, kind: str, target: str, params: dict[str, Any], rationale: str, gain: float | None,
                  status: str, reason: str = "", features: dict[str, float] | None = None, did: str | None = None) -> m.Decision:
        d = m.Decision(
            ts=self._now, id=did or f"DEC-{next(self._dec):05d}", agent=agent, kind=kind, target=target, params=params,
            rationale=rationale, expected_gain=gain, status=status, reason=reason, features=features or {},
        )
        self.bus.publish(T.DECISION, d)
        return d

    def _propose(self, agent: str, kind: str, target: str, params: dict[str, Any], rationale: str, gain: float | None,
                 emergency: bool, features: dict[str, float], inverse: dict[str, Any] | None, channel: int | None = None) -> bool:
        verdict = self.guard.check(kind, params, self._now, emergency)
        if not verdict.ok:
            key = f"{kind}:{verdict.reason}"
            self.stats["rejected"] += 1
            if self._now - self._reject_logged.get(key, -1e9) > 30.0:
                self._reject_logged[key] = self._now
                self._decision(agent, kind, target, params, rationale, gain, "rejected", verdict.reason, features)
            return False
        self.guard.commit(kind, self._now)
        act = self._action(target, kind, params, ttl=15.0, issued_by=agent)
        dec = self._decision(agent, kind, target, params, rationale, gain, "pending", "", features)
        self._pending[act.id] = dec
        if inverse is not None:
            base = self._baseline()
            self.canary.start(Canary(dec.id, kind, agent, self._now, base, inverse, target, self._now + self.cfg.ai.guard.canary_s, channel))
        return True

    def _baseline(self) -> float:
        recent = self._qoe[-5:]
        return sum(recent) / len(recent) if recent else 1.0

    # ------------------------------------------------------------------ main loop
    def tick(self, now: float) -> None:
        self._now = now
        sp: m.SpectrumFrame | None = self.state.latest(T.SPECTRUM)
        link: m.LinkReport | None = self.state.latest(T.LINK)
        if sp is None or link is None:
            return
        probe: m.ProbeReport | None = self.state.latest(T.PROBE)
        net: m.NetKpi | None = self.state.latest(T.NETKPI)
        phy: m.PhyHealth | None = self.state.latest(T.PHY_HEALTH)
        dt = now - self._last_tick if self._last_tick is not None else self.cfg.tick_s
        self._last_tick = now
        self._handle_acks()
        if net is not None:
            q = qoe(net)
            self._qoe.append(q)
            del self._qoe[:-120]
            for c, rolled_back, post in self.canary.observe(now, q):
                self._finish_canary(c, rolled_back, post)
        ai = self.cfg.ai
        active = next((c for c in sp.channels if c.id == sp.active_channel), None)
        feats: dict[str, float | None] = {
            "sinr_db": link.sinr_db, "snr_probe_db": probe.snr_db if probe else None,
            "excess_db": active.excess_db if active else None, "fer": probe.fer if probe else None,
        }
        if net is not None:
            pa = net.paths.get(self.rf_path)
            feats.update(loss_a=pa.loss_ratio if pa else None, delay_a_ms=pa.mean_delay_ms if pa else None,
                         voice_mos=net.voice_mos, util_a=pa.utilization if pa else None)
        flat = {k: round(v, 3) for k, v in feats.items() if v is not None}
        if ai.anomaly:
            self.bus.publish(T.ANOMALY, self.anomaly.update(feats, now))
        self.kalman.update(link.sinr_db, max(dt, 1e-3))
        self.selector.observe(sp, now)
        if ai.amc:
            self._amc(link, probe, now, flat)
        if ai.channel:
            self._channel(sp, link, active, flat)
        if ai.traffic and net is not None:
            self._traffic(net, link, flat)
        if ai.afc:
            self._afc(sp, phy, flat)

    # ------------------------------------------------------------------ agents
    def _amc(self, link: m.LinkReport, probe: m.ProbeReport | None, now: float, flat: dict[str, float]) -> None:
        if probe is not None and probe.ts > self._last_probe_ts:
            self._last_probe_ts = probe.ts
            if probe.frames > 0 and self._ctx_sinr is not None:
                self.bandit.update(self._ctx_sinr, probe.mcs, probe.ok, probe.frames - probe.ok)
        mcs, info = self.bandit.select(link.sinr_db)
        self._ctx_sinr = link.sinr_db
        self._action("ran", "set_mcs", {"mcs": int(mcs)}, ttl=self.cfg.ran.ai_ttl_s, issued_by="amc-bandit")
        if mcs != self._last_mcs and now - self._last_mcs_dec >= 4.0:
            self._last_mcs_dec = now
            self._decision(
                "amc-bandit", "set_mcs", "ran", {"mcs": int(mcs)},
                f"Thompson sampling at SINR {link.sinr_db:.1f} dB: MCS {mcs} (model suggests {int(info['model_mcs'])}, posterior success {info['p_success']:.2f})",
                None, "applied", "", flat,
            )
        self._last_mcs = int(mcs)

    def _channel(self, sp: m.SpectrumFrame, link: m.LinkReport, active: m.ChannelStat | None, flat: dict[str, float]) -> None:
        if any(c.kind == "set_channel" for c in self.canary.active):
            return
        kinds = {c.id: c.interferer for c in sp.channels}
        prop = self.selector.decide(sp.active_channel, link.sinr_db, self._now, kinds)
        if prop is None:
            return
        self._propose(
            "channel-selector", "set_channel", "phy", {"channel": prop.channel},
            prop.rationale, prop.expected_gain_db, emergency=link.sinr_db < 6.0, features=flat,
            inverse={"channel": sp.active_channel}, channel=sp.active_channel,
        )

    def _traffic(self, net: m.NetKpi, link: m.LinkReport, flat: dict[str, float]) -> None:
        if any(c.kind == "set_path_weights" for c in self.canary.active):
            return
        plan = self.te.decide(net, link, self.rf_path, net.weights, self.base_delay)
        if plan is None:
            return
        self._propose(
            "traffic-engineer", "set_path_weights", "fabric", {"weights": plan.weights, "reason": plan.rationale, "emergency": plan.emergency},
            plan.rationale, plan.expected_gain, emergency=plan.emergency, features={**flat, **plan.detail},
            inverse={"weights": {c: dict(row) for c, row in net.weights.items()}},
        )

    def _afc(self, sp: m.SpectrumFrame, phy: m.PhyHealth | None, flat: dict[str, float]) -> None:
        applied = phy.ppm_applied if phy is not None else 0.0
        prop = self.afc.decide(sp.ppm_est, applied)
        if prop is None:
            return
        self._propose("afc", "set_ppm", "phy", {"ppm": prop.ppm}, prop.rationale, None, emergency=False, features=flat, inverse=None)

    # ------------------------------------------------------------------ feedback
    def _handle_acks(self) -> None:
        for _topic, ack in self.inbox.drain():
            dec = self._pending.pop(ack.action_id, None)
            if dec is None:
                continue
            status = "applied" if ack.ok else "rejected"
            self._decision(dec.agent, dec.kind, dec.target, dec.params, dec.rationale, dec.expected_gain, status,
                           ack.detail, dec.features, did=dec.id)

    def _finish_canary(self, c: Canary, rolled_back: bool, post: float) -> None:
        dec_id = c.decision_id
        if rolled_back:
            self.stats["rollbacks"] += 1
            if c.kind == "set_channel":
                sp = self.state.latest(T.SPECTRUM)
                if sp is not None:
                    self.selector.penalise(sp.active_channel, self._now)
                cmd, params = "set_channel", {"channel": c.inverse["channel"]}
            elif c.kind == "set_path_weights":
                cmd, params = "set_path_weights", {"weights": c.inverse["weights"], "emergency": True}
            else:
                return
            self._action(c.target, cmd, params, ttl=15.0, issued_by="guardrails")
            self._decision(c.agent, c.kind, c.target, params,
                           f"rollback: QoE fell from {c.baseline:.2f} to {post:.2f} after the change", None, "rolled_back",
                           "canary regression", {"qoe_before": round(c.baseline, 3), "qoe_after": round(post, 3)}, did=dec_id)
        else:
            self.stats["confirmed"] += 1
            self._decision(c.agent, c.kind, c.target, {}, f"confirmed: QoE {c.baseline:.2f} -> {post:.2f}", None, "confirmed", "",
                           {"qoe_before": round(c.baseline, 3), "qoe_after": round(post, 3)}, did=dec_id)
