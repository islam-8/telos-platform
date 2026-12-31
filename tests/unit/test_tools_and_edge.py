"""Field tools, edge agents and the command line, exercised with fakes, replay captures and local services."""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest

from fakes import FakeMqttClient, LoopbackDevice
from telos import log as telos_log
from telos.cli import main
from telos.config import Config
from telos.dsp import fm
from telos.edge import agent, metrics_relay
from telos.hal import hostsensors, sigmf
from telos.hal.base import DeviceInfo, SdrDevice
from telos.hal.replay import ReplayDevice
from telos.safety import TxInterlock
from telos.sim import datasets
from telos.tools import make_dashboards, record, validate

ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------------- edge agent, relay, host sensors
def test_the_edge_agent_announces_itself_publishes_health_and_says_goodbye(monkeypatch):
    clients = []

    class Client(FakeMqttClient):
        def __init__(self, *a, client_id="x", **kw):
            super().__init__(client_id)
            self.will = None
            clients.append(self)

        def will_set(self, topic, payload, qos=0, retain=False):
            self.will = (topic, json.loads(payload), retain)

        def loop_start(self):
            return None

    ticks = []

    def sleep(_):
        ticks.append(1)
        if len(ticks) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(agent.mqtt, "Client", Client)
    monkeypatch.setattr(agent.time, "sleep", sleep)
    assert agent.run("mqtt://u:p@broker.local:1999", node_id="pi-1", interval_s=0.0) == 0
    c = clients[0]
    assert c.auth == ("u", "p") and c.target == ("broker.local", 1999)
    assert c.will[0] == "telos/v1/node/pi-1/status" and c.will[1]["online"] is False and c.will[2]
    topics = [t for t, _, _ in c.published]
    assert topics.count("telos/v1/node/pi-1/telemetry") == 2
    statuses = [p["online"] for t, p, _ in c.published if t.endswith("/status")]
    assert statuses == [True, False]
    tlm = next(p for t, p, _ in c.published if t.endswith("/telemetry"))
    assert tlm["node_id"] == "pi-1" and "ts" not in tlm and 0 <= tlm["mem_pct"] <= 100


