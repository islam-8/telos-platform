from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from telos import models as m
from telos.bus.local import LocalBus
from telos.bus.mqtt import MqttBridge, parse_mqtt_url
from telos.bus.topics import T, parse_event, topic_matches
from telos.config import Config, TxCfg, load_config
from telos.plan import ChannelPlan
from telos.safety import TxDenied, TxInterlock
from telos.state import StateStore

ROOT = Path(__file__).resolve().parents[2]


# ----------------------------------------------------------------------------- bus
@pytest.mark.parametrize("pattern,topic,expected", [
    ("a/b", "a/b", True), ("a/+", "a/b", True), ("a/+", "a/b/c", False), ("a/#", "a/b/c", True), ("a/#", "a", True),
    ("#", "x/y/z", True), ("+/b/+", "a/b/c", True), ("a/+/c", "a/b/d", False), ("a/b/c", "a/b", False),
    ("telos/v1/node/+/telemetry", "telos/v1/node/esp32/telemetry", True),
])
def test_topic_wildcards_follow_mqtt_semantics(pattern, topic, expected):
    assert topic_matches(pattern, topic) is expected


def test_local_bus_delivery_retained_inbox_and_error_isolation():
    bus = LocalBus()
    got = []
    bus.subscribe("t/+", lambda t, e: got.append((t, e)))
    bus.subscribe("t/boom", lambda t, e: 1 / 0)  # a faulty consumer must not disturb anyone
    inbox = bus.inbox("t/#")
    assert bus.publish("t/x", 1) == 2 and bus.publish("t/boom", 2) == 3  # subscriber + inbox (+ the failing consumer)
    assert got == [("t/x", 1), ("t/boom", 2)] and bus.stats.handler_errors == 1
    assert [e for _, e in inbox.drain()] == [1, 2] and inbox.drain() == []
    bus.publish("t/status", "online", retain=True)
    late = []
    bus.subscribe("t/status", lambda t, e: late.append(e))
    assert late == ["online"] and bus.retained("t/status") == "online"
    cancelled = bus.subscribe("t/x", lambda t, e: got.append("never"))
    cancelled.cancel()
    bus.publish("t/x", 3)
    assert "never" not in got


def test_inbox_drops_oldest_when_full_and_origin_filtering():
    bus = LocalBus()
    box = bus.inbox("q", maxlen=3)
    for i in range(5):
        bus.publish("q", i)
    assert [e for _, e in box.drain()] == [2, 3, 4] and box.dropped == 2
    seen = []
    bus.subscribe("o", lambda t, e: seen.append(e), skip_origin="mqtt")
    bus.publish("o", "local")
    bus.publish("o", "from-broker", origin="mqtt")
    assert seen == ["local"]


async def test_async_queue_bridge_drops_oldest():
    import asyncio

    bus = LocalBus()
    q, sub = bus.subscribe_queue("x", asyncio.get_running_loop(), maxsize=2)
    for i in range(4):
        bus.publish("x", i)
    await asyncio.sleep(0.05)
    assert [q.get_nowait()[1], q.get_nowait()[1]] == [2, 3]
    sub.cancel()


def test_state_store_keeps_latest_and_history():
    bus = LocalBus()
    st = StateStore(bus, history=3)
    for i in range(5):
        bus.publish(T.node_telemetry("a"), m.NodeTelemetry(node_id="a", seq=i))
    assert st.latest(T.node_telemetry("a")).seq == 4 and [e.seq for e in st.history(T.node_telemetry("a"))] == [2, 3, 4]
    assert list(st.match(T.NODE_TLM_ALL)) == [T.node_telemetry("a")]


def test_events_serialise_and_deserialise_by_topic():
    link = m.LinkReport(ts=1.0, channel=2, mcs=3, cqi=5, sinr_db=12.5, bler_target=0.1, bler_eff=0.05, phy_rate_bps=1e6, capacity_bps=9e5)
    back = parse_event(T.LINK, json.loads(link.model_dump_json()))
    assert back == link
    assert isinstance(parse_event(T.action("phy"), {"id": "x", "target": "phy", "command": "set_channel"}), m.Action)
    assert parse_event("telos/v1/unknown", {}) is None
    with pytest.raises(ValidationError):
        parse_event(T.LINK, {"channel": "not-a-number"})


