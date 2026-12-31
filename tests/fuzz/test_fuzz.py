"""Deterministic fuzz tests: random and mutated inputs against every parser, codec and control-plane entry point.

Each target states an invariant ("never raises anything but X", "round-trips", "matches a reference oracle"). The number of
iterations scales with ``TELOS_FUZZ_ITERS`` (default 300; ``make fuzz`` runs 20000) and runs are reproducible through
``TELOS_FUZZ_SEED``.
"""

from __future__ import annotations

import json
import math
import os
import re
import string
import struct
import zlib

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from telos import models as m
from telos.ai.anomaly import AnomalyEnsemble
from telos.ai.forecast import KalmanTrend
from telos.ai.guardrails import Guardrails
from telos.api.app import create_app
from telos.bus.topics import T, parse_event, topic_matches
from telos.config import Config, GuardCfg
from telos.dsp import fec, ofdm
from telos.dsp.spectrum import SpectrumAnalyzer
from telos.hal import serialnode, sigmf
from telos.net import packets, pcap, traffic
from telos.plan import ChannelPlan
from telos.ran.abstraction import default_model
from telos.ran.amc import OllaAmc
from telos.services.platform import build_platform
from telos.telemetry.faults import AlarmManager, load_rules
from telos.telemetry.slo import SloTracker
from telos.transport.runner import Runner

ITERS = int(os.environ.get("TELOS_FUZZ_ITERS", "300"))
SEED = int(os.environ.get("TELOS_FUZZ_SEED", "20260101"))


def rng_for(name: str) -> np.random.Generator:
    return np.random.default_rng([SEED, zlib.crc32(name.encode())])


def mutate(rng: np.random.Generator, data: bytes) -> bytes:
    """Apply 1-6 random edits: bit flips, deletions, insertions, duplications, truncation, boundary bytes."""
    b = bytearray(data)
    for _ in range(int(rng.integers(1, 7))):
        op = int(rng.integers(0, 6))
        pos = int(rng.integers(0, len(b) + 1))
        n = int(rng.integers(1, 9))
        if op == 0 and b:
            b[min(pos, len(b) - 1)] ^= 1 << int(rng.integers(0, 8))
        elif op == 1:
            del b[pos : pos + n]
        elif op == 2:
            b[pos:pos] = rng.bytes(n)
        elif op == 3:
            b[pos:pos] = b[pos : pos + n * 4]
        elif op == 4:
            del b[pos:]
        else:
            b[pos : pos + n] = bytes([0x00 if rng.random() < 0.5 else 0xFF]) * n
    return bytes(b)


# --------------------------------------------------------------------------------- captures and packets
def _pcap_seed(nanos: bool, big: bool) -> bytes:
    e = ">" if big else "<"
    magic = 0xA1B23C4D if nanos else 0xA1B2C3D4
    out = struct.pack(e + "IHHiIII", magic, 2, 4, 0, 0, 65535, 1)
    for i in range(4):
        frame = traffic.build_frame(1, 2, 17, 10, 20, 100 + i, 0, i)
        out += struct.pack(e + "IIII", i, 5, len(frame), len(frame)) + frame
    return out


def _pcapng_seed() -> bytes:
    def block(kind: int, body: bytes) -> bytes:
        total = 12 + len(body) + (-len(body) % 4)
        return struct.pack("<II", kind, total) + body + b"\x00" * (-len(body) % 4) + struct.pack("<I", total)

    frame = traffic.build_frame(1, 2, 6, 10, 20, 200, 0, 1)
    shb = block(0x0A0D0D0A, struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1))
    idb = block(1, struct.pack("<HHI", 1, 0, 65535))
    epb = block(6, struct.pack("<IIIII", 0, 0, 1000, len(frame), len(frame)) + frame)
    return shb + idb + epb * 3


