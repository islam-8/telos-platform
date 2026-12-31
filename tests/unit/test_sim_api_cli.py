from __future__ import annotations

import json
import threading

import numpy as np
import pytest
from fastapi.testclient import TestClient

from telos import cli
from telos.api.app import create_app, snapshot
from telos.bus.topics import T
from telos.config import Config, ScenarioCfg
from telos.dsp.spectrum import SpectrumAnalyzer
from telos.hal.base import RxSettings
from telos.hal.replay import ReplayDevice
from telos.services.platform import build_platform
from telos.sim import datasets
from telos.sim.nodes import SyntheticFleet
from telos.sim.scenario import ScenarioEngine


# ----------------------------------------------------------------------------- scenario engine
def _engine(name="quiet", **kw):
    cfg = Config()
    return ScenarioEngine(ScenarioCfg(name=name, **kw), cfg.phy.plan(), -70.0, 1, active_channel_fn=lambda: 2), cfg.phy.plan()


def test_scenario_events_have_windows_and_can_be_injected_and_cleared():
    eng, _ = _engine("link-outage")
    assert eng.blockage_db(10.0) == 0 and eng.blockage_db(25.0) == 32.0 and eng.blockage_db(45.0) == 0
    assert eng.outaged_paths(65.0) == {"B"} and eng.outaged_paths(10.0) == set()
    ev = eng.inject("blockage", 100.0, 10.0, attenuation_db=12.0)
    assert eng.blockage_db(105.0) == 12.0 and eng.blockage_db(111.0) == 0
    assert eng.clear(ev.id) and eng.blockage_db(105.0) == 0 and not eng.clear("EVT-999")
    for bad in (("interferer", {"channel": 9}), ("interferer", {"style": "laser"}), ("nonsense", {})):
        with pytest.raises(ValueError):
            eng.inject(bad[0], 0.0, 5.0, **bad[1])


def test_thermal_event_ramps_the_front_end_temperature_offset():
    eng, _ = _engine("thermal-drift")
    assert eng.temp_offset_c(10.0, "stm32-rf") == 0
    assert eng.temp_offset_c(35.0, "stm32-rf") == pytest.approx(15.0) and eng.temp_offset_c(70.0, "stm32-rf") == pytest.approx(30.0)
    assert eng.temp_offset_c(70.0, "other-node") == 0


@pytest.mark.parametrize("style", ["wideband", "bursty", "cw", "swept"])
def test_iq_layer_renders_interferers_on_the_requested_channel(style):
    eng, plan = _engine()
    eng.inject("interferer", 0.0, 60.0, channel=3, style=style, excess_db=24.0)
    x = (np.random.default_rng(1).standard_normal(200_000) + 1j * np.random.default_rng(2).standard_normal(200_000)).astype(np.complex64) * 1e-2
    y = eng.iq_layer(x, 1.0, plan.sample_rate, plan.center_hz)
    res = SpectrumAnalyzer(plan, dbfs_to_dbm=-70.0).analyze(y)
    assert res.channels[3].interferer == style and res.channels[3].excess_db > 10 and res.channels[0].interferer == "none"


def test_active_channel_jammer_is_pinned_where_it_started():
    eng, plan = _engine()
    ev = eng.inject("interferer", 0.0, 60.0, channel="active", style="wideband")
    x = np.zeros(8192, np.complex64)
    eng.iq_layer(x, 1.0, plan.sample_rate, plan.center_hz)
    assert ev.params["channel"] == 2
    eng.active_channel_fn = lambda: 0  # the link moved, the jammer must not follow instantly
    eng.iq_layer(x, 2.0, plan.sample_rate, plan.center_hz)
    assert ev.params["channel"] == 2


def test_fleet_couples_temperature_to_oscillator_drift():
    eng, _ = _engine("thermal-drift")
    fleet = SyntheticFleet(1, eng)
    ppm0 = fleet.ppm_error()
    for t in range(1, 80):
        out = fleet.step(float(t), float(t), 0.4)
    assert {n.node_id for n in out} == {"esp32-mast", "rpi-gw", "stm32-rf"}
    assert fleet.sdr_temperature_c > 55 and fleet.ppm_error() > ppm0 + 6  # +0.45 ppm per degree C