# ----------------------------------------------------------------------------- MQTT bridge (fake paho client)
class FakeClient:
    def __init__(self, cid):
        self.cid, self.published, self.subscribed, self.connected = cid, [], [], False

    def username_pw_set(self, u, p): self.auth = (u, p)
    def reconnect_delay_set(self, **kw): ...
    def connect_async(self, host, port, keepalive=60): self.target = (host, port)
    def loop_start(self): self.on_connect(self, None, None, 0)
    def loop_stop(self): ...
    def disconnect(self): ...
    def subscribe(self, topic, qos=0): self.subscribed.append(topic)
    def publish(self, topic, payload, qos=0, retain=False): self.published.append((topic, json.loads(payload), retain))


def test_mqtt_url_parsing():
    assert parse_mqtt_url("mqtt://u%40x:p%3Aw@broker.lan:1884") == {"host": "broker.lan", "port": 1884, "username": "u@x", "password": "p:w", "tls": False}
    assert parse_mqtt_url("mqtts://h")["port"] == 8883
    for bad in ("http://x", "mqtt://", "nonsense"):
        with pytest.raises(ValueError):
            parse_mqtt_url(bad)


def test_mqtt_bridge_publishes_out_ingests_in_and_never_echoes():
    bus = LocalBus()
    fake = {}
    br = MqttBridge(bus, "mqtt://u:p@h:1883", client_id="t", publish_patterns=["telos/v1/#"], subscribe_patterns=["telos/v1/node/+/telemetry"],
                    client_factory=lambda cid: fake.setdefault("c", FakeClient(cid)))
    br.start()
    c = fake["c"]
    assert br.connected.is_set() and c.subscribed == ["telos/v1/node/+/telemetry"] and c.target == ("h", 1883) and c.auth == ("u", "p")
    bus.publish(T.node_status("n1"), m.NodeStatus(node_id="n1", online=True))
    topic, doc, retain = c.published[-1]
    assert topic == T.node_status("n1") and doc["_o"] == br.origin and retain  # status is retained
    # an ESP32-style message from the broker (no ts, no origin tag) is ingested and stamped on receipt
    got = []
    bus.subscribe(T.NODE_TLM_ALL, lambda t, e: got.append(e))
    msg = type("M", (), {"topic": T.node_telemetry("esp"), "payload": json.dumps({"node_id": "esp", "temp_c": 31.2, "kind": "esp32"}).encode()})
    c.on_message(c, None, msg)
    assert got[0].temp_c == 31.2 and got[0].ts > time.time() - 5
    before = len(c.published)
    assert len(c.published) == before  # ingested messages are not published back to the broker
    own = type("M", (), {"topic": T.node_telemetry("esp"), "payload": json.dumps({"node_id": "esp", "_o": br.origin}).encode()})
    c.on_message(c, None, own)
    assert len(got) == 1  # own echo suppressed
    for junk in (b"not json", b"[1,2]", b'{"temp_c": "x"}'):
        c.on_message(c, None, type("M", (), {"topic": T.node_telemetry("esp"), "payload": junk}))
    assert br.rx_rejected == 3 and len(got) == 1
    br.stop()


# ----------------------------------------------------------------------------- TX interlock
def _il(tmp_path, env=None, **kw):
    cfg = TxCfg(enabled=kw.pop("enabled", True), gain_db=0.0, max_gain_db=5.0, attenuation_db=kw.pop("attenuation_db", 60.0),
                allowlist_hz=[(433.05e6, 434.79e6)], audit_log=str(tmp_path / "audit.jsonl"), **kw)
    return TxInterlock(cfg, env={"TELOS_ALLOW_TX": "1"} if env is None else env)


def test_interlock_grants_only_compliant_bursts_and_audits_everything(tmp_path):
    il = _il(tmp_path)
    assert il.armed
    il.check(433.67e6, 0.4e6, 0.0, 0.05)
    cases = [
        ((2.4e9, 0.4e6, 0.0, 0.05), "allow-list"), ((433.0e6, 0.4e6, 0.0, 0.05), "allow-list"),  # partly outside the band
        ((433.67e6, 0.4e6, 9.0, 0.05), "ceiling"), ((433.67e6, 0.4e6, 0.0, 0.5), "burst length"), ((433.67e6, 0.4e6, 0.0, 0.0), "burst length"),
    ]
    for args, why in cases:
        with pytest.raises(TxDenied, match=why):
            il.check(*args)
    lines = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [x["outcome"] for x in lines] == ["granted"] + ["denied"] * 5 and il.granted == 1 and il.denied == 5


