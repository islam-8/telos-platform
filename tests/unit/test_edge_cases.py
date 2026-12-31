"""Boundary values: every limit is tested on both sides, so an off-by-one cannot slip through."""

from __future__ import annotations

import math

import numpy as np
import pytest

from telos.ai.guardrails import MAX_PPM, Canary, CanaryTracker, Guardrails
from telos.config import GuardCfg, TxCfg
from telos.dsp import fec, ofdm
from telos.plan import ChannelPlan
from telos.ran.abstraction import default_model
from telos.ran.amc import OllaAmc
from telos.safety import DUTY_WINDOW_S, TxDenied, TxInterlock
from telos.telemetry.slo import SloTracker


# --------------------------------------------------------------------------------- channel plan
def test_channel_plan_geometry_is_symmetric_and_bounded():
    plan = ChannelPlan(433.92e6, 2e6, 4, 500e3, 500e3)
    assert plan.occupied_bw_hz == 500e3 * 52 / 64 and plan.decimation == 4
    assert plan.offsets_hz() == [-750e3, -250e3, 250e3, 750e3]
    assert plan.channel_hz(0) == 433.92e6 - 750e3
    lo, hi = plan.edges_hz(3)
    assert lo == pytest.approx(433.92e6 + 750e3 - plan.occupied_bw_hz / 2) and hi - lo == pytest.approx(plan.occupied_bw_hz)
    for bad in (-1, 4):
        with pytest.raises(IndexError):
            plan.offset_hz(bad)
    assert ChannelPlan(0.0, 500e3, 1, 500e3, 500e3).offset_hz(0) == 0.0


def test_channel_plan_rejects_impossible_geometry_at_the_exact_limit():
    fs, link = 2e6, 500e3
    occupied = link * 52 / 64
    widest = (fs * 0.98 - occupied) / 3  # four channels that exactly fill 98 % of the capture
    ChannelPlan(0.0, fs, 4, widest * 0.999, link)
    with pytest.raises(ValueError, match="does not fit"):
        ChannelPlan(0.0, fs, 4, widest * 1.001, link)
    with pytest.raises(ValueError, match="integer"):
        ChannelPlan(0.0, 2e6, 1, 500e3, 3e6)
    with pytest.raises(ValueError, match="at least one"):
        ChannelPlan(0.0, 2e6, 0, 500e3, 500e3)


def test_channel_plan_accepts_the_exact_limit_and_is_immutable():
    plan = ChannelPlan(0.0, 2e6, 2, 1_553_750.0, 500e3)  # span is exactly 98 % of the capture
    with pytest.raises(AttributeError):
        plan.count = 3  # type: ignore[misc]


# --------------------------------------------------------------------------------- interlock
def _il(tmp_path, clock, **kw):
    params = dict(enabled=True, gain_db=0.0, max_gain_db=10.0, attenuation_db=50.0, max_burst_s=0.25, max_duty_cycle=0.1,
                  allowlist_hz=[(433.0e6, 434.0e6)], audit_log=str(tmp_path / "a.jsonl"))
    params.update(kw)
    return TxInterlock(TxCfg(**params), env={"TELOS_ALLOW_TX": "1"}, clock=clock)


def test_interlock_limits_are_inclusive_and_nothing_beyond_them_passes(tmp_path):
    t = [0.0]
    il = _il(tmp_path, lambda: t[0])
    il.check(433.5e6, 1.0e6, 10.0, 0.25)  # band edges, gain ceiling and burst length exactly at the limit
    for args in ((433.5e6, 1.000002e6, 10.0, 0.01), (433.5e6 + 2, 1.0e6, 10.0, 0.01), (433.5e6 - 2, 1.0e6, 10.0, 0.01),
                 (433.5e6, 0.5e6, 10.000001, 0.01), (433.5e6, 0.5e6, 0.0, 0.250001)):
        t[0] += 100.0
        with pytest.raises(TxDenied):
            il.check(*args)
    with pytest.raises(TxDenied, match="conducted"):
        t[0] += 100.0
        _il(tmp_path, lambda: t[0], attenuation_db=49.9).check(433.5e6, 0.5e6, 0.0, 0.01)
    with pytest.raises(TxDenied, match="conducted"):
        _il(tmp_path, lambda: t[0], conducted_only=False).check(433.5e6, 0.5e6, 0.0, 0.01)
    _il(tmp_path, lambda: t[0], conducted_only=False, attenuation_db=0.0, licensed_ack="EG-LIC-1").check(433.5e6, 0.5e6, 0.0, 0.01)


