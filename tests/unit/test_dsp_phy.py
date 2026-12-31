from __future__ import annotations

import numpy as np
import pytest

from telos.dsp import calibration as cal
from telos.dsp import channel as chan
from telos.dsp import channelizer, fec, fm, ofdm, spectrum
from telos.dsp import signals as sig
from telos.plan import ChannelPlan

RNG = np.random.default_rng(42)
PLAN = ChannelPlan(433.92e6, 2e6, 4, 0.5e6, 0.5e6)
OFFSET = -70.0
FS = 2e6


# ----------------------------------------------------------------------------- FEC
@pytest.mark.parametrize("rate", [(1, 2), (2, 3), (3, 4)])
def test_conv_code_roundtrip_all_rates(rate):
    bits = RNG.integers(0, 2, 400).astype(np.uint8)
    bits[-6:] = 0
    coded = fec.puncture(fec.conv_encode(bits), rate)
    llr = (1 - 2.0 * coded.astype(np.float32)) * 4
    out = fec.viterbi_decode(fec.depuncture(llr, rate, len(bits))[None, :])[0]
    assert np.array_equal(out, bits)


def test_viterbi_corrects_channel_errors():
    bits = RNG.integers(0, 2, 600).astype(np.uint8)
    bits[-6:] = 0
    coded = fec.conv_encode(bits)
    llr = (1 - 2.0 * coded.astype(np.float32)) * 4
    flip = RNG.choice(len(llr), 30, replace=False)  # 2.5% hard errors
    llr[flip] *= -1
    assert np.array_equal(fec.viterbi_decode(llr[None, :])[0], bits)


def test_viterbi_batch_matches_single():
    frames = [RNG.integers(0, 2, 120).astype(np.uint8) for _ in range(3)]
    for f in frames:
        f[-6:] = 0
    llr = np.stack([(1 - 2.0 * fec.conv_encode(f).astype(np.float32)) * 3 for f in frames])
    out = fec.viterbi_decode(llr)
    assert all(np.array_equal(out[i], frames[i]) for i in range(3))


@pytest.mark.parametrize("m", ofdm.MCS_TABLE, ids=lambda m: m.name)
def test_interleaver_is_a_permutation_and_invertible(m):
    perm = fec.interleaver_permutation(m.ncbps, m.nbpsc)
    assert sorted(perm) == list(range(m.ncbps))
    x = RNG.integers(0, 2, m.ncbps * 3).astype(np.uint8)
    assert np.array_equal(fec.deinterleave(fec.interleave(x, m.ncbps, m.nbpsc).astype(float), m.ncbps, m.nbpsc), x)


def test_scrambler_period_and_start():
    seq = fec.scrambler(254)
    assert np.array_equal(seq[:127], seq[127:])
    assert list(seq[:16]) == [0, 0, 0, 0, 1, 1, 1, 0, 1, 1, 1, 1, 0, 0, 1, 0]


def test_bit_byte_conversion_and_crc():
    data = bytes(range(37))
    assert fec.bits_to_bytes(fec.bytes_to_bits(data)) == data
    assert len(fec.crc32_le(data)) == 4


# ----------------------------------------------------------------------------- OFDM modem
def _link(mcs, snr_db, cfo_hz=0.0, delay=137, fs=1e6, payload=60):
    pl = RNG.bytes(payload)
    frame = ofdm.build_frame(pl, mcs).astype(np.complex128)
    rx = np.concatenate([np.zeros(delay, complex), frame, np.zeros(120, complex)])
    rx = chan.apply_cfo(rx, cfo_hz, fs)
    rx = chan.add_noise(rx, chan.noise_var_for_snr(snr_db), RNG)
    return pl, ofdm.receive(rx, fs)


@pytest.mark.parametrize("mcs", range(8))
def test_modem_decodes_every_mcs_at_high_snr(mcs):
    pl, r = _link(mcs, 35)
    assert r.ok and r.payload == pl and r.mcs == mcs and r.length == 60


@pytest.mark.parametrize("cfo", [-25e3, -8e3, 0.0, 12e3, 28e3])
def test_modem_tolerates_carrier_offset(cfo):
    pl, r = _link(2, 18, cfo_hz=cfo)
    assert r.ok and r.payload == pl
    assert abs(r.cfo_hz - cfo) < 600


@pytest.mark.parametrize("delay", [0, 1, 63, 400])
def test_modem_finds_frame_at_any_offset(delay):
    pl, r = _link(3, 25, delay=delay)
    assert r.ok and r.payload == pl


