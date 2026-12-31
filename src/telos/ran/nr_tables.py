"""3GPP NR reference tables used to express the link state in 5G vocabulary.

CQI table 2 (64QAM) from TS 38.214 Table 5.2.2.1-2 and PDSCH MCS table 1 from Table 5.1.3.1-1. The TELOS OFDM
link has its own eight-entry MCS set; ``cqi_for_efficiency`` reports the highest NR CQI whose spectral
efficiency does not exceed that of the TELOS MCS in use ("NR-equivalent CQI").
"""

from __future__ import annotations

from dataclasses import dataclass

from telos.dsp import ofdm


@dataclass(frozen=True)
class CqiEntry:
    cqi: int
    modulation: str
    code_rate_x1024: int
    efficiency: float


NR_CQI_TABLE2: list[CqiEntry] = [
    CqiEntry(1, "QPSK", 78, 0.1523),
    CqiEntry(2, "QPSK", 120, 0.2344),
    CqiEntry(3, "QPSK", 193, 0.3770),
    CqiEntry(4, "QPSK", 308, 0.6016),
    CqiEntry(5, "QPSK", 449, 0.8770),
    CqiEntry(6, "QPSK", 602, 1.1758),
    CqiEntry(7, "16QAM", 378, 1.4766),
    CqiEntry(8, "16QAM", 490, 1.9141),
    CqiEntry(9, "16QAM", 616, 2.4063),
    CqiEntry(10, "64QAM", 466, 2.7305),
    CqiEntry(11, "64QAM", 567, 3.3223),
    CqiEntry(12, "64QAM", 666, 3.9023),
    CqiEntry(13, "64QAM", 772, 4.5234),
    CqiEntry(14, "64QAM", 873, 5.1152),
    CqiEntry(15, "64QAM", 948, 5.5547),
]

# (Qm, target code rate x 1024) per I_MCS, TS 38.214 Table 5.1.3.1-1
NR_MCS_TABLE1: list[tuple[int, int]] = [
    (2, 120), (2, 157), (2, 193), (2, 251), (2, 308), (2, 379), (2, 449), (2, 526), (2, 602), (2, 679),
    (4, 340), (4, 378), (4, 434), (4, 490), (4, 553), (4, 616), (4, 658),
    (6, 438), (6, 466), (6, 517), (6, 567), (6, 616), (6, 666), (6, 719), (6, 772), (6, 822), (6, 873), (6, 910), (6, 948),
]


def efficiency(mcs_index: int) -> float:
    """Information bits per modulation symbol of the TELOS MCS."""
    m = ofdm.MCS_TABLE[mcs_index]
    return m.nbpsc * m.rate[0] / m.rate[1]


def cqi_for_efficiency(eff: float) -> int:
    best = 0
    for e in NR_CQI_TABLE2:
        if e.efficiency <= eff + 1e-9:
            best = e.cqi
    return best


def cqi_for_mcs(mcs_index: int) -> int:
    return cqi_for_efficiency(efficiency(mcs_index))