def test_duty_cycle_window_slides_exactly(tmp_path):
    t = [1000.0]
    il = _il(tmp_path, lambda: t[0], max_duty_cycle=0.05, max_burst_s=0.25)
    il.check(433.5e6, 0.5e6, 0.0, 0.25)
    il.check(433.5e6, 0.5e6, 0.0, 0.25)  # exactly 0.5 s of 10 s = 5 %
    with pytest.raises(TxDenied, match="duty"):
        il.check(433.5e6, 0.5e6, 0.0, 0.01)
    t[0] += DUTY_WINDOW_S  # exactly one window later the old bursts still count
    with pytest.raises(TxDenied, match="duty"):
        il.check(433.5e6, 0.5e6, 0.0, 0.01)
    t[0] += 0.001
    il.check(433.5e6, 0.5e6, 0.0, 0.25)


def test_interlock_names_the_reason_for_nonsensical_frequencies_even_with_a_wide_allow_list(tmp_path):
    il = _il(tmp_path, lambda: 0.0, allowlist_hz=[(-1e9, 1e9)])
    for center, bandwidth in ((0.0, 0.5e6), (-1.0, 0.5e6), (1.0e6, 0.0), (1.0e6, -1.0)):
        with pytest.raises(TxDenied, match="finite, with a positive"):
            il.check(center, bandwidth, 0.0, 0.01)
    il.check(1.0, 0.5e6, 0.0, 0.01)  # the smallest positive frequency is not nonsense


def test_interlock_refuses_when_disabled_or_unarmed(tmp_path):
    disabled = TxInterlock(TxCfg(audit_log=str(tmp_path / "a.jsonl")), env={"TELOS_ALLOW_TX": "1"})
    assert not disabled.armed
    with pytest.raises(TxDenied, match="disabled"):
        disabled.check(433.5e6, 0.5e6, 0.0, 0.01)
    cfg = TxCfg(enabled=True, gain_db=0, max_gain_db=1, attenuation_db=60, audit_log=str(tmp_path / "a.jsonl"))
    for env in ({}, {"TELOS_ALLOW_TX": "0"}, {"TELOS_ALLOW_TX": "true"}):
        il = TxInterlock(cfg, env=env)
        assert not il.armed
        with pytest.raises(TxDenied, match="TELOS_ALLOW_TX"):
            il.check(433.67e6, 0.5e6, 0.0, 0.01)
    st = TxInterlock(cfg, env={}).status()
    assert st["configured"] and not st["armed"] and not st["env_key_present"] and st["allowlist_hz"] == [[433.05e6, 434.79e6]]


