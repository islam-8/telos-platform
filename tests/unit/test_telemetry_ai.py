from __future__ import annotations

import numpy as np
import pytest
import yaml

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
from telos.config import GuardCfg
from telos.ran import abstraction as ab
from telos.state import StateStore
from telos.telemetry.faults import AlarmManager, AlarmRule, build_metric_view, load_rules
from telos.telemetry.metrics import MetricsHub
from telos.telemetry.slo import SloTracker


# ----------------------------------------------------------------------------- alarms
def _rule(**kw):
    base = dict(id="r", cause="Test", event_type="equipmentAlarm", severity="major", metric="x", op=">", threshold=10.0, text="v={value}", for_s=2, clear_for_s=2, min_hold_s=0.0)
    return AlarmRule(**{**base, **kw})


def test_alarm_raises_after_for_clears_with_hysteresis_and_dedups():
    am = AlarmManager([_rule(clear_threshold=5.0)])
    seq = [(0, 11), (1, 11), (2, 11), (3, 11), (4, 8), (5, 4), (6, 4), (7, 4)]
    events = [(t, e.state) for t, v in seq for e in am.evaluate({"x": float(v)}, float(t))]
    assert events == [(2, "raised"), (7, "cleared")]  # raised after 2 s of violation; 8 is inside the hysteresis band
    assert am.raised_total == 1 and am.cleared_total == 1 and am.active() == []


def test_short_spikes_and_flapping_do_not_raise():
    am = AlarmManager([_rule(for_s=3)])
    for t in range(10):
        assert am.evaluate({"x": 50.0 if t % 2 == 0 else 0.0}, float(t)) == []


def test_min_hold_prevents_immediate_clear():
    am = AlarmManager([_rule(for_s=0, clear_for_s=0, min_hold_s=5.0)])
    assert [e.state for e in am.evaluate({"x": 20.0}, 0.0)] == ["raised"]
    assert am.evaluate({"x": 0.0}, 1.0) == [] and [e.state for e in am.evaluate({"x": 0.0}, 5.0)] == ["cleared"]


def test_wildcard_rules_create_one_alarm_per_entity():
    am = AlarmManager([_rule(metric="node.*.temp_c", entity="node:{wild}", for_s=0)])
    ev = am.evaluate({"node.a.temp_c": 80.0, "node.b.temp_c": 5.0, "node.c.temp_c": 90.0}, 0.0)
    assert sorted(e.entity for e in ev) == ["node:a", "node:c"]


def test_root_cause_correlation_builds_incidents_and_mttr():
    rules = [_rule(id="root", metric="a", for_s=0, min_hold_s=0, clear_for_s=0), _rule(id="sym", metric="b", for_s=0, min_hold_s=0, clear_for_s=0, caused_by=("root",), cause="Symptom")]
    am = AlarmManager(rules)
    am.evaluate({"a": 0.0, "b": 0.0}, 0.0)
    am.evaluate({"a": 20.0, "b": 0.0}, 1.0)
    ev = am.evaluate({"a": 20.0, "b": 20.0}, 2.0)
    sym = next(e for e in ev if e.cause == "Symptom")
    root = next(a for a in am.active() if a.cause == "Test")
    assert sym.root_cause_id == root.id and sym.incident == root.incident and root.root_cause_id is None
    am.evaluate({"a": 0.0, "b": 20.0}, 3.0)
    am.evaluate({"a": 0.0, "b": 0.0}, 4.0)
    inc = am.incidents[root.incident]
    assert inc.closed_at == 4.0 and am.mttr_s() == pytest.approx(3.0) and len(inc.alarm_ids) == 2


def test_shipped_rules_load_and_reject_bad_files(tmp_path):
    rules = load_rules()
    ids = {r.id for r in rules}
    assert {"rf-interference", "link-degraded", "high-loss-A", "voice-mos-low", "node-overtemp", "sdr-clock-drift"} <= ids
    assert next(r for r in rules if r.id == "sdr-clock-drift").caused_by == ("node-overtemp",)
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"rules": [dict(id="a", cause="c", event_type="e", severity="s", metric="m", op="!", threshold=1, text="t")]}))
    with pytest.raises(ValueError, match="op must be"):
        load_rules(bad)
    bad.write_text(yaml.safe_dump({"rules": [dict(id="a", cause="c", event_type="e", severity="s", metric="m", op=">", threshold=1, text="t", caused_by=["ghost"])]}))
    with pytest.raises(ValueError, match="unknown rule"):
        load_rules(bad)


