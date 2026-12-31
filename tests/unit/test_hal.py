from __future__ import annotations

import numpy as np
import pytest

from fakes import FakeRtlTcpServer, fake_soapy_module
from telos.config import Config, TxCfg
from telos.hal import detect, serialnode, sigmf
from telos.hal.base import DeviceNotFound, RxSettings, SdrError, StreamError, TxNotSupported
from telos.hal.factory import create_sdr
from telos.hal.hostsensors import read_host
from telos.hal.replay import ReplayDevice
from telos.hal.rtltcp import RtlTcpDevice
from telos.hal.soapy import SoapyDevice
from telos.safety import TxDenied, TxInterlock

RNG = np.random.default_rng(3)


# ----------------------------------------------------------------------------- SigMF
@pytest.mark.parametrize("dtype,tol", [("cf32_le", 1e-6), ("ci16_le", 1e-4), ("ci8", 1e-2), ("cu8", 1.2e-2)])
def test_sigmf_roundtrip_and_wraparound(tmp_path, dtype, tol):
    x = (0.6 * (RNG.standard_normal(1000) + 1j * RNG.standard_normal(1000)) / 3).astype(np.complex64)
    sigmf.write(tmp_path / "r", x, 2e6, 433.92e6, dtype, annotations=[{"core:sample_start": 0, "core:sample_count": 10}],
                extra_global={"telos:dbfs_to_dbm": -70.0})
    ds = sigmf.open_dataset(tmp_path / "r")
    assert (ds.datatype, ds.sample_rate, ds.center_hz, ds.n_samples, ds.dbfs_to_dbm) == (dtype, 2e6, 433.92e6, 1000, -70.0)
    assert np.max(np.abs(ds.read(0, 1000) - x)) < tol
    wrapped = ds.read(990, 30)
    assert np.allclose(wrapped[:10], ds.read(990, 10)) and np.allclose(wrapped[10:], ds.read(0, 20))
    assert len(ds.annotations) == 1


def test_sigmf_append_and_bad_datatype(tmp_path):
    sigmf.write(tmp_path / "a", np.ones(100, np.complex64) * 0.1, 1e6, 1e8, "ci16_le")
    sigmf.write(tmp_path / "a", np.ones(50, np.complex64) * 0.1, 1e6, 1e8, "ci16_le", append=True)
    assert sigmf.open_dataset(tmp_path / "a").n_samples == 150
    with pytest.raises(ValueError):
        sigmf.write(tmp_path / "b", np.ones(4, np.complex64), 1e6, 1e8, "cs4")


# ----------------------------------------------------------------------------- replay device
def test_replay_device_is_time_addressed_and_retunable(data_dir):
    cfg = Config(data_dir=data_dir)
    dev = ReplayDevice(f"{data_dir}/iq/scenario.sigmf-data")
    dev.open()
    dev.configure(RxSettings(cfg.phy.center_hz, 2e6, 30.0))
    a, b = dev.read(4096, t_sim=0.5), dev.read(4096, t_sim=0.5)
    assert np.array_equal(a, b) and len(a) == 4096
    assert not np.array_equal(a, dev.read(4096, t_sim=0.9))
    dev.configure(RxSettings(cfg.phy.center_hz, 1e6, None))  # decimated narrow capture inside the recorded band
    dev.retune(cfg.phy.center_hz + 0.25e6)  # virtual retune
    assert len(dev.read(2000, t_sim=0.1)) == 2000
    with pytest.raises(SdrError):
        dev.retune(cfg.phy.center_hz + 3e6)
    with pytest.raises(SdrError):
        dev.configure(RxSettings(cfg.phy.center_hz, 5e6, None))
    dev.close()


def test_replay_device_applies_oscillator_error_and_layer(data_dir):
    cfg = Config(data_dir=data_dir)
    path = f"{data_dir}/iq/scenario.sigmf-data"
    fs, f0 = 2e6, cfg.phy.center_hz
    marks = []
    dev = ReplayDevice(path, layer=lambda x, t, fs_, c: (marks.append(t), x)[1], ppm_error=lambda t: 5.0)
    dev.open()
    dev.configure(RxSettings(f0, fs, None, 0.0))
    x = dev.read(262144, t_sim=1.0)
    from telos.dsp.calibration import estimate_tone

    f, _ = estimate_tone(x, fs, -0.5e6, 60e3)
    assert f == pytest.approx(-0.5e6 - f0 * 5e-6, abs=30)  # beacon drifts by -f0*ppm
    dev.set_ppm(5.0)  # AFC correction cancels it
    f2, _ = estimate_tone(dev.read(262144, t_sim=1.0), fs, -0.5e6, 60e3)
    assert f2 == pytest.approx(-0.5e6, abs=30) and marks