def test_fuzz_capture_reader_only_fails_with_pcap_error(tmp_path):
    rng = rng_for("pcap")
    seeds = [_pcap_seed(False, False), _pcap_seed(True, True), _pcapng_seed()]
    f = tmp_path / "fz.pcap"
    for i in range(ITERS):
        blob = mutate(rng, seeds[i % len(seeds)]) if i % 10 else rng.bytes(int(rng.integers(0, 200)))
        f.write_bytes(blob)
        try:
            for n, rec in enumerate(pcap.read_pcap(f)):
                assert isinstance(rec.data, bytes) and n < 10_000
                packets.parse_frame(rec.data, rec.linktype)
        except pcap.PcapError:
            continue


@pytest.mark.parametrize("linktype", [0, 1, 101, 113, 276, 999])
def test_fuzz_packet_parser_returns_none_or_a_sane_packet(linktype):
    rng = rng_for(f"packets-{linktype}")
    seeds = [
        traffic.build_frame(1, 2, 17, 12000, 24000, 200, 46, 1, rtp=(7, 8, 9)),
        traffic.build_frame(3, 4, 6, 443, 5000, 1500, 0, 2, tcp_seq=1),
        b"\x00" * 64,
    ]
    for i in range(ITERS):
        frame = mutate(rng, seeds[i % 3]) if i % 7 else rng.bytes(int(rng.integers(0, 300)))
        p = packets.parse_frame(frame, linktype)
        if p is not None:
            assert 0 <= p.proto <= 255 and 0 <= p.sport <= 65535 and 0 <= p.dport <= 65535 and p.l3_len >= 0


# --------------------------------------------------------------------------------- serial telemetry
def test_fuzz_serial_frames_roundtrip_and_reject_with_frame_error_only():
    rng = rng_for("serial")
    alphabet = string.printable + "\x00\x7f\u00e9"
    for i in range(ITERS):
        node = "n" + str(int(rng.integers(0, 1000)))
        values = [None if rng.random() < 0.2 else float(np.round(rng.uniform(-50, 120), 2)) for _ in range(3)]
        line = serialnode.encode_tlm(node, i, float(rng.integers(0, 10**6)), *values)
        t = serialnode.parse_tlm(line)
        assert t.node_id == node and t.seq == i
        for got, want in ((t.temp_c, values[0]), (t.vbat_v, values[1]), (t.rssi_dbm, values[2])):
            assert (got is None) == (want is None) and (got is None or abs(got - want) <= 0.51)
        if i % 2:
            bad = mutate(rng, line.encode()).decode("latin-1")
        else:
            bad = "".join(alphabet[int(k)] for k in rng.integers(0, len(alphabet), int(rng.integers(0, 80))))
        try:
            parsed = serialnode.parse_tlm(bad)
        except serialnode.FrameError:
            continue
        for v in (parsed.temp_c, parsed.vbat_v, parsed.rssi_dbm, parsed.uptime_s):
            assert v is None or math.isfinite(v), bad


def test_serial_frames_with_non_finite_numbers_are_rejected():
    for value in ("nan", "inf", "-inf", "1e999"):
        body = f"TLM,n,1,5,{value},3.3,"
        with pytest.raises(serialnode.FrameError):
            serialnode.parse_tlm(f"${body}*{serialnode.checksum(body)}")


# --------------------------------------------------------------------------------- topics and bus payloads
def _oracle(pattern: str, topic: str) -> bool:
    p, t = pattern.split("/"), topic.split("/")

    def match(i: int, j: int) -> bool:
        if i == len(p):
            return j == len(t)
        if p[i] == "#":
            return i == len(p) - 1 and j <= len(t)
        if j == len(t):
            return False
        return (p[i] == "+" or p[i] == t[j]) and match(i + 1, j + 1)

    return pattern == topic or match(0, 0)


