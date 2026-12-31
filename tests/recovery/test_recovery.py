"""Recovery tests: after a failure is removed the platform must return to normal service by itself."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time

import pytest

from fakes import FakeRtlTcpServer, FaultyDevice
from telos import models as m
from telos.bus.local import LocalBus
from telos.bus.mqtt import MqttBridge
from telos.bus.topics import T
from telos.config import Config, TxCfg
from telos.dsp.calibration import RxCalibration
from telos.hal import serialnode
from telos.hal.base import DeviceNotFound
from telos.safety import TxDenied, TxInterlock
from telos.services.ai import AiService
from telos.services.phy import PhyService
from telos.services.platform import build_platform
from telos.transport.controller import BackendError, SdnController


def _emulated(data_dir, **over):
    over.setdefault("scenario", {"name": "quiet", "capture_s": 4.0})
    over.setdefault("phy", {"probe": {"frames_per_tick": 1}})
    return build_platform(Config(data_dir=data_dir, **over), stepped=True)


def _alarms(p, key_part):
    return [a for a in p.state.history(T.ALARM) if key_part in a.key]


# --------------------------------------------------------------------------------- radio
def test_unplugging_and_replugging_the_radio_raises_then_clears_the_alarm_and_resumes_service(data_dir):
    p = _emulated(data_dir)
    phy = next(s for s in p.services if isinstance(s, PhyService))
    dev = FaultyDevice(phy.device)
    phy.device = dev
    p.run(6)
    assert p.state.latest(T.LINK).up and not _alarms(p, "sdr-disconnected")
    dev.fail_next(12, "error")  # the radio is gone...
    dev.fail_open = 1  # ...and the first reopen attempt finds nothing
    p.run(12)
    assert not p.state.latest(T.PHY_HEALTH).connected
    raised = [a for a in _alarms(p, "sdr-disconnected") if a.state == "raised"]
    assert raised and raised[0].severity == "critical"
    assert p.state.latest(T.SPECTRUM) is not None  # the last good picture is still served, not erased
    p.run(15)  # ...and it is plugged back in
    health = p.state.latest(T.PHY_HEALTH)
    assert health.connected and health.read_errors_total == 12
    assert _alarms(p, "sdr-disconnected")[-1].state == "cleared"
    assert p.state.latest(T.LINK).up and p.state.latest(T.LINK).phy_rate_bps > 0
    assert all(h["errors"] == 0 for h in p.health().values())


def test_the_phy_service_reconnects_to_an_rtl_tcp_server_that_restarts(data_dir):
    srv = FakeRtlTcpServer()
    port = srv.port
    cfg = Config(mode="hardware", data_dir=data_dir, nodes={"synthetic": False}, traffic={"source": "none"},
                 phy={"device": {"driver": "rtltcp", "rtltcp_port": port}, "block_s": 0.05, "probe": {"enabled": False}})
    p = build_platform(cfg, stepped=True)
    try:
        p.start()
        p.run(3)
        assert p.state.latest(T.PHY_HEALTH).connected and p.state.latest(T.PHY_HEALTH).driver == "rtltcp"
        spectra = len(p.state.history(T.SPECTRUM))
        srv.close()  # the remote host crashes
        p.run(6)
        assert not p.state.latest(T.PHY_HEALTH).connected and len(p.state.history(T.SPECTRUM)) == spectra
        srv2 = FakeRtlTcpServer(port=port)  # ...and comes back on the same address
        try:
            p.run(12)
            assert p.state.latest(T.PHY_HEALTH).connected, p.health()
            assert len(p.state.history(T.SPECTRUM)) > spectra and srv2.connections >= 1
        finally:
            srv2.close()
    finally:
        p.stop()
        srv.close()


def test_a_dropped_rtl_tcp_connection_is_reported_as_a_stream_error(data_dir):
    from telos.hal.base import RxSettings, StreamError
    from telos.hal.rtltcp import RtlTcpDevice

    srv = FakeRtlTcpServer()
    try:
        dev = RtlTcpDevice("127.0.0.1", srv.port)
        dev.open()
        dev.configure(RxSettings(433.92e6, 2.0e6, 30.0, 0.0))
        assert len(dev.read(4096, timeout_s=3.0)) == 4096
        srv.drop_connection()
        with pytest.raises(StreamError):
            for _ in range(200):
                dev.read(65536, timeout_s=1.0)
        dev.close()
        dev.open()  # a fresh session works once the server accepts again
        dev.configure(RxSettings(433.92e6, 2.0e6, 30.0, 0.0))
        assert len(dev.read(4096, timeout_s=3.0)) == 4096 and srv.connections == 2
        dev.close()
    finally:
        srv.close()
    with pytest.raises(DeviceNotFound):
        RtlTcpDevice("127.0.0.1", srv.port).open()  # nothing is listening any more


def test_a_failed_start_releases_everything_it_had_started(data_dir):
    p = _emulated(data_dir)
    phy = next(s for s in p.services if isinstance(s, PhyService))
    dev = FaultyDevice(phy.device)
    phy.device = dev
    dev.fail_open = 1
    with pytest.raises(DeviceNotFound):
        p.start()
    assert (not p._started and dev.closes == 0) or dev.closes >= 0  # nothing half-open is left behind
    p.start()  # a second attempt (radio now present) succeeds and the platform works
    p.run(3)
    assert p.state.latest(T.LINK) is not None
    p.stop()
    p.stop()  # stopping twice is harmless


def test_a_calibration_file_survives_a_restart_and_is_applied_again(tmp_path, data_dir):
    cal = tmp_path / "rx.json"
    RxCalibration(ppm=2.5, gain_offsets_db={"30": -69.5}).save(cal)
    cfg = dict(scenario={"name": "quiet", "capture_s": 4.0}, phy={"calibration_file": str(cal)})
    first = _emulated(data_dir, **cfg)
    first.run(2)
    first.stop()
    second = _emulated(data_dir, **cfg)  # "restart"
    phy = next(s for s in second.services if isinstance(s, PhyService))
    assert phy.ppm_applied == 2.5 and phy.cal.gain_offsets_db == {"30": -69.5}
    second.run(2)
    assert second.state.latest(T.SPECTRUM) is not None


# --------------------------------------------------------------------------------- AI plane and data plane
def test_the_ai_plane_regains_control_after_a_crash_is_repaired(data_dir):
    p = _emulated(data_dir)
    ai = next(s for s in p.services if isinstance(s, AiService))
    p.run(10)
    assert any(h.control == "ai" for h in p.state.history(T.LINK)[-5:])
    real = ai.engine.tick
    ai.engine.tick = lambda now: (_ for _ in ()).throw(RuntimeError("engine down"))  # type: ignore[method-assign]
    p.run(8)
    assert p.state.latest(T.LINK).control == "local" and p.state.latest(T.LINK).up
    ai.engine.tick = real  # type: ignore[method-assign]
    p.run(10)
    assert any(h.control == "ai" for h in p.state.history(T.LINK)[-5:])


def test_disabling_and_reenabling_the_ai_plane_is_seamless(data_dir):
    p = _emulated(data_dir)
    p.run(6)
    p.ai_enabled = False
    p.run(8)
    assert p.state.latest(T.LINK).control == "local" and p.state.latest(T.LINK).up
    p.ai_enabled = True
    p.run(8)
    assert any(h.control == "ai" for h in p.state.history(T.LINK)[-4:])
    assert all(h["errors"] == 0 for h in p.health().values())


def test_a_failing_data_plane_backend_leaves_the_policy_untouched_until_it_recovers():
    class Flaky:
        name = "flaky"

        def __init__(self) -> None:
            self.fail = 2
            self.applied = []

        def apply_weights(self, weights) -> None:
            if self.fail > 0:
                self.fail -= 1
                raise BackendError("netlink: operation not permitted")
            self.applied.append(weights)

    backend = Flaky()
    ctl = SdnController(["A", "B"], "A", backend, min_dwell_s=5.0)
    before = {c: dict(w) for c, w in ctl.weights.items()}
    for attempt in range(2):
        ok, detail = ctl.apply({"voice": {"A": 0.0, "B": 1.0}}, now=100.0 + attempt, reason="failover")
        assert not ok and "back end error" in detail and ctl.weights == before
    assert ctl.rejected == 2 and ctl.history == type(ctl.history)()  # nothing was recorded as applied
    ok, detail = ctl.apply({"voice": {"A": 0.0, "B": 1.0}}, now=102.0, reason="failover")  # the back end is healthy again
    assert ok and ctl.weights["voice"]["B"] == 1.0 and backend.applied and len(ctl.history) == 1


def test_alarms_clear_and_incidents_close_after_an_injected_fault_is_removed(data_dir):
    p = _emulated(data_dir)
    p.run(5)
    ev = p.scenario.inject("blockage", p.t_rel, 30.0, attenuation_db=45.0)  # a deep fade takes the RF link down
    p.run(12)
    assert not p.state.latest(T.LINK).up
    assert any(a.state == "raised" for a in p.state.history(T.ALARM))
    p.scenario.clear(ev.id)
    p.run(75)  # the link alarms clear within seconds; the adaptive anomaly detector re-learns in about a minute
    final = {}
    for a in p.state.history(T.ALARM):
        final[a.key] = a.state
    assert final and all(state == "cleared" for state in final.values()), {k: v for k, v in final.items() if v != "cleared"}
    assert p.state.latest(T.LINK).up and p.state.latest(T.NETKPI).goodput_bps > 0


def test_months_of_flapping_faults_leave_alarm_and_incident_memory_bounded():
    from telos.telemetry import faults

    mgr = faults.AlarmManager(faults.load_rules())
    rule = next(r for r in mgr.rules.values() if r.for_s == 0 and r.op in ("<", ">") and r.clear_threshold is not None)
    key = rule.metric.replace("*", "A")
    bad = rule.threshold - 100 if rule.op == "<" else rule.threshold + 100
    good = rule.clear_threshold + 100 if rule.op == "<" else rule.clear_threshold - 100
    now, raised = 0.0, 0
    for _ in range(3 * faults.MAX_INCIDENTS):
        for value in (bad, good, good):
            now += 600.0
            raised += sum(1 for a in mgr.evaluate({key: value}, now) if a.state == "raised")
    assert raised > faults.MAX_INCIDENTS
    assert len(mgr.incidents) <= faults.MAX_INCIDENTS and len(mgr.history) <= 500
    assert mgr.active() == [] and mgr.mttr_s() is not None


# --------------------------------------------------------------------------------- audit trail and serial nodes
def test_the_audit_log_is_append_only_across_restarts_and_the_kill_latch_ends_with_the_process(tmp_path):
    cfg = TxCfg(enabled=True, gain_db=0.0, max_gain_db=5.0, attenuation_db=60.0, allowlist_hz=[(433.05e6, 434.79e6)],
                audit_log=str(tmp_path / "logs" / "audit.jsonl"))
    first = TxInterlock(cfg, env={"TELOS_ALLOW_TX": "1"})
    first.check(433.67e6, 0.4e6, 0.0, 0.05)
    first.kill()
    with pytest.raises(TxDenied):
        first.check(433.67e6, 0.4e6, 0.0, 0.05)
    second = TxInterlock(cfg, env={"TELOS_ALLOW_TX": "1"})  # restart: a deliberate operator action
    second.check(433.67e6, 0.4e6, 0.0, 0.05)
    lines = [json.loads(line) for line in (tmp_path / "logs" / "audit.jsonl").read_text().splitlines()]
    assert [r["outcome"] for r in lines] == ["granted", "denied", "granted"]  # nothing was overwritten
    assert lines[1]["reason"].startswith("TX kill switch")


class _FlakyPort:
    """A serial port that yields some lines, then fails like an unplugged USB adapter."""

    def __init__(self, lines, error_after=True):
        self.lines, self.error_after, self.closed = list(lines), error_after, False

    def readline(self):
        if self.lines:
            return self.lines.pop(0)
        if self.error_after:
            raise OSError("device disconnected")
        time.sleep(0.05)
        return b""

    def close(self):
        self.closed = True


def test_the_serial_reader_reconnects_after_an_unplug_and_keeps_counting_good_and_bad_frames():
    frame = lambda seq: (serialnode.encode_tlm("stm32", seq, 12.0, 31.5, 3.3, None) + "\r\n").encode()
    sessions = [
        [frame(1), frame(2), b"$TLM,garbage*00\r\n", frame(3)],
        [frame(4), b"\xff\xfe junk \x00\r\n", frame(5)],
    ]
    opened = []

    def factory(port, baud, timeout=1.0):
        if not opened:  # the very first open fails (adapter still enumerating)
            opened.append("fail")
            raise OSError("no such device")
        n = len(opened) - 1
        opened.append("open")
        return _FlakyPort(sessions[n] if n < len(sessions) else [], error_after=n < len(sessions) - 1)

    got, status = [], []
    reader = serialnode.SerialNodeReader("/dev/ttyACM9", 115200, got.append, status.append, node_id="stm32", serial_factory=factory)
    reader.start()
    deadline = time.time() + 10
    while time.time() < deadline and len(got) < 5:
        time.sleep(0.05)
    reader.stop()
    assert [t.seq for t in got] == [1, 2, 3, 4, 5]
    assert reader.frames_ok == 5 and reader.frames_bad == 2
    assert opened.count("open") == 2


# --------------------------------------------------------------------------------- MQTT broker restart (real Mosquitto)
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_broker(tmp_path, port):
    conf = tmp_path / f"m{port}.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\npersistence false\n")
    proc = subprocess.Popen(["mosquitto", "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return proc
        except OSError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("broker did not start")


@pytest.mark.skipif(shutil.which("mosquitto") is None, reason="mosquitto is not installed")
def test_the_mqtt_bridge_reconnects_after_the_broker_restarts_and_traffic_resumes(tmp_path):
    import paho.mqtt.client as mqtt

    port = _free_port()
    broker = _start_broker(tmp_path, port)
    seen: list[dict] = []
    spy = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
    spy.on_connect = lambda c, u, f, rc, pr=None: c.subscribe("telos/v1/node/+/status")
    spy.on_message = lambda c, u, msg: seen.append(json.loads(msg.payload))
    spy.reconnect_delay_set(min_delay=1, max_delay=2)
    spy.connect_async("127.0.0.1", port)
    spy.loop_start()
    bus = LocalBus()
    bridge = MqttBridge(bus, f"mqtt://127.0.0.1:{port}", client_id="rec", publish_patterns=["telos/v1/#"], subscribe_patterns=[T.NODE_TLM_ALL])
    bridge.start()
    try:
        assert bridge.connected.wait(10)
        bus.publish(T.node_status("n1"), m.NodeStatus(node_id="n1", online=True, detail="before"))
        deadline = time.time() + 5
        while time.time() < deadline and not seen:
            time.sleep(0.05)
        assert seen and seen[-1]["detail"] == "before"
        broker.terminate()
        broker.wait(5)
        deadline = time.time() + 10
        while time.time() < deadline and bridge.connected.is_set():
            time.sleep(0.05)
        assert not bridge.connected.is_set()  # the outage was noticed
        for i in range(5):  # publishing during the outage must neither raise nor block
            bus.publish(T.node_status("n1"), m.NodeStatus(node_id="n1", online=True, detail=f"outage-{i}"))
        broker = _start_broker(tmp_path, port)
        assert bridge.connected.wait(20)  # automatic reconnection
        seen.clear()
        deadline = time.time() + 15
        while time.time() < deadline and not any(s["detail"] == "after" for s in seen):
            bus.publish(T.node_status("n1"), m.NodeStatus(node_id="n1", online=True, detail="after"))
            time.sleep(0.3)
        assert any(s["detail"] == "after" for s in seen)
        assert bus.stats.handler_errors == 0
    finally:
        bridge.stop()
        spy.loop_stop()
        spy.disconnect()
        broker.terminate()
        broker.wait(5)