# ----------------------------------------------------------------------------- SoapySDR driver (API-faithful fake)
def test_soapy_driver_configures_streams_and_reports_errors():
    mod = fake_soapy_module()
    dev = SoapyDevice("driver=hackrf", module=mod, settle_s=0.0)
    dev.open()
    assert dev.info.driver == "hackrf" and dev.info.tx_capable and dev.info.serial == "0123"
    s = dev.configure(RxSettings(433.92e6, 2e6, 25.0, 1.5))
    fake = mod.Device.registry[0]
    assert (s.sample_rate, fake.ppm, fake.gain[1], fake.agc) == (2e6, 1.5, 25.0, False)
    mod.Device.read_script = [-1, 1000, -4, 1000, 48]  # timeout, partial, overflow, partial, rest
    x = dev.read(2048, timeout_s=2.0)
    assert len(x) == 2048 and dev.stats.overflows == 1 and dev.last_read_overflowed
    mod.Device.read_script = [-2] * 8
    with pytest.raises(StreamError):
        dev.read(100)
    dev.set_gain(None)
    assert fake.agc is True
    assert dev.sensors() == {"temp": 41.5}
    with pytest.raises(SdrError):
        dev.configure(RxSettings(7e9, 2e6))  # outside the tuning range
    dev.close()
    assert "unmake" in fake.calls


def test_soapy_missing_bindings_and_no_device(monkeypatch):
    import importlib

    monkeypatch.setattr(importlib, "import_module", lambda name: (_ for _ in ()).throw(ImportError(name)))
    with pytest.raises(DeviceNotFound, match="apt install python3-soapysdr"):
        SoapyDevice().open()
    mod = fake_soapy_module()
    mod.Device.enumerate = staticmethod(lambda args="": [])
    with pytest.raises(DeviceNotFound):
        SoapyDevice(module=mod).open()


def test_soapy_transmit_requires_interlock_and_scales_burst(tmp_path):
    mod = fake_soapy_module()
    cfg = TxCfg(enabled=True, gain_db=0.0, max_gain_db=5.0, attenuation_db=60.0, allowlist_hz=[(433.0e6, 435.0e6)], audit_log=str(tmp_path / "tx.jsonl"))
    il = TxInterlock(cfg, env={"TELOS_ALLOW_TX": "1"})
    dev = SoapyDevice(module=mod, interlock=il, settle_s=0.0)
    dev.open()
    dev.configure(RxSettings(433.92e6, 2e6, 20.0))
    burst = (3.0 * np.exp(2j * np.pi * 0.05 * np.arange(4000))).astype(np.complex64)
    dev.transmit(burst, 433.67e6, 2e6, 0.0, 0.4e6)
    fake = mod.Device.registry[0]
    assert fake.written == 4000 and dev.stats.tx_bursts == 1
    with pytest.raises(TxDenied):
        dev.transmit(burst, 2.4e9, 2e6, 0.0, 0.4e6)  # outside the allow-list
    assert dev.stats.tx_denied == 1
    rx_only = SoapyDevice(module=fake_soapy_module(tx_capable=False), interlock=il)
    rx_only.open()
    with pytest.raises(TxNotSupported):
        rx_only.transmit(burst, 433.67e6, 2e6, 0.0, 0.4e6)


# ----------------------------------------------------------------------------- rtl_tcp client
@pytest.mark.parametrize("flush_after", [0, 1, 2, 3])
def test_rtl_tcp_client_handshake_commands_and_streaming(flush_after):
    srv = FakeRtlTcpServer()
    try:
        dev = RtlTcpDevice("127.0.0.1", srv.port)
        dev.open()
        assert dev.tuner == "R820T"
        dev.configure(RxSettings(433.92e6, 2.0e6, 30.0, 3.0))
        for _ in range(flush_after):  # flushes land at arbitrary byte offsets; I/Q alignment must survive them
            dev.read(1000 + 7 * flush_after, timeout_s=3.0)
            dev._flush()
        x = dev.read(16384, timeout_s=3.0)
        assert len(x) == 16384 and x.dtype == np.complex64
        spec = np.abs(np.fft.fft(x))
        assert np.argmax(spec) == pytest.approx(0.1 * 16384, abs=3)
        cmds = dict(srv.commands)
        assert cmds[0x02] == 2_000_000 and cmds[0x01] == 433_920_000 and cmds[0x04] == 300 and cmds[0x03] == 1
        with pytest.raises(SdrError):
            dev.configure(RxSettings(433.92e6, 3.4e6, None))
        with pytest.raises(SdrError):
            dev.configure(RxSettings(3e9, 2e6, None))
        dev.close()
    finally:
        srv.close()


def test_rtl_tcp_rejects_foreign_servers_and_unreachable():
    with pytest.raises(DeviceNotFound):
        RtlTcpDevice("127.0.0.1", 9, connect_timeout=0.3).open()
    import socket
    import threading

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    threading.Thread(target=lambda: (s.accept()[0].sendall(b"HTTP/1.1 200 OK\r\n\r\n"),), daemon=True).start()
    with pytest.raises(DeviceNotFound, match="not an rtl_tcp"):
        RtlTcpDevice("127.0.0.1", s.getsockname()[1]).open()


# ----------------------------------------------------------------------------- detection (fake sysfs)
def _usb(root, name, vid, pid, product, speed="480", serial=None):
    d = root / name
    d.mkdir(parents=True)
    for k, v in (("idVendor", vid), ("idProduct", pid), ("product", product), ("speed", speed)):
        (d / k).write_text(v + "\n")
    if serial:
        (d / "serial").write_text(serial)


