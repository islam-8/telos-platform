"""``telos`` command line: run the platform, detect and calibrate hardware, validate, record, verify, benchmark."""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import signal
import sys
import threading
from pathlib import Path
from typing import Any

import yaml

from telos import __version__
from telos.config import Config, Mode, load_config
from telos.hal.base import SdrError
from telos.log import configure_logging
from telos.net.capture import CaptureError
from telos.safety import TxDenied
from telos.transport.runner import CommandError


# ----------------------------------------------------------------------------- helpers
def _load(args: argparse.Namespace, **extra: Any) -> Config:
    over: dict[str, Any] = {}
    if getattr(args, "mode", None):
        over["mode"] = args.mode
    if getattr(args, "scenario", None):
        over.setdefault("scenario", {})["name"] = args.scenario
    if getattr(args, "tick", None):
        over["tick_s"] = args.tick
    if getattr(args, "data_dir", None):
        over["data_dir"] = args.data_dir
    for k, v in extra.items():
        over[k] = v
    return load_config(getattr(args, "config", None), overrides=over)


def _device(cfg: Config, replay: bool = False):
    from telos.hal.factory import create_sdr
    from telos.safety import TxInterlock

    if replay and cfg.mode is Mode.HARDWARE:
        cfg = cfg.model_copy(update={"mode": Mode.EMULATION})
    if cfg.mode is Mode.EMULATION:
        from telos.sim.datasets import ensure_data

        ensure_data(cfg)
    return create_sdr(cfg, TxInterlock(cfg.tx))


# ----------------------------------------------------------------------------- commands
def cmd_run(args: argparse.Namespace) -> int:
    from telos.api.app import create_app, resolve_token
    from telos.services.platform import build_platform

    cfg = _load(args)
    if args.host:
        cfg.api.host = args.host
    if args.port:
        cfg.api.port = args.port
    configure_logging(cfg.log_level)
    if args.stepped:
        p = build_platform(cfg, stepped=True)
        p.run(args.stepped)
        _summary(p)
        p.stop()
        return 0
    p = build_platform(cfg)
    token = None
    if cfg.api.enabled:
        token = resolve_token(cfg.api.token_env)
        if token is None and cfg.mode is Mode.EMULATION:
            token = secrets.token_urlsafe(16)
            print(f"control API token (generated for this demo run): {token}")
    print(f"TELOS {__version__} | mode={cfg.mode.value} | scenario={cfg.scenario.name if cfg.mode is Mode.EMULATION else 'live RF'}")
    if not cfg.api.enabled:
        stop = asyncio.Event()
        loop = asyncio.new_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        try:
            loop.run_until_complete(p.run_realtime(stop))
        finally:
            p.stop()
        return 0
    import uvicorn

    app = create_app(p, token, run_loop=True)
    print(f"console: http://{cfg.api.host}:{cfg.api.port}/   metrics: /metrics   API docs: /docs")
    server = uvicorn.Server(uvicorn.Config(app, host=cfg.api.host, port=cfg.api.port, log_level="warning"))
    if args.duration:
        threading.Timer(args.duration, lambda: setattr(server, "should_exit", True)).start()
    server.run()
    return 0


def _summary(p) -> None:
    from telos.bus.topics import T

    lk, nk = p.state.latest(T.LINK), p.state.latest(T.NETKPI)
    fm = p.faults
    print(f"t={p.t_rel:.0f}s  link: SINR {lk.sinr_db:.1f} dB, MCS {lk.mcs}, control={lk.control}, up={lk.up}")
    print(f"        net: goodput {nk.goodput_bps / 1e3:.0f} kb/s, voice MOS {nk.voice_mos and round(nk.voice_mos, 2)}, voice weights {nk.weights['voice']}")
    print(f"        alarms active: {[a.cause for a in (fm.manager.active() if fm else [])]}; AI: {p.ai.engine.stats if p.ai else {}}")