# --------------------------------------------------------------------------------- guardrails and canary
def test_guardrail_rate_limit_and_dwell_times_at_the_boundaries():
    g = Guardrails(GuardCfg(max_actions_per_min=2, channel_dwell_s=10.0, path_dwell_s=5.0), 4, ["A", "B"])
    assert g.check("set_channel", {"channel": 3}, 0.0).ok
    g.commit("set_channel", 0.0)
    assert not g.check("set_channel", {"channel": 2}, 9.999).ok and g.check("set_channel", {"channel": 2}, 10.0).ok
    weights = {"weights": {"voice": {"A": 1.0, "B": 0.0}}}
    assert g.check("set_path_weights", weights, 10.0).ok
    g.commit("set_path_weights", 10.0)
    limited = g.check("set_channel", {"channel": 2}, 20.0)
    assert not limited.ok and "rate limit" in limited.reason
    assert g.check("set_ppm", {"ppm": 1.0}, 20.0).ok  # frequency trims are not disruptive
    assert g.check("set_channel", {"channel": 2}, 20.0, emergency=True).ok  # emergencies skip dwell and rate limits
    assert g.check("set_channel", {"channel": 2}, 60.0).ok is False and g.check("set_channel", {"channel": 2}, 60.001).ok
    assert g.rejections["set_channel"] >= 2
    assert g.check("set_mcs", {"mcs": 0}, 0.0).ok and g.check("set_mcs", {"mcs": ofdm.N_MCS - 1}, 0.0).ok
    for bad in (-1, ofdm.N_MCS):
        assert not g.check("set_mcs", {"mcs": bad}, 0.0).ok
    assert g.check("set_ppm", {"ppm": MAX_PPM}, 100.0).ok and g.check("set_ppm", {"ppm": -MAX_PPM}, 200.0).ok
    assert not g.check("set_ppm", {"ppm": MAX_PPM + 0.001}, 300.0).ok
    assert not g.check("set_channel", {"channel": 4}, 400.0).ok and not g.check("set_channel", {"channel": -1}, 400.0).ok
    for w in ({"voice": {"A": 0.0, "B": 0.0}}, {"voice": {"C": 1.0}}, {"voice": {"A": -0.1, "B": 1.0}}, {}):
        assert not g.check("set_path_weights", {"weights": w}, 500.0).ok, w
    restricted = Guardrails(GuardCfg(), 4, ["A"], allowed_channels=[1])
    assert restricted.check("set_channel", {"channel": 1}, 0.0).ok
    assert "permitted" in restricted.check("set_channel", {"channel": 2}, 0.0).reason


def test_canary_rolls_back_only_for_a_real_degradation():
    def run(baseline, samples):
        tr = CanaryTracker(canary_s=float(len(samples)), drop=0.3, settle_ticks=2)
        tr.start(Canary("d", "set_channel", "a", 0.0, baseline, {}, "phy", float(len(samples))))
        out = []
        for i, q in enumerate(samples, start=1):
            out += tr.observe(float(i), q)
        assert not tr.active and len(out) == 1
        return out[0]

    _, worse, post = run(1.0, [0.0, 0.0, 0.5, 0.5])  # the two settling samples are ignored
    assert worse and post == 0.5
    assert not run(1.0, [0.0, 0.0, 0.71, 0.71])[1]  # just inside the allowed drop
    assert run(1.0, [0.0, 0.0, 0.69, 0.69])[1]
    assert not run(0.1, [0.0, 0.0, 0.06, 0.06])[1]  # 40 % relative but below the 0.05 absolute floor
    assert run(0.2, [0.0, 0.0, 0.1, 0.1])[1]
    assert run(1.0, [0.2, 0.2])[2] == pytest.approx(0.2)  # too few samples: use what there is
    tr = CanaryTracker(5.0, 0.3)
    tr.start(Canary("d", "k", "a", 10.0, 1.0, {}, "phy", 15.0))
    assert tr.observe(10.0, 0.0) == [] and tr.active[0].samples == []  # the application instant is not a sample


# --------------------------------------------------------------------------------- link adaptation and SLOs
def test_olla_steps_offsets_and_hysteresis():
    model = default_model()
    olla = OllaAmc(model, bler_target=0.1, step_db=0.9, initial_mcs=0, max_offset_db=2.0)
    assert olla.step_down == 0.9 and olla.step_up == pytest.approx(0.1)
    olla.feedback(True)
    assert olla.offset_db == pytest.approx(0.1)
    olla.feedback(False)
    assert olla.offset_db == pytest.approx(-0.8)
    for _ in range(10):
        olla.feedback(False)
    assert olla.offset_db == -2.0
    for _ in range(100):
        olla.feedback(True)
    assert olla.offset_db == 2.0
    flat = OllaAmc(model, initial_mcs=0, hysteresis_db=1.5)
    assert flat.select(-50.0) == 0 and flat.select(60.0) == ofdm.N_MCS - 1 and flat.select(-50.0) == 0  # down is immediate
    held = flat.mcs
    assert flat.select(float("nan")) == held
    # just above the threshold of the next MCS: hysteresis holds the current one
    threshold = next(s for s in np.arange(-5, 30, 0.01) if model.best_mcs(float(s), 0.1) >= 3)
    cautious = OllaAmc(model, initial_mcs=2, hysteresis_db=0.5)
    assert cautious.select(float(threshold) + 0.1) == 2
    assert cautious.select(float(threshold) + 1.0) >= 3


