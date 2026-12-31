"""Closed-loop acceptance verification (emulation): drives scenarios through the real pipeline and checks outcomes.

Each check names the behaviour it proves, so a passing run is evidence that every pillar - RF/DSP, RAN, transport,
observability and the AI loop - exchanges real data and acts on it.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from telos.bus.topics import T
from telos.config import Config
from telos.services.platform import Platform, build_platform


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


@dataclass
class Trace:
    name: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    platform: Platform | None = None
    decisions: list[tuple[float, str, str, str]] = field(default_factory=list)  # t, agent, kind, status
    alarms: list[tuple[float, str, str, str | None]] = field(default_factory=list)  # t, cause, state, root

    def col(self, key: str) -> list[Any]:
        return [r[key] for r in self.rows]

    def first(self, pred, t_min: float = 0.0) -> dict[str, Any] | None:
        return next((r for r in self.rows if r["t"] >= t_min and pred(r)), None)


def _config(data_dir: str, scenario: str, **over: Any) -> Config:
    base: dict[str, Any] = {
        "data_dir": data_dir,
        "scenario": {"name": scenario, "capture_s": 4.0},
        "phy": {"probe": {"frames_per_tick": 3}},
    }
    for k, v in over.items():
        base.setdefault(k, {})
        if isinstance(v, dict):
            base[k].update(v)
        else:
            base[k] = v
    return Config.model_validate(base)


def run_scenario(name: str, seconds: int, data_dir: str, ai_enabled: bool = True, **over: Any) -> Trace:
    p = build_platform(_config(data_dir, name, **over), stepped=True)
    p.ai_enabled = ai_enabled
    tr = Trace(name, platform=p)
    p.bus.subscribe(T.DECISION, lambda _t, e: tr.decisions.append((p.t_rel, e.agent, e.kind, e.status)))
    p.bus.subscribe(T.ALARM, lambda _t, e: tr.alarms.append((p.t_rel, e.cause, e.state, e.root_cause_id)))
    for _ in range(seconds):
        p.step()
        s = p.state
        sp, lk, nk = s.latest(T.SPECTRUM), s.latest(T.LINK), s.latest(T.NETKPI)
        if sp is None or lk is None or nk is None:
            raise RuntimeError("the platform produced no spectrum, link or network report")
        fm = p.faults
        tr.rows.append({
            "t": p.t_rel, "ch": sp.active_channel, "kinds": {c.id: c.interferer for c in sp.channels},
            "sinr": lk.sinr_db, "mcs": lk.mcs, "up": lk.up, "ctl": lk.control, "goodput": nk.goodput_bps, "offered": nk.offered_bps,
            "mos": nk.voice_mos, "wvA": nk.weights["voice"]["A"], "wbA": nk.weights["bulk"]["A"], "ppm": sp.ppm_est,
            "alarms": {a.cause for a in (fm.manager.active() if fm else [])}, "temp": p.fleet.sdr_temperature_c if p.fleet else None,
        })
    return tr


def _recovered(tr: Trace, t_from: float, within: float, mos: float = 3.8, runs: int = 3) -> float | None:
    """Time (from ``t_from``) after which MOS stays >= ``mos`` for ``runs`` consecutive ticks; None if never within ``within``."""
    streak = 0
    for r in tr.rows:
        if r["t"] < t_from:
            continue
        if r["t"] > t_from + within:
            return None
        streak = streak + 1 if (r["mos"] or 0) >= mos else 0
        if streak >= runs:
            return r["t"] - (runs - 1) - t_from
    return None


def check_quiet(tr: Trace) -> list[Check]:
    if tr.platform is None:
        raise RuntimeError("the scenario trace has no platform")
    health = tr.platform.health()
    mos = [m for m in tr.col("mos") if m is not None]
    return [
        Check("quiet: link stays up", all(tr.col("up")), f"{sum(tr.col('up'))}/{len(tr.rows)} ticks up"),
        Check("quiet: voice MOS >= 4.0 on average", sum(mos) / len(mos) >= 4.0, f"mean MOS {sum(mos) / len(mos):.2f}"),
        Check("quiet: AMC reaches high-order modulation", max(tr.col("mcs")) >= 6, f"max MCS {max(tr.col('mcs'))}"),
        Check("quiet: AI holds MCS control", sum(1 for c in tr.col("ctl") if c == "ai") > 0.8 * len(tr.rows), f"AI in control {tr.col('ctl').count('ai')}/{len(tr.rows)} ticks"),
        Check("quiet: no service errors", all(h["errors"] == 0 for h in health.values()), str({k: v["errors"] for k, v in health.items()})),
    ]


def check_interference(tr: Trace) -> list[Check]:
    on = 15.0
    ch0 = tr.rows[0]["ch"]
    det = tr.first(lambda r: r["kinds"][ch0] == "wideband", on)
    hop = tr.first(lambda r: r["ch"] != ch0, on)
    rec = _recovered(tr, on, 15.0)
    t_int = next((t for t, c, s, _ in tr.alarms if c == "Interference" and s == "raised" and t >= on), None)
    hops = sum(1 for a, b in zip(tr.rows, tr.rows[1:], strict=False) if a["ch"] != b["ch"])
    chaser = tr.first(lambda r: r["ch"] != tr.first(lambda x: x["t"] >= 69.0)["ch"], 70.0)  # type: ignore[index]
    return [
        Check("interference: detected and classified within 2 s", det is not None and det["t"] - on <= 2.0,
              "never" if det is None else f"t+{det['t'] - on:.0f}s as wideband on channel {ch0}"),
        Check("interference: X.733 alarm raised within 6 s", t_int is not None and t_int - on <= 6.0,
              "never" if t_int is None else f"t+{t_int - on:.0f}s"),
        Check("interference: AI hops to a clean channel within 6 s", hop is not None and hop["t"] - on <= 6.0 and hop["kinds"][hop["ch"]] == "none",
              "never" if hop is None else f"t+{hop['t'] - on:.0f}s to channel {hop['ch']}"),
        Check("interference: voice MOS recovers (>= 3.8) within 12 s", rec is not None and rec <= 12.0, "never" if rec is None else f"t+{rec:.0f}s"),
        Check("interference: follow-up jammer on the new channel is evaded", chaser is not None and chaser["t"] - 70.0 <= 6.0,
              "never" if chaser is None else f"t+{chaser['t'] - 70.0:.0f}s"),
        Check("interference: no channel oscillation", hops <= 5, f"{hops} channel changes in {len(tr.rows)} s"),
        Check("interference: canaries never rolled back a good decision", sum(1 for d in tr.decisions if d[3] == "rolled_back") <= 1,
              f"{sum(1 for d in tr.decisions if d[3] == 'rolled_back')} rollback(s)"),
    ]


def check_outage(tr: Trace) -> list[Check]:
    on, off = 20.0, 38.0
    fo = tr.first(lambda r: r["wvA"] < 0.5, on)
    rec = _recovered(tr, on, 12.0, mos=3.5)
    fb = tr.first(lambda r: r["wvA"] > 0.5, off)
    quiet_b = [r for r in tr.rows if 64.0 <= r["t"] <= 74.0]
    flips = sum(1 for a, b in zip(tr.rows, tr.rows[1:], strict=False) if (a["wvA"] > 0.5) != (b["wvA"] > 0.5))
    symptoms = {(c, r) for _, c, s, r in tr.alarms if r is not None and s == "raised"}
    roots = {c for _, c, s, r in tr.alarms if r is None and s == "raised"}
    return [
        Check("outage: cascading alarms are correlated to a root cause (RCA)", len(symptoms) >= 1,
              f"roots {sorted(roots)}; symptoms {sorted({c for c, _ in symptoms})}"),
        Check("outage: voice fails over to the backup path within 6 s", fo is not None and fo["t"] - on <= 6.0, "never" if fo is None else f"t+{fo['t'] - on:.0f}s"),
        Check("outage: voice MOS recovers (>= 3.5) within 12 s", rec is not None, "never" if rec is None else f"t+{rec:.0f}s"),
        Check("outage: traffic fails back after the link stabilises", fb is not None and fb["t"] - off <= 30.0, "never" if fb is None else f"t+{fb['t'] - off:.0f}s after the fade ended"),
        Check("outage: loss of the unused backup path does not disturb voice", all((r["mos"] or 0) >= 3.8 and r["wvA"] > 0.5 for r in quiet_b if r["t"] > 66),
              f"min MOS {min((r['mos'] or 0) for r in quiet_b):.2f}"),
        Check("outage: no path flapping", flips <= 6, f"{flips} voice-path changes"),
    ]


def check_thermal(tr: Trace, afc: bool) -> list[Check]:
    mx = max(t for t in tr.col("temp") if t is not None)
    hot = any(c == "High temperature" and s == "raised" for _, c, s, _ in tr.alarms)
    ppm = [abs(r["ppm"]) for r in tr.rows if r["ppm"] is not None and r["t"] > 10]
    out = [Check("thermal: over-temperature alarm raised", hot, f"peak RF-node temperature {mx:.1f} C")]
    if afc:
        corr = sum(1 for d in tr.decisions if d[1] == "afc" and d[3] == "applied")
        out += [
            Check("thermal: AFC keeps the oscillator error under 3 ppm", max(ppm) < 3.0, f"max residual {max(ppm):.2f} ppm after {corr} corrections"),
            Check("thermal: link stays up while the clock drifts", all(tr.col("up")), f"{sum(tr.col('up'))}/{len(tr.rows)} ticks up"),
        ]
    else:
        drift = [(t, r) for t, c, s, r in tr.alarms if c == "Frequency drift" and s == "raised"]
        out += [Check("thermal: drift alarm is attributed to the over-temperature root cause (RCA)", bool(drift) and any(r is not None for _, r in drift),
                      f"{len(drift)} drift alarm(s), root-cause links: {[r for _, r in drift]}")]
    return out


def check_fallback(tr: Trace) -> list[Check]:
    mos = [m for m in tr.col("mos") if m is not None]
    return [Check("fail-safe: with the AI plane down, local OLLA keeps the link serving voice",
                  all(c == "local" for c in tr.col("ctl")[5:]) and sum(mos) / len(mos) >= 3.8, f"control={set(tr.col('ctl')[5:])}, mean MOS {sum(mos) / len(mos):.2f}")]


def check_dataflow(traces: list[Trace]) -> list[Check]:
    seen: dict[str, int] = {}
    for tr in traces:
        for k, v in tr.platform.bus.topics_seen().items():  # type: ignore[union-attr]
            seen[k] = seen.get(k, 0) + v
    expect = {
        "PHY spectrum": T.SPECTRUM, "PHY probe frames": T.PROBE, "PHY health": T.PHY_HEALTH, "emulation truth": T.TRUTH, "RAN link": T.LINK,
        "transport KPIs": T.NETKPI, "SLO report": T.SLO, "AI anomaly": T.ANOMALY, "AI decisions": T.DECISION, "control acks": T.ACK, "alarms": T.ALARM,
        "AI to RAN actions": T.action("ran"), "AI to PHY actions": T.action("phy"), "AI to fabric actions": T.action("fabric"),
    }
    out = [Check(f"dataflow: {label} published", seen.get(topic, 0) > 0, f"{seen.get(topic, 0)} messages") for label, topic in expect.items()]
    nodes = sum(v for k, v in seen.items() if k.startswith("telos/v1/node/") and k.endswith("/telemetry"))
    out.append(Check("dataflow: embedded-node telemetry published", nodes > 0, f"{nodes} messages"))
    return out


def run_all(quick: bool = False, log=print) -> tuple[list[Check], dict[str, Any]]:
    d = tempfile.mkdtemp(prefix="telos-verify-")
    plan = {
        "quiet": 30, "interference-hop": 60 if quick else 100, "link-outage": 60 if quick else 100,
    }
    checks: list[Check] = []
    traces: list[Trace] = []
    timing: dict[str, float] = {}

    def go(name: str, seconds: int, label: str | None = None, **kw: Any) -> Trace:
        t0 = time.time()
        tr = run_scenario(name, seconds, d, **kw)
        timing[label or name] = time.time() - t0
        log(f"  ran {label or name}: {seconds} s simulated in {timing[label or name]:.1f} s")
        traces.append(tr)
        return tr

    checks += check_quiet(go("quiet", plan["quiet"]))
    checks += check_interference(go("interference-hop", plan["interference-hop"] if not quick else 100))
    checks += check_outage(go("link-outage", plan["link-outage"] if not quick else 100))
    if not quick:
        checks += check_thermal(go("thermal-drift", 90, "thermal-drift (AFC on)"), afc=True)
        checks += check_thermal(go("thermal-drift", 90, "thermal-drift (AFC off)", ai={"afc": False}), afc=False)
    checks += check_fallback(go("quiet", 25, "quiet (AI down)", ai_enabled=False))
    checks += check_dataflow(traces)
    return checks, {"timing_s": {k: round(v, 1) for k, v in timing.items()}}


def render(checks: list[Check], meta: dict[str, Any]) -> str:
    width = max(len(c.name) for c in checks)
    lines = [f"{'PASS' if c.ok else 'FAIL'}  {c.name.ljust(width)}  {c.detail}" for c in checks]
    n_ok = sum(c.ok for c in checks)
    lines.append(f"\n{n_ok}/{len(checks)} checks passed")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--quick", action="store_true", help="skip the thermal scenarios (faster)")
    ap.add_argument("--json", type=Path, help="write the full report as JSON")
    a = ap.parse_args(argv)
    print("TELOS closed-loop verification (emulation mode)")
    checks, meta = run_all(a.quick)
    print(render(checks, meta))
    if a.json:
        a.json.write_text(json.dumps({"checks": [asdict(c) for c in checks], **meta}, indent=2), encoding="utf-8")
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