def cmd_service(args: argparse.Namespace) -> int:
    from telos.services.platform import build_platform

    cfg = _load(args, bus={"mqtt_url": args.mqtt_url} if args.mqtt_url else {})
    if not cfg.bus.mqtt_url:
        print("error: microservice mode needs --mqtt-url (or TELOS_BUS_URL)", file=sys.stderr)
        return 2
    configure_logging(cfg.log_level)
    p = build_platform(cfg, only=[args.name])
    stop = asyncio.Event()
    loop = asyncio.new_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        loop.run_until_complete(p.run_realtime(stop))
    finally:
        p.stop()
    return 0


def cmd_detect(args: argparse.Namespace) -> int:
    from telos.hal.detect import detect_all

    rep = detect_all()
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2))
        return 0
    print(f"SoapySDR Python bindings: {'yes' if rep.soapy_available else 'no'}   recommended mode: {rep.recommended_mode}")
    for cat in ("sdr", "embedded", "serial", "nic"):
        items = [d for d in rep.devices if d.category == cat]
        if not items:
            continue
        print(f"\n{cat.upper()}")
        for d in items:
            extra = f" serial={d.serial}" if d.serial else ""
            tx = " [TX-capable]" if d.tx_capable else ""
            ident = f" ({d.vid}:{d.pid})" if d.vid else ""
            print(f"  {d.name}{ident}{extra}{tx} {' | '.join(d.notes)}")
    if rep.warnings:
        print("\nWARNINGS")
        for w in rep.warnings:
            print(f"  - {w}")
    return 0


def cmd_gen_data(args: argparse.Namespace) -> int:
    from telos.sim.datasets import ensure_data

    cfg = _load(args, scenario={"capture_s": args.duration} if args.duration else {})
    iq, pc = ensure_data(cfg, force=args.force)
    print(f"IQ capture : {iq}  ({iq.stat().st_size / 1e6:.1f} MB)\nPCAP       : {pc}  ({pc.stat().st_size / 1e6:.1f} MB)")
    return 0


def cmd_calibrate(args: argparse.Namespace) -> int:
    from telos.tools import calibrate

    cfg = _load(args)
    plan = cfg.phy.plan()
    steps = args.steps or ["dc-iq", "noise", "gain", "ppm"]
    out = Path(args.out or cfg.phy.calibration_file or "calibration/rx.json")
    dev = _device(cfg, replay=args.replay)
    def ask(message: str) -> None:
        input(f"\n>> {message}\n   Press Enter when ready... ")

    prompt = None if args.yes else ask
    gains = args.gains or ([cfg.phy.gain_db] if cfg.phy.gain_db is not None else [30.0])
    _cal, results = calibrate.run(
        dev, out, steps, plan.center_hz, plan.sample_rate, cfg.phy.gain_db, args.ref_hz, gains, args.tone_offset, args.known_dbm,
        prompt, ppm_center_hz=args.ppm_center_hz,
    )
    print()
    for r in results:
        print(f"{'PASS' if r.ok else 'FAIL'}  {r.step:7} {r.detail}")
    return 0 if all(r.ok for r in results) else 1


def cmd_validate(args: argparse.Namespace) -> int:
    from telos.tools import validate as v

    cfg = _load(args)
    wanted = set(args.only or ["stream", "spectrum", "fm", "loopback", "nic", "mqtt", "serial", "pcap"])
    results: list[v.Result] = []
    needs_dev = wanted & {"stream", "spectrum", "fm", "loopback"}
    dev = None
    if needs_dev:
        try:
            dev = _device(cfg)
            dev.open()
        except Exception as exc:
            results.append(v.Result("sdr open", "FAIL", str(exc), "run `telos detect-hw` and see docs/hardware/troubleshooting.md"))
            needs_dev = set()
    try:
        if dev is not None:
            pc = cfg.phy
            if "stream" in wanted:
                results.append(v.check_stream(dev, pc.center_hz, pc.sample_rate, pc.gain_db))
            if "spectrum" in wanted:
                results.append(v.check_spectrum(dev, cfg))
            if "fm" in wanted:
                results.append(v.check_fm(dev))
            if "loopback" in wanted:
                results.append(v.check_loopback(dev, cfg))
    finally:
        if dev is not None:
            dev.close()
    if "nic" in wanted:
        results.append(v.check_nic(args.nic) if args.nic else v.Result("nic", "SKIP", "pass --nic IFACE"))
    if "mqtt" in wanted:
        url = args.mqtt_url or cfg.bus.mqtt_url
        results.append(v.check_mqtt(url) if url else v.Result("mqtt", "SKIP", "pass --mqtt-url"))
    if "serial" in wanted:
        results.append(v.check_serial(args.serial) if args.serial else v.Result("serial", "SKIP", "pass --serial PORT"))
    if "pcap" in wanted:
        results.append(v.check_pcap(args.pcap) if args.pcap else v.Result("pcap", "SKIP", "pass --pcap FILE"))
    print(v.to_json(results) if args.json else v.render(results))
    return 1 if any(r.status == "FAIL" for r in results) else 0