def test_fuzz_topic_matching_agrees_with_a_reference_implementation():
    rng = rng_for("topics")
    levels = ["a", "b", "telos", "v1", "+", "#", ""]
    for _ in range(ITERS * 10):
        pattern = "/".join(levels[int(i)] for i in rng.integers(0, len(levels), int(rng.integers(1, 5))))
        topic = "/".join(levels[int(i)] for i in rng.integers(0, 4, int(rng.integers(1, 5))))
        assert topic_matches(pattern, topic) == _oracle(pattern, topic), (pattern, topic)


def _random_json(rng: np.random.Generator, depth: int = 0):
    kind = int(rng.integers(0, 9 if depth < 3 else 6))
    if kind == 0:
        return None
    if kind == 1:
        return bool(rng.integers(0, 2))
    if kind == 2:
        return int(rng.integers(-(2**40), 2**40))
    if kind == 3:
        return float(rng.normal() * 10 ** int(rng.integers(-5, 12)))
    if kind == 4:
        return "".join(string.printable[int(i)] for i in rng.integers(0, len(string.printable), int(rng.integers(0, 12))))
    if kind == 5:
        return []
    if kind == 6:
        return [_random_json(rng, depth + 1) for _ in range(int(rng.integers(0, 4)))]
    keys = ["ts", "id", "node_id", "channel", "params", "target", "command", "key", "state", "value", "x"]
    return {keys[int(rng.integers(0, len(keys)))]: _random_json(rng, depth + 1) for _ in range(int(rng.integers(0, 5)))}


def test_fuzz_event_parsing_raises_only_validation_errors():
    rng = rng_for("events")
    topics = [T.SPECTRUM, T.PROBE, T.PHY_HEALTH, T.LINK, T.CORE5G, T.NETKPI, T.TRAFFIC_LIVE, T.ALARM, T.SLO, T.ANOMALY,
              T.DECISION, T.ACK, T.TRUTH, T.node_telemetry("n"), T.node_status("n"), T.action("ran"), "telos/v1/unknown"]
    for i in range(ITERS * 3):
        topic = topics[i % len(topics)]
        payload = {f"{k}": _random_json(rng) for k in ("ts", "node_id", "channel", "id", "target", "command", "params")[: int(rng.integers(0, 8))]}
        try:
            event = parse_event(topic, payload)
        except ValidationError:
            continue
        assert event is None or isinstance(event, m.Event)


def test_fuzz_configuration_documents_either_validate_and_roundtrip_or_are_refused():
    rng = rng_for("config")
    base = Config().model_dump(mode="json")

    def leaves(node, path=()):
        if isinstance(node, dict):
            for k, v in node.items():
                yield from leaves(v, (*path, k))
        else:
            yield path

    paths = list(leaves(base))
    accepted = 0
    for _ in range(ITERS * 2):
        doc = json.loads(json.dumps(base))
        for _ in range(int(rng.integers(1, 3))):
            path = paths[int(rng.integers(0, len(paths)))]
            node = doc
            for key in path[:-1]:
                node = node.get(key, {}) if isinstance(node, dict) else {}
            if isinstance(node, dict):
                node[path[-1]] = _random_json(rng)
        try:
            cfg = Config.model_validate(doc)
        except ValidationError:
            continue
        accepted += 1
        assert cfg.phy.plan().count >= 1
        assert Config.model_validate(cfg.model_dump(mode="json")) == cfg
    assert accepted > 0  # the fuzzer exercises the accepting path too