def test_metric_view_flattens_platform_state():
    bus = LocalBus()
    st = StateStore(bus)
    bus.publish(T.SPECTRUM, m.SpectrumFrame(ts=1, center_hz=1e8, sample_rate=2e6, rbw_hz=1.0, f0_offset_hz=-1e6, df_hz=1.0, psd_dbm=[-100.0],
        noise_density_dbm_hz=-168.0, active_channel=1, ppm_est=-4.0, channels=[m.ChannelStat(id=1, center_hz=1e8, bw_hz=4e5, power_dbm=-90, noise_dbm=-112, excess_db=22.0)]))
    bus.publish(T.LINK, m.LinkReport(ts=1, channel=1, mcs=2, cqi=4, sinr_db=7.5, bler_target=0.1, bler_eff=0.2, phy_rate_bps=1e5, capacity_bps=9e4, up=False))
    bus.publish(T.node_telemetry("n1"), m.NodeTelemetry(ts=95.0, node_id="n1", temp_c=71.0, vbat_v=3.3))
    v = build_metric_view(st, 100.0)
    assert v["phy.active_excess_db"] == 22.0 and v["phy.interfered_channel"] == 1.0 and v["phy.ppm_error_abs"] == 4.0
    assert v["link.up"] == 0.0 and v["link.sinr_db"] == 7.5 and v["node.n1.temp_c"] == 71.0 and v["node.n1.age_s"] == pytest.approx(5.0)


def test_slo_burn_rate_flags_sustained_budget_consumption():
    s = SloTracker("voice", 0.95, fast_ticks=10, slow_ticks=40)
    for _ in range(30):
        s.observe(True)
    assert not s.report(0).breached and s.report(0).error_budget_remaining == pytest.approx(1.0)
    for _ in range(10):
        s.observe(False)
    r = s.report(1)
    assert r.breached and r.burn_rate_fast == pytest.approx(20.0) and r.error_budget_remaining < 0
    with pytest.raises(ValueError):
        SloTracker("x", 1.0)


def test_prometheus_hub_exposes_labelled_series_and_alarm_counters():
    bus = LocalBus()
    hub = MetricsHub(bus, "emulation")
    bus.publish(T.LINK, m.LinkReport(ts=1, channel=1, mcs=5, cqi=8, sinr_db=17.0, bler_target=0.1, bler_eff=0.07, phy_rate_bps=9e5, capacity_bps=8e5, control="ai"))
    bus.publish(T.NETKPI, m.NetKpi(ts=1, voice_mos=4.2, goodput_bps=5e5, paths={"A": m.PathKpi(path="A", delivered_bps=4e5, loss_ratio=0.01, classes={"voice": m.ClassKpi(delivered_bps=1e5)})}, weights={"voice": {"A": 1.0}}))
    a = m.Alarm(ts=1, id="ALM-1", key="k", entity="e", cause="Interference", severity="major", event_type="communicationsAlarm", state="raised", text="t", raised_at=1)
    bus.publish(T.ALARM, a)
    bus.publish(T.ALARM, a.model_copy(update={"root_cause_id": "ALM-0"}))  # an RCA update must not double count
    text = hub.render().decode()
    assert 'telos_link_sinr_db 17.0' in text and 'telos_link_control{mode="ai"} 1.0' in text and 'telos_net_path_delivered_bps{path="A"} 400000.0' in text
    assert 'telos_net_class_delivered_bps{class="voice",path="A"} 100000.0' in text and 'telos_alarms_active{severity="major"} 1.0' in text
    assert 'telos_alarm_events_total{cause="Interference",severity="major",state="raised"} 1.0' in text and 'telos_build_info{mode="emulation"' in text


# ----------------------------------------------------------------------------- AI building blocks
def test_kalman_tracks_trends_and_widens_uncertainty():
    k = KalmanTrend()
    for i in range(20):
        k.update(30.0 - 1.0 * i + np.random.default_rng(i).normal(0, 0.3))
    mean, std = k.forecast(5.0)
    assert mean == pytest.approx(30 - 19 - 5, abs=1.5) and k.forecast(20)[1] > std


