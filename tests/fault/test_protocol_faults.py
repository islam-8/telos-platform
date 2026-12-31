"""Fault injection into the control and messaging planes: transmit interlock, MQTT, REST API, AI engine and data-plane back ends."""

from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from fakes import FakeMqttClient
from telos import models as m
from telos.api.app import create_app
from telos.bus.local import LocalBus
from telos.bus.mqtt import MqttBridge
from telos.bus.topics import T
from telos.config import Config, TxCfg
from telos.safety import TxDenied, TxInterlock
from telos.services.ai import AiService
from telos.services.platform import build_platform


# --------------------------------------------------------------------------------- transmit interlock
def _il(tmp_path, clock=time.time, **kw):
    cfg = TxCfg(enabled=True, gain_db=0.0, max_gain_db=5.0, attenuation_db=60.0, allowlist_hz=[(433.05e6, 434.79e6)],
                audit_log=str(tmp_path / "audit.jsonl"), **kw)
    return TxInterlock(cfg, env={"TELOS_ALLOW_TX": "1"}, clock=clock)


NONSENSE = [
    ("nan frequency", (float("nan"), 0.4e6, 0.0, 0.05)),
    ("nan bandwidth", (433.67e6, float("nan"), 0.0, 0.05)),
    ("nan gain", (433.67e6, 0.4e6, float("nan"), 0.05)),
    ("nan duration", (433.67e6, 0.4e6, 0.0, float("nan"))),
    ("infinite gain", (433.67e6, 0.4e6, float("inf"), 0.05)),
    ("negative infinite gain", (433.67e6, 0.4e6, float("-inf"), 0.05)),
    ("infinite bandwidth", (433.67e6, float("inf"), 0.0, 0.05)),
    ("infinite duration", (433.67e6, 0.4e6, 0.0, float("inf"))),
    ("zero bandwidth", (433.67e6, 0.0, 0.0, 0.05)),
    ("negative bandwidth", (433.67e6, -0.4e6, 0.0, 0.05)),
    ("zero frequency", (0.0, 0.4e6, 0.0, 0.05)),
    ("negative frequency", (-433.67e6, 0.4e6, 0.0, 0.05)),
    ("zero duration", (433.67e6, 0.4e6, 0.0, 0.0)),
    ("negative duration", (433.67e6, 0.4e6, 0.0, -1.0)),
    ("gain over the ceiling", (433.67e6, 0.4e6, 5.01, 0.05)),
]


@pytest.mark.parametrize("params", [p for _, p in NONSENSE], ids=[n for n, _ in NONSENSE])
def test_the_interlock_fails_closed_on_nonsensical_burst_parameters(tmp_path, params):
    il = _il(tmp_path)
    with pytest.raises(TxDenied):
        il.check(*params)
    assert il.granted == 0 and il.denied == 1
    assert json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])["outcome"] == "denied"
    il.check(433.67e6, 0.4e6, 0.0, 0.05)  # and a compliant burst still passes afterwards