# --------------------------------------------------------------------------------- modem and coding
def test_fuzz_fec_roundtrips_and_interleaver_is_a_bijection():
    rng = rng_for("fec")
    for mcs in ofdm.MCS_TABLE:
        x = rng.integers(0, 2, mcs.ncbps * 3).astype(np.uint8)
        assert np.array_equal(fec.deinterleave(fec.interleave(x, mcs.ncbps, mcs.nbpsc), mcs.ncbps, mcs.nbpsc), x)
        llr = ofdm.demap_llr(ofdm.map_bits(x, mcs.nbpsc), np.full(len(x) // mcs.nbpsc, 1e-3), mcs.nbpsc)
        assert np.array_equal((llr < 0).astype(np.uint8), x)
    for _ in range(max(ITERS // 10, 10)):
        rate = [(1, 2), (2, 3), (3, 4)][int(rng.integers(0, 3))]
        n = int(rng.integers(8, 200)) * 12
        bits = rng.integers(0, 2, n).astype(np.uint8)
        bits[-6:] = 0  # trellis termination
        tx = fec.puncture(fec.conv_encode(bits), rate)
        llr = (1.0 - 2.0 * tx.astype(np.float32)) * 4.0
        assert np.array_equal(fec.viterbi_decode(fec.depuncture(llr, rate, n)[None, :])[0], bits)
    with pytest.raises(ValueError):
        fec.depuncture(np.zeros(7, np.float32), (1, 2), 8)
    garbage = fec.viterbi_decode(rng.normal(size=(4, 400)).astype(np.float32))
    assert garbage.shape == (4, 200) and set(np.unique(garbage)) <= {0, 1}


def test_fuzz_receiver_never_raises_and_never_accepts_a_wrong_payload():
    rng = rng_for("ofdm")
    for i in range(ITERS):
        mcs = int(rng.integers(0, ofdm.N_MCS))
        payload = rng.bytes(int(rng.integers(1, 80)))
        frame = ofdm.build_frame(payload, mcs).astype(np.complex128)
        rx = np.concatenate([np.zeros(int(rng.integers(0, 200))), frame, np.zeros(60)])
        kind = i % 6
        if kind == 0:
            rx = (rng.standard_normal(int(rng.integers(0, 2000))) + 1j * rng.standard_normal(1)[0]).astype(np.complex128)
        elif kind == 1:
            rx = rx[: int(rng.integers(0, len(rx)))]
        elif kind == 2:
            a = int(rng.integers(0, len(rx) - 1))
            rx[a : a + int(rng.integers(1, 300))] = 0
        elif kind == 3:
            rx = rx * 10.0 ** rng.uniform(-9, 9) + 0.3 * (rng.standard_normal(len(rx)) + 1j * rng.standard_normal(len(rx)))
        elif kind == 4:
            rx[rng.integers(0, len(rx), 5)] = [np.nan, np.inf, -np.inf, 1e30, 0]
        else:
            rx = rx + 0.02 * (rng.standard_normal(len(rx)) + 1j * rng.standard_normal(len(rx)))
        res = ofdm.receive(rx, 1e6)
        if res.ok:
            assert res.payload == payload and res.mcs == mcs
        for v in (res.snr_db, res.cfo_hz, res.evm_db):
            assert v is None or math.isfinite(v) or kind == 4


def test_fuzz_spectrum_analyzer_stays_finite_for_any_finite_input():
    rng = rng_for("spectrum")
    plan = ChannelPlan(433.92e6, 2e6, 4, 500e3, 500e3)
    an = SpectrumAnalyzer(plan, nfft=256)
    for i in range(max(ITERS // 5, 20)):
        n = int(rng.integers(1024, 6000))
        kind = i % 5
        if kind == 0:
            x = np.zeros(n, np.complex64)
        elif kind == 1:
            x = np.full(n, 1 + 1j, np.complex64)
        elif kind == 2:
            x = np.zeros(n, np.complex64)
            x[int(rng.integers(0, n))] = 1e3
        elif kind == 3:
            x = ((rng.standard_normal(n) + 1j * rng.standard_normal(n)) * 10.0 ** rng.uniform(-6, 2)).astype(np.complex64)
        else:
            x = np.exp(2j * np.pi * rng.uniform(-0.5, 0.5) * np.arange(n)).astype(np.complex64)
        res = an.analyze(x)
        assert np.isfinite(res.psd_dbm).all() and math.isfinite(res.noise_density_dbm_hz)
        for ch in res.channels:
            assert math.isfinite(ch.power_dbm) and math.isfinite(ch.excess_db) and 0.0 <= ch.duty <= 1.0
            assert ch.interferer in {"none", "cw", "swept", "narrowband", "bursty", "wideband"}
    with pytest.raises(ValueError):
        an.analyze(np.zeros(100, np.complex64))


# --------------------------------------------------------------------------------- recordings
def test_fuzz_sigmf_roundtrip_for_every_datatype_and_mutated_metadata(tmp_path):
    rng = rng_for("sigmf")
    for i in range(max(ITERS // 10, 12)):
        dt = ["cf32_le", "ci16_le", "ci8", "cu8"][i % 4]
        x = (rng.uniform(-0.9, 0.9, 256) + 1j * rng.uniform(-0.9, 0.9, 256)).astype(np.complex64)
        base = tmp_path / f"r{i}"
        sigmf.write(base, x, 2e6, 1e8, dt)
        ds = sigmf.open_dataset(base)
        tol = {"cf32_le": 1e-6, "ci16_le": 1e-4, "ci8": 2e-2, "cu8": 2e-2}[dt]
        assert np.max(np.abs(ds.read(0, 256) - x)) <= tol
        ds.close()
        meta = base.with_suffix(".sigmf-meta")
        meta.write_bytes(mutate(rng, meta.read_bytes()))
        try:
            sigmf.open_dataset(base).close()
        except sigmf.SigmfError:
            continue


# --------------------------------------------------------------------------------- control plane
def test_fuzz_runner_accepts_only_allow_listed_characters_and_executes_nothing():
    rng = rng_for("runner")
    alphabet = string.printable
    ok_token = re.compile(r"^[A-Za-z0-9_.:/@%+=,\-]{1,256}$")
    runner = Runner(dry_run=True)
    for _ in range(ITERS * 3):
        arg = "".join(alphabet[int(i)] for i in rng.integers(0, len(alphabet), int(rng.integers(0, 20))))
        try:
            runner.run(["ip", arg])
        except ValueError:
            assert not ok_token.match(arg), arg
        else:
            assert ok_token.match(arg), arg


def test_fuzz_guardrails_always_answer_and_never_allow_out_of_range_values():
    rng = rng_for("guard")
    g = Guardrails(GuardCfg(), 4, ["A", "B"], [1, 2])
    now = 0.0
    kinds = ["set_channel", "set_path_weights", "set_ppm", "set_mcs", "bogus"]
    for _ in range(ITERS * 5):
        kind = kinds[int(rng.integers(0, len(kinds)))]
        params = {}
        if kind == "set_channel":
            params = {"channel": [int(rng.integers(-5, 9)), "1", None, 1.5, True][int(rng.integers(0, 5))]}
        elif kind == "set_ppm":
            params = {"ppm": [float(rng.normal() * 500), float("nan"), float("inf"), "3", None][int(rng.integers(0, 5))]}
        elif kind == "set_path_weights":
            params = {"weights": _random_json(rng) if rng.random() < 0.5 else {"voice": {"A": float(rng.uniform(-1, 2)), "B": 1.0}}}
        else:
            params = {"mcs": _random_json(rng)}
        now += float(rng.exponential(20.0))
        verdict = g.check(kind, params, now)
        assert isinstance(verdict.ok, bool)
        if verdict.ok and kind == "set_channel":
            assert params["channel"] in (1, 2) and not isinstance(params["channel"], bool)
        if verdict.ok and kind == "set_ppm":
            assert isinstance(params["ppm"], (int, float)) and math.isfinite(params["ppm"]) and abs(params["ppm"]) <= 100
        if verdict.ok:
            g.commit(kind, now)


def test_fuzz_estimators_ignore_non_finite_observations():
    rng = rng_for("estimators")
    kf = KalmanTrend()
    anomaly = AnomalyEnsemble(seed=1, window=120, min_fit=40, refit_every=20)
    olla = OllaAmc(default_model(), 0.1, 0.4)
    bad = [float("nan"), float("inf"), float("-inf")]
    for i in range(ITERS):
        z = bad[i % 3] if i % 11 == 0 else float(rng.normal(20, 3))
        est = kf.update(z, 1.0)
        mean, sd = kf.forecast(5.0)
        assert math.isfinite(est) and math.isfinite(mean) and math.isfinite(sd) and sd >= 0
        rep = anomaly.update({"sinr_db": z, "loss": float(rng.random()), "temp_c": None if i % 5 else 30.0}, float(i))
        assert math.isfinite(rep.score) and 0.0 <= rep.score <= 1.0
        olla.feedback(bool(rng.integers(0, 2)))
        assert 0 <= olla.select(z) < ofdm.N_MCS
    assert math.isfinite(kf.x[0]) and math.isfinite(kf.x[1])


def test_fuzz_alarm_engine_keeps_a_consistent_state_machine():
    rng = rng_for("alarms")
    rules = load_rules()
    mgr = AlarmManager(rules)
    metrics_names = sorted({r.metric for r in rules})
    state: dict[str, str] = {}
    now = 1000.0
    for _ in range(ITERS * 3):
        now += float(rng.uniform(0.2, 3.0))
        sample = {}
        for name in metrics_names:
            key = name.replace("*", "A")
            if rng.random() < 0.6:
                sample[key] = float([rng.uniform(-200, 200), float("nan"), float("inf")][int(rng.integers(0, 10) == 0) * int(rng.integers(1, 3))])
        for alarm in mgr.evaluate(sample, now):
            if alarm.state == "raised":
                state[alarm.key] = "raised"
            else:
                assert state.get(alarm.key) == "raised", alarm.key  # nothing is cleared that was not raised
                state[alarm.key] = "cleared"
        assert {a.key for a in mgr.active()} == {k for k, s in state.items() if s == "raised"}


def test_fuzz_slo_tracker_reports_stay_within_bounds():
    rng = rng_for("slo")
    slo = SloTracker("voice", 0.99, fast_ticks=10, slow_ticks=40)
    for i in range(ITERS * 3):
        slo.observe(bool(rng.random() < 0.9))
        r = slo.report(float(i))
        assert 0.0 <= r.sli <= 1.0 and r.burn_rate_fast >= 0 and r.burn_rate_slow >= 0 and r.error_budget_remaining <= 1.0


def test_fuzz_every_api_write_endpoint_never_returns_a_server_error(data_dir):
    rng = rng_for("api")
    p = build_platform(Config(data_dir=data_dir, scenario={"capture_s": 4.0}), stepped=True)
    p.run(2)
    client = TestClient(create_app(p, token="s3cret"), raise_server_exceptions=False)
    head = {"Authorization": "Bearer s3cret"}
    paths = ["/api/v1/scenario/inject", "/api/v1/control/channel", "/api/v1/control/path", "/api/v1/control/ai",
             "/api/v1/webhooks/alertmanager", "/api/v1/control/tx/kill"]
    keys = ["kind", "duration_s", "params", "channel", "path", "traffic_class", "enabled", "alerts", "status", "labels"]
    for i in range(ITERS):
        body = {keys[int(k)]: _random_json(rng) for k in rng.integers(0, len(keys), int(rng.integers(0, 4)))}
        if i % 9 == 0:
            r = client.post(paths[i % len(paths)], headers=head, content=rng.bytes(int(rng.integers(0, 80))))
        else:
            r = client.post(paths[i % len(paths)], headers=head, json=body if i % 4 else _random_json(rng))
        assert r.status_code < 500, (paths[i % len(paths)], body, r.text[:200])
    p.run(3)
    assert all(h["errors"] == 0 for h in p.health().values()), p.health()