def test_slo_burn_rates_budget_and_breach_condition():
    with pytest.raises(ValueError):
        SloTracker("x", 0.0)
    with pytest.raises(ValueError):
        SloTracker("x", 1.0)
    slo = SloTracker("voice", 0.9, fast_ticks=5, slow_ticks=20, fast_burn=6.0, slow_burn=3.0)
    empty = slo.report(0.0)
    assert empty.sli == 1.0 and empty.error_budget_remaining == 1.0 and empty.burn_rate_fast == 0.0 and not empty.breached
    for _ in range(20):
        slo.observe(True)
    for _ in range(3):
        slo.observe(False)
    r = slo.report(1.0)
    assert r.sli == pytest.approx(17 / 20) and r.burn_rate_fast == pytest.approx(6.0) and r.burn_rate_slow == pytest.approx(1.5)
    assert r.error_budget_remaining == pytest.approx(-0.5) and not r.breached
    for _ in range(4):
        slo.observe(False)
    r = slo.report(2.0)
    assert r.burn_rate_fast == pytest.approx(10.0) and r.burn_rate_slow == pytest.approx(3.5) and r.breached
    for _ in range(20):
        slo.observe(False)
    assert slo.report(3.0).error_budget_remaining == -1.0  # floored


# --------------------------------------------------------------------------------- codec and modem edges
def test_payload_length_limits_of_the_modem():
    for size in (1, 4095):
        payload = bytes(range(256)) * 16
        frame = ofdm.build_frame(payload[:size], 7)
        assert len(frame) == ofdm.frame_samples(size, 7)
    for size in (0, 4096):
        with pytest.raises(ValueError):
            ofdm.build_frame(bytes(size), 0)
    for mcs in (-1, ofdm.N_MCS):
        with pytest.raises(ValueError):
            ofdm.build_frame(b"x", mcs)
    pl = b"\x00" * 300 + b"\xff" * 300
    assert ofdm.receive(np.concatenate([np.zeros(50), ofdm.build_frame(pl, 4), np.zeros(50)]), 1e6).payload == pl


def test_scrambler_period_and_crc_known_answers():
    s = fec.scrambler(254)
    assert np.array_equal(s[:127], s[127:]) and s[:127].sum() == 64  # maximal-length sequence: 64 ones, 63 zeros
    assert fec.crc32_le(b"123456789") == (0xCBF43926).to_bytes(4, "little")
    assert list(fec.bytes_to_bits(b"\x01\x80")) == [1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1]
    assert fec.bits_to_bytes(np.array([1, 0, 1], np.uint8)) == b"\x05"
    assert math.isclose(ofdm.phy_rate_bps(0, 500e3), 24 * 500e3 / 80)


def test_puncturing_keeps_exactly_the_standard_positions():
    """Round trips cannot see a wrong pattern (both ends change together), so the positions are pinned here."""
    index = np.arange(12, dtype=np.uint8)
    assert list(fec.puncture(index, (1, 2))) == list(range(12))
    assert list(fec.puncture(index, (2, 3))) == [0, 1, 2, 4, 5, 6, 8, 9, 10]
    assert list(fec.puncture(index, (3, 4))) == [0, 1, 2, 5, 6, 7, 8, 11]


@pytest.mark.parametrize(
    "ncbps,nbpsc,head",
    [
        (48, 1, [0, 3, 6, 9, 12, 15, 18, 21]),
        (96, 2, [0, 6, 12, 18, 24, 30, 36, 42]),
        (192, 4, [0, 13, 24, 37, 48, 61, 72, 85]),
        (288, 6, [0, 20, 37, 54, 74, 91, 108, 128]),
    ],
)
def test_interleaver_matches_the_ieee_802_11_permutation(ncbps, nbpsc, head):
    perm = fec.interleaver_permutation(ncbps, nbpsc)
    assert [int(v) for v in perm[:8]] == head
    assert sorted(int(v) for v in perm) == list(range(ncbps))