def test_datasets_are_idempotent_and_regenerate_when_stale(tmp_path):
    cfg = Config(data_dir=str(tmp_path), scenario={"capture_s": 2.0})
    iq, pc = datasets.ensure_data(cfg)
    stamp = iq.stat().st_mtime_ns
    assert datasets.ensure_data(cfg)[0].stat().st_mtime_ns == stamp
    cfg2 = Config(data_dir=str(tmp_path), scenario={"capture_s": 2.0}, phy={"center_hz": 434.5e6})
    datasets.ensure_data(cfg2)
    assert iq.stat().st_mtime_ns != stamp
    from telos.hal import sigmf

    assert sigmf.open_dataset(iq).center_hz == 434.5e6 and pc.stat().st_size > 1e6


# ----------------------------------------------------------------------------- API
@pytest.fixture()
def api(emu_cfg):
    cfg = emu_cfg.model_copy(update={"scenario": emu_cfg.scenario.model_copy(update={"name": "interference-hop"})})
    p = build_platform(cfg, stepped=True)
    for _ in range(6):
        p.step()
    return p, TestClient(create_app(p, token="s3cret"))


def test_read_endpoints_serve_live_state(api):
    p, c = api
    assert c.get("/healthz").json()["status"] in ("ok", "degraded") and c.get("/readyz").status_code == 200
    metrics = c.get("/metrics")
    assert metrics.status_code == 200 and "telos_link_sinr_db" in metrics.text and "telos_net_path_delivered_bps" in metrics.text
    state = c.get("/api/v1/state").json()
    assert {"spectrum", "link", "net", "alarms", "decisions", "nodes", "tx", "mode"} <= set(state) and state["mode"] == "emulation"
    assert state["spectrum"]["channels"][1]["id"] == 1 and len(state["spectrum"]["psd_dbm"]) == 256
    for path in ("/api/v1/spectrum", "/api/v1/link", "/api/v1/net", "/api/v1/nodes", "/api/v1/slo", "/api/v1/tx", "/api/v1/devices", "/api/v1/topics", "/api/v1/incidents", "/api/v1/decisions"):
        assert c.get(path).status_code == 200, path
    assert c.get("/api/v1/tx").json()["armed"] is False and "telos/v1/ran/link" in c.get("/api/v1/topics").json()
    assert "TELOS Operations Console" in c.get("/").text
    assert c.get("/api/v1/scenario").json()["name"] == "interference-hop"
    assert c.get("/api/v1/alarms?limit=0").status_code == 422