class _Upstream(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"core_metric 1\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        return None


def _serve(server):
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return t


def test_the_metrics_relay_merges_upstreams_and_reports_the_ones_that_are_down(monkeypatch):
    up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    _serve(up)
    urls = [f"http://127.0.0.1:{up.server_port}/metrics", "http://127.0.0.1:1/metrics"]
    relay = ThreadingHTTPServer(("127.0.0.1", 0), metrics_relay.make_handler(urls, timeout=0.5))
    _serve(relay)
    try:
        base = f"http://127.0.0.1:{relay.server_port}"
        with urllib.request.urlopen(base + "/metrics?x=1", timeout=5) as r:
            body = r.read().decode()
        assert "core_metric 1" in body and "upstream http://127.0.0.1:1/metrics unavailable" in body
        with pytest.raises(urllib.error.HTTPError) as nf:
            urllib.request.urlopen(base + "/admin", timeout=5)
        assert nf.value.code == 404
    finally:
        relay.shutdown()
        up.shutdown()
        relay.server_close()
        up.server_close()
    served = []
    monkeypatch.setattr(metrics_relay.ThreadingHTTPServer, "serve_forever", lambda self: served.append(self.server_port))
    assert metrics_relay.main(["http://x/metrics", "--listen", "127.0.0.1:0"]) == 0 and served


def test_host_sensors_read_the_hottest_cpu_zone_and_tolerate_broken_ones(tmp_path):
    for name, kind, temp in (("thermal_zone0", "cpu-thermal", "51250"), ("thermal_zone1", "soc", "60000"),
                             ("thermal_zone2", "battery", "99000"), ("thermal_zone3", "cpu", "garbage")):
        z = tmp_path / name
        z.mkdir()
        (z / "type").write_text(kind)
        (z / "temp").write_text(temp)
    assert hostsensors.cpu_temperature_c(str(tmp_path / "thermal_zone*")) == 60.0
    assert hostsensors.cpu_temperature_c(str(tmp_path / "nothing*")) is None


def test_raspberry_pi_throttling_flags_are_decoded(tmp_path, monkeypatch):
    fake = tmp_path / "vcgencmd"
    fake.write_text("#!/bin/sh\necho throttled=0x50005\n")
    fake.chmod(0o755)
    monkeypatch.setattr(hostsensors.shutil, "which", lambda _: str(fake))
    assert hostsensors.pi_throttled() == 0x50005
    t = hostsensors.read_host("pi", seq=3)
    assert t.extra["undervoltage_now"] == 1.0 and t.extra["throttled_now"] == 1.0 and t.seq == 3 and t.kind == "host"
    fake.write_text("#!/bin/sh\nexit 1\n")
    assert hostsensors.pi_throttled() is None
    monkeypatch.setattr(hostsensors.shutil, "which", lambda _: None)
    assert hostsensors.pi_throttled() is None


def test_json_logging_emits_one_parseable_object_per_line(capsys):
    telos_log.configure_logging("info", json_lines=True)
    try:
        lg = telos_log.get_logger("test")
        lg.info("hello %s", "world")
        try:
            raise ValueError("boom")
        except ValueError:
            lg.exception("failed")
    finally:
        telos_log.configure_logging("warning")
    lines = [json.loads(line) for line in capsys.readouterr().err.strip().splitlines()]
    assert lines[0]["msg"] == "hello world" and lines[0]["logger"] == "telos.test"
    assert lines[1]["level"] == "ERROR" and "ValueError: boom" in lines[1]["exc"]
    assert logging.getLogger("uvicorn.access").level == logging.WARNING


# --------------------------------------------------------------------------------- dashboards and recording
def test_committed_grafana_dashboards_match_the_generator(tmp_path):
    assert make_dashboards.main(["--out", str(tmp_path)]) == 0
    committed = ROOT / "deploy" / "grafana" / "dashboards"
    generated = sorted(p.name for p in tmp_path.glob("*.json"))
    assert generated == sorted(p.name for p in committed.glob("*.json"))
    for name in generated:
        assert json.loads((tmp_path / name).read_text()) == json.loads((committed / name).read_text()), f"{name} is stale: run make dashboards"


@pytest.fixture(scope="module")
def emu_capture(tmp_path_factory):
    d = tmp_path_factory.mktemp("capture")
    cfg = Config(data_dir=str(d), scenario={"capture_s": 4.0})
    datasets.ensure_data(cfg)
    iq = next(Path(d).rglob("*.sigmf-data"))
    return iq.with_suffix("")


def test_recording_writes_a_replayable_sigmf_capture(tmp_path, emu_capture):
    dev = ReplayDevice(emu_capture)
    messages = []
    meta = record.record_iq(dev, tmp_path / "field", 1.5, 433.92e6, 2e6, 30.0, datatype="ci16_le", log=messages.append)
    ds = sigmf.open_dataset(tmp_path / "field")
    assert meta.exists() and ds.n_samples == 3_000_000 and ds.datatype == "ci16_le" and len(messages) == 2
    ds.close()


@pytest.mark.skipif(os.geteuid() != 0, reason="raw sockets need CAP_NET_RAW")
def test_raw_packet_recording_captures_loopback_traffic(tmp_path):
    out = tmp_path / "lo.pcap"

    def burst():
        time.sleep(0.2)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            for i in range(10):
                s.sendto(b"telos" + bytes([i]), ("127.0.0.1", 40998))

    th = threading.Thread(target=burst)
    th.start()
    n = record.record_pcap_raw("lo", out, 0.8)
    th.join()
    assert n >= 10 and out.stat().st_size > 24


# --------------------------------------------------------------------------------- live validation checks
class _Scripted(SdrDevice):
    """A receiver that returns a prepared block, to drive each validation verdict."""

    def __init__(self, block, driver="scripted", overflows=0, error=None):
        super().__init__()
        self.block, self.error = block, error
        self.stats.overflows = overflows
        self.info = DeviceInfo(driver=driver, label="scripted")

    def open(self):
        return None

    def close(self):
        return None

    def configure(self, settings):
        self.settings = settings
        return settings

    def retune(self, center_hz):
        return center_hz

    def set_gain(self, gain_db):
        return None

    def set_ppm(self, ppm):
        return None

    def read(self, n, timeout_s=2.0, t_sim=None):
        if self.error:
            raise OSError(self.error)
        return np.resize(self.block, n).astype(np.complex64)


def _noise(n=4096):
    r = np.random.default_rng(1)
    return 0.01 * (r.standard_normal(n) + 1j * r.standard_normal(n))


@pytest.mark.parametrize(
    "dev,status,needle",
    [
        (_Scripted(_noise(), driver="replay"), "PASS", "no overflows"),
        (_Scripted(np.zeros(16), driver="replay"), "FAIL", "all-zero"),
        (_Scripted(_noise(), driver="replay", overflows=3), "FAIL", "overflow"),
        (_Scripted(_noise(), error="usb gone"), "FAIL", "usb gone"),
    ],
)
def test_stream_check_verdicts(dev, status, needle):
    res = validate.check_stream(dev, 433.92e6, 2.0e6, 30.0)
    assert res.status == status and needle in res.detail


def test_spectrum_check_reports_noise_density_and_failures():
    assert validate.check_spectrum(_Scripted(_noise()), Config()).status == "PASS"
    assert validate.check_spectrum(_Scripted(_noise(), error="nope"), Config()).status == "FAIL"


def _fm_block(fs=2.4e6, pilot=True, offsets=(-0.4e6, 0.5e6), seconds=1.0):
    n = int(fs * seconds)
    t = np.arange(n) / fs
    audio = 0.45 * np.sin(2 * np.pi * 1000 * t) + (0.1 * np.sin(2 * np.pi * 19000 * t) if pilot else 0.0)
    phase = 2 * np.pi * 75e3 * np.cumsum(audio) / fs
    r = np.random.default_rng(2)
    x = 0.001 * (r.standard_normal(n) + 1j * r.standard_normal(n))
    for k, off in enumerate(offsets):
        x = x + (0.3 / (k + 1)) * np.exp(1j * (2 * np.pi * off * t + phase))
    return x.astype(np.complex64)


def test_fm_check_requires_stations_and_a_stereo_pilot():
    good = validate.check_fm(_Scripted(_fm_block()))
    assert good.status == "PASS", good.detail
    stations = fm.scan_fm(_fm_block(), 2.4e6, 98e6)
    assert {round(s.freq_hz / 1e5) for s in stations} >= {976, 985}
    assert validate.check_fm(_Scripted(_fm_block(pilot=False))).status == "FAIL"
    assert validate.check_fm(_Scripted(_noise())).status == "FAIL"
    assert validate.check_fm(_Scripted(_noise(), driver="replay")).status == "SKIP"
    assert validate.check_fm(_Scripted(_noise(), error="x")).status == "FAIL"
    with pytest.raises(ValueError):
        fm.scan_fm(np.zeros(100, np.complex64), 2.4e6, 98e6)


def test_loopback_check_decodes_over_the_software_cable_and_skips_when_unarmed(monkeypatch, tmp_path):
    cfg = Config(mode="hardware", tx={"enabled": True, "gain_db": 0.0, "max_gain_db": 5.0, "attenuation_db": 60.0,
                                      "max_duty_cycle": 0.5, "audit_log": str(tmp_path / "a.jsonl")})
    plan = cfg.phy.plan()
    monkeypatch.delenv("TELOS_ALLOW_TX", raising=False)
    dev = LoopbackDevice(plan.sample_rate, plan.center_hz, TxInterlock(cfg.tx))
    assert validate.check_loopback(dev, cfg).status == "SKIP"
    monkeypatch.setenv("TELOS_ALLOW_TX", "1")
    dev = LoopbackDevice(plan.sample_rate, plan.center_hz, TxInterlock(cfg.tx))
    res = validate.check_loopback(dev, cfg, frames=3)
    assert res.status == "PASS", res.detail
    deaf = LoopbackDevice(plan.sample_rate, plan.center_hz, TxInterlock(cfg.tx), loss_db=160.0)
    assert validate.check_loopback(deaf, cfg, frames=2).status == "FAIL"


def test_network_and_file_checks(tmp_path):
    assert validate.check_nic("does-not-exist0", 0.1).status == "FAIL"
    if os.geteuid() == 0:
        assert validate.check_nic("lo", 0.5).status == "PASS"
    ref = ROOT / "data" / "pcap" / "reference" / "loopback_http.pcap"
    assert validate.check_pcap(str(ref)).status == "PASS"
    (tmp_path / "junk").write_bytes(b"junk")
    assert validate.check_pcap(str(tmp_path / "junk")).status == "FAIL"
    assert validate.check_mqtt("mqtt://127.0.0.1:1").status == "FAIL"
    assert validate.check_serial("/dev/does-not-exist").status == "FAIL"
    results = [validate.Result("a", "PASS", "ok"), validate.Result("b", "FAIL", "bad", "fix it")]
    text = validate.render(results)
    assert "1 passed, 1 failed" in text and "-> fix it" in text
    assert json.loads(validate.to_json(results))[1]["hint"] == "fix it"


@pytest.mark.skipif(shutil.which("mosquitto") is None, reason="mosquitto is not installed")
def test_mqtt_check_passes_against_a_real_broker(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    conf = tmp_path / "m.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n")
    proc = subprocess.Popen(["mosquitto", "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        assert validate.check_mqtt(f"mqtt://127.0.0.1:{port}").status == "PASS"
    finally:
        proc.terminate()
        proc.wait(5)


def test_serial_check_reads_frames_from_a_pseudo_terminal():
    from telos.hal.serialnode import encode_tlm

    master, slave = os.openpty()
    stop = threading.Event()

    def writer():
        seq = 0
        while not stop.is_set():
            seq += 1
            os.write(master, (encode_tlm("stm32", seq, 1.0, 25.0, 3.3, None) + "\n").encode())
            os.write(master, b"noise\n")
            time.sleep(0.1)

    th = threading.Thread(target=writer, daemon=True)
    th.start()
    try:
        res = validate.check_serial(os.ttyname(slave), seconds=1.0)
    finally:
        stop.set()
        th.join(2)
        os.close(master)
        os.close(slave)
    assert res.status == "PASS" and "rejected" in res.detail


# --------------------------------------------------------------------------------- command line
def test_command_line_end_to_end(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    data = str(tmp_path / "data")
    with pytest.raises(SystemExit) as version:
        main(["--version"])
    assert version.value.code == 0
    assert main(["config"]) == 0
    assert main(["detect-hw", "--json"]) == 0
    out = capsys.readouterr().out
    assert '"soapy_available"' in out or "soapy" in out
    assert main(["gen-data", "--data-dir", data, "--duration", "4"]) == 0
    assert main(["run", "--stepped", "4", "--scenario", "quiet", "--data-dir", data]) == 0
    ref = str(ROOT / "data" / "pcap" / "reference" / "loopback_http.pcap")
    assert main(["validate", "--only", "pcap", "--pcap", ref, "--json", "--data-dir", data]) == 0
    assert main(["validate", "--only", "stream", "spectrum", "fm", "--data-dir", data]) == 0
    assert main(["bench", "--steps", "200", "--out", str(tmp_path / "bench.md")]) == 0
    assert "|" in (tmp_path / "bench.md").read_text()
    assert main(["calibrate", "--replay", "--yes", "--data-dir", data, "--out", str(tmp_path / "rx.json")]) in (0, 1)
    assert json.loads((tmp_path / "rx.json").read_text())["device"]
    cfg = tmp_path / "replay.yaml"
    cfg.write_text("phy:\n  device:\n    driver: replay\n    replay_path: " + str(next(Path(data).rglob("*.sigmf-data"))) + "\n")
    assert main(["record", "iq", "--config", str(cfg), "--out", str(tmp_path / "rec"), "--seconds", "0.5"]) == 0
    assert (tmp_path / "rec.sigmf-data").stat().st_size > 0
    if os.geteuid() == 0:
        assert main(["record", "pcap", "--iface", "lo", "--out", str(tmp_path / "c.pcap"), "--seconds", "0.3"]) == 0
    assert main(["validate", "--only", "pcap", "--pcap", str(tmp_path / "missing.pcap"), "--data-dir", data]) == 1