def cmd_record(args: argparse.Namespace) -> int:
    from telos.tools import record

    cfg = _load(args)
    if args.kind == "iq":
        from telos.dsp.calibration import RxCalibration

        cal = RxCalibration.load(cfg.phy.calibration_file) if cfg.phy.calibration_file and Path(cfg.phy.calibration_file).is_file() else None
        meta = record.record_iq(
            _device(cfg), Path(args.out), args.seconds, args.center_hz or cfg.phy.center_hz, args.rate or cfg.phy.sample_rate,
            cfg.phy.gain_db, args.datatype, cal, cfg.phy.dbfs_to_dbm,
        )
        print(f"wrote {meta}")
    else:
        n = record.record_pcap_raw(args.iface, Path(args.out), args.seconds)
        print(f"captured {n} frames to {args.out}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    from telos.tools import verify

    return verify.main((["--quick"] if args.quick else []) + (["--json", args.json] if args.json else []))


def cmd_bench(args: argparse.Namespace) -> int:
    from telos.tools import bench

    return bench.main(["--steps", str(args.steps)] + (["--out", args.out] if args.out else []))


def cmd_dashboards(args: argparse.Namespace) -> int:
    from telos.tools import make_dashboards

    return make_dashboards.main(["--out", args.out])


def cmd_gen_bler(args: argparse.Namespace) -> int:
    from telos.tools import gen_bler

    return gen_bler.main(["--frames", str(args.frames)])


def cmd_node_sim(args: argparse.Namespace) -> int:
    from telos.edge import node_sim

    return node_sim.run(args.mqtt_url, args.interval, args.duration)


def cmd_edge_agent(args: argparse.Namespace) -> int:
    from telos.edge import agent

    return agent.run(args.mqtt_url, args.node_id, args.interval)


def cmd_config(args: argparse.Namespace) -> int:
    cfg = _load(args)
    print(yaml.safe_dump(json.loads(cfg.model_dump_json()), sort_keys=False))
    return 0


# ----------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="telos", description="TELOS closed-loop telecom intelligence platform")
    ap.add_argument("--version", action="version", version=f"telos {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", help="YAML configuration (default: configs/telos.<mode>.yaml)")
    common.add_argument("--mode", choices=["hardware", "emulation"], help="override the mode (also MODE / TELOS_MODE)")
    common.add_argument("--data-dir", help="directory for generated captures")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, help_: str, parents=(common,)):
        p = sub.add_parser(name, parents=list(parents), help=help_, description=help_)
        p.set_defaults(func=fn)
        return p

    p = add("run", cmd_run, "run the whole platform (API, console, metrics)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--tick", type=float)
    p.add_argument("--scenario", choices=["quiet", "interference-hop", "link-outage", "ntn-pass", "thermal-drift", "storm"])
    p.add_argument("--duration", type=float, help="stop after this many seconds")
    p.add_argument("--stepped", type=int, metavar="SECONDS", help="deterministic faster-than-real-time run without API; prints a summary")
    p = add("service", cmd_service, "run a single service (microservice mode over MQTT)")
    p.add_argument("name", choices=["nodes", "phy", "ran", "fabric", "faults", "ai"])
    p.add_argument("--mqtt-url")
    p = add("detect-hw", cmd_detect, "detect SDRs, MCU boards, serial adapters and NICs", parents=())
    p.add_argument("--json", action="store_true")
    p = add("gen-data", cmd_gen_data, "generate the emulation IQ capture and PCAP")
    p.add_argument("--duration", type=float, help="capture length in seconds")
    p.add_argument("--force", action="store_true")
    p = add("calibrate", cmd_calibrate, "calibrate the receiver (ppm, DC/IQ, gain map, noise floor)")
    p.add_argument("steps", nargs="*", choices=["ppm", "dc-iq", "gain", "noise"])
    p.add_argument("--out")
    p.add_argument("--ref-hz", type=float, help="absolute frequency of the reference tone (ppm step)")
    p.add_argument("--ppm-center-hz", type=float, help="tuning used for the ppm step (default: reference - 100 kHz)")
    p.add_argument("--known-dbm", type=float, help="tone level at the SDR input (gain step)")
    p.add_argument("--tone-offset", type=float, default=100e3, help="tone offset from the centre frequency (gain step)")
    p.add_argument("--gains", type=float, nargs="+")
    p.add_argument("--yes", action="store_true", help="do not pause for bench set-up prompts")
    p.add_argument("--replay", action="store_true", help="calibrate against the emulation capture (demo)")
    p = add("validate", cmd_validate, "live validation checklist (SDR, FM broadcast, loopback, NIC, MQTT, serial, PCAP)")
    p.add_argument("--only", nargs="+", choices=["stream", "spectrum", "fm", "loopback", "nic", "mqtt", "serial", "pcap"])
    p.add_argument("--nic")
    p.add_argument("--mqtt-url")
    p.add_argument("--serial")
    p.add_argument("--pcap")
    p.add_argument("--json", action="store_true")
    p = add("record", cmd_record, "record real IQ (SigMF) or packets (PCAP) for later replay")
    p.add_argument("kind", choices=["iq", "pcap"])
    p.add_argument("--out", required=True)
    p.add_argument("--seconds", type=float, default=10.0)
    p.add_argument("--center-hz", type=float)
    p.add_argument("--rate", type=float)
    p.add_argument("--datatype", default="cu8", choices=["cu8", "ci8", "ci16_le", "cf32_le"])
    p.add_argument("--iface", default="eth0")
    p = add("verify", cmd_verify, "closed-loop acceptance verification in emulation", parents=())
    p.add_argument("--quick", action="store_true")
    p.add_argument("--json")
    p = add("bench", cmd_bench, "link-adaptation benchmark", parents=())
    p.add_argument("--steps", type=int, default=20000)
    p.add_argument("--out")
    p = add("dashboards", cmd_dashboards, "regenerate the Grafana dashboards", parents=())
    p.add_argument("--out", default="deploy/grafana/dashboards")
    p = add("gen-bler", cmd_gen_bler, "regenerate the BLER abstraction tables from the real modem", parents=())
    p.add_argument("--frames", type=int, default=50)
    p = add("node-sim", cmd_node_sim, "publish synthetic ESP32-style node telemetry to MQTT", parents=())
    p.add_argument("--mqtt-url", required=True)
    p.add_argument("--interval", type=float, default=1.0)
    p.add_argument("--duration", type=float)
    p = add("edge-agent", cmd_edge_agent, "Raspberry Pi/Linux host agent publishing health to MQTT", parents=())
    p.add_argument("--mqtt-url", required=True)
    p.add_argument("--node-id")
    p.add_argument("--interval", type=float, default=5.0)
    add("config", cmd_config, "print the effective, validated configuration")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except BrokenPipeError:  # e.g. `telos detect-hw | head`
        import os

        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except KeyboardInterrupt:
        return 130
    except (FileNotFoundError, ValueError) as exc:  # bad usage or configuration (pydantic errors are ValueErrors)
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (SdrError, CaptureError, CommandError, TxDenied, OSError) as exc:  # the environment failed us
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
