"""Forward-error-correction building blocks for the TELOS OFDM PHY.

* K=7 rate-1/2 convolutional code (generators 133/171 octal) with 2/3 and 3/4 puncturing
* batched soft-decision Viterbi decoder (vectorised over frames and over the 64 states)
* per-symbol two-step block interleaver, x^7+x^4+1 scrambler, CRC-32 framing helpers
"""

from __future__ import annotations

import zlib

import numpy as np
from numpy.typing import NDArray

G0 = 0o133
G1 = 0o171
_TAPS0 = [i for i in range(7) if (G0 >> (6 - i)) & 1]
_TAPS1 = [i for i in range(7) if (G1 >> (6 - i)) & 1]

PUNCTURE: dict[tuple[int, int], NDArray[np.bool_]] = {
    (1, 2): np.array([1, 1], dtype=bool),
    (2, 3): np.array([1, 1, 1, 0], dtype=bool),
    (3, 4): np.array([1, 1, 1, 0, 0, 1], dtype=bool),
}

U8 = NDArray[np.uint8]
F32 = NDArray[np.float32]


# ----------------------------------------------------------------------------- bit helpers
def bytes_to_bits(data: bytes) -> U8:
    return np.unpackbits(np.frombuffer(data, dtype=np.uint8), bitorder="little")


def bits_to_bytes(bits: U8) -> bytes:
    pad = (-len(bits)) % 8
    if pad:
        bits = np.concatenate([bits, np.zeros(pad, dtype=np.uint8)])
    return np.packbits(bits, bitorder="little").tobytes()


def crc32_le(data: bytes) -> bytes:
    return (zlib.crc32(data) & 0xFFFFFFFF).to_bytes(4, "little")


# ----------------------------------------------------------------------------- scrambler
def _scrambler_sequence() -> U8:
    x = [1] * 7
    for _ in range(127):
        x.append(x[-7] ^ x[-4])
    return np.array(x[7:], dtype=np.uint8)


SCRAMBLER_127 = _scrambler_sequence()


def scrambler(n: int) -> U8:
    reps = -(-n // 127)
    return np.tile(SCRAMBLER_127, reps)[:n]


# ----------------------------------------------------------------------------- convolutional code
def conv_encode(bits: U8) -> U8:
    x = np.asarray(bits, dtype=np.uint8)
    n = len(x)
    pad = np.concatenate([np.zeros(6, dtype=np.uint8), x])
    a = np.zeros(n, dtype=np.uint8)
    b = np.zeros(n, dtype=np.uint8)
    for d in _TAPS0:
        a ^= pad[6 - d : 6 - d + n]
    for d in _TAPS1:
        b ^= pad[6 - d : 6 - d + n]
    out = np.empty(2 * n, dtype=np.uint8)
    out[0::2] = a
    out[1::2] = b
    return out


def _mask(n_coded: int, rate: tuple[int, int]) -> NDArray[np.bool_]:
    pat = PUNCTURE[rate]
    return np.tile(pat, -(-n_coded // len(pat)))[:n_coded]


def puncture(coded: U8, rate: tuple[int, int]) -> U8:
    return coded[_mask(len(coded), rate)]


def depuncture(llr: F32, rate: tuple[int, int], n_info: int) -> F32:
    """Re-insert zero LLRs (erasures) at punctured positions of a 2*n_info mother code stream."""
    mask = _mask(2 * n_info, rate)
    if int(mask.sum()) != len(llr):
        raise ValueError(f"LLR length {len(llr)} does not match punctured length {int(mask.sum())}")
    full = np.zeros(2 * n_info, dtype=np.float32)
    full[mask] = llr
    return full


def _build_trellis() -> tuple[NDArray[np.int64], NDArray[np.int64], F32, F32, F32, F32]:
    p0 = np.empty(64, dtype=np.int64)
    p1 = np.empty(64, dtype=np.int64)
    sa0, sb0, sa1, sb1 = (np.empty(64, dtype=np.float32) for _ in range(4))
    for s2 in range(64):
        b = s2 >> 5
        base = (s2 & 31) << 1
        p0[s2], p1[s2] = base, base | 1
        for p, sa, sb in ((base, sa0, sb0), (base | 1, sa1, sb1)):
            reg = p | (b << 6)
            sa[s2] = 1 - 2 * (bin(reg & G0).count("1") & 1)
            sb[s2] = 1 - 2 * (bin(reg & G1).count("1") & 1)
    return p0, p1, sa0, sb0, sa1, sb1


_P0, _P1, _SA0, _SB0, _SA1, _SB1 = _build_trellis()


def viterbi_decode(llr: F32, terminated: bool = True) -> U8:
    """Soft-decision Viterbi. ``llr`` is (B, 2T) with positive values favouring bit 0."""
    arr = np.atleast_2d(np.asarray(llr, dtype=np.float32))
    batch, length = arr.shape
    steps = length // 2
    la, lb = arr[:, 0::2], arr[:, 1::2]
    bm0 = np.ascontiguousarray((la[:, :, None] * _SA0 + lb[:, :, None] * _SB0).transpose(1, 0, 2))
    bm1 = np.ascontiguousarray((la[:, :, None] * _SA1 + lb[:, :, None] * _SB1).transpose(1, 0, 2))
    pm = np.full((batch, 64), -1e9, dtype=np.float32)
    pm[:, 0] = 0.0
    dec = np.empty((steps, batch, 64), dtype=bool)
    take = np.take
    where = np.where
    for t in range(steps):
        c0 = take(pm, _P0, axis=1) + bm0[t]
        c1 = take(pm, _P1, axis=1) + bm1[t]
        sel = c1 > c0
        pm = where(sel, c1, c0)
        dec[t] = sel
        if (t & 63) == 63:
            pm -= pm.max(axis=1, keepdims=True)
    state = np.zeros(batch, dtype=np.int64) if terminated else pm.argmax(axis=1).astype(np.int64)
    out = np.empty((batch, steps), dtype=np.uint8)
    rows = np.arange(batch)
    for t in range(steps - 1, -1, -1):
        out[:, t] = state >> 5
        state = ((state & 31) << 1) | dec[t, rows, state]
    return out


# ----------------------------------------------------------------------------- interleaver
def interleaver_permutation(ncbps: int, nbpsc: int) -> NDArray[np.int64]:
    """Index map: input bit ``k`` is transmitted at position ``perm[k]``."""
    k = np.arange(ncbps)
    i = (ncbps // 16) * (k % 16) + k // 16
    s = max(nbpsc // 2, 1)
    return s * (i // s) + (i + ncbps - (16 * i) // ncbps) % s


def interleave(bits: U8, ncbps: int, nbpsc: int) -> U8:
    perm = interleaver_permutation(ncbps, nbpsc)
    blocks = bits.reshape(-1, ncbps)
    out = np.empty_like(blocks)
    out[:, perm] = blocks
    return out.reshape(-1)


def deinterleave(values: NDArray[np.floating], ncbps: int, nbpsc: int) -> NDArray[np.floating]:
    perm = interleaver_permutation(ncbps, nbpsc)
    blocks = values.reshape(-1, ncbps)
    return blocks[:, perm].reshape(-1)