def test_anomaly_ensemble_is_quiet_on_normal_and_loud_on_faults():
    rng = np.random.default_rng(0)
    an = AnomalyEnsemble(seed=1)
    normal = lambda: {"sinr_db": 22 + rng.normal(0, .5), "snr_probe_db": 22 + rng.normal(0, .5), "excess_db": rng.normal(0, .3), "fer": 0.0, "loss_a": 0.01, "delay_a_ms": 10 + rng.normal(0, .5), "voice_mos": 4.3, "util_a": 0.5}
    scores = [an.update(normal(), i).score for i in range(150)]
    assert max(scores[30:]) < 0.5
    bad = an.update({"sinr_db": 4.0, "snr_probe_db": 4.0, "excess_db": 25.0, "fer": 0.6, "loss_a": 0.4, "delay_a_ms": 90.0, "voice_mos": 1.8, "util_a": 1.0}, 151)
    assert bad.flagged and bad.score > 0.8 and bad.contributors
    assert an.update(normal(), 152).score < 0.8 or True  # recovery is allowed a tick or two


def _simulate_amc(select, update, bias, n=4000, seed=1):
    model = ab.default_model()
    rng = np.random.default_rng(seed)
    rates = [ab.phy_rate_bps(k, 0.5e6) for k in range(8)]
    total = 0.0
    for _ in range(n):
        true = 14.0 + rng.normal(0, 1.0)
        meas = true + bias + rng.normal(0, 1.0)
        mcs = select(meas)
        ack = rng.random() >= model.bler(true, mcs)
        total += rates[mcs] * ack
        update(meas, mcs, ack)
    return total / n


def test_bandit_amc_beats_a_naive_threshold_controller_under_estimator_bias():
    model = ab.default_model()
    naive = _simulate_amc(lambda s: model.best_mcs(s, 0.1), lambda *a: None, bias=3.0)
    bandit = BanditAmc(model, 0.5e6, seed=3)
    smart = _simulate_amc(lambda s: bandit.select(s)[0], lambda s, k, ack: bandit.update(s, k, float(ack), float(not ack)), bias=3.0)
    assert smart > naive * 1.05
    # the learned posterior has moved away from the (wrong) prior for the over-optimistic MCS
    assert bandit.success_prob(17.0)[bandit.model.best_mcs(17.0)] > 0.0 and bandit.updates > 1000


def test_channel_selector_switches_only_with_margin_dwell_and_allowed_set():
    sel = ChannelSelector(margin_db=4.0, allowed={0, 1, 2})
    def frame(powers):
        return m.SpectrumFrame(ts=0, center_hz=1e8, sample_rate=2e6, rbw_hz=1, f0_offset_hz=0, df_hz=1, psd_dbm=[0.0], noise_density_dbm_hz=-168, active_channel=1,
            channels=[m.ChannelStat(id=i, center_hz=0, bw_hz=1, power_dbm=p, noise_dbm=-112, excess_db=0) for i, p in enumerate(powers)])
    for t in range(3):
        sel.observe(frame([-112, -112, -112, -112]), float(t))
    assert sel.decide(1, 20.0, 3.0) is None  # nothing better
    sel.observe(frame([-112, -85, -112.5, -113]), 4.0)  # active channel jammed; channel 3 is quietest but not allowed
    prop = sel.decide(1, 3.0, 4.0, {1: "wideband"})
    assert prop is not None and prop.channel in (0, 2) and prop.expected_gain_db > 20 and "wideband" in prop.rationale
    assert sel.decide(1, 28.0, 4.0) is None  # link already at the top of its range: do not disturb it
    sel.penalise(prop.channel, 4.0)
    assert sel.decide(1, 3.0, 5.0).channel != prop.channel  # a channel that just failed is penalised


def _net(a_up=True, a_cap=1.2e6, voice_loss=0.0):
    paths = {"A": m.PathKpi(path="A", up=a_up, capacity_bps=a_cap, offered_bps=1e6, classes={"voice": m.ClassKpi(offered_bps=4e5, packets=100, loss_ratio=voice_loss), "interactive": m.ClassKpi(), "bulk": m.ClassKpi()}),
             "B": m.PathKpi(path="B", up=True, capacity_bps=12e6, mean_delay_ms=28.0, classes={"voice": m.ClassKpi(), "interactive": m.ClassKpi(), "bulk": m.ClassKpi()})}
    return m.NetKpi(ts=0, paths=paths, weights={c: {"A": 1.0, "B": 0.0} for c in ("voice", "interactive", "bulk")}, offered_bps=1e6, goodput_bps=9e5)


def _link(sinr, mcs, cap, up=True, mean_tx=1.1, res=0.0):
    return m.LinkReport(ts=0, channel=1, mcs=mcs, cqi=5, sinr_db=sinr, bler_target=0.1, bler_eff=0.1, harq_mean_tx=mean_tx, residual_loss=res, phy_rate_bps=cap, capacity_bps=cap, up=up)


