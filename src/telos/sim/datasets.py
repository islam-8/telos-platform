"""Deterministic generators for the emulation data set: a SigMF IQ capture and a protocol-correct PCAP.

The capture models what an RTL-SDR-class receiver sees in the ISM band: thermal noise (kTB + noise figure), a stable
reference beacon (used by AFC), and weak ambient narrowband-FM occupants. Interferers are rendered at run time by the
scenario engine so that scenarios stay controllable; recordings from real hardware (``telos record``) can replace this file.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from telos.config import Config
from telos.dsp import signals as sig
from telos.hal import sigmf
from telos.net.traffic import write_synthetic_pcap
from telos.plan import ChannelPlan
from telos.sim.scenario import NOISE_DENSITY_DBM_HZ

BEACON_OFFSET_HZ = -0.5e6  # in the guard gap between channels 0 and 1 (outside every channel filter)
BEACON_DBM = -85.0
CHUNK_S = 1.0


def beacon_frequency(plan: ChannelPlan) -> float:
    return plan.center_hz + BEACON_OFFSET_HZ


def generate_capture(
    base: str | Path, plan: ChannelPlan, duration_s: float, dbfs_to_dbm: float = -70.0, seed: int = 7, datatype: str = "cu8"
) -> Path:
    rng = np.random.default_rng(seed)
    fs = plan.sample_rate
    n_total = round(duration_s * fs)
    chunk = int(CHUNK_S * fs)
    noise_p = sig.dbm_to_power(NOISE_DENSITY_DBM_HZ + 10 * np.log10(fs), dbfs_to_dbm)
    chan_noise_dbm = NOISE_DENSITY_DBM_HZ + 10 * np.log10(plan.occupied_bw_hz)
    beacon_p = sig.dbm_to_power(BEACON_DBM, dbfs_to_dbm)
    fm_p = sig.dbm_to_power(chan_noise_dbm + 2.5, dbfs_to_dbm)  # weak ambient FM occupant on channel 0 (+2.5 dB)
    fm_off = plan.offset_hz(0) - 60e3
    data_path, _ = sigmf._paths(base)
    if data_path.exists():
        data_path.unlink()
    done = 0
    meta = None
    while done < n_total:
        n = min(chunk, n_total - done)
        x = sig.white_noise(n, noise_p, rng)
        x += sig.cw(n, fs, BEACON_OFFSET_HZ, beacon_p, n0=done)
        x += sig.fm_carrier(n, fs, fm_off, fm_p, 3e3, rng, n0=done)
        meta = sigmf.write(
            base, x.astype(np.complex64), fs, plan.center_hz, datatype, append=done > 0,
            description="TELOS emulation baseline: thermal noise, reference beacon, weak ambient FM (synthetic)",
            extra_global={
                "telos:dbfs_to_dbm": dbfs_to_dbm,
                "telos:noise_density_dbm_hz": NOISE_DENSITY_DBM_HZ,
                "telos:seed": seed,
            },
            annotations=[
                {"core:sample_start": 0, "core:sample_count": n_total, "core:freq_lower_edge": plan.center_hz + BEACON_OFFSET_HZ - 1e3,
                 "core:freq_upper_edge": plan.center_hz + BEACON_OFFSET_HZ + 1e3, "core:label": "reference beacon"},
                {"core:sample_start": 0, "core:sample_count": n_total, "core:freq_lower_edge": plan.center_hz + fm_off - 8e3,
                 "core:freq_upper_edge": plan.center_hz + fm_off + 8e3, "core:label": "ambient narrowband FM"},
            ],
        )
        done += n
    if meta is None:
        raise RuntimeError("no samples were generated: the capture duration must be positive")
    return meta


def ensure_data(cfg: Config, force: bool = False) -> tuple[Path, Path]:
    """Create the emulation capture and PCAP under ``cfg.data_dir`` if they are missing or stale."""
    plan = cfg.phy.plan()
    root = Path(cfg.data_dir)
    iq_base = root / "iq" / "scenario"
    pcap_path = root / "pcap" / "synthetic_mix.pcap"
    meta_path = iq_base.with_name("scenario.sigmf-meta")
    stale = force or not meta_path.exists() or not iq_base.with_name("scenario.sigmf-data").exists()
    if not stale:
        try:
            ds = sigmf.open_dataset(iq_base)
            stale = abs(ds.sample_rate - plan.sample_rate) > 1 or abs(ds.center_hz - plan.center_hz) > 1 or ds.duration_s < 0.9 * cfg.scenario.capture_s
            ds.close()
        except (OSError, KeyError, ValueError):
            stale = True
    if stale:
        generate_capture(iq_base, plan, cfg.scenario.capture_s, cfg.phy.dbfs_to_dbm, cfg.scenario.seed)
    if force or not pcap_path.exists():
        pcap_path.parent.mkdir(parents=True, exist_ok=True)
        write_synthetic_pcap(pcap_path, 30.0, cfg.traffic.seed, cfg.traffic.voice_calls)
    return iq_base.with_name("scenario.sigmf-data"), pcap_path