def test_external_commands_have_a_bounded_default_timeout():
    from telos.transport.runner import Runner

    assert Runner().timeout_s == 10.0 and not Runner().dry_run


# --------------------------------------------------------------------------------- SDN controller and SLO policy
class _Recorder:
    name = "recorder"

    def __init__(self):
        self.applied = []

    def apply_weights(self, weights):
        self.applied.append(weights)


def test_controller_initial_state_validation_and_bounded_history():
    from telos.transport.controller import SdnController

    with pytest.raises(ValueError, match="primary"):
        SdnController(["A", "B"], "Z", _Recorder())
    ctl = SdnController(["A", "B"], "A", _Recorder(), min_dwell_s=0.0)
    assert all(row == {"A": 1.0, "B": 0.0} for row in ctl.weights.values())
    assert ctl.validate({"voice": {"B": 3.0}})["voice"] == {"A": 0.0, "B": 1.0}  # an unnamed path gets no share
    for bad in ({}, [], None, "x"):
        with pytest.raises(ValueError, match="non-empty mapping"):
            ctl.validate(bad)  # type: ignore[arg-type]
    assert ctl.pin("voice", "B", now=1.0) == (True, "applied")
    assert ctl.pin("voice", "B", now=2.0) == (True, "no change")
    for i in range(450):
        ctl.pin_all("A" if i % 2 else "B", now=10.0 + i)
    assert ctl.history.maxlen == 200 and len(ctl.history) == 200


def test_slo_default_policy_and_strict_breach_threshold():
    slo = SloTracker("voice", 0.99)
    assert (slo.fast_ticks, slo.fast_burn, slo.slow_burn) == (30, 6.0, 3.0)
    for _ in range(400):
        slo.observe(True)
    assert slo._good.maxlen == 180 and len(slo._good) == 180
    exact = SloTracker("x", 0.5, fast_ticks=2, slow_ticks=4, fast_burn=2.0, slow_burn=1.0)
    for good in (False, False, False, False):
        exact.observe(good)
    r = exact.report(0.0)
    assert r.burn_rate_fast == 2.0 and r.burn_rate_slow == 2.0 and not r.breached  # equal to the threshold is not above it


# --------------------------------------------------------------------------------- policy defaults and exact boundaries
def test_link_adaptation_defaults_and_step_up_at_the_exact_target():
    olla = OllaAmc(default_model())
    assert (olla.target, olla.step_down, olla.mcs, olla.hyst, olla.max_offset) == (0.1, 0.4, 2, 0.3, 12.0)

    class ExactlyOnTarget:
        def best_mcs(self, eff, target):
            return 3

        def bler(self, sinr, mcs):
            return 0.1

    assert OllaAmc(ExactlyOnTarget(), bler_target=0.1).select(10.0) == 3  # "at the target" is good enough


def test_guardrail_dwell_applies_to_any_positive_value_and_rejections_are_counted_once():
    g = Guardrails(GuardCfg(channel_dwell_s=0.5), 4, ["A"])
    assert g.check("set_channel", {"channel": 0}, 0.0).ok  # channel 0 is a valid channel
    g.commit("set_channel", 0.0)
    assert not g.check("set_channel", {"channel": 0}, 0.25).ok and g.check("set_channel", {"channel": 0}, 0.5).ok
    assert g.rejections == {"set_channel": 1}
    g.commit("set_ppm", 10.0)
    assert not g.check("set_ppm", {"ppm": 1.0}, 11.999).ok and g.check("set_ppm", {"ppm": 1.0}, 12.0).ok
    assert g.rejections == {"set_channel": 1, "set_ppm": 1}


def test_quality_of_experience_score():
    from telos.ai.guardrails import qoe
    from telos.models import NetKpi

    def net(offered, goodput, mos):
        return NetKpi(paths={}, weights={}, offered_bps=offered, goodput_bps=goodput, voice_mos=mos)

    assert qoe(net(0, 0, None)) == 1.0 and qoe(net(100, 50, None)) == 0.5 and qoe(net(100, 200, None)) == 1.0
    assert qoe(net(100, 100, 4.5)) == 1.0 and qoe(net(100, 100, 1.0)) == 0.5 and qoe(net(100, 100, 2.75)) == pytest.approx(0.75)
    assert qoe(net(100, 100, 5.0)) == 1.0 and qoe(net(100, 100, 0.0)) == 0.5


