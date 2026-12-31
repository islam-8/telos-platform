"""Fault injection at the system boundaries: malformed configuration, captures, calibration, packets and commands."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import numpy as np
import pytest
import yaml
from pydantic import ValidationError

from telos.config import Config, load_config
from telos.dsp.calibration import CalibrationError, RxCalibration
from telos.hal import sigmf
from telos.hal.base import SdrError
from telos.hal.replay import ReplayDevice
from telos.net import packets, pcap, traffic
from telos.transport.runner import CommandError, Runner, check_iface

# --------------------------------------------------------------------------------- configuration
INVALID_CONFIGS = {
    "negative tick": {"tick_s": -1},
    "tick too large": {"tick_s": 1000},
    "unknown top-level key": {"phyy": {}},
    "unknown nested key": {"phy": {"nfftt": 1}},
    "unknown mode": {"mode": "satellite"},
    "zero channels": {"phy": {"channels": {"count": 0}}},
    "channel plan does not fit the capture": {"phy": {"channels": {"count": 16, "spacing_hz": 500e3}}},
    "link rate is not a divisor of the capture rate": {"phy": {"channels": {"link_fs": 700e3}}},
    "initial channel out of range": {"phy": {"initial_channel": 9}},
    "allowed channels exclude the initial one": {"phy": {"allowed_channels": [0, 2]}},
    "allowed channel out of range": {"phy": {"allowed_channels": [1, 7]}},
    "allowed channels empty": {"phy": {"allowed_channels": []}},
    "tx enabled in emulation": {"tx": {"enabled": True, "gain_db": 0, "max_gain_db": 1}},
    "tx enabled without gain limits": {"mode": "hardware", "tx": {"enabled": True}},
    "tx gain above the ceiling": {"mode": "hardware", "tx": {"enabled": True, "gain_db": 9, "max_gain_db": 3}},
    "allow-list range reversed": {"tx": {"allowlist_hz": [[2e9, 1e9]]}},
    "duplicate path names": {"transport": {"paths": [{"name": "A"}, {"name": "A"}], "primary": "A"}},
    "primary path unknown": {"transport": {"primary": "Z"}},
    "unknown path kind": {"transport": {"paths": [{"name": "A", "kind": "pigeon"}], "primary": "A"}},
    "bler target out of range": {"ran": {"bler_target": 0.9}},
    "zero HARQ transmissions": {"ran": {"harq_max_tx": 0}},
    "api port out of range": {"api": {"port": 70000}},
    "text where a number belongs": {"phy": {"sample_rate": "fast"}},
    "negative sample rate": {"phy": {"sample_rate": -1}},
    "zero block length": {"phy": {"block_s": 0.0}},
    "unknown scenario": {"scenario": {"name": "meteor"}},
    "serial port without a device": {"nodes": {"serial_ports": [{"baud": 9600}]}},
    "zero duty cycle": {"tx": {"max_duty_cycle": 0}},
    "zero traffic target": {"traffic": {"target_mbps": 0}},
    "rtl_tcp port zero": {"phy": {"device": {"rtltcp_port": 0}}},
}


@pytest.mark.parametrize("doc", INVALID_CONFIGS.values(), ids=INVALID_CONFIGS.keys())
def test_invalid_configuration_is_rejected(doc):
    with pytest.raises(ValidationError):
        Config.model_validate(doc)


def test_loader_reports_unusable_files_and_environment_with_clear_errors(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "missing.yaml", env={})
    with pytest.raises(FileNotFoundError):
        load_config(None, env={"TELOS_CONFIG": str(tmp_path / "missing.yaml")})
    broken = tmp_path / "broken.yaml"
    broken.write_text("phy: [unclosed\n  - x: : :", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid YAML"):
        load_config(broken, env={})
    listing = tmp_path / "list.yaml"
    listing.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mapping"):
        load_config(listing, env={})
    binary = tmp_path / "binary.yaml"
    binary.write_bytes(b"\xff\xfe\x00garbage")
    with pytest.raises(ValueError):
        load_config(binary, env={})
    empty = tmp_path / "empty.yaml"
    empty.write_text("", encoding="utf-8")
    assert load_config(empty, env={}).mode.value == "emulation"  # an empty file means "all defaults"
    with pytest.raises(ValueError, match="TELOS_TICK_S"):
        load_config(None, env={"TELOS_TICK_S": "soon"})
    with pytest.raises(ValueError, match="TELOS_API_PORT"):
        load_config(None, env={"TELOS_API_PORT": "http"})
    with pytest.raises(ValidationError):
        load_config(None, env={"MODE": "quantum"})


def test_cli_exit_codes_distinguish_usage_errors_from_environment_failures(tmp_path, capsys):
    from telos.cli import main

    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"tick_s": -5}), encoding="utf-8")
    assert main(["config", "--config", str(bad)]) == 2
    assert main(["config", "--config", str(tmp_path / "nope.yaml")]) == 2
    err = capsys.readouterr().err
    assert err.count("error:") == 2
    ok = tmp_path / "ok.yaml"
    ok.write_text("tick_s: 2.0\n", encoding="utf-8")
    assert main(["config", "--config", str(ok)]) == 0


# --------------------------------------------------------------------------------- SigMF recordings
def _good_recording(tmp_path: Path) -> Path:
    base = tmp_path / "rec"
    x = (np.exp(2j * np.pi * 0.01 * np.arange(4096))).astype(np.complex64)
    sigmf.write(base, x, 1e6, 433.92e6, "cf32_le")
    return base


def _meta(base: Path) -> Path:
    return base.with_suffix(".sigmf-meta")


def _data(base: Path) -> Path:
    return base.with_suffix(".sigmf-data")


def _corrupt(base: Path, how: str) -> None:
    meta = json.loads(_meta(base).read_text())
    if how == "invalid json":
        _meta(base).write_text("{not json")
    elif how == "binary meta":
        _meta(base).write_bytes(b"\xff\xfe\x00\x01")
    elif how == "meta is a list":
        _meta(base).write_text("[1, 2, 3]")
    elif how == "no global":
        del meta["global"]
        _meta(base).write_text(json.dumps(meta))
    elif how == "missing datatype":
        del meta["global"]["core:datatype"]
        _meta(base).write_text(json.dumps(meta))
    elif how == "unsupported datatype":
        meta["global"]["core:datatype"] = "cf64_le"
        _meta(base).write_text(json.dumps(meta))
    elif how == "missing sample rate":
        del meta["global"]["core:sample_rate"]
        _meta(base).write_text(json.dumps(meta))
    elif how == "zero sample rate":
        meta["global"]["core:sample_rate"] = 0
        _meta(base).write_text(json.dumps(meta))
    elif how == "text sample rate":
        meta["global"]["core:sample_rate"] = "fast"
        _meta(base).write_text(json.dumps(meta))
    elif how == "text frequency":
        meta["captures"][0]["core:frequency"] = "high"
        _meta(base).write_text(json.dumps(meta))
    elif how == "no data file":
        _data(base).unlink()
    elif how == "empty data file":
        _data(base).write_bytes(b"")
    elif how == "less than one sample":
        _data(base).write_bytes(b"\x01\x02\x03")
    else:  # pragma: no cover - guards the parametrisation
        raise AssertionError(how)


CORRUPTIONS = [
    "invalid json", "binary meta", "meta is a list", "no global", "missing datatype", "unsupported datatype",
    "missing sample rate", "zero sample rate", "text sample rate", "text frequency", "no data file", "empty data file",
    "less than one sample",
]


@pytest.mark.parametrize("how", CORRUPTIONS)
def test_corrupt_recordings_fail_with_a_descriptive_error_and_never_crash_the_replay_device(tmp_path, how):
    base = _good_recording(tmp_path)
    _corrupt(base, how)
    with pytest.raises(sigmf.SigmfError):
        sigmf.open_dataset(base)
    with pytest.raises(SdrError, match="rec"):
        ReplayDevice(base).open()


def test_truncated_recordings_keep_the_complete_samples_and_wrap_correctly(tmp_path):
    base = _good_recording(tmp_path)
    raw = _data(base).read_bytes()
    _data(base).write_bytes(raw[: 8 * 1000 + 5])  # 1000 whole complex samples plus 5 stray bytes
    ds = sigmf.open_dataset(base)
    assert ds.n_samples == 1000
    assert len(ds.read(900, 300)) == 300  # wraps around the end of the shortened recording
    ds.close()


# --------------------------------------------------------------------------------- calibration files
@pytest.mark.parametrize(
    "text",
    [
        "{broken", "[]", "42", '{"ppm": "fast"}', '{"unknown_field": 1}', '{"iq_matrix": [1, 0, 0]}',
        '{"iq_matrix": "identity"}', '{"ppm": NaN}', '{"dc_real": Infinity}', '{"gain_offsets_db": {"30": "loud"}}',
        '{"gain_offsets_db": []}', '{"noise_floor_dbfs": 5}',
    ],
)
def test_corrupt_calibration_files_are_rejected_clearly(tmp_path, text):
    f = tmp_path / "rx.json"
    f.write_text(text, encoding="utf-8")
    with pytest.raises(CalibrationError):
        RxCalibration.load(f)


def test_missing_calibration_file_and_a_roundtrip(tmp_path):
    with pytest.raises(CalibrationError, match="cannot read"):
        RxCalibration.load(tmp_path / "missing.json")
    cal = RxCalibration(ppm=1.5, dc_real=0.01, gain_offsets_db={"30": -71.0})
    cal.save(tmp_path / "rx.json")
    assert RxCalibration.load(tmp_path / "rx.json").ppm == 1.5


def test_the_platform_refuses_to_start_with_a_corrupt_calibration_file(tmp_path, data_dir):
    from telos.services.platform import build_platform

    bad = tmp_path / "rx.json"
    bad.write_text("{oops", encoding="utf-8")
    cfg = Config(data_dir=data_dir, scenario={"capture_s": 4.0}, phy={"calibration_file": str(bad)})
    with pytest.raises(CalibrationError):
        build_platform(cfg, stepped=True)


# --------------------------------------------------------------------------------- PCAP files and packets
def _good_pcap(tmp_path: Path) -> Path:
    path = tmp_path / "ok.pcap"
    with pcap.PcapWriter(path) as w:
        for i in range(5):
            w.write(1.0 + i, traffic.build_frame(0x0A000001, 0x0A000002, 17, 5000, 6000, 120, 0, i))
    return path


def test_pcap_reader_survives_every_kind_of_damage(tmp_path):
    good = _good_pcap(tmp_path).read_bytes()
    assert len(list(pcap.read_pcap(_good_pcap(tmp_path)))) == 5
    cases = {
        "empty": b"",
        "too short": b"\xd4\xc3\xb2",
        "not a capture": b"GET / HTTP/1.1\r\n\r\n" * 4,
        "header only": good[:24],
        "truncated global header": good[:20] + b"\x00" * 6,
        "truncated record header": good[:24 + 7],
        "truncated record body": good[: 24 + 16 + 30],
        "absurd captured length": good[:24] + struct.pack("<IIII", 1, 0, 0xFFFFFFFF, 0xFFFFFFFF) + b"x" * 40,
        "trailing junk": good + b"\x00" * 9,
    }
    for name, blob in cases.items():
        f = tmp_path / "case.pcap"
        f.write_bytes(blob)
        try:
            records = list(pcap.read_pcap(f))
        except pcap.PcapError:
            continue  # a clear, typed failure is acceptable
        assert all(isinstance(r.data, bytes) for r in records), name
    ng = tmp_path / "ng.pcapng"
    shb = struct.pack("<IIIHHqI", 0x0A0D0D0A, 28, 0x1A2B3C4D, 1, 0, -1, 28)
    ng.write_bytes(shb + struct.pack("<II", 6, 0))  # block with length zero must not loop forever
    assert list(pcap.read_pcap(ng)) == []


def test_replaying_an_unusable_pcap_fails_with_a_message_not_a_crash(tmp_path):
    junk = tmp_path / "junk.pcap"
    junk.write_bytes(b"not a pcap at all, just text")
    with pytest.raises(ValueError):
        traffic.load_pcap_timeline([str(junk)], 1e6)
    empty = tmp_path / "empty.pcap"
    with pcap.PcapWriter(empty):
        pass
    with pytest.raises(ValueError):
        traffic.load_pcap_timeline([str(empty)], 1e6)
    with pytest.raises(FileNotFoundError):
        traffic.load_pcap_timeline([str(tmp_path / "absent.pcap")], 1e6)


def _frames() -> dict[str, tuple[bytes, int]]:
    ip6 = bytes([0x60, 0, 0, 0, 0, 12, 17, 64]) + b"\x20\x01\x0d\xb8" + b"\x00" * 11 + b"\x01" + b"\x20\x01\x0d\xb8" + b"\x00" * 11 + b"\x02" + struct.pack(">HHHH", 5000, 6000, 12, 0) + b"abcd"
    inner = traffic.build_frame(0xC0A80001, 0xC0A80002, 6, 80, 40000, 600, 0, 3)[14:]
    gtp = struct.pack(">BBHI", 0x30, 0xFF, len(inner), 0xCAFE) + inner
    udp = struct.pack(">HHHH", 2152, 2152, 8 + len(gtp), 0) + gtp
    outer = struct.pack(">BBHHHBBHII", 0x45, 0, 20 + len(udp), 1, 0, 64, 17, 0, 0x0A000001, 0x0A000002) + udp
    return {
        "rtp": (traffic.build_frame(1, 2, 17, 12000, 24000, 200, 46, 1, rtp=(77, 1600, 0xDEADBEEF)), 1),
        "tcp": (traffic.build_frame(1, 2, 6, 443, 50000, 1500, 0, 1, tcp_seq=99), 1),
        "ipv6": (b"\x02" * 12 + struct.pack(">HHH", 0x8100, 5, 0x86DD) + ip6, 1),
        "gtp-u": (struct.pack(">HHH8sH", 0, 1, 6, b"\0" * 8, 0x0800) + outer, 113),
    }


@pytest.mark.parametrize("name", ["rtp", "tcp", "ipv6", "gtp-u"])
def test_every_truncation_of_a_valid_frame_parses_or_is_ignored(name):
    frame, linktype = _frames()[name]
    assert packets.parse_frame(frame, linktype) is not None  # the intact frame is understood
    for cut in range(len(frame)):
        pkt = packets.parse_frame(frame[:cut], linktype)
        assert pkt is None or isinstance(pkt, packets.Pkt)


def test_bit_flips_in_valid_frames_never_raise():
    rng = np.random.default_rng(3)
    for name, (frame, linktype) in _frames().items():
        for _ in range(300):
            buf = bytearray(frame)
            for pos in rng.integers(0, len(buf), size=int(rng.integers(1, 6))):
                buf[int(pos)] ^= 1 << int(rng.integers(0, 8))
            packets.parse_frame(bytes(buf), linktype)
        assert name  # every format exercised


# --------------------------------------------------------------------------------- command execution
HOSTILE_ARGUMENTS = [
    "; rm -rf /", "$(id)", "`id`", "a b", "a\nb", "a\x00b", "", "x" * 257, "a|b", "a&b", "a>b", "a<b", "a'b", 'a"b', "a\\b",
    "{ type filter hook input priority 0 ; }; flush ruleset", "{ type filter hook bogus priority 0 ; }", "$HOME", "*", "a;b",
]


@pytest.mark.parametrize("arg", HOSTILE_ARGUMENTS)
def test_the_runner_refuses_hostile_arguments_before_anything_runs(arg):
    runner = Runner(dry_run=True)
    with pytest.raises(ValueError, match="refusing argument"):
        runner.run(["ip", "route", arg])
    assert runner.history == []  # nothing was recorded or executed


def test_the_runner_rejects_non_string_arguments_and_bad_interface_names():
    runner = Runner(dry_run=True)
    for bad in (None, 5, b"ip", ["ip"]):
        with pytest.raises(ValueError):
            runner.run(["ip", bad])  # type: ignore[list-item]
    for name in ("", "x" * 33, "eth0;reboot", "eth 0", "../etc"):
        with pytest.raises(ValueError):
            check_iface(name)
    assert check_iface("veth-a.1@if2") == "veth-a.1@if2"


def test_the_runner_reports_missing_binaries_failures_and_timeouts():
    with pytest.raises(CommandError) as missing:
        Runner().run(["definitely-not-a-real-binary-xyz", "--help"])
    assert missing.value.rc == 127
    with pytest.raises(CommandError) as failing:
        Runner().run(["false"])
    assert failing.value.rc == 1
    assert Runner().run(["false"], check=False).rc == 1
    with pytest.raises(CommandError) as slow:
        Runner(timeout_s=0.2).run(["sleep", "5"])
    assert slow.value.rc == 124 and "timed out" in str(slow.value)
    runner = Runner(dry_run=True, prefix=["ip", "netns", "exec", "ns1"])
    assert runner.run(["tc", "qdisc", "show"]).rc == 0 and runner.history == [["tc", "qdisc", "show"]]
