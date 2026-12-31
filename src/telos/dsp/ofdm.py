"""Burst OFDM modem (64-point FFT, 52 used sub-carriers, 16-sample cyclic prefix).

Frame = short training field (10 x 16 samples) | long training field (2 symbols + GI2) |
SIGNAL symbol (BPSK 1/2: MCS, length) | DATA symbols (convolutionally coded, CRC-32 protected).

The receiver performs Schmidl-Cox style detection, coarse + fine carrier-frequency-offset
estimation, LTF cross-correlation timing, per-sub-carrier channel estimation, pilot-aided common
phase tracking, soft demapping and Viterbi decoding, and reports SNR/EVM/CFO/pre-FEC BER.
Waveforms are scaled so that the average power per used sub-carrier is 1 (sample power 52/64).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy.signal import correlate

from telos.dsp import fec

NFFT = 64
NCP = 16
SYM_LEN = NFFT + NCP
USED_K = np.concatenate([np.arange(-26, 0), np.arange(1, 27)])
PILOT_K = np.array([-21, -7, 7, 21])
DATA_K = np.array([k for k in USED_K if k not in PILOT_K])
USED_BINS = USED_K % NFFT
PILOT_BINS = PILOT_K % NFFT
DATA_BINS = DATA_K % NFFT
PILOT_BASE = np.array([1, 1, 1, -1], dtype=np.float64)
N_DATA_SC = len(DATA_K)
RX_BACKOFF = 2
STF_LEN = 160
LTF_LEN = 160
SAMPLE_POWER = len(USED_K) / NFFT
MAX_AMPLITUDE = 1e12  # SDR samples are normalised to about +-1; anything near this is corrupt

C128 = NDArray[np.complex128]


@dataclass(frozen=True)
class Mcs:
    index: int
    name: str
    nbpsc: int
    rate: tuple[int, int]

    @property
    def ncbps(self) -> int:
        return N_DATA_SC * self.nbpsc

    @property
    def ndbps(self) -> int:
        return self.ncbps * self.rate[0] // self.rate[1]


MCS_TABLE: list[Mcs] = [
    Mcs(0, "BPSK 1/2", 1, (1, 2)),
    Mcs(1, "BPSK 3/4", 1, (3, 4)),
    Mcs(2, "QPSK 1/2", 2, (1, 2)),
    Mcs(3, "QPSK 3/4", 2, (3, 4)),
    Mcs(4, "16QAM 1/2", 4, (1, 2)),
    Mcs(5, "16QAM 3/4", 4, (3, 4)),
    Mcs(6, "64QAM 2/3", 6, (2, 3)),
    Mcs(7, "64QAM 3/4", 6, (3, 4)),
]
N_MCS = len(MCS_TABLE)


# --------------------------------------------------------------------------- constellations
def _pam_lut(m: int) -> NDArray[np.float64]:
    size = 1 << m
    lut = np.zeros(size)
    for k in range(size):
        lut[k ^ (k >> 1)] = 2 * k - (size - 1)
    return lut


_QAM_NORM = {1: 1.0, 2: 1 / np.sqrt(2), 4: 1 / np.sqrt(10), 6: 1 / np.sqrt(42)}


def map_bits(bits: fec.U8, nbpsc: int) -> C128:
    if nbpsc == 1:
        return (2.0 * bits - 1.0).astype(np.complex128)
    m = nbpsc // 2
    b = bits.reshape(-1, nbpsc).astype(np.int64)
    w = 1 << np.arange(m - 1, -1, -1)
    lut = _pam_lut(m)
    vi = (b[:, :m] * w).sum(axis=1)
    vq = (b[:, m:] * w).sum(axis=1)
    return (lut[vi] + 1j * lut[vq]) * _QAM_NORM[nbpsc]


def demap_llr(y: C128, noise_var: NDArray[np.float64], nbpsc: int) -> NDArray[np.float32]:
    """Max-log LLRs (positive favours bit 0). ``noise_var`` is the complex noise variance per symbol."""
    nv = np.maximum(noise_var, 1e-12)
    if nbpsc == 1:
        return (-4.0 * y.real / nv).astype(np.float32)
    m = nbpsc // 2
    size = 1 << m
    levels = _pam_lut(m) * _QAM_NORM[nbpsc]
    values = np.arange(size)
    out = np.empty((len(y), nbpsc), dtype=np.float32)
    for axis, comp in enumerate((y.real, y.imag)):
        d2 = (comp[:, None] - levels[None, :]) ** 2
        for j in range(m):
            bit = (values >> (m - 1 - j)) & 1
            d1 = np.where(bit[None, :] == 1, d2, np.inf).min(axis=1)
            d0 = np.where(bit[None, :] == 0, d2, np.inf).min(axis=1)
            out[:, axis * m + j] = ((d1 - d0) / nv).astype(np.float32)
    return out.reshape(-1)


# --------------------------------------------------------------------------- preamble
def _stf_freq() -> C128:
    s = np.zeros(NFFT, dtype=np.complex128)
    vals = {-24: 1, -20: -1, -16: 1, -12: -1, -8: -1, -4: 1, 4: -1, 8: -1, 12: 1, 16: 1, 20: 1, 24: 1}
    for k, v in vals.items():
        s[k % NFFT] = v * (1 + 1j) * np.sqrt(13 / 6)
    return s


_LTF_NEG = [1, 1, -1, -1, 1, 1, -1, 1, -1, 1, 1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1, 1, 1, 1]
_LTF_POS = [1, -1, -1, 1, 1, -1, 1, -1, 1, -1, -1, -1, -1, -1, 1, 1, -1, -1, 1, -1, 1, -1, 1, 1, 1, 1]
if len(_LTF_NEG) != 26 or len(_LTF_POS) != 26:  # the training sequence is fixed by design
    raise RuntimeError("the long training field must define 26 negative and 26 positive sub-carriers")


def _ltf_freq() -> C128:
    f = np.zeros(NFFT, dtype=np.complex128)
    f[np.arange(-26, 0) % NFFT] = _LTF_NEG
    f[np.arange(1, 27) % NFFT] = _LTF_POS
    return f


_STF_F = _stf_freq()
_LTF_F = _ltf_freq()
_STF_T = np.fft.ifft(_STF_F) * np.sqrt(NFFT)
_LTF_T = np.fft.ifft(_LTF_F) * np.sqrt(NFFT)
STF = np.tile(_STF_T, 3)[:STF_LEN]
LTF = np.concatenate([_LTF_T[-32:], _LTF_T, _LTF_T])
_PILOT_POL = 1 - 2 * fec.SCRAMBLER_127.astype(np.float64)


def _pilot_pol(n: NDArray[np.int64] | int) -> NDArray[np.float64] | float:
    return _PILOT_POL[np.asarray(n) % 127]


def frame_samples(payload_len: int, mcs: int) -> int:
    m = MCS_TABLE[mcs]
    nsym = -(-(8 * (payload_len + 4) + 6) // m.ndbps)
    return STF_LEN + LTF_LEN + SYM_LEN * (1 + nsym)


def frame_airtime_symbols(payload_len: int, mcs: int) -> int:
    m = MCS_TABLE[mcs]
    return -(-(8 * (payload_len + 4) + 6) // m.ndbps)


def phy_rate_bps(mcs: int, fs: float) -> float:
    """Raw data rate of back-to-back DATA symbols at sample rate ``fs``."""
    return MCS_TABLE[mcs].ndbps * fs / SYM_LEN


# --------------------------------------------------------------------------- transmitter
def _symbols_to_time(grid: C128, first_pol_index: int) -> C128:
    n = grid.shape[0]
    full = np.zeros((n, NFFT), dtype=np.complex128)
    full[:, DATA_BINS] = grid
    pol = np.asarray(_pilot_pol(first_pol_index + np.arange(n)))
    full[:, PILOT_BINS] = pol[:, None] * PILOT_BASE[None, :]
    t = np.fft.ifft(full, axis=1) * np.sqrt(NFFT)
    return np.concatenate([t[:, -NCP:], t], axis=1).reshape(-1)


def encode_payload_bits(payload: bytes, mcs: int) -> tuple[fec.U8, int]:
    m = MCS_TABLE[mcs]
    data = payload + fec.crc32_le(payload)
    bits = fec.bytes_to_bits(data)
    nsym = -(-(len(bits) + 6) // m.ndbps)
    total = nsym * m.ndbps
    padded = np.zeros(total, dtype=np.uint8)
    padded[: len(bits)] = bits
    scrambled = padded ^ fec.scrambler(total)
    scrambled[len(bits) : len(bits) + 6] = 0  # tail bits are zeroed after scrambling to flush the encoder
    coded = fec.puncture(fec.conv_encode(scrambled), m.rate)
    inter = fec.interleave(coded, m.ncbps, m.nbpsc)
    return inter, nsym


def _signal_bits(mcs: int, length: int) -> fec.U8:
    bits = np.zeros(24, dtype=np.uint8)
    for i in range(4):
        bits[i] = (mcs >> i) & 1
    for i in range(12):
        bits[5 + i] = (length >> i) & 1
    bits[17] = int(bits[:17].sum()) & 1
    return bits


def build_frame(payload: bytes, mcs: int) -> NDArray[np.complex64]:
    if not 0 <= mcs < N_MCS:
        raise ValueError(f"MCS must be 0..{N_MCS - 1}")
    if not 1 <= len(payload) <= 4095:
        raise ValueError("payload must be 1..4095 bytes")
    m = MCS_TABLE[mcs]
    sig_coded = fec.conv_encode(_signal_bits(mcs, len(payload)))
    sig_syms = map_bits(fec.interleave(sig_coded, 48, 1), 1).reshape(1, -1)
    sig_time = _symbols_to_time(sig_syms, 0)
    bits, nsym = encode_payload_bits(payload, mcs)
    grid = map_bits(bits, m.nbpsc).reshape(nsym, N_DATA_SC)
    data_time = _symbols_to_time(grid, 1)
    return np.concatenate([STF, LTF, sig_time, data_time]).astype(np.complex64)


# --------------------------------------------------------------------------- receiver
@dataclass
class RxResult:
    ok: bool
    payload: bytes | None = None
    mcs: int | None = None
    length: int | None = None
    snr_db: float | None = None
    snr_ltf_db: float | None = None
    evm_db: float | None = None
    cfo_hz: float | None = None
    ber_pre_fec: float | None = None
    start: int | None = None
    rx_power: float | None = None
    reason: str = ""


def _msum(x: NDArray, window: int) -> NDArray:
    c = np.concatenate([np.zeros(1, dtype=x.dtype), np.cumsum(x)])
    return c[window:] - c[:-window]


def _first_run(mask: NDArray[np.bool_], min_len: int) -> tuple[int, int] | None:
    edges = np.flatnonzero(np.diff(np.concatenate([[0], mask.astype(np.int8), [0]])))
    for s, e in zip(edges[0::2], edges[1::2], strict=False):
        if e - s >= min_len:
            return int(s), int(e - s)
    return None


def _fft_syms(x: C128, starts: NDArray[np.int64]) -> C128:
    idx = starts[:, None] + np.arange(NFFT)[None, :]
    return np.fft.fft(x[idx], axis=1) / np.sqrt(NFFT)


def _to_db(x: float) -> float:
    return float(10.0 * np.log10(max(x, 1e-30)))


def receive(rx: NDArray, fs: float, *, detect_threshold: float = 0.25) -> RxResult:
    """Detect and decode one frame from ``rx`` (complex baseband at the link sample rate)."""
    x = np.asarray(rx, dtype=np.complex128)
    n = len(x)
    if n < STF_LEN + LTF_LEN + 2 * SYM_LEN:
        return RxResult(False, reason="capture too short")
    if not np.isfinite(x).all() or float(np.max(np.abs(x))) > MAX_AMPLITUDE:
        return RxResult(False, reason="non-finite or implausibly large samples")
    lag, win = 16, 96
    prod = x[:-lag] * np.conj(x[lag:])
    c = _msum(prod, win)
    p = _msum(np.abs(x[lag:]) ** 2, win)
    metric = np.abs(c) ** 2 / (p**2 + 1e-30)
    run = _first_run(metric > detect_threshold, 24)
    if run is None:
        return RxResult(False, reason="no preamble detected")
    s, r = run
    c_avg = c[s + r // 4 : s + max(3 * r // 4, r // 4 + 1)].sum()
    w_coarse = -np.angle(c_avg) / lag
    xc = x * np.exp(-1j * w_coarse * np.arange(n))

    lo = max(0, s + 140)
    hi = min(n - 2 * NFFT - 1, s + 300)
    if hi - lo < 8:
        return RxResult(False, reason="timing search window outside capture")
    seg = xc[lo : hi + 2 * NFFT]
    corr = np.abs(correlate(seg, _LTF_T, mode="valid", method="fft"))
    if len(corr) <= NFFT:
        return RxResult(False, reason="timing search too short")
    pair = corr[: len(corr) - NFFT] + corr[NFFT:]
    n0 = lo + int(np.argmax(pair))
    if n0 + 2 * NFFT > n:
        return RxResult(False, reason="LTF truncated")

    y1, y2 = xc[n0 : n0 + NFFT], xc[n0 + NFFT : n0 + 2 * NFFT]
    w_fine = -np.angle(np.sum(y1 * np.conj(y2))) / NFFT
    xc = xc * np.exp(-1j * w_fine * np.arange(n))
    cfo_hz = float((w_coarse + w_fine) * fs / (2 * np.pi))

    starts = np.array([n0 - RX_BACKOFF, n0 + NFFT - RX_BACKOFF], dtype=np.int64)
    if starts[0] < 0:
        return RxResult(False, reason="LTF too close to capture start")
    ltf_y = _fft_syms(xc, starts)
    y_avg = ltf_y.mean(axis=0)
    h = np.zeros(NFFT, dtype=np.complex128)
    h[USED_BINS] = y_avg[USED_BINS] / _LTF_F[USED_BINS]
    h[USED_BINS] = np.where(np.abs(h[USED_BINS]) < 1e-12, 1e-12, h[USED_BINS])  # a dead sub-carrier must not divide by zero
    sigma2 = float(np.mean(np.abs(ltf_y[0, USED_BINS] - ltf_y[1, USED_BINS]) ** 2) / 2.0) + 1e-18
    h_pow = float(np.mean(np.abs(h[USED_BINS]) ** 2)) - sigma2 / 2.0
    snr_ltf = _to_db(max(h_pow, 1e-18) / sigma2)

    data_start = n0 + 2 * NFFT  # first sample after the second LTF symbol
    if data_start + SYM_LEN > n:
        return RxResult(False, cfo_hz=cfo_hz, snr_ltf_db=snr_ltf, reason="SIGNAL symbol truncated")

    def equalise(first: int, count: int, pol0: int) -> tuple[C128, NDArray[np.float64]]:
        st = data_start + first * SYM_LEN + NCP - RX_BACKOFF + np.arange(count) * SYM_LEN
        y = _fft_syms(xc, st.astype(np.int64))
        hp = h[PILOT_BINS]
        pol = np.asarray(_pilot_pol(pol0 + np.arange(count)))
        ref = pol[:, None] * PILOT_BASE[None, :]
        cpe = np.angle(np.sum((y[:, PILOT_BINS] / hp[None, :]) * ref, axis=1))
        yd = y[:, DATA_BINS] / h[DATA_BINS][None, :] * np.exp(-1j * cpe)[:, None]
        nv = 1.5 * sigma2 / np.maximum(np.abs(h[DATA_BINS]) ** 2, 1e-18)
        return yd, np.broadcast_to(nv, yd.shape)

    sig_y, sig_nv = equalise(0, 1, 0)
    sig_llr = fec.deinterleave(demap_llr(sig_y.reshape(-1), sig_nv.reshape(-1), 1), 48, 1)
    sig_bits = fec.viterbi_decode(sig_llr.astype(np.float32)[None, :])[0]
    parity_ok = int(sig_bits[:17].sum()) & 1 == int(sig_bits[17])
    mcs_idx = int(sum(int(sig_bits[i]) << i for i in range(4)))
    length = int(sum(int(sig_bits[5 + i]) << i for i in range(12)))
    if not parity_ok or sig_bits[4] != 0 or mcs_idx >= N_MCS or length < 1:
        return RxResult(False, cfo_hz=cfo_hz, snr_ltf_db=snr_ltf, snr_db=snr_ltf, start=n0, reason="SIGNAL field invalid")

    m = MCS_TABLE[mcs_idx]
    nsym = -(-(8 * (length + 4) + 6) // m.ndbps)
    end = data_start + SYM_LEN * (1 + nsym)
    if end > n:
        return RxResult(
            False, mcs=mcs_idx, length=length, cfo_hz=cfo_hz, snr_ltf_db=snr_ltf, snr_db=snr_ltf, start=n0,
            reason="frame truncated",
        )
    yd, nv = equalise(1, nsym, 1)
    llr = demap_llr(yd.reshape(-1), nv.reshape(-1), m.nbpsc)
    llr_d = fec.deinterleave(llr, m.ncbps, m.nbpsc).astype(np.float32)
    total_bits = nsym * m.ndbps
    t_data = 8 * (length + 4) + 6  # data + CRC + tail; the trellis is terminated at the tail, pad bits follow
    mother = fec.depuncture(llr_d, m.rate, total_bits)[: 2 * t_data]
    decoded = fec.viterbi_decode(mother[None, :])[0]
    desc = decoded ^ fec.scrambler(t_data)
    raw = fec.bits_to_bytes(desc[: 8 * (length + 4)])
    payload, crc = raw[:length], raw[length : length + 4]
    ok = fec.crc32_le(payload) == crc

    ber = None
    evm_db = None
    snr_db = snr_ltf
    power = float(np.mean(np.abs(xc[data_start:end]) ** 2))
    if ok:
        ideal_bits, _ = encode_payload_bits(payload, mcs_idx)  # exact re-synthesis of the transmitted stream
        ber = float(np.mean((llr < 0).astype(np.uint8) != ideal_bits))
        ideal = map_bits(ideal_bits, m.nbpsc).reshape(nsym, N_DATA_SC)
        err = float(np.mean(np.abs(yd - ideal) ** 2))
        evm_db = _to_db(err)
    return RxResult(
        ok=ok, payload=payload if ok else None, mcs=mcs_idx, length=length, snr_db=snr_db, snr_ltf_db=snr_ltf,
        evm_db=evm_db, cfo_hz=cfo_hz, ber_pre_fec=ber, start=n0, rx_power=power,
        reason="" if ok else "CRC mismatch",
    )