def test_modem_waterfall_ordering():
    """Higher-order MCS need more SNR: at 8 dB QPSK 1/2 works, 64QAM 3/4 does not."""
    ok_low = sum(_link(2, 9.0)[1].ok for _ in range(6))
    ok_high = sum(_link(7, 9.0)[1].ok for _ in range(6))
    assert ok_low >= 5 and ok_high == 0


@pytest.mark.parametrize("snr", [6.0, 12.0, 20.0])
def test_snr_estimate_is_accurate(snr):
    est = [_link(2 if snr < 15 else 5, snr)[1].snr_ltf_db for _ in range(6)]
    assert abs(np.mean(est) - snr) < 1.5


def test_modem_through_multipath_channel():
    fs = 2e6
    fch = chan.FadingChannel(fs, "eva", doppler_hz=3.0, k_db=-30.0, rng=np.random.default_rng(1))
    pl = RNG.bytes(60)
    frame = ofdm.build_frame(pl, 2).astype(np.complex128)
    rx = np.concatenate([np.zeros(200, complex), fch.apply(frame, fs), np.zeros(120, complex)])
    rx = chan.add_noise(rx, chan.noise_var_for_snr(30), RNG)
    r = ofdm.receive(rx, fs)
    assert r.ok and r.payload == pl


def test_modem_rejects_short_buffer_and_noise():
    assert not ofdm.receive(np.zeros(100, complex), 1e6).ok
    noise = chan.add_noise(np.zeros(4000, complex), 1.0, RNG)
    assert not ofdm.receive(noise, 1e6).ok


def test_frame_geometry_helpers():
    assert len(ofdm.build_frame(b"x" * 100, 4)) == ofdm.frame_samples(100, 4)
    assert ofdm.phy_rate_bps(7, 20e6) == pytest.approx(54e6, rel=0.01)  # 802.11a-class rate at 20 MS/s
    with pytest.raises(ValueError):
        ofdm.build_frame(b"", 0)
    with pytest.raises(ValueError):
        ofdm.build_frame(b"x", 8)


# ----------------------------------------------------------------------------- spectrum analysis
def _blk(extra=None, n=200_000):
    x = sig.white_noise(n, sig.dbm_to_power(-105, OFFSET), RNG)
    return (x if extra is None else x + extra).astype(np.complex64)


def test_psd_calibration_noise_density_and_tone_power():
    an = spectrum.SpectrumAnalyzer(PLAN, dbfs_to_dbm=OFFSET)
    r = an.analyze(_blk())
    assert r.noise_density_dbm_hz == pytest.approx(-168.0, abs=0.3)
    an.reset()
    tone = sig.cw(200_000, FS, 120e3, sig.dbm_to_power(-60, OFFSET))
    r = an.analyze(_blk(tone))
    peak = r.nb_detections[0]
    assert peak.offset_hz == pytest.approx(120e3, abs=3e3) and peak.power_dbm == pytest.approx(-60, abs=1.0)


@pytest.mark.parametrize("style", ["cw", "bursty", "wideband", "swept"])
def test_interference_is_detected_and_classified(style):
    an = spectrum.SpectrumAnalyzer(PLAN, dbfs_to_dbm=OFFSET)
    an.analyze(_blk())
    chan_i, n = 2, 200_000
    off = PLAN.offset_hz(chan_i)
    if style == "cw":
        x = sig.cw(n, FS, off + 30e3, sig.dbm_to_power(-92, OFFSET))
    elif style == "bursty":
        x = sig.bursty_noise(n, FS, off, 0.4e6, sig.dbm_to_power(-85, OFFSET), 0.5, 0.01, RNG)
    elif style == "wideband":
        x = sig.band_noise(n, FS, off, 0.4e6, sig.dbm_to_power(-95, OFFSET), RNG)
    else:
        x = sig.sweep(n, FS, off - 0.2e6, off + 0.2e6, 0.5, sig.dbm_to_power(-92, OFFSET))
    an.reset()
    res = an.analyze(_blk(x))
    kinds = {c.id: c.interferer for c in res.channels}
    assert kinds[chan_i] == style
    assert all(k == "none" for i, k in kinds.items() if i != chan_i)


def test_clean_spectrum_reports_no_interference():
    an = spectrum.SpectrumAnalyzer(PLAN, dbfs_to_dbm=OFFSET)
    assert all(c.interferer == "none" for c in an.analyze(_blk()).channels)
    with pytest.raises(ValueError):
        an.analyze(np.zeros(100, np.complex64))