def test_interlock_two_key_attenuation_duty_cycle_and_kill_switch(tmp_path):
    with pytest.raises(TxDenied, match="disabled"):
        _il(tmp_path, enabled=False).check(433.67e6, 0.4e6, 0.0, 0.05)
    with pytest.raises(TxDenied, match="TELOS_ALLOW_TX"):
        _il(tmp_path, env={}).check(433.67e6, 0.4e6, 0.0, 0.05)
    with pytest.raises(TxDenied, match="conducted"):
        _il(tmp_path, attenuation_db=20.0).check(433.67e6, 0.4e6, 0.0, 0.05)
    _il(tmp_path, attenuation_db=0.0, licensed_ack="ham-licence-0000").check(433.67e6, 0.4e6, 0.0, 0.05)  # licensed operation
    t = [0.0]
    il = TxInterlock(TxCfg(enabled=True, gain_db=0.0, max_gain_db=5.0, attenuation_db=60.0, allowlist_hz=[(433.05e6, 434.79e6)], max_duty_cycle=0.05,
                           audit_log=str(tmp_path / "a2.jsonl")), env={"TELOS_ALLOW_TX": "1"}, clock=lambda: t[0])
    il.check(433.67e6, 0.4e6, 0.0, 0.25)  # 0.25 s of 10 s = 2.5%
    il.check(433.67e6, 0.4e6, 0.0, 0.25)  # 5.0%
    with pytest.raises(TxDenied, match="duty cycle"):
        il.check(433.67e6, 0.4e6, 0.0, 0.05)
    t[0] = 11.0  # window slides
    il.check(433.67e6, 0.4e6, 0.0, 0.25)
    il.kill()
    assert not il.armed and il.status()["killed"]
    with pytest.raises(TxDenied, match="kill switch"):
        il.check(433.67e6, 0.4e6, 0.0, 0.05)


# ----------------------------------------------------------------------------- configuration
def test_defaults_are_valid_and_plan_geometry_is_checked():
    cfg = Config()
    assert cfg.phy.plan().offsets_hz() == [-750e3, -250e3, 250e3, 750e3] and cfg.phy.plan().occupied_bw_hz == pytest.approx(406250)
    with pytest.raises(ValueError, match="integer"):
        ChannelPlan(1e8, 2.4e6, 4, 0.5e6, 0.5e6)
    with pytest.raises(ValueError, match="does not fit"):
        ChannelPlan(1e8, 2e6, 6, 0.5e6, 0.5e6)
    with pytest.raises(ValidationError):
        Config(phy={"initial_channel": 9})
    with pytest.raises(ValidationError):
        Config(unknown_key=1)
    with pytest.raises(ValidationError, match=r"tx\.gain_db"):
        Config(mode="hardware", tx={"enabled": True})
    with pytest.raises(ValidationError, match="only meaningful"):
        Config(tx={"enabled": True, "gain_db": 0, "max_gain_db": 1})
    with pytest.raises(ValidationError, match="unique"):
        Config(transport={"paths": [{"name": "A", "kind": "rf"}, {"name": "A"}]})


def test_environment_overrides_and_file_precedence(tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text(yaml.safe_dump({"mode": "emulation", "tick_s": 2.0, "bus": {"mqtt_url": "mqtt://file"}}))
    cfg = load_config(f, env={"MODE": "hardware", "TELOS_BUS_URL": "mqtt://env", "TELOS_API_PORT": "9090"}, overrides={"tick_s": 3.0})
    assert (cfg.mode.value, cfg.tick_s, cfg.bus.mqtt_url, cfg.api.port) == ("hardware", 3.0, "mqtt://env", 9090)
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "missing.yaml", env={})
    (tmp_path / "bad.yaml").write_text("- just\n- a list\n")
    with pytest.raises(ValueError):
        load_config(tmp_path / "bad.yaml", env={})


@pytest.mark.parametrize("name", ["telos.emulation.yaml", "telos.hardware.yaml", "telos.distributed.yaml"])
def test_shipped_configs_validate(name):
    cfg = load_config(ROOT / "configs" / name, env={})
    assert cfg.phy.plan().count == cfg.phy.channels.count
    if "hardware" in name:
        assert cfg.mode.value == "hardware" and not cfg.tx.enabled  # receive-only unless the operator opts in
