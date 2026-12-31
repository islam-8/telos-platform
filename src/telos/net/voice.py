"""ITU-T G.107 E-model (simplified, G.711 with packet-loss concealment) -> MOS-CQE."""

from __future__ import annotations


def mos_from_network(one_way_delay_ms: float, jitter_ms: float, loss_ratio: float, codec_delay_ms: float = 25.0) -> float:
    """Estimated conversational MOS (1.0-4.5) from one-way delay, jitter and random packet loss."""
    d = one_way_delay_ms + 2.0 * jitter_ms + codec_delay_ms  # jitter buffer ~ 2 x jitter
    id_ = 0.024 * d + (0.11 * (d - 177.3) if d > 177.3 else 0.0)
    ppl = max(min(loss_ratio, 1.0), 0.0) * 100.0
    bpl = 25.1  # G.711 with PLC (G.113 Appendix I)
    ie_eff = 0.0 + (95.0 - 0.0) * ppl / (ppl + bpl)
    r = 93.2 - id_ - ie_eff
    if r < 0:
        return 1.0
    if r > 100:
        return 4.5
    return float(1.0 + 0.035 * r + r * (r - 60.0) * (100.0 - r) * 7e-6)
