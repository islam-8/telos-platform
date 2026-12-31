from __future__ import annotations

import socket
import struct
import time

import numpy as np
import pytest

from telos.net import flows, packets, pcap, traffic, voice
from telos.net.capture import AfPacketSource, CaptureError
from telos.ran import abstraction as ab
from telos.ran import core5g, nr_tables, orbital
from telos.ran.amc import OllaAmc

RNG = np.random.default_rng(11)


# ----------------------------------------------------------------------------- PCAP / parsing
def test_pcap_classic_roundtrip_and_pcapng(tmp_path):
    frames = [traffic.build_frame(0x0A000001, 0x0A000002, 17, 1000 + i, 2000, 100 + i, 46, i, rtp=(i, 160 * i, 0xABCD)) for i in range(5)]
    with pcap.PcapWriter(tmp_path / "a.pcap") as w:
        for i, f in enumerate(frames):
            w.write(100.0 + i * 0.02, f)
    recs = list(pcap.read_pcap(tmp_path / "a.pcap"))
    assert [r.data for r in recs] == frames and recs[2].ts == pytest.approx(100.04, abs=1e-6)
    # hand-built PCAPNG: SHB + IDB (Ethernet, if_tsresol=6) + two EPBs
    def blk(btype, body):
        total = 12 + len(body)
        return struct.pack("<II", btype, total) + body + struct.pack("<I", total)

    shb = blk(0x0A0D0D0A, struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1))
    idb = blk(1, struct.pack("<HHI", 1, 0, 65535) + struct.pack("<HHB3x", 9, 1, 6) + struct.pack("<HH", 0, 0))
    def epb(ts_us, data):
        pad = (-len(data)) % 4
        return blk(6, struct.pack("<IIIII", 0, ts_us >> 32, ts_us & 0xFFFFFFFF, len(data), len(data)) + data + b"\0" * pad)

    (tmp_path / "b.pcapng").write_bytes(shb + idb + epb(5_000_000, frames[0]) + epb(5_020_000, frames[1]))
    ng = list(pcap.read_pcap(tmp_path / "b.pcapng"))
    assert [r.data for r in ng] == frames[:2] and ng[1].ts == pytest.approx(5.02) and ng[0].linktype == 1
    (tmp_path / "c").write_bytes(b"not a capture at all")
    with pytest.raises(pcap.PcapError):
        list(pcap.read_pcap(tmp_path / "c"))


def test_parse_ipv4_udp_rtp_and_tcp():
    f = traffic.build_frame(0x0A000001, 0x0A000002, 17, 12000, 24000, 200, 46, 1, rtp=(77, 1600, 0xDEADBEEF))
    p = packets.parse_frame(f, 1, 1.0)
    assert (p.src, p.dst, p.proto, p.sport, p.dport, p.dscp, p.l3_len) == ("10.0.0.1", "10.0.0.2", 17, 12000, 24000, 46, 200)
    assert p.rtp == (0, 77, 1600, 0xDEADBEEF)
    t = packets.parse_frame(traffic.build_frame(1, 2, 6, 443, 50000, 1500, 0, 1, tcp_seq=1234), 1, 2.0)
    assert (t.proto, t.tcp_seq, t.payload_len, t.rtp) == (6, 1234, 1460, None)
    assert packets.parse_frame(b"\x00" * 10, 1) is None


def test_parse_ipv6_vlan_sll_and_gtpu():
    ip6 = bytes([0x60, 0, 0, 0, 0, 12, 17, 64]) + socket.inet_pton(socket.AF_INET6, "2001:db8::1") + socket.inet_pton(socket.AF_INET6, "2001:db8::2") + struct.pack(">HHHH", 5000, 6000, 12, 0) + b"abcd"
    eth = b"\x02" * 12 + struct.pack(">HHH", 0x8100, 0x0005, 0x86DD)  # 802.1Q tagged
    p = packets.parse_frame(eth + ip6, 1)
    assert (p.ip_version, p.src, p.dport) == (6, "2001:db8::1", 6000)
    sll = struct.pack(">HHH8sH", 0, 1, 6, b"\0" * 8, 0x0800)  # 16-byte Linux cooked header
    inner = traffic.build_frame(0xC0A80001, 0xC0A80002, 6, 80, 40000, 600, 0, 3)[14:]
    gtp = struct.pack(">BBHI", 0x30, 0xFF, len(inner), 0xCAFE) + inner
    udp = struct.pack(">HHHH", 2152, 2152, 8 + len(gtp), 0) + gtp
    outer = struct.pack(">BBHHHBBHII", 0x45, 0, 20 + len(udp), 1, 0, 64, 17, 0, 0x0A000001, 0x0A000002) + udp
    g = packets.parse_frame(sll + outer, 113)
    assert (g.teid, g.src, g.dst, g.sport, g.dport) == (0xCAFE, "192.168.0.1", "192.168.0.2", 80, 40000)


