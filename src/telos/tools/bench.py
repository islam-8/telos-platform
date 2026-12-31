"""Link-adaptation benchmark: fixed MCS vs threshold vs OLLA vs Bayesian bandit vs oracle.

Environment: slowly varying mean SNR + shadowing + Rician fast fading; the controllers only see a delayed,
noisy, possibly biased SNR estimate and ACK/NACK feedback (first-transmission BLER drawn from the BLER model that was
calibrated on the real modem).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from telos.ai.amc_agent import BanditAmc
from telos.ran.abstraction import BlerModel, default_model, phy_rate_bps
from telos.ran.amc import OllaAmc

FS = 0.5e6
SCENARIOS = {
    "calibrated estimator": (0.0, 1.0, 1),
    "optimistic estimator (+3 dB)": (3.0, 1.5, 2),
    "pessimistic estimator (-3 dB)": (-3.0, 1.5, 2),
}


def make_trace(n: int, rng: np.random.Generator) -> np.ndarray:
    plan = np.repeat([22.0, 12.0, 6.0, 16.0, 26.0, 9.0], -(-n // 6))[:n]
    shadow = np.zeros(n)
    fast = np.zeros(n)
    for t in range(1, n):
        shadow[t] = 0.995 * shadow[t - 1] + np.sqrt(1 - 0.995**2) * 2.0 * rng.standard_normal()
        fast[t] = 0.85 * fast[t - 1] + np.sqrt(1 - 0.85**2) * rng.standard_normal()
    k = 10 ** (6.0 / 10)
    diffuse = (rng.standard_normal(n) + 1j * rng.standard_normal(n)) / np.sqrt(2)
    # AR(1)-correlated complex Gaussian for the diffuse component
    cn = np.zeros(n, dtype=complex)
    for t in range(1, n):
        cn[t] = 0.9 * cn[t - 1] + np.sqrt(1 - 0.81) * diffuse[t]
    gain = np.abs(np.sqrt(k / (k + 1)) + np.sqrt(1 / (k + 1)) * cn) ** 2
    return plan + shadow + 10 * np.log10(np.maximum(gain, 1e-3)) + 0.0 * fast


@dataclass
class Outcome:
    name: str
    goodput_bps: float
    bler: float
    mean_mcs: float


def simulate(controller: str, true_snr: np.ndarray, bias: float, sigma: float, delay: int, model: BlerModel, seed: int,
             fixed_mcs: int = 4) -> Outcome:
    rng = np.random.default_rng(seed)
    n = len(true_snr)
    rates = np.array([phy_rate_bps(m, FS) for m in range(model.n_mcs)])
    meas_noise = rng.normal(0, sigma, n)
    olla = OllaAmc(model, 0.1, 0.4, 2)
    bandit = BanditAmc(model, FS, 0.1, seed=seed)
    good = 0.0
    nacks = 0
    mcs_sum = 0
    u = rng.random(n)
    for t in range(n):
        meas = true_snr[max(t - delay, 0)] + bias + meas_noise[t]
        if controller == "fixed":
            mcs = fixed_mcs
        elif controller == "threshold":
            mcs = model.best_mcs(meas, 0.1)
        elif controller == "olla":
            mcs = olla.select(meas)
        elif controller == "bandit":
            mcs, _ = bandit.select(meas)
        else:  # oracle with perfect instantaneous knowledge
            mcs = model.best_mcs(true_snr[t], 0.1)
        ack = u[t] >= model.bler(true_snr[t], mcs)
        good += rates[mcs] * ack
        nacks += 0 if ack else 1
        mcs_sum += mcs
        if controller == "olla":
            olla.feedback(bool(ack))
        elif controller == "bandit":
            bandit.update(meas, mcs, 1.0 if ack else 0.0, 0.0 if ack else 1.0)
    return Outcome(controller, good / n, nacks / n, mcs_sum / n)


def run_benchmark(n: int = 20000, seed: int = 1) -> dict[str, list[Outcome]]:
    model = default_model()
    out: dict[str, list[Outcome]] = {}
    for name, (bias, sigma, delay) in SCENARIOS.items():
        trace = make_trace(n, np.random.default_rng(seed))
        # best fixed MCS chosen with hindsight over the whole trace (a strong static baseline)
        best_fixed = max(range(model.n_mcs), key=lambda m: simulate("fixed", trace, bias, sigma, delay, model, seed, m).goodput_bps)
        rows = [
            simulate("fixed", trace, bias, sigma, delay, model, seed, best_fixed),
            simulate("threshold", trace, bias, sigma, delay, model, seed),
            simulate("olla", trace, bias, sigma, delay, model, seed),
            simulate("bandit", trace, bias, sigma, delay, model, seed),
            simulate("oracle", trace, bias, sigma, delay, model, seed),
        ]
        rows[0].name = f"fixed (hindsight MCS {best_fixed})"
        out[name] = rows
    return out


def render_markdown(res: dict[str, list[Outcome]], n: int) -> str:
    lines = ["# Link-adaptation benchmark", "",
             f"{n:,} one-step decisions per scenario on a time-varying SNR trace (mean SNR 6-26 dB, shadowing, Rician fading); the "
             "controllers see only a delayed, noisy SNR estimate and ACK/NACK feedback. Goodput is relative to the oracle.", ""]
    for name, rows in res.items():
        oracle = rows[-1].goodput_bps
        lines += [f"## {name}", "", "| Controller | Goodput (kb/s) | vs oracle | First-tx BLER | Mean MCS |", "|---|---:|---:|---:|---:|"]
        for r in rows:
            lines.append(f"| {r.name} | {r.goodput_bps / 1e3:.1f} | {100 * r.goodput_bps / oracle:.0f}% | {100 * r.bler:.1f}% | {r.mean_mcs:.2f} |")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--steps", type=int, default=20000)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", type=Path, default=None, help="write the markdown report here")
    a = ap.parse_args(argv)
    res = run_benchmark(a.steps, a.seed)
    md = render_markdown(res, a.steps)
    print(md)
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(md + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