# ----------------------------------------------------------------------------- calibration
def test_iq_imbalance_and_dc_are_estimated_and_corrected():
    x = sig.white_noise(300_000, 1.0, RNG)
    xi = chan.iq_imbalance(x, 1.0, 5.0) + (0.02 + 0.01j)
    matrix, g_db, ph = cal.estimate_iq_imbalance(xi)
    assert g_db == pytest.approx(1.0, abs=0.05) and ph == pytest.approx(5.0, abs=0.3)
    c = cal.RxCalibration(iq_matrix=matrix, dc_real=cal.estimate_dc(xi).real, dc_imag=cal.estimate_dc(xi).imag)
    tone = chan.iq_imbalance(sig.cw(300_000, FS, 300e3, 0.05), 1.0, 5.0)
    assert cal.image_rejection_db(c.apply(tone), 300e3, FS) < cal.image_rejection_db(tone, 300e3, FS) - 25


def test_ppm_estimate_is_exact():
    ref = 433.92e6 + 100e3
    f_bb = ref - 433.92e6 * (1 + 7.3e-6)
    x = sig.cw(1_000_000, FS, f_bb, 0.01) + sig.white_noise(1_000_000, 1e-5, RNG)
    assert cal.estimate_ppm(x, FS, 433.92e6, ref, 60e3) == pytest.approx(7.3, abs=0.05)


def test_tone_estimator_and_gain_offset():
    f, p = cal.estimate_tone(sig.cw(500_000, FS, 123456.7, 0.01), FS, 120e3, 20e3)
    assert f == pytest.approx(123456.7, abs=0.5) and p == pytest.approx(-20.0, abs=0.1)
    assert cal.gain_offset_from_tone(sig.cw(500_000, FS, 100e3, 0.01), FS, 100e3, -50.0) == pytest.approx(-30.0, abs=0.2)


def test_calibration_file_roundtrip_and_gain_interpolation(tmp_path):
    c = cal.RxCalibration(ppm=3.2, gain_offsets_db={"10": -60.0, "30": -40.0})
    c.stamp("test-dev", "notes")
    c.save(tmp_path / "c.json")
    d = cal.RxCalibration.load(tmp_path / "c.json")
    assert d.ppm == 3.2 and d.device == "test-dev"
    assert d.offset_db(20.0, -70.0) == pytest.approx(-50.0)
    assert cal.RxCalibration().offset_db(20.0, -70.0) == -70.0


# ----------------------------------------------------------------------------- channelizer
def test_channelizer_isolates_channels_and_roundtrips_power():
    link = sig.white_noise(40_000, 1.0, RNG)
    wide = channelizer.upsample_to_capture(link, PLAN, 1)
    own = channelizer.extract_channel(wide, PLAN, 1)[200:-200]
    other = channelizer.extract_channel(wide, PLAN, 3)[200:-200]
    assert np.mean(np.abs(own) ** 2) == pytest.approx(1.0, rel=0.15)
    assert 10 * np.log10(np.mean(np.abs(other) ** 2)) < -45  # adjacent-channel leakage after the 4x decimating filter


def test_guard_band_tone_is_rejected_by_both_neighbours():
    tone = sig.cw(80_000, FS, -0.5e6, 1.0)  # reference beacon sits between channels 0 and 1
    for c in (0, 1):
        y = channelizer.extract_channel(tone, PLAN, c)[100:-100]
        assert 10 * np.log10(np.mean(np.abs(y) ** 2)) < -60


# ----------------------------------------------------------------------------- FM broadcast chain
def _fm_station(fs, offset, n, stereo=True):
    t = np.arange(n) / fs
    audio = 0.4 * np.sin(2 * np.pi * 1000 * t)
    mpx = audio + (0.1 * np.sin(2 * np.pi * 19e3 * t) if stereo else 0)
    phase = 2 * np.pi * offset * t + 2 * np.pi * 75e3 * np.cumsum(mpx) / fs
    return np.exp(1j * phase)


def test_fm_scan_finds_stations_and_pilot():
    fs, fc = 2.4e6, 98.0e6
    x = _fm_station(fs, -0.4e6, 2_400_000) + 0.3 * _fm_station(fs, 0.5e6, 2_400_000) + sig.white_noise(2_400_000, 1e-4, RNG)
    stations = fm.scan_fm(x.astype(np.complex64), fs, fc)
    freqs = {round(s.freq_hz / 1e5) / 10 for s in stations}
    assert {97.6, 98.5} <= freqs
    mpx, rate = fm.fm_demod_mpx(x, fs, -0.4e6)
    assert fm.pilot_snr_db(mpx, rate) > 15
    mono, rate = fm.fm_demod_mpx(_fm_station(fs, -0.4e6, 1_200_000, stereo=False) + sig.white_noise(1_200_000, 1e-4, RNG), fs, -0.4e6)
    assert fm.pilot_snr_db(mono, rate) < 8
