"""Generate link-abstraction tables: measured frame-error-rate of the real OFDM modem vs SNR per MCS.

The full receiver (detection, CFO, timing, channel estimation, Viterbi) is run over AWGN with random
timing offsets and carrier-frequency offsets. A logistic curve FER = 1 / (1 + exp((snr - snr50) / w))
is fitted per MCS and written to ``telos/ran/bler_params.json``.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
from scipy.optimize import curve_fit

from telos.dsp import channel as chan
from telos.dsp import ofdm

# first SNR of each per-MCS sweep (dB); sweeps cover 16 points at 1 dB spacing
SWEEP_START = [-3.0, -1.0, 1.0, 4.0, 6.0, 9.0, 13.0, 15.0]
FS = 1.0e6


def fer_point(mcs: int, snr_db: float, frames: int, payload_bytes: int, rng: np.random.Generator) -> float:
    ok = 0
    nv = chan.noise_var_for_snr(snr_db)
    for _ in range(frames):
        payload = rng.bytes(payload_bytes)
        frame = ofdm.build_frame(payload, mcs)
        rx = np.concatenate([np.zeros(int(rng.integers(40, 300))), frame, np.zeros(100)])
        rx = chan.apply_cfo(rx, float(rng.uniform(-3e3, 3e3)), FS)
        rx = chan.add_noise(rx, nv, rng)
        res = ofdm.receive(rx, FS)
        ok += int(res.ok and res.payload == payload)
    return 1.0 - ok / frames


def _logistic(snr: np.ndarray, snr50: float, width: float) -> np.ndarray:
    return 1.0 / (1.0 + np.exp((snr - snr50) / width))


def fit(points: list[tuple[float, float]]) -> tuple[float, float]:
    snr = np.array([p[0] for p in points])
    fer = np.array([p[1] for p in points])
    below = np.flatnonzero(fer <= 0.5)
    guess = float(snr[below[0]]) if len(below) else float(snr[-1])
    popt, _ = curve_fit(_logistic, snr, fer, p0=[guess, 0.8], bounds=([-20.0, 0.05], [50.0, 5.0]))
    return float(popt[0]), float(popt[1])


def generate(frames: int, payload_bytes: int, seed: int, verbose: bool = True) -> dict:
    rng = np.random.default_rng(seed)
    out = []
    for m in ofdm.MCS_TABLE:
        pts: list[tuple[float, float]] = []
        for k in range(16):
            snr = SWEEP_START[m.index] + k
            fer = fer_point(m.index, snr, frames, payload_bytes, rng)
            pts.append((snr, fer))
            if verbose:
                print(f"MCS{m.index} {m.name:10s} snr={snr:5.1f} fer={fer:.3f}", file=sys.stderr, flush=True)
        snr50, width = fit(pts)
        out.append({"mcs": m.index, "name": m.name, "snr50_db": round(snr50, 3), "width_db": round(width, 3),
                    "points": [[s, round(f, 4)] for s, f in pts]})
    return {
        "description": "AWGN frame-error-rate of the TELOS OFDM modem (full receiver), logistic fit per MCS",
        "payload_bytes": payload_bytes,
        "frames_per_point": frames,
        "seed": seed,
        "generated_unix": int(time.time()),
        "mcs": out,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--frames", type=int, default=50)
    ap.add_argument("--payload", type=int, default=100)
    ap.add_argument("--seed", type=int, default=2024)
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "ran" / "bler_params.json")
    args = ap.parse_args(argv)
    doc = generate(args.frames, args.payload, args.seed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