def test_control_endpoints_require_the_bearer_token(api):
    p, c = api
    body = {"kind": "blockage", "duration_s": 5, "params": {"attenuation_db": 10}}
    assert c.post("/api/v1/scenario/inject", json=body).status_code == 401
    assert c.post("/api/v1/scenario/inject", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    good = {"Authorization": "Bearer s3cret"}
    ev = c.post("/api/v1/scenario/inject", json=body, headers=good)
    assert ev.status_code == 200 and ev.json()["kind"] == "blockage"
    assert c.post("/api/v1/scenario/inject", json={"kind": "interferer", "params": {"channel": 99}}, headers=good).status_code == 422
    assert c.delete(f"/api/v1/scenario/{ev.json()['id']}", headers=good).status_code == 200 and c.delete("/api/v1/scenario/EVT-X", headers=good).status_code == 404
    assert c.post("/api/v1/control/ai", json={"enabled": False}, headers=good).json() == {"ai_enabled": False} and p.ai_enabled is False
    disabled = TestClient(create_app(p, token=""))
    assert disabled.post("/api/v1/control/ai", json={"enabled": True}).status_code == 403


def test_operator_commands_flow_through_the_control_bus(api):
    p, c = api
    good = {"Authorization": "Bearer s3cret"}
    p.ai_enabled = False  # keep the AI from overriding the operator in this test
    assert c.post("/api/v1/control/channel", json={"channel": 3}, headers=good).status_code == 200
    assert c.post("/api/v1/control/channel", json={"channel": 12}, headers=good).status_code == 422
    assert c.post("/api/v1/control/path", json={"traffic_class": "all", "path": "B"}, headers=good).status_code == 200
    assert c.post("/api/v1/control/path", json={"traffic_class": "voice", "path": "Z"}, headers=good).status_code == 422
    p.step()
    assert p.phy.active_channel == 3
    assert p.state.latest(T.NETKPI).weights["voice"]["B"] == 1.0
    acks = [a for a in p.state.history(T.ACK) if a.action_id.startswith("OPR-")]
    assert len(acks) == 2 and all(a.ok for a in acks)
    c.post("/api/v1/control/tx/kill", headers=good)
    assert c.get("/api/v1/tx").json()["killed"] is True


def test_alertmanager_webhook_becomes_an_external_alarm(api):
    p, c = api
    good = {"Authorization": "Bearer s3cret"}
    def hook(status):
        return {"alerts": [{"status": status, "fingerprint": "abc123", "labels": {"alertname": "HighLatency", "severity": "critical", "instance": "node:9100"}, "annotations": {"summary": "p95 latency"}}]}
    assert c.post("/api/v1/webhooks/alertmanager", json=hook("firing"), headers=good).json() == {"ingested": 1}
    assert next(a for a in c.get("/api/v1/alarms").json() if a["id"] == "PRM-abc123")["severity"] == "critical"
    c.post("/api/v1/webhooks/alertmanager", json=hook("resolved"), headers=good)
    assert not [a for a in c.get("/api/v1/alarms").json() if a["id"] == "PRM-abc123"]


def test_websocket_streams_a_snapshot_per_tick(api):
    p, c = api
    with c.websocket_connect("/ws/stream") as ws:
        first = ws.receive_json()
        threading.Timer(0.2, p.step).start()
        second = ws.receive_json()
    assert second["t_rel"] > first["t_rel"] and second["link"]["mcs"] in range(8)
    assert snapshot(p)["version"]


# ----------------------------------------------------------------------------- CLI
def test_cli_commands_end_to_end(tmp_path, capsys, data_dir):
    assert cli.main(["detect-hw", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["recommended_mode"] in ("emulation", "hardware") and isinstance(rep["devices"], list)
    assert cli.main(["config", "--mode", "emulation"]) == 0 and "mode: emulation" in capsys.readouterr().out
    assert cli.main(["gen-data", "--data-dir", str(tmp_path), "--duration", "2"]) == 0 and "IQ capture" in capsys.readouterr().out
    assert cli.main(["run", "--stepped", "8", "--scenario", "quiet", "--data-dir", data_dir]) == 0
    out = capsys.readouterr().out
    assert "link: SINR" in out and "control=" in out
    assert cli.main(["bench", "--steps", "400"]) == 0 and "Link-adaptation benchmark" in capsys.readouterr().out
    (tmp_path / "x.pcap").write_bytes(b"")
    assert cli.main(["validate", "--only", "pcap", "--pcap", str(tmp_path / "x.pcap")]) == 1  # empty file: reported, not crashed
    assert "FAIL" in capsys.readouterr().out
    assert cli.main(["service", "ran"]) == 2  # microservice mode refuses to run without a broker
    assert cli.main(["config", "--config", str(tmp_path / "nope.yaml")]) == 2


def test_cli_calibrate_against_the_emulation_capture(tmp_path, capsys, data_dir):
    out = tmp_path / "cal.json"
    rc = cli.main(["calibrate", "dc-iq", "--replay", "--yes", "--out", str(out), "--data-dir", data_dir])
    assert rc == 0 and json.loads(out.read_text())["iq_matrix"] and "PASS" in capsys.readouterr().out


def test_replay_device_listing_is_usable_by_calibration_defaults(data_dir):
    dev = ReplayDevice(f"{data_dir}/iq/scenario.sigmf-data")
    dev.open()
    assert dev.configure(RxSettings(433.92e6, 2e6, 30.0)).sample_rate == 2e6