def test_voice_mos_is_monotonic_and_bounded():
    assert voice.mos_from_network(20, 2, 0.0) > 4.3
    assert voice.mos_from_network(20, 2, 0.05) < voice.mos_from_network(20, 2, 0.01) < voice.mos_from_network(20, 2, 0.0)
    assert voice.mos_from_network(300, 30, 0.0) < voice.mos_from_network(40, 2, 0.0)
    assert voice.mos_from_network(20, 2, 1.0) == pytest.approx(1.0, abs=0.2)


# ----------------------------------------------------------------------------- traffic sources
def test_synthetic_pcap_replay_matches_target_rate_and_classes(tmp_path):
    n = traffic.write_synthetic_pcap(tmp_path / "s.pcap", 30.0, 5, 6)
    assert n > 3000
    tl = traffic.load_pcap_timeline([tmp_path / "s.pcap"], 0.9e6)
    assert tl.mean_rate_bps == pytest.approx(0.9e6, rel=0.02)
    rates = tl.class_rates_bps()
    assert rates[packets.VOICE] > 0.1e6 and rates[packets.INTERACTIVE] > 0.1e6
    b = tl.packets(10.0, 11.0)
    assert len(b) > 100 and np.all(b.t >= 10.0) and np.all(b.t < 11.0) and np.all(np.diff(b.t) >= 0)
    wrap = tl.packets(tl.duration_s - 0.5, tl.duration_s + 0.5)  # loops seamlessly
    assert (wrap.t < tl.duration_s).any() and (wrap.t >= tl.duration_s).any()
    assert len(traffic.load_pcap_timeline([tmp_path / "s.pcap"], None, loop=False).packets(1e6, 1e6 + 1)) == 0


def test_flow_tracker_measures_rtp_loss_jitter_and_tcp_retransmissions():
    ft = flows.FlowTracker(window_s=5.0)
    t = 0.0
    for i in range(200):
        if i in (50, 51, 120):  # three lost packets
            continue
        jitter = 0.004 if i % 2 else 0.0
        p = packets.Pkt(ts=t + i * 0.02 + jitter, wire_len=214, l3_len=200, proto=17, sport=12000, dport=24000, dscp=46, rtp=(0, i, 160 * i, 7))
        ft.update(p)
    st = ft.snapshot(4.0)
    assert st.rtp_loss_ratio == pytest.approx(3 / 200, abs=1e-3)
    assert 1.0 < st.rtp_jitter_ms < 6.0
    ft.update(packets.Pkt(ts=1.0, wire_len=100, proto=6, tcp_flags=0x02, sport=40000, dport=80, src="a", dst="b"))
    ft.update(packets.Pkt(ts=1.05, wire_len=100, proto=6, tcp_flags=0x12, sport=80, dport=40000, src="b", dst="a"))
    for seq in (1000, 2000, 1000):  # the last one is a retransmission
        ft.update(packets.Pkt(ts=1.1, wire_len=1500, l3_len=1500, proto=6, tcp_seq=seq, payload_len=1000, src="b", dst="a", sport=80, dport=40000, tcp_flags=0x10))
    st = ft.snapshot(4.0)
    assert st.tcp_rtt_ms == pytest.approx(50.0, abs=1.0) and st.tcp_retrans_ratio == pytest.approx(1 / 3, abs=0.01)


def test_live_capture_on_loopback_sees_real_kernel_traffic():
    try:
        src = AfPacketSource("lo")
    except CaptureError:
        pytest.skip("raw sockets not permitted here")
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    port = rx.getsockname()[1]
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for i in range(10):
        tx.sendto(b"x" * (50 + i), ("127.0.0.1", port))
    time.sleep(0.05)
    pk = [p for p in src.read(0.5) if p.dport == port]
    src.close()
    assert len(pk) >= 10 and all(p.proto == 17 and p.src == "127.0.0.1" for p in pk)


# ----------------------------------------------------------------------------- link abstraction
def test_bler_model_is_monotonic_and_invertible():
    m = ab.default_model()
    snr = np.linspace(-3, 30, 60)
    for mcs in range(8):
        b = m.bler(snr, mcs)
        assert np.all(np.diff(b) <= 1e-12) and b[0] > 0.99 and b[-1] < 1e-3
        assert m.bler(m.snr_for_bler(mcs, 0.1), mcs) == pytest.approx(0.1, rel=1e-6)
    thresholds = [m.snr_for_bler(k, 0.1) for k in range(8)]
    assert thresholds == sorted(thresholds)  # higher MCS needs more SNR
    assert m.bler(10, 4, 1500) > m.bler(10, 4, 100)  # longer packets fail more often
    assert [m.best_mcs(s) for s in (0, 8, 14, 30)] == [0, 2, 4, 7]


def test_bler_table_agrees_with_fresh_modem_simulation():
    """The abstraction is calibrated on the real modem: re-measure one point and compare."""
    from telos.tools.gen_bler import fer_point

    m = ab.default_model()
    snr = m.snr50[3]  # 50% point of QPSK 3/4
    measured = fer_point(3, float(snr), 60, 100, np.random.default_rng(99))
    assert measured == pytest.approx(0.5, abs=0.2)