def test_serial_frames_need_the_start_delimiter_and_default_to_no_timestamp():
    from telos.hal import serialnode

    line = serialnode.encode_tlm("n", 1, 2.0, 30.0, 3.3, None)
    assert serialnode.parse_tlm(line).ts == 0.0
    for bad in ("X" + line[1:], line[1:], line.replace("*", "#")):
        with pytest.raises(serialnode.FrameError):
            serialnode.parse_tlm(bad)


def test_the_serial_reader_uses_a_real_port_and_reports_its_connection_state():
    import os
    import threading
    import time

    from telos.hal import serialnode

    master, slave = os.openpty()
    got = []
    reader = serialnode.SerialNodeReader(os.ttyname(slave), 115200, got.append, lambda s: None, node_id="pty")
    reader.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not got:
            os.write(master, (serialnode.encode_tlm("pty", 9, 1.0, 20.0, 3.3, None) + "\n").encode())
            time.sleep(0.1)
        assert got and got[0].seq == 9 and reader.connected
    finally:
        reader.stop()
        os.close(master)
        os.close(slave)
    assert not reader.connected and threading.active_count() >= 1


def test_a_port_that_fails_on_every_read_is_retried_with_back_off_not_in_a_busy_loop():
    import time

    from telos.hal import serialnode

    opens, timeouts = [], []

    class Broken:
        def readline(self):
            raise OSError("input/output error")

        def close(self):
            return None

    def factory(port, baud, timeout):
        opens.append(time.monotonic())
        timeouts.append(timeout)
        return Broken()

    reader = serialnode.SerialNodeReader("/dev/x", 9600, lambda t: None, lambda s: None, node_id="x", serial_factory=factory)
    reader.start()
    time.sleep(1.5)
    reader.stop()
    assert 1 <= len(opens) <= 2 and set(timeouts) == {1.0}


def test_serial_port_reconnect_back_off_schedule_is_exact(monkeypatch):
    """Doubling from 1 s, capped at 30 s, reset only by a good frame. Waits are recorded, not slept."""
    from telos.hal import serialnode

    good = (serialnode.encode_tlm("n", 1, 1.0, 20.0, 3.3, None) + "\n").encode()

    class Port:
        def __init__(self, lines):
            self.lines = list(lines)

        def readline(self):
            if self.lines:
                return self.lines.pop(0)
            raise OSError("unplugged")

        def close(self):
            return None

    plan = [None] * 7 + [Port([good]), Port([b"noise\n"])]  # seven failed opens, a healthy session, a broken one

    def factory(port, baud, timeout):
        item = plan.pop(0)
        if item is None:
            raise OSError("no such device")
        return item

    class RecordingStop:
        def __init__(self):
            self.waits = []

        def is_set(self):
            return not plan and len(self.waits) >= 9

        def wait(self, seconds):
            self.waits.append(seconds)
            return False

    reader = serialnode.SerialNodeReader("/dev/x", 9600, lambda t: None, node_id="n", serial_factory=factory)
    stop = RecordingStop()
    reader._stop = stop  # type: ignore[assignment]
    reader._run()
    assert stop.waits == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 1.0, 2.0]
    assert reader.frames_ok == 1 and reader.frames_bad == 1

    import serial

    seen = {}
    monkeypatch.setattr(serial, "Serial", lambda port, baud, **kw: seen.update(port=port, baud=baud, **kw))
    serialnode.SerialNodeReader("/dev/ttyACM7", 57600, lambda t: None)._open()
    assert seen == {"port": "/dev/ttyACM7", "baud": 57600, "timeout": 1.0}  # reads return at least once a second


