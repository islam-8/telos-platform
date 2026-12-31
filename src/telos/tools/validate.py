"""Live validation checklist: proves each link in the chain (SDR, antenna, drivers, NIC, broker, MCU) with real signals."""

from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass

import numpy as np

from telos.config import Config
from telos.dsp import fm, ofdm
from telos.dsp.spectrum import SpectrumAnalyzer
from telos.hal.base import RxSettings, SdrDevice
from telos.hal.serialnode import parse_tlm
from telos.net import pcap
from telos.net.capture import AfPacketSource, CaptureError
from telos.net.packets import parse_frame


@dataclass
class Result:
    name: str
    status: str  # PASS | FAIL | SKIP
    detail: str
    hint: str = ""


def check_stream(dev: SdrDevice, center_hz: float, fs: float, gain_db: float | None) -> Result:
    """Open, configure, stream 4 x 0.25 s and verify throughput, level and absence of drops."""
    try:
        dev.configure(RxSettings(center_hz, fs, gain_db))
        n = int(0.25 * fs)
        t0 = time.monotonic()
        total = 0
        for _ in range(4):
            x = dev.read(n, timeout_s=3.0)
            total += len(x)
        dt = time.monotonic() - t0
    except Exception as exc:
        return Result("sdr stream", "FAIL", str(exc), "run `telos detect-hw`; check cable/USB port, udev rules and `rtl_test`/`hackrf_info`/`uhd_find_devices`")
    rate = total / dt
    power = float(np.mean(np.abs(x) ** 2))
    live = dev.info.driver != "replay"
    if live and rate < 0.95 * fs:
        return Result("sdr stream", "FAIL", f"measured {rate / 1e6:.2f} MS/s, expected {fs / 1e6:.2f}", "USB bandwidth/CPU: lower the sample rate, use a USB 2.0/3.0 port without a hub, close other SDR apps")
    if power <= 0 or not np.isfinite(power):
        return Result("sdr stream", "FAIL", "received all-zero or invalid samples", "device is streaming nothing: re-plug it and check the driver")
    if dev.stats.overflows:
        return Result("sdr stream", "FAIL", f"{dev.stats.overflows} overflow(s) while streaming", "reduce the sample rate or CPU load; see troubleshooting 'overflows'")
    return Result("sdr stream", "PASS", f"{rate / 1e6:.2f} MS/s, mean power {10 * np.log10(power):.1f} dBFS, no overflows")


def check_spectrum(dev: SdrDevice, cfg: Config) -> Result:
    plan = cfg.phy.plan()
    try:
        dev.configure(RxSettings(plan.center_hz, plan.sample_rate, cfg.phy.gain_db))
        res = SpectrumAnalyzer(plan, cfg.phy.nfft, cfg.phy.dbfs_to_dbm).analyze(dev.read(int(0.2 * plan.sample_rate)))
    except Exception as exc:
        return Result("spectrum", "FAIL", str(exc))
    busy = [c.id for c in res.channels if c.interferer != "none"]
    return Result("spectrum", "PASS", f"noise density {res.noise_density_dbm_hz:.1f} dBm/Hz; channels with interference: {busy or 'none'}",
                  "all channels busy - move the antenna/band or accept degraded operation" if len(busy) == len(res.channels) else "")


def check_fm(dev: SdrDevice, min_stations: int = 2, center_hz: float = 98e6, fs: float = 2.4e6) -> Result:
    """The classic over-the-air proof: find FM broadcasts and demodulate the 19 kHz stereo pilot."""
    if dev.info.driver == "replay":
        return Result("fm broadcast", "SKIP", "replay device has no FM band")
    try:
        dev.configure(RxSettings(center_hz, fs, 30.0))
        iq = dev.read(int(1.0 * fs), timeout_s=5.0)
        stations = fm.scan_fm(iq, fs, center_hz)
    except Exception as exc:
        return Result("fm broadcast", "FAIL", str(exc), "this check needs an SDR that tunes 88-108 MHz and an FM-capable antenna")
    if len(stations) < min_stations:
        return Result("fm broadcast", "FAIL", f"found {len(stations)} station(s), expected >= {min_stations}", "check antenna/gain; try another location or `--gain 40`")
    best = stations[0]
    mpx, rate = fm.fm_demod_mpx(iq, fs, best.freq_hz - center_hz)
    pilot = fm.pilot_snr_db(mpx, rate)
    status = "PASS" if pilot >= 10.0 else "FAIL"
    return Result("fm broadcast", status, f"{len(stations)} stations; strongest {best.freq_hz / 1e6:.1f} MHz ({best.snr_db:.0f} dB SNR), stereo pilot {pilot:.0f} dB",
                  "" if status == "PASS" else "no stereo pilot: the strongest station may be mono or the front-end is overloaded (lower the gain)")