def test_harq_profile_and_goodput():
    m = ab.default_model()
    prof = m.harq(m.snr_for_bler(3, 0.3), 3, 4)
    assert prof.p_fail[0] == pytest.approx(0.3, rel=1e-3) and prof.p_fail[1] < prof.p_fail[0] / 3  # chase combining gain
    assert 1.2 < prof.mean_tx < 1.6 and prof.residual_loss < 1e-3
    assert np.all(np.diff(prof.thresholds()) <= 0)
    assert ab.goodput_bps(m, 30, 7, 0.5e6, 0.9) == pytest.approx(0.9 * ab.phy_rate_bps(7, 0.5e6), rel=0.01)
    assert ab.goodput_bps(m, 5, 7, 0.5e6, 0.9) < 1e3
    assert m.harq_from_bler(0.2, 4, 4).p_fail[0] == pytest.approx(0.2, rel=1e-3)


def test_nr_tables_and_cqi_mapping():
    assert len(nr_tables.NR_CQI_TABLE2) == 15 and len(nr_tables.NR_MCS_TABLE1) == 29
    assert nr_tables.NR_CQI_TABLE2[14].efficiency == pytest.approx(5.5547)
    cqis = [nr_tables.cqi_for_mcs(m) for m in range(8)]
    assert cqis == sorted(cqis) and cqis[0] >= 1 and cqis[-1] <= 15
    assert all(abs(r * q / 1024 - e.efficiency) < 0.02 for (q, r), e in zip(
        [(2, 78), (2, 120), (2, 193)], nr_tables.NR_CQI_TABLE2[:3], strict=True))


def test_olla_converges_to_target_bler_despite_biased_estimate():
    m = ab.default_model()
    for bias in (-3.0, 0.0, 3.0):
        olla = OllaAmc(m, 0.1, 0.4, 2)
        rng = np.random.default_rng(1)
        nack = 0
        n = 6000
        for t in range(n):
            true = 14.0
            mcs = olla.select(true + bias)
            ack = rng.random() >= m.bler(true, mcs)
            olla.feedback(bool(ack))
            if t >= n // 2:
                nack += not ack
        assert nack / (n // 2) == pytest.approx(0.1, abs=0.06), bias


# ----------------------------------------------------------------------------- non-terrestrial link
def test_leo_pass_geometry_doppler_and_delay():
    leo = orbital.LeoPass(time_scale=45.0)
    assert leo.pass_s == pytest.approx(10.6, abs=1.0)
    mid = leo.state(leo.revisit / 2)
    assert mid.visible and mid.elevation_deg == pytest.approx(90.0, abs=1.5) and mid.slant_km == pytest.approx(550, abs=2)
    assert mid.delay_ms == pytest.approx(2 * 550 / 299792.458 * 1000 + 10, abs=0.1) and abs(mid.doppler_hz) < 1e3
    rise = leo.state(leo.revisit / 2 - leo.pass_s / 2 + 0.5)
    setting = leo.state(leo.revisit / 2 + leo.pass_s / 2 - 0.5)
    assert rise.doppler_hz > 1e5 > -1e5 > setting.doppler_hz and rise.slant_km > mid.slant_km * 2
    assert not leo.state(0.0).visible and leo.state(0.0).capacity_bps == 0


# ----------------------------------------------------------------------------- 5G core adapter
OPEN5GS_SAMPLE = """# HELP fivegs_amffunction_rm_registeredsubnbr Number of registered subscribers
# TYPE fivegs_amffunction_rm_registeredsubnbr gauge
fivegs_amffunction_rm_registeredsubnbr 2
fivegs_smffunction_sm_sessionnbr{plmn="00101"} 3
fivegs_ep_n3_gtp_indatapktn3upf 1000
fivegs_ep_n3_gtp_outdatapktn3upf 800
garbage line that must be ignored
"""


def test_prometheus_parser_and_core_adapter_rates():
    parsed = core5g.parse_prometheus_text(OPEN5GS_SAMPLE + 'weird{a="b c"} 1.5e2\nnan_metric NaN\n')
    assert parsed["fivegs_smffunction_sm_sessionnbr"] == 3 and parsed["weird"] == 150 and "nan_metric" not in parsed
    t = [100.0]
    bodies = [OPEN5GS_SAMPLE, OPEN5GS_SAMPLE.replace("1000", "1600").replace(" 800", " 1000")]
    adapter = core5g.Core5gAdapter(["http://x/metrics"], fetch=lambda u, to: bodies.pop(0), clock=lambda: t[0])
    first = adapter.poll()
    assert first.reachable and first.registered_ues == 2 and first.pdu_sessions == 3 and first.gtp_in_pps is None
    t[0] = 102.0
    second = adapter.poll()
    assert second.gtp_in_pps == pytest.approx(300.0) and second.gtp_out_pps == pytest.approx(100.0)
    down = core5g.Core5gAdapter(["http://x"], fetch=lambda u, to: (_ for _ in ()).throw(OSError("refused")), clock=lambda: 1.0).poll()
    assert not down.reachable
