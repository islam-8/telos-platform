"""Fault injection: the PHY chain must survive every failure mode a real radio can produce."""

from __future__ import annotations

import math

import pytest

from fakes import FaultyDevice
from telos.bus.topics import T
from telos.config import Config
from telos.services.phy import PhyService
from telos.services.platform import build_platform


def _platform(data_dir, **over):
    cfg = Config(data_dir=data_dir, scenario={"name": "quiet", "capture_s": 4.0}, phy={"probe": {"frames_per_tick": 1}}, **over)
    p = build_platform(cfg, stepped=True)
    phy = next(s for s in p.services if isinstance(s, PhyService))
    dev = FaultyDevice(phy.device)
    phy.device = dev
    return p, phy, dev


def _alarm_states(p, key):
    return [a.state for a in p.state.history(T.ALARM) if a.key == key]


@pytest.mark.parametrize("kind", ["error", "sdr_error"])
def test_read_failures_mark_the_radio_down_alarm_and_never_crash_the_platform(data_dir, kind):
    p, phy, dev = _platform(data_dir)
    p.run(5)
    assert p.state.latest(T.PHY_HEALTH).connected
    spectra_before = len(p.state.history(T.SPECTRUM))
    dev.fail_next(6, kind)
    p.run(6)
    health = p.state.latest(T.PHY_HEALTH)
    assert not health.connected and health.read_errors_total == 6
    assert len(p.state.history(T.SPECTRUM)) == spectra_before  # no stale frames are published while down
    assert "raised" in _alarm_states(p, "sdr-disconnected:sdr:rx") or any("sdr-disconnected" in a.key for a in p.state.history(T.ALARM))
    assert all(h["errors"] == 0 for h in p.health().values()), p.health()  # failures are handled, not exceptions
    p.run(8)
    assert p.state.latest(T.PHY_HEALTH).connected
    assert len(p.state.history(T.SPECTRUM)) > spectra_before


def test_unexpected_driver_exceptions_are_isolated_by_the_service_runner(data_dir):
    p, phy, dev = _platform(data_dir)
    p.run(3)
    dev.fail_next(2, "oserror")
    p.run(2)
    assert phy.errors == 2 and "OSError" in phy.last_error
    assert all(s.errors == 0 for s in p.services if s is not phy)  # the rest of the platform kept ticking
    p.run(3)
    assert p.state.latest(T.PHY_HEALTH).connected and phy.errors == 2


@pytest.mark.parametrize("kind", ["short", "empty", "nan", "inf"])
def test_malformed_sample_blocks_are_rejected_not_propagated(data_dir, kind):
    p, phy, dev = _platform(data_dir)
    p.run(3)
    good = len(p.state.history(T.SPECTRUM))
    dev.fail_next(3, kind)
    p.run(3)
    for frame in p.state.history(T.SPECTRUM)[good:]:  # whatever was published must be finite
        assert all(math.isfinite(v) for v in frame.psd_dbm)
        assert all(math.isfinite(c.power_dbm) and math.isfinite(c.excess_db) for c in frame.channels)
    assert all(s.errors == 0 for s in p.services), [(s.name, s.last_error) for s in p.services]
    health = p.state.latest(T.PHY_HEALTH)
    assert not health.connected and health.read_errors_total >= 3  # a violated read contract counts as a stream error
    p.run(6)
    assert p.state.latest(T.PHY_HEALTH).connected


def test_silence_and_clipping_do_not_break_the_pipeline(data_dir):
    p, phy, dev = _platform(data_dir)
    p.run(3)
    dev.fail_next(2, "zeros")
    p.run(2)
    dev.fail_next(2, "clip")
    p.run(2)
    assert all(s.errors == 0 for s in p.services)
    frame = p.state.latest(T.SPECTRUM)
    assert all(math.isfinite(c.power_dbm) for c in frame.channels)


def test_reopen_after_repeated_failures_survives_an_unplugged_radio(data_dir):
    p, phy, dev = _platform(data_dir)
    p.run(3)
    dev.fail_next(10, "error")
    dev.fail_open = 1  # the first reopen attempt finds no device, the second succeeds
    p.run(10)
    assert dev.opens >= 2 and not p.state.latest(T.PHY_HEALTH).connected
    p.run(6)
    assert p.state.latest(T.PHY_HEALTH).connected
    assert all(s.errors == 0 for s in p.services)


def test_actions_with_garbage_parameters_are_refused_with_an_ack(data_dir):
    from telos import models as m

    p, phy, dev = _platform(data_dir)
    p.run(2)
    now = p.clock.now()
    bad = [
        m.Action(id="x1", target="phy", command="set_channel", params={"channel": 99}, ts=now),
        m.Action(id="x2", target="phy", command="set_channel", params={"channel": "one"}, ts=now),
        m.Action(id="x3", target="phy", command="set_channel", params={}, ts=now),
        m.Action(id="x4", target="phy", command="set_ppm", params={"ppm": "fast"}, ts=now),
        m.Action(id="x5", target="phy", command="set_ppm", params={}, ts=now),
        m.Action(id="x6", target="phy", command="launch_missiles", params={}, ts=now),
        m.Action(id="x7", target="phy", command="set_channel", params={"channel": 2}, ts=now - 1000, ttl_s=1.0),
    ]
    for a in bad:
        p.bus.publish(T.action("phy"), a)
    before = phy.active_channel
    p.run(1)
    acks = {a.action_id: a for a in p.state.history(T.ACK) if a.action_id.startswith("x")}
    assert set(acks) == {a.id for a in bad} and not any(a.ok for a in acks.values())
    assert phy.active_channel == before