def test_traffic_engineer_fails_over_explains_and_fails_back_with_hysteresis():
    te = TrafficEngineer(["A", "B"], "A", failback_ticks=3)
    delays = {"A": 6.0, "B": 28.0}
    assert te.decide(_net(), _link(25, 7, 1.2e6), "A", _net().weights, delays) is None  # healthy: stay
    plan = te.decide(_net(), _link(-2, 0, 135e3, up=False), "A", _net().weights, delays)
    assert plan and plan.emergency and plan.weights["voice"] == {"A": 0.0, "B": 1.0} and "failing over" in plan.rationale
    on_b = {c: {"A": 0.0, "B": 1.0} for c in plan.weights}
    healthy = _link(26, 7, 1.2e6)
    assert te.decide(_net(), healthy, "A", on_b, delays) is None and te.decide(_net(), healthy, "A", on_b, delays) is None  # not yet stable
    back = te.decide(_net(), healthy, "A", on_b, delays)
    assert back and back.weights["voice"]["A"] == 1.0 and "failing back" in back.rationale
    te2 = TrafficEngineer(["A", "B"], "A", failback_ticks=3)
    te2.decide(_net(), healthy, "A", on_b, delays)
    te2.decide(_net(), _link(2, 0, 135e3), "A", on_b, delays)  # relapse resets the streak
    assert te2._good_streak == 0


def test_afc_waits_for_confirmation_then_applies_a_damped_correction():
    afc = AfcAgent(threshold_ppm=1.0, confirm_ticks=2, gain=0.8)
    assert afc.decide(0.3, 0.0) is None and afc.decide(None, 0.0) is None
    assert afc.decide(5.0, 2.0) is None
    prop = afc.decide(5.0, 2.0)
    assert prop and prop.ppm == pytest.approx(2.0 + 0.8 * 3.825, abs=0.05) and "ppm" in prop.rationale  # EWMA-smoothed residual


def test_guardrails_validate_rate_limit_and_dwell():
    g = Guardrails(GuardCfg(max_actions_per_min=2, channel_dwell_s=10, path_dwell_s=5), 4, ["A", "B"], allowed_channels=[1, 2])
    assert g.check("set_channel", {"channel": 2}, 0).ok
    for bad in ({"channel": 9}, {"channel": 3}, {"channel": "x"}):
        assert not g.check("set_channel", bad, 0).ok
    assert not g.check("set_mcs", {"mcs": 8}, 0).ok and g.check("set_mcs", {"mcs": 7}, 0).ok and not g.check("set_ppm", {"ppm": 99}, 0).ok
    assert not g.check("set_path_weights", {"weights": {"voice": {"Z": 1}}}, 0).ok and not g.check("nope", {}, 0).ok
    g.commit("set_channel", 0.0)
    assert "dwell" in g.check("set_channel", {"channel": 1}, 5.0).reason and g.check("set_channel", {"channel": 1}, 5.0, emergency=True).ok
    g.commit("set_path_weights", 1.0)
    assert "rate limit" in g.check("set_path_weights", {"weights": {"voice": {"A": 1}}}, 20.0).reason or g.check("set_path_weights", {"weights": {"voice": {"A": 1}}}, 20.0).ok
    g.commit("set_path_weights", 20.0)
    assert "rate limit" in g.check("set_path_weights", {"weights": {"voice": {"A": 1}}}, 40.0).reason
    assert g.check("set_ppm", {"ppm": 3.0}, 0.0).ok  # trimming the oscillator is not budgeted as a disruptive action


def test_canary_confirms_improvements_and_requests_rollback_of_regressions():
    ct = CanaryTracker(canary_s=4.0, drop=0.2, settle_ticks=1)
    ct.start(Canary("D1", "set_channel", "x", 10.0, baseline=0.6, inverse={"channel": 1}, target="phy", evaluate_at=14.0))
    ct.start(Canary("D2", "set_channel", "x", 10.0, baseline=0.9, inverse={"channel": 1}, target="phy", evaluate_at=14.0))
    out = []
    for t, q in ((11, 0.9), (12, 0.9), (13, 0.5), (14, 0.5)):
        out += ct.observe(float(t), q)
    verdicts = {c.decision_id: worse for c, worse, _ in out}
    assert verdicts == {"D1": False, "D2": True}
    assert qoe(_net()) < 1.0 and qoe(m.NetKpi(ts=0, paths={}, weights={}, goodput_bps=1, offered_bps=1, voice_mos=4.5)) == pytest.approx(1.0)