def test_an_unwritable_audit_log_never_changes_a_decision(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    cfg = TxCfg(enabled=True, gain_db=0.0, max_gain_db=5.0, attenuation_db=60.0, allowlist_hz=[(433.05e6, 434.79e6)],
                audit_log=str(blocker / "audit.jsonl"))  # a path *below a regular file* can never be created
    il = TxInterlock(cfg, env={"TELOS_ALLOW_TX": "1"})
    assert il.check(433.67e6, 0.4e6, 0.0, 0.05).gain_db == 0.0
    with pytest.raises(TxDenied):
        il.check(2.4e9, 0.4e6, 0.0, 0.05)
    assert (il.granted, il.denied) == (1, 1)


def test_the_duty_cycle_holds_under_concurrent_requests_and_a_backwards_clock(tmp_path):
    il = _il(tmp_path, max_duty_cycle=0.1)
    granted, lock = [], threading.Lock()

    def worker() -> None:
        for _ in range(40):
            try:
                il.check(433.67e6, 0.4e6, 0.0, 0.1)
            except TxDenied:
                continue
            with lock:
                granted.append(1)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(granted) * 0.1 <= 0.1 * 10.0 + 1e-9  # never more than 10 % of the 10 s window

    now = [1000.0]
    il2 = _il(tmp_path, clock=lambda: now[0], max_duty_cycle=0.1)
    il2.check(433.67e6, 0.4e6, 0.0, 0.25)
    now[0] = 500.0  # the clock jumps backwards (NTP step): old bursts must keep counting
    with pytest.raises(TxDenied, match="duty"):
        for _ in range(10):
            il2.check(433.67e6, 0.4e6, 0.0, 0.25)


def test_the_kill_switch_cannot_be_undone_by_configuration_or_environment(tmp_path):
    il = _il(tmp_path)
    il.kill()
    il._env = {"TELOS_ALLOW_TX": "1"}  # even with every key present
    assert not il.armed
    for _ in range(3):
        with pytest.raises(TxDenied, match="kill"):
            il.check(433.67e6, 0.4e6, 0.0, 0.05)
    assert il.status()["killed"] and il.granted == 0


# --------------------------------------------------------------------------------- MQTT bridge and bus
def _bridge(bus):
    box = {}
    br = MqttBridge(bus, "mqtt://h:1883", client_id="t", publish_patterns=["telos/v1/#"], subscribe_patterns=["telos/v1/node/+/telemetry"],
                    client_factory=lambda cid: box.setdefault("c", FakeMqttClient(cid)))
    br.start()
    return br, box["c"]


def _msg(topic, payload):
    return type("M", (), {"topic": topic, "payload": payload})


HOSTILE_PAYLOADS = [
    b"", b"null", b"true", b"42", b'"text"', b"[1,2,3]", b"{", b"\xff\xfe\xfd", b"\x00" * 64, b"{}",
    b'{"node_id": 5}', b'{"node_id": "n", "temp_c": "hot"}', b'{"node_id": "n", "extra": {"a": [1, {"b": null}]}}',
    b"[" * 20000 + b"]" * 20000, b'{"node_id": "' + b"A" * 1_000_000 + b'"}', b'{"node_id": "n", "temp_c": NaN}',
    b'{"node_id": "n", "ts": "yesterday"}',
]


@pytest.mark.parametrize("payload", HOSTILE_PAYLOADS, ids=[f"payload-{i}" for i in range(len(HOSTILE_PAYLOADS))])
def test_the_mqtt_bridge_survives_hostile_payloads(payload):
    bus = LocalBus()
    br, client = _bridge(bus)
    got = []
    bus.subscribe(T.NODE_TLM_ALL, lambda t, e: got.append(e))
    client.on_message(client, None, _msg(T.node_telemetry("n"), payload))  # must never raise
    assert br.rx_count + br.rx_rejected == 1
    for e in got:  # whatever was accepted must be a valid event
        assert isinstance(e, m.NodeTelemetry)


def test_the_mqtt_bridge_ignores_unknown_topics_and_foreign_event_types():
    bus = LocalBus()
    br, client = _bridge(bus)
    client.on_message(client, None, _msg("telos/v1/unknown/topic", b'{"a": 1}'))
    client.on_message(client, None, _msg("other/prefix", b"{}"))
    assert br.rx_count == 0 and br.rx_rejected == 2
    bus.publish(T.LINK, "not an event model")  # non-Event payloads are never forwarded
    assert client.published == []


def test_a_failing_broker_connection_never_blocks_or_crashes_publishers():
    bus = LocalBus()
    br, client = _bridge(bus)

    def broken(*a, **kw):
        raise OSError("broker connection lost")

    client.publish = broken
    n = bus.publish(T.node_status("n1"), m.NodeStatus(node_id="n1", online=True))
    assert n >= 1 and bus.stats.handler_errors == 1  # isolated and counted
    del client.publish  # broker is back
    bus.publish(T.node_status("n1"), m.NodeStatus(node_id="n1", online=False))
    assert client.published and client.published[-1][1]["online"] is False


def test_a_refused_broker_login_does_not_mark_the_bridge_connected():
    bus = LocalBus()
    br = MqttBridge(bus, "mqtt://h", client_factory=lambda cid: FakeMqttClient(cid, reason=5))
    br.start()
    assert not br.connected.is_set()
    br.stop()


# --------------------------------------------------------------------------------- REST API
@pytest.fixture()
def api(data_dir):
    p = build_platform(Config(data_dir=data_dir, scenario={"capture_s": 4.0}), stepped=True)
    p.run(3)
    return p, TestClient(create_app(p, token="s3cret"))


AUTH = {"Authorization": "Bearer s3cret"}
BAD_BODIES = [
    ("/api/v1/scenario/inject", None), ("/api/v1/scenario/inject", "not json"), ("/api/v1/scenario/inject", {}),
    ("/api/v1/scenario/inject", {"kind": "meteor"}), ("/api/v1/scenario/inject", {"kind": "interferer", "duration_s": -5}),
    ("/api/v1/scenario/inject", {"kind": "interferer", "duration_s": 0}), ("/api/v1/scenario/inject", {"kind": "interferer", "duration_s": 99999}),
    ("/api/v1/scenario/inject", {"kind": "interferer", "params": {"excess_db": "loud"}}),
    ("/api/v1/scenario/inject", {"kind": "interferer", "params": {"excess_db": 1e9}}),
    ("/api/v1/scenario/inject", {"kind": "interferer", "params": {"channel": 99}}),
    ("/api/v1/scenario/inject", {"kind": "interferer", "params": {"channel": True}}),
    ("/api/v1/scenario/inject", {"kind": "interferer", "params": {"style": "laser"}}),
    ("/api/v1/scenario/inject", {"kind": "interferer", "params": {"surprise": 1}}),
    ("/api/v1/scenario/inject", {"kind": "blockage", "params": {"attenuation_db": "deep"}}),
    ("/api/v1/scenario/inject", {"kind": "blockage", "params": {"attenuation_db": -5}}),
    ("/api/v1/scenario/inject", {"kind": "path_outage", "params": {}}),
    ("/api/v1/scenario/inject", {"kind": "path_outage", "params": {"path": 7}}),
    ("/api/v1/scenario/inject", {"kind": "fan_failure", "params": {"delta_c": "hot"}}),
    ("/api/v1/scenario/inject", {"kind": "fan_failure", "params": {"ramp_s": 0}}),
    ("/api/v1/control/channel", {"channel": -1}), ("/api/v1/control/channel", {"channel": 16}), ("/api/v1/control/channel", {"channel": 99}),
    ("/api/v1/control/channel", {"channel": "x"}), ("/api/v1/control/channel", {"channel": None}), ("/api/v1/control/channel", {"channel": 1.5}),
    ("/api/v1/control/channel", {}), ("/api/v1/control/path", {"traffic_class": "voice", "path": "Z"}),
    ("/api/v1/control/path", {"traffic_class": "telepathy", "path": "A"}), ("/api/v1/control/path", {"path": "A"}),
    ("/api/v1/control/ai", {"enabled": "maybe"}), ("/api/v1/control/ai", {}), ("/api/v1/webhooks/alertmanager", "not json"),
    ("/api/v1/webhooks/alertmanager", [1, 2]), ("/api/v1/webhooks/alertmanager", {"alerts": "none"}), ("/api/v1/webhooks/alertmanager", None),
]


@pytest.mark.parametrize("path,body", BAD_BODIES, ids=[f"{i}-{p.rsplit('/', 1)[-1]}" for i, (p, _) in enumerate(BAD_BODIES)])
def test_malformed_control_requests_get_a_4xx_and_leave_the_platform_healthy(api, path, body):
    p, c = api
    kwargs = {"content": body} if isinstance(body, str) else ({} if body is None else {"json": body})
    r = c.post(path, headers=AUTH, **kwargs)
    assert 400 <= r.status_code < 500, (r.status_code, r.text[:200])
    p.run(3)  # the platform keeps running with whatever was refused
    assert all(h["errors"] == 0 for h in p.health().values())


def test_garbage_inside_a_valid_alertmanager_envelope_is_skipped_not_fatal(api):
    p, c = api
    doc = {"alerts": [None, 5, "x", [], {"labels": "nope"}, {"labels": {"alertname": ["list"], "severity": {"a": 1}}, "annotations": 3},
                      {"labels": {"alertname": "Real", "severity": "critical"}, "annotations": {"summary": "real one"}, "fingerprint": "f1"}]}
    r = c.post("/api/v1/webhooks/alertmanager", headers=AUTH, json=doc)
    assert r.status_code == 200 and r.json()["ingested"] == 3
    assert any(a.cause == "Real" and a.severity == "critical" for a in p.state.history(T.ALARM))


def test_authentication_failures_are_uniform_and_never_leak_the_token(api):
    p, c = api
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic czNjcmV0"}, {"Authorization": "Bearer "}, {"Authorization": "bearer s3cret"}):
        r = c.post("/api/v1/control/ai", headers=headers, json={"enabled": False})
        assert r.status_code == 401 and "s3cret" not in r.text, headers
    assert p.ai_enabled
    assert c.post("/api/v1/control/ai", headers=AUTH, json={"enabled": False}).status_code == 200 and not p.ai_enabled
    assert c.delete("/api/v1/scenario/EVT-999", headers=AUTH).status_code == 404
    assert c.get("/api/v1/nothing-here").status_code == 404


# --------------------------------------------------------------------------------- AI plane
def test_an_ai_engine_that_crashes_is_isolated_and_the_local_controllers_keep_the_link_up(data_dir):
    p = build_platform(Config(data_dir=data_dir, scenario={"name": "quiet", "capture_s": 4.0}), stepped=True)
    ai = next(s for s in p.services if isinstance(s, AiService))
    p.run(8)
    assert p.state.latest(T.LINK).up
    real_tick = ai.engine.tick

    def explode(now):
        raise RuntimeError("injected AI failure")

    ai.engine.tick = explode  # type: ignore[method-assign]
    p.run(10)
    assert ai.errors == 10 and "injected AI failure" in ai.last_error
    link = p.state.latest(T.LINK)
    assert link.up and link.control == "local" and link.phy_rate_bps > 0  # OLLA took over (the AI override expired)
    assert all(s.errors == 0 for s in p.services if s is not ai)
    ai.engine.tick = real_tick  # type: ignore[method-assign]
    p.run(10)
    assert ai.errors == 10 and p.state.latest(T.LINK).up  # no further errors after the repair


def test_ai_actions_with_forged_parameters_are_refused_by_the_actuators(data_dir):
    p = build_platform(Config(data_dir=data_dir, scenario={"name": "quiet", "capture_s": 4.0}), stepped=True)
    p.run(3)
    now = p.clock.now()
    forged = [
        m.Action(id="f1", target="fabric", command="set_path_weights", params={"weights": {"voice": {"A": "all", "B": -1}}}, ts=now),
        m.Action(id="f2", target="fabric", command="set_path_weights", params={"weights": "everything"}, ts=now),
        m.Action(id="f3", target="fabric", command="set_path_weights", params={"weights": {"telepathy": {"A": 1}}}, ts=now),
        m.Action(id="f4", target="fabric", command="set_path_weights", params={}, ts=now),
        m.Action(id="f5", target="ran", command="set_mcs", params={"mcs": 99}, ts=now),
        m.Action(id="f6", target="ran", command="set_mcs", params={"mcs": "max"}, ts=now),
        m.Action(id="f7", target="ran", command="set_mcs", params={}, ts=now),
        m.Action(id="f8", target="ran", command="format_disk", params={}, ts=now),
    ]
    for a in forged:
        p.bus.publish(T.action(a.target), a)
    p.run(2)
    acks = {a.action_id: a for a in p.state.history(T.ACK) if a.action_id.startswith("f")}
    assert set(acks) == {a.id for a in forged} and not any(a.ok for a in acks.values()), {k: v.detail for k, v in acks.items()}
    assert all(h["errors"] == 0 for h in p.health().values())