# --------------------------------------------------------------------------------- calibration maths with known impairments
def test_gain_offset_lookup_interpolates_and_averages():
    from telos.dsp.calibration import RxCalibration

    cal = RxCalibration(gain_offsets_db={"10": -40.0, "30": -60.0})
    assert cal.offset_db(20.0, -70.0) == -50.0 and cal.offset_db(5.0, -70.0) == -40.0 and cal.offset_db(99.0, -70.0) == -60.0
    assert cal.offset_db(None, -70.0) == -50.0
    assert RxCalibration().offset_db(20.0, -70.0) == -70.0 and RxCalibration().offset_db(None, -70.0) == -70.0


def test_dc_and_iq_correction_apply_the_stored_matrix():
    from telos.dsp.calibration import RxCalibration

    x = np.array([1.0 + 2.0j, -0.5 + 0.25j], np.complex64)
    assert np.allclose(RxCalibration().apply(x), x)
    dc = RxCalibration(dc_real=0.5, dc_imag=-1.0).apply(x)
    assert np.allclose(dc, [0.5 + 3.0j, -1.0 + 1.25j])
    mixed = RxCalibration(iq_matrix=(2.0, 3.0, 5.0, 7.0)).apply(x)
    assert np.allclose(mixed, [(2 + 6) + 1j * (5 + 14), (-1 + 0.75) + 1j * (-2.5 + 1.75)])


def test_iq_imbalance_estimate_recovers_a_known_impairment_even_with_dc():
    from telos.dsp import calibration, channel

    rng = np.random.default_rng(4)
    clean = (rng.standard_normal(200_000) + 1j * rng.standard_normal(200_000)) * 0.1
    bad = channel.iq_imbalance(clean, gain_db=1.5, phase_deg=4.0) + (0.3 - 0.2j)
    matrix, gain_db, phase_deg = calibration.estimate_iq_imbalance(bad)
    assert gain_db == pytest.approx(1.5, abs=0.05) and phase_deg == pytest.approx(4.0, abs=0.2)
    fixed = calibration.RxCalibration(dc_real=0.3, dc_imag=-0.2, iq_matrix=matrix).apply(bad)
    i, q = fixed.real.astype(float), fixed.imag.astype(float)
    assert np.var(q) / np.var(i) == pytest.approx(1.0, abs=0.01) and abs(np.mean(i * q) / np.var(i)) < 0.01
    assert calibration.estimate_dc(bad) == pytest.approx(0.3 - 0.2j, abs=0.005)


def test_image_rejection_matches_the_injected_image_level():
    from telos.dsp import calibration

    fs, n = 1.0e6, 4096
    k = 400
    t = np.arange(n)
    for tone_bin in (k, 0 + 3):
        x = np.exp(2j * np.pi * tone_bin * t / n) + 0.1 * np.exp(-2j * np.pi * tone_bin * t / n)
        if tone_bin == k:
            assert calibration.image_rejection_db(x, tone_bin * fs / n, fs) == pytest.approx(-20.0, abs=0.1)
    edge = np.exp(2j * np.pi * 2 * t / n)  # a tone two bins from DC: the window around it must be clipped at zero
    assert math.isfinite(calibration.image_rejection_db(edge, 2 * fs / n, fs))


def test_tone_estimator_measures_frequency_power_and_ppm_precisely():
    from telos.dsp import calibration

    fs, n = 2.0e6, 65536
    t = np.arange(n) / fs
    for f, amp in ((123_456.7, 0.5), (-250_013.2, 0.01), (0.0, 0.2), (999_990.0, 0.3)):
        freq, power = calibration.estimate_tone(amp * np.exp(2j * np.pi * f * t), fs, f, 5e3)
        assert freq == pytest.approx(f, abs=2.0) and power == pytest.approx(20 * np.log10(amp), abs=0.05), f
    with pytest.raises(ValueError, match="no FFT bins"):
        calibration.estimate_tone(np.ones(1024, complex), fs, 0.0, 100.0)
    measured = 100_000.0 - 433.92e6 * 2.0e-6  # oscillator 2 ppm fast: the tone appears lower
    x = np.exp(2j * np.pi * measured * t)
    assert calibration.estimate_ppm(x, fs, 433.92e6, 433.92e6 + 100_000.0) == pytest.approx(2.0, abs=0.005)
    assert calibration.gain_offset_from_tone(0.1 * np.exp(2j * np.pi * 100e3 * t), fs, 100e3, -50.0) == pytest.approx(-30.0, abs=0.05)
    assert calibration.measure_noise_floor_dbfs(np.full(100, 3.0 + 1.0j)) <= -290  # pure DC has no noise