def check_loopback(dev: SdrDevice, cfg: Config, frames: int = 5) -> Result:
    """Cabled TX->RX loopback; needs an armed interlock (see docs/hardware/rf-regulatory-safety.md)."""
    from telos.safety import TxInterlock

    il = TxInterlock(cfg.tx)
    if not dev.info.tx_capable or not il.armed:
        return Result("tx/rx loopback", "SKIP", "TX not armed or device is receive-only", "set tx.enabled + TELOS_ALLOW_TX=1 and declare the attenuation (conducted set-up only)")
    plan = cfg.phy.plan()
    try:  # this check may run on its own, so tune the receiver here rather than relying on an earlier check
        dev.configure(RxSettings(plan.center_hz, plan.sample_rate, cfg.phy.gain_db))
    except Exception as exc:
        return Result("tx/rx loopback", "FAIL", f"cannot configure the receiver: {exc}", "run `telos validate --only stream` first")
    ok = 0
    snrs: list[float] = []
    rng = np.random.default_rng(1)
    for _ in range(frames):
        pl = rng.bytes(48)
        from telos.dsp import channelizer

        wide = channelizer.upsample_baseband(ofdm.build_frame(pl, 2), plan)
        err: list[Exception] = []

        def _tx(wide: np.ndarray = wide, err: list[Exception] = err) -> None:
            time.sleep(0.04)
            try:
                dev.transmit(wide, plan.channel_hz(cfg.phy.initial_channel), plan.sample_rate, float(cfg.tx.gain_db or 0), plan.occupied_bw_hz)
            except Exception as exc:
                err.append(exc)

        th = threading.Thread(target=_tx, daemon=True)
        th.start()
        try:
            rx = dev.read(int((len(wide) / plan.sample_rate + 0.25) * plan.sample_rate) // 1024 * 1024, timeout_s=3.0)
        finally:
            th.join()
        if err:
            return Result("tx/rx loopback", "FAIL", str(err[0]), "interlock denied or TX stream failed")
        r = ofdm.receive(channelizer.extract_channel(rx, plan, cfg.phy.initial_channel), plan.link_fs)
        if r.ok and r.payload == pl:
            ok += 1
        if r.snr_ltf_db is not None:
            snrs.append(r.snr_ltf_db)
    status = "PASS" if ok >= frames - 1 else "FAIL"
    return Result("tx/rx loopback", status, f"{ok}/{frames} frames decoded, SNR {np.mean(snrs):.1f} dB" if snrs else f"{ok}/{frames} decoded, no preamble seen",
                  "" if status == "PASS" else "check the cable chain/attenuators (RX input should be -40..-20 dBm), TX gain and the sample-rate match")


def check_nic(iface: str, seconds: float = 2.0) -> Result:
    """Capture on a real interface while a local UDP burst is generated, then parse what was seen."""
    try:
        src = AfPacketSource(iface)
    except CaptureError as exc:
        return Result(f"nic {iface}", "FAIL", str(exc), "run as root or `setcap cap_net_raw+eip` on the Python binary")
    try:
        if iface == "lo":
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for i in range(20):
                s.sendto(b"telos-nic-check" + bytes([i]), ("127.0.0.1", 40999))
            s.close()
        pkts = src.read(seconds)
    finally:
        src.close()
    if not pkts:
        return Result(f"nic {iface}", "FAIL", "no packets captured", "is the interface up and carrying traffic? try `ping` through it while this runs")
    flows = {p.flow_key for p in pkts}
    return Result(f"nic {iface}", "PASS", f"{len(pkts)} packets, {len(flows)} flows parsed (IPv4/IPv6/TCP/UDP)")


def check_pcap(path: str) -> Result:
    try:
        recs = list(pcap.read_pcap(path))
    except Exception as exc:
        return Result("pcap", "FAIL", str(exc))
    parsed = sum(1 for r in recs if parse_frame(r.data, r.linktype, r.ts, r.orig_len) is not None)
    return Result("pcap", "PASS" if parsed else "FAIL", f"{len(recs)} records, {parsed} IP packets parsed")


def check_mqtt(url: str) -> Result:
    from telos.bus.mqtt import parse_mqtt_url

    try:
        import paho.mqtt.client as mqtt

        p = parse_mqtt_url(url)
        got = threading.Event()
        topic = f"telos/v1/validate/{int(time.time())}"
        cl = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
        if p["username"]:
            cl.username_pw_set(p["username"], p["password"])
        cl.on_connect = lambda c, u, f, rc, pr=None: c.subscribe(topic)
        cl.on_subscribe = lambda c, u, _mid, rc, pr=None: c.publish(topic, b"ok")
        cl.on_message = lambda c, u, msg: got.set()
        cl.connect(p["host"], p["port"], 10)
        cl.loop_start()
        ok = got.wait(5.0)
        cl.loop_stop()
        cl.disconnect()
    except Exception as exc:
        return Result("mqtt", "FAIL", str(exc), "is Mosquitto running and reachable? check credentials/firewall")
    return Result("mqtt", "PASS" if ok else "FAIL", "publish/subscribe round trip ok" if ok else "no round trip within 5 s")


def check_serial(port: str, baud: int = 115200, seconds: float = 4.0) -> Result:
    try:
        import serial

        ser = serial.Serial(port, baud, timeout=1.0)
    except Exception as exc:
        return Result(f"serial {port}", "FAIL", str(exc), "check the port name, permissions (dialout group) and baud rate")
    good = bad = 0
    end = time.monotonic() + seconds
    try:
        while time.monotonic() < end:
            line = ser.readline().decode("ascii", errors="replace")
            if not line.strip():
                continue
            try:
                parse_tlm(line)
                good += 1
            except ValueError:
                bad += 1
    finally:
        ser.close()
    return Result(f"serial {port}", "PASS" if good else "FAIL", f"{good} valid TLM frames, {bad} rejected", "" if good else "no $TLM frames: flash firmware/serial-node and check TX/RX wiring")


def render(results: list[Result]) -> str:
    w = max(len(r.name) for r in results)
    lines = []
    for r in results:
        lines.append(f"{r.status:4}  {r.name.ljust(w)}  {r.detail}")
        if r.hint and r.status == "FAIL":
            lines.append(f"{'':4}  {'':{w}}  -> {r.hint}")
    fails = sum(r.status == "FAIL" for r in results)
    lines.append(f"\n{sum(r.status == 'PASS' for r in results)} passed, {fails} failed, {sum(r.status == 'SKIP' for r in results)} skipped")
    return "\n".join(lines)


def to_json(results: list[Result]) -> str:
    return json.dumps([r.__dict__ for r in results], indent=2)