def test_detection_of_sdr_embedded_serial_and_nics(tmp_path):
    usb = tmp_path / "usb"
    _usb(usb, "1-1", "0bda", "2838", "RTL2838UHIDIR", serial="00000001")
    _usb(usb, "1-2", "1d50", "6089", "HackRF One", speed="12")
    _usb(usb, "1-3", "10c4", "ea60", "CP2102")
    _usb(usb, "1-4", "dead", "beef", "unknown thing")
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev" / "ttyUSB0").write_text("")
    net = tmp_path / "net" / "eth9"
    net.mkdir(parents=True)
    (net / "operstate").write_text("up\n")
    (tmp_path / "mods").write_text("dvb_usb_rtl28xxu 28672 0 - Live 0x0\n")
    rep = detect.detect_all(usb, tmp_path / "dev", tmp_path / "net", tmp_path / "mods", soapy_module=None, euid=1000, group_names=[])
    names = {d.name for d in rep.devices}
    assert {"RTL-SDR (RTL2838UHIDIR)", "HackRF One", "ttyUSB0", "eth9"} <= names
    assert any(d.family == "esp32" for d in rep.devices) and rep.recommended_mode == "hardware"
    assert next(d for d in rep.devices if d.name == "HackRF One").tx_capable
    text = " | ".join(rep.warnings)
    assert "dvb_usb_rtl28xxu" in text and "SoapySDR Python bindings" in text and "udev" in text
    assert any("USB 1.1" in n for d in rep.devices for n in d.notes)
    assert detect.detect_all(tmp_path / "none", tmp_path / "none", tmp_path / "none", tmp_path / "none").recommended_mode == "emulation"


def test_detection_merges_soapy_enumeration(tmp_path):
    usb = tmp_path / "usb"
    _usb(usb, "1-2", "1d50", "6089", "HackRF One")
    rep = detect.detect_all(usb, tmp_path / "d", tmp_path / "n", tmp_path / "m", soapy_module=fake_soapy_module())
    hack = [d for d in rep.devices if d.soapy_driver == "hackrf"]
    assert len(hack) == 1 and "visible to SoapySDR" in hack[0].notes
    assert rep.soapy_available


# ----------------------------------------------------------------------------- serial telemetry
def test_serial_frames_roundtrip_and_corruption():
    line = serialnode.encode_tlm("stm32-a", 7, 1234.0, 31.5, 3.712, None)
    t = serialnode.parse_tlm(line, ts=5.0)
    assert (t.node_id, t.seq, t.temp_c, t.vbat_v, t.rssi_dbm, t.ts) == ("stm32-a", 7, 31.5, 3.712, None, 5.0)
    for bad in (line.replace("31.50", "31.51"), line[:-2] + "00", "TLM,x", "$TLM,a,1*00", "$TLM,a,b,c,d,e,f*" + serialnode.checksum("TLM,a,b,c,d,e,f")):
        with pytest.raises(serialnode.FrameError):
            serialnode.parse_tlm(bad)


def test_serial_reader_counts_good_and_bad_lines():
    got = []
    r = serialnode.SerialNodeReader("/dev/null", 115200, got.append, node_id="n1")
    assert r.handle_line(serialnode.encode_tlm("", 1, 1, 20.0, 3.3, -60.0)).node_id == "n1"
    assert r.handle_line("garbage") is None and r.handle_line("  ") is None
    assert (r.frames_ok, r.frames_bad, len(got)) == (1, 1, 0 + 1)


def test_serial_reader_thread_with_fake_port():
    import time

    lines = [serialnode.encode_tlm("n", i, i, 20.0, 3.3, None).encode() + b"\r\n" for i in range(3)]

    class Port:
        def readline(self):
            time.sleep(0.01)
            return lines.pop(0) if lines else b""

        def close(self): ...

    got = []
    r = serialnode.SerialNodeReader("fake", 9600, got.append, serial_factory=lambda *a, **k: Port())
    r.start()
    time.sleep(0.3)
    r.stop()
    assert [t.seq for t in got] == [0, 1, 2]


def test_host_sensors_return_plausible_values():
    t = read_host("h1", ts=1.0, seq=3)
    assert t.node_id == "h1" and t.kind == "host" and 0 <= (t.cpu_pct or 0) <= 100 and 0 < (t.mem_pct or 0) <= 100 and t.uptime_s > 0


# ----------------------------------------------------------------------------- factory
def test_factory_selects_backend_by_mode(data_dir):
    il = TxInterlock(TxCfg())
    assert isinstance(create_sdr(Config(data_dir=data_dir), il), ReplayDevice)
    hw = Config(mode="hardware", data_dir=data_dir, nodes={"synthetic": False}, phy={"device": {"driver": "rtltcp"}})
    assert isinstance(create_sdr(hw, il), RtlTcpDevice)
    auto = Config(mode="hardware", data_dir=data_dir, phy={"device": {"driver": "auto", "rtltcp_port": 9}})
    with pytest.raises(DeviceNotFound, match="no SDR found"):
        create_sdr(auto, il)