# --------------------------------------------------------------------------------- SigMF
def test_sigmf_full_scale_rounding_metadata_and_errors(tmp_path):
    from telos.hal import sigmf

    x = np.array([1.0 + 1.0j, -1.0 - 1.0j, 0.0j, 0.5 - 0.5j], np.complex64)
    for dt, tol in (("cu8", 1 / 127), ("ci8", 1 / 127), ("ci16_le", 1 / 32767), ("cf32_le", 0.0)):
        sigmf.write(tmp_path / dt, x, 1e6, 1e8, dt)
        ds = sigmf.open_dataset(tmp_path / dt)
        err = ds.read(0, 4) - x  # +1.0 has no exact integer code: each component may clip by one step
        assert max(np.max(np.abs(err.real)), np.max(np.abs(err.imag))) <= tol + 1e-7, dt
        assert ds.n_samples == 4 and ds.duration_s == pytest.approx(4e-6) and ds.center_hz == 1e8
        ds.close()
    assert np.frombuffer((tmp_path / "cu8.sigmf-data").read_bytes(), np.uint8)[:4].tolist() == [255, 255, 0, 0]
    sigmf.write(tmp_path / "app", x, 1e6, 1e8, "cu8")
    sigmf.write(tmp_path / "app", x, 1e6, 1e8, "cu8", append=True)
    assert sigmf.open_dataset(tmp_path / "app").n_samples == 8
    sigmf.write(tmp_path / "app", x, 1e6, 1e8, "cu8")  # without append the recording is replaced
    assert sigmf.open_dataset(tmp_path / "app").n_samples == 4
    with pytest.raises(sigmf.SigmfError, match="cannot read"):
        sigmf.open_dataset(tmp_path / "nothing-here")


def test_measurement_windows_exclude_neighbouring_spurs():
    from telos.dsp import calibration

    n, k, fs = 4096, 400, 1.0e6
    t = np.arange(n)
    tone = lambda b, a: a * np.exp(2j * np.pi * b * t / n)  # noqa: E731
    with_spur = tone(k, 1.0) + tone(-k, 0.1) + tone(k + 4, 1.0)  # a neighbour four bins away must not count as the tone
    assert calibration.image_rejection_db(with_spur, k * fs / n, fs) == pytest.approx(-20.0, abs=0.2)
    fs2 = 2.0e6
    ts = np.arange(65536) / fs2
    wanted = 0.1 * np.exp(2j * np.pi * 100e3 * ts) + 0.5 * np.exp(2j * np.pi * 130e3 * ts)  # stronger signal 30 kHz away
    assert calibration.gain_offset_from_tone(wanted, fs2, 100e3, -50.0) == pytest.approx(-30.0, abs=0.1)


def test_sigmf_captures_start_at_sample_zero(tmp_path):
    from telos.hal import sigmf

    sigmf.write(tmp_path / "s", np.zeros(4, np.complex64), 1e6, 1e8, "cu8")
    ds = sigmf.open_dataset(tmp_path / "s")
    assert ds.meta["captures"][0]["core:sample_start"] == 0
    ds.close()


def test_interlock_permits_are_immutable_and_audit_records_are_precise_and_always_written(tmp_path):
    import json

    nested = tmp_path / "var" / "log" / "telos" / "audit.jsonl"  # none of these directories exist yet
    il = _il(tmp_path, lambda: 12.3456789, audit_log=str(nested), allowlist_hz=[(-1e9, 1e9)])
    permit = il.check(1.0e6, 1.0, 0.0, 0.01)  # a one-hertz bandwidth is narrow but not nonsense
    with pytest.raises(AttributeError):
        permit.gain_db = 99.0  # type: ignore[misc]
    il.check(1.0e6, 1.0, 0.0, 0.01)
    records = [json.loads(line) for line in nested.read_text().splitlines()]
    assert [r["outcome"] for r in records] == ["granted", "granted"] and records[0]["ts"] == 12.346
