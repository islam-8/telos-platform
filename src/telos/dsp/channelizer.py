"""Digital down/up conversion between the wideband SDR stream and a link channel."""

from __future__ import annotations

from functools import lru_cache

import numpy as np
from numpy.typing import NDArray
from scipy.signal import firwin, resample_poly

from telos.plan import ChannelPlan

C64 = NDArray[np.complex64]


def mix(iq: NDArray, shift_hz: float, fs: float, n0: int = 0) -> NDArray[np.complex128]:
    """Multiply by exp(j*2*pi*shift*n/fs); positive ``shift_hz`` moves the spectrum up."""
    n = np.arange(n0, n0 + len(iq), dtype=np.float64)
    return np.asarray(iq, dtype=np.complex128) * np.exp(2j * np.pi * shift_hz / fs * n)


@lru_cache(maxsize=16)
def _taps(sample_rate: float, link_fs: float, occupied_bw: float) -> NDArray[np.float64]:
    decim = round(sample_rate / link_fs)
    cutoff = occupied_bw / 2.0 + 0.03 * link_fs  # -6 dB point just outside the outermost sub-carrier
    numtaps = max(16 * decim * 8 + 1, 257)  # ~20 kHz transition at 2 MS/s: guard-band tones are rejected by >70 dB
    return firwin(numtaps, min(cutoff, 0.98 * link_fs / 2.0), fs=sample_rate, window=("kaiser", 8.0))


def extract_channel(iq: NDArray, plan: ChannelPlan, channel: int, n0: int = 0) -> C64:
    """Return channel ``channel`` of a wideband capture at the link sample rate."""
    shifted = mix(iq, -plan.offset_hz(channel), plan.sample_rate, n0)
    if plan.decimation == 1:
        return shifted.astype(np.complex64)
    taps = _taps(plan.sample_rate, plan.link_fs, plan.occupied_bw_hz)
    out = resample_poly(shifted, 1, plan.decimation, window=taps)
    return out.astype(np.complex64)


def upsample_to_capture(link_iq: NDArray, plan: ChannelPlan, channel: int, n0: int = 0) -> C64:
    """Place a link-rate waveform onto its channel inside the wideband sample stream (for TX / emulation)."""
    if plan.decimation == 1:
        up = np.asarray(link_iq, dtype=np.complex128)
    else:
        taps = _taps(plan.sample_rate, plan.link_fs, plan.occupied_bw_hz)
        up = resample_poly(np.asarray(link_iq, dtype=np.complex128), plan.decimation, 1, window=taps)
    return mix(up, plan.offset_hz(channel), plan.sample_rate, n0).astype(np.complex64)


def upsample_baseband(link_iq: NDArray, plan: ChannelPlan) -> C64:
    """Interpolate a link-rate waveform to the SDR sample rate without frequency shift (TX is tuned to the channel)."""
    if plan.decimation == 1:
        return np.asarray(link_iq, dtype=np.complex64)
    taps = _taps(plan.sample_rate, plan.link_fs, plan.occupied_bw_hz)
    return resample_poly(np.asarray(link_iq, dtype=np.complex128), plan.decimation, 1, window=taps).astype(np.complex64)
