"""Channel plan shared by DSP, HAL, RAN and the emulator.

The plan describes a wideband SDR capture (``sample_rate`` around ``center_hz``)
that is divided into ``count`` adjacent link channels.  Each channel carries the
OFDM link at ``link_fs`` samples/s (64-point FFT, 52 used sub-carriers), so the
occupied bandwidth is ``link_fs * 52 / 64``.
"""

from __future__ import annotations

from dataclasses import dataclass

NFFT = 64
N_USED = 52


@dataclass(frozen=True)
class ChannelPlan:
    center_hz: float
    sample_rate: float
    count: int
    spacing_hz: float
    link_fs: float

    def __post_init__(self) -> None:
        if self.count < 1:
            raise ValueError("channel plan needs at least one channel")
        ratio = self.sample_rate / self.link_fs
        if abs(ratio - round(ratio)) > 1e-9 or round(ratio) < 1:
            raise ValueError(f"sample_rate/link_fs must be an integer, got {ratio}")
        span = (self.count - 1) * self.spacing_hz + self.occupied_bw_hz
        if span > self.sample_rate * 0.98:
            raise ValueError(
                f"channels span {span / 1e6:.3f} MHz which does not fit in a {self.sample_rate / 1e6:.3f} MS/s capture"
            )

    @property
    def occupied_bw_hz(self) -> float:
        return self.link_fs * N_USED / NFFT

    @property
    def decimation(self) -> int:
        return round(self.sample_rate / self.link_fs)

    def offset_hz(self, channel: int) -> float:
        if not 0 <= channel < self.count:
            raise IndexError(f"channel {channel} outside 0..{self.count - 1}")
        return (channel - (self.count - 1) / 2.0) * self.spacing_hz

    def channel_hz(self, channel: int) -> float:
        return self.center_hz + self.offset_hz(channel)

    def offsets_hz(self) -> list[float]:
        return [self.offset_hz(i) for i in range(self.count)]

    def edges_hz(self, channel: int) -> tuple[float, float]:
        c = self.channel_hz(channel)
        half = self.occupied_bw_hz / 2.0
        return c - half, c + half
