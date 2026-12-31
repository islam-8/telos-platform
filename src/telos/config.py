"""Typed, validated configuration for TELOS (YAML file + environment overrides)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from telos.plan import ChannelPlan


class Mode(str, Enum):
    HARDWARE = "hardware"
    EMULATION = "emulation"


class _Cfg(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SiteCfg(_Cfg):
    name: str = "telos-lab-01"


class ChannelsCfg(_Cfg):
    count: int = Field(4, ge=1, le=16)
    spacing_hz: float = Field(500e3, gt=0)
    link_fs: float = Field(500e3, gt=0)


class DeviceCfg(_Cfg):
    driver: Literal["auto", "soapy", "rtltcp", "replay"] = "auto"
    soapy_args: str = ""
    tx_soapy_args: str | None = None
    rtltcp_host: str = "127.0.0.1"
    rtltcp_port: int = Field(1234, ge=1, le=65535)
    replay_path: str | None = None
    antenna: str | None = None
    rx_channel: int = 0


class ProbeCfg(_Cfg):
    enabled: bool = True
    frames_per_tick: int = Field(4, ge=0, le=64)
    payload_bytes: int = Field(48, ge=8, le=1500)


class PhyCfg(_Cfg):
    device: DeviceCfg = Field(default_factory=DeviceCfg)
    center_hz: float = 433.92e6
    sample_rate: float = 2.0e6
    gain_db: float | None = 30.0
    ppm: float = 0.0
    block_s: float = Field(0.1, gt=0.005, le=2.0)
    nfft: int = Field(1024, ge=128, le=16384)
    channels: ChannelsCfg = Field(default_factory=ChannelsCfg)
    calibration_file: str | None = None
    dbfs_to_dbm: float = -70.0
    probe: ProbeCfg = Field(default_factory=ProbeCfg)
    reference_beacon_hz: float | None = None
    initial_channel: int = 1
    allowed_channels: list[int] | None = None  # channels the controller may select (e.g. those inside the TX allow-list)
    interference_threshold_db: float = 6.0

    def plan(self) -> ChannelPlan:
        return ChannelPlan(
            center_hz=self.center_hz,
            sample_rate=self.sample_rate,
            count=self.channels.count,
            spacing_hz=self.channels.spacing_hz,
            link_fs=self.channels.link_fs,
        )


class LinkCfg(_Cfg):
    """Link budget / channel model. In emulation it drives the synthetic channel;
    in hardware mode ``fixed_loss_db`` documents the cabled attenuation."""

    rsl_dbm: float = -85.0
    shadowing_sigma_db: float = 2.0
    shadowing_tau_s: float = 30.0
    fading_profile: Literal["flat", "epa", "eva", "etu"] = "epa"
    rician_k_db: float = 10.0
    doppler_hz: float = 5.0
    fixed_loss_db: float = 60.0
    tx_power_dbm: float = -25.0


class Core5gCfg(_Cfg):
    enabled: bool = False
    metrics_urls: list[str] = Field(default_factory=list)
    poll_s: float = 5.0
    timeout_s: float = 1.5


class RanCfg(_Cfg):
    bler_target: float = Field(0.1, gt=0.0, lt=0.5)
    olla_step_db: float = Field(0.4, gt=0.0)
    harq_max_tx: int = Field(4, ge=1, le=8)
    harq_rtt_ms: float = 8.0
    ai_ttl_s: float = 3.0
    overhead: float = Field(0.9, gt=0.1, le=1.0)
    initial_mcs: int = Field(2, ge=0, le=7)
    estimate_alpha: float = Field(0.5, gt=0.0, le=1.0)
    core5g: Core5gCfg = Field(default_factory=Core5gCfg)


class TxCfg(_Cfg):
    enabled: bool = False
    allowlist_hz: list[tuple[float, float]] = Field(default_factory=lambda: [(433.05e6, 434.79e6)])
    gain_db: float | None = None
    max_gain_db: float | None = None
    conducted_only: bool = True
    attenuation_db: float = 0.0
    min_attenuation_db: float = 50.0
    licensed_ack: str | None = None
    require_env_key: bool = True
    max_burst_s: float = 0.25
    max_duty_cycle: float = Field(0.1, gt=0.0, le=1.0)
    audit_log: str = "logs/tx_audit.jsonl"

    @model_validator(mode="after")
    def _check(self) -> TxCfg:
        if self.enabled:
            if self.gain_db is None or self.max_gain_db is None:
                raise ValueError("tx.enabled requires explicit tx.gain_db and tx.max_gain_db")
            if self.gain_db > self.max_gain_db:
                raise ValueError("tx.gain_db exceeds tx.max_gain_db")
        for lo, hi in self.allowlist_hz:
            if lo >= hi:
                raise ValueError("tx.allowlist_hz ranges must be (low, high) with low < high")
        return self


class PathCfg(_Cfg):
    name: str
    kind: Literal["rf", "static", "ntn", "core5g"] = "static"
    capacity_bps: float = 20e6
    delay_ms: float = 20.0
    jitter_ms: float = 2.0
    loss: float = 0.001
    buffer_ms: float = 300.0
    iface: str | None = None
    nexthop: str | None = None


class LinuxCfg(_Cfg):
    netns: str | None = None  # run every tc/ip/nft/ping command inside this network namespace
    use_netem: bool = True
    dry_run: bool = False
    ping_targets: dict[str, str] = Field(default_factory=dict)
    ping_count: int = 5
    ping_interval_s: float = 0.2
    sdn_backend: Literal["route", "ovs"] = "route"
    ovs_bridge: str = "br-telos"
    table_base: int = 100
    mark_base: int = 0x10


class TransportCfg(_Cfg):
    backend: Literal["sim", "linux"] = "sim"
    paths: list[PathCfg] = Field(
        default_factory=lambda: [
            PathCfg(name="A", kind="rf", capacity_bps=1.35e6, delay_ms=6.0, jitter_ms=1.0, loss=0.0),
            PathCfg(name="B", kind="static", capacity_bps=12e6, delay_ms=28.0, jitter_ms=4.0, loss=0.002),
        ]
    )
    primary: str = "A"
    min_dwell_s: float = 6.0
    linux: LinuxCfg = Field(default_factory=LinuxCfg)

    @model_validator(mode="after")
    def _check(self) -> TransportCfg:
        names = [p.name for p in self.paths]
        if len(set(names)) != len(names):
            raise ValueError("transport.paths must have unique names")
        if self.primary not in names:
            raise ValueError("transport.primary must name one of transport.paths")
        return self


class TrafficCfg(_Cfg):
    source: Literal["synthetic", "pcap", "none"] = "synthetic"
    pcap_paths: list[str] = Field(default_factory=list)
    target_mbps: float = Field(0.9, gt=0.0)
    loop: bool = True
    seed: int = 11
    capture_iface: str | None = None
    voice_calls: int = 6


class SerialPortCfg(_Cfg):
    port: str
    baud: int = 115200
    node_id: str | None = None


class NodesCfg(_Cfg):
    synthetic: bool = True
    serial_ports: list[SerialPortCfg] = Field(default_factory=list)
    host_sensors: bool = False
    host_node_id: str = "host"
    stale_s: float = 20.0


class AlarmsCfg(_Cfg):
    rules_file: str | None = None


class GuardCfg(_Cfg):
    max_actions_per_min: int = 8
    channel_dwell_s: float = 15.0
    path_dwell_s: float = 10.0
    canary_s: float = 6.0
    rollback_goodput_drop: float = 0.3


class AiCfg(_Cfg):
    enabled: bool = True
    amc: bool = True
    channel: bool = True
    traffic: bool = True
    afc: bool = True
    anomaly: bool = True
    forecast_horizon_s: float = 5.0
    guard: GuardCfg = Field(default_factory=GuardCfg)
    seed: int = 5


class ApiCfg(_Cfg):
    host: str = "127.0.0.1"
    port: int = Field(8080, ge=1, le=65535)
    token_env: str = "TELOS_API_TOKEN"
    enabled: bool = True


class BusCfg(_Cfg):
    mqtt_url: str | None = None
    client_id: str = "telos"
    bridge_out: list[str] = Field(default_factory=lambda: ["telos/v1/#"])
    bridge_in: list[str] = Field(default_factory=lambda: ["telos/v1/node/+/telemetry", "telos/v1/node/+/status"])
    keepalive_s: int = 30


class ScenarioCfg(_Cfg):
    name: Literal["quiet", "interference-hop", "link-outage", "ntn-pass", "thermal-drift", "storm"] = "interference-hop"
    seed: int = 7
    capture_s: float = 12.0
    events: list[dict[str, Any]] = Field(default_factory=list)


class Config(_Cfg):
    mode: Mode = Mode.EMULATION
    tick_s: float = Field(1.0, gt=0.05, le=30.0)
    log_level: str = "INFO"
    site: SiteCfg = Field(default_factory=SiteCfg)
    phy: PhyCfg = Field(default_factory=PhyCfg)
    link: LinkCfg = Field(default_factory=LinkCfg)
    ran: RanCfg = Field(default_factory=RanCfg)
    tx: TxCfg = Field(default_factory=TxCfg)
    transport: TransportCfg = Field(default_factory=TransportCfg)
    traffic: TrafficCfg = Field(default_factory=TrafficCfg)
    nodes: NodesCfg = Field(default_factory=NodesCfg)
    alarms: AlarmsCfg = Field(default_factory=AlarmsCfg)
    ai: AiCfg = Field(default_factory=AiCfg)
    api: ApiCfg = Field(default_factory=ApiCfg)
    bus: BusCfg = Field(default_factory=BusCfg)
    scenario: ScenarioCfg = Field(default_factory=ScenarioCfg)
    data_dir: str = "data"

    @model_validator(mode="after")
    def _check(self) -> Config:
        plan = self.phy.plan()  # validates geometry
        if not 0 <= self.phy.initial_channel < plan.count:
            raise ValueError("phy.initial_channel must index a configured channel")
        allowed = self.phy.allowed_channels
        if allowed is not None and (not allowed or any(not 0 <= c < plan.count for c in allowed) or self.phy.initial_channel not in allowed):
            raise ValueError("phy.allowed_channels must be valid channel indexes and include phy.initial_channel")
        if self.mode is Mode.EMULATION and self.tx.enabled:
            raise ValueError("tx.enabled is only meaningful with mode=hardware")
        return self

    @property
    def hardware(self) -> bool:
        return self.mode is Mode.HARDWARE


def _deep_merge(base: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _number(env: Mapping[str, str], key: str, cast: type[float] | type[int]) -> Any:
    try:
        return cast(env[key])
    except ValueError as exc:
        raise ValueError(f"{key} must be {'an integer' if cast is int else 'a number'}, got {env[key]!r}") from exc


def _env_overrides(env: Mapping[str, str]) -> dict[str, Any]:
    ov: dict[str, Any] = {}
    mode = env.get("MODE") or env.get("TELOS_MODE")
    if mode:
        ov["mode"] = mode.strip().lower()
    if env.get("TELOS_BUS_URL"):
        ov.setdefault("bus", {})["mqtt_url"] = env["TELOS_BUS_URL"]
    if env.get("TELOS_TICK_S"):
        ov["tick_s"] = _number(env, "TELOS_TICK_S", float)
    if env.get("TELOS_API_HOST"):
        ov.setdefault("api", {})["host"] = env["TELOS_API_HOST"]
    if env.get("TELOS_API_PORT"):
        ov.setdefault("api", {})["port"] = _number(env, "TELOS_API_PORT", int)
    if env.get("TELOS_LOG_LEVEL"):
        ov["log_level"] = env["TELOS_LOG_LEVEL"]
    if env.get("TELOS_SCENARIO"):
        ov.setdefault("scenario", {})["name"] = env["TELOS_SCENARIO"]
    if env.get("TELOS_DATA_DIR"):
        ov["data_dir"] = env["TELOS_DATA_DIR"]
    return ov


def find_config(mode: str, env: Mapping[str, str], cwd: Path | None = None) -> Path | None:
    explicit = env.get("TELOS_CONFIG")
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise FileNotFoundError(f"TELOS_CONFIG points to a missing file: {p}")
        return p
    here = cwd or Path.cwd()
    for base in (here / "configs", Path("/app/configs"), Path("/etc/telos")):
        cand = base / f"telos.{mode}.yaml"
        if cand.is_file():
            return cand
    return None


def load_config(
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> Config:
    """Load configuration: YAML file < environment < explicit overrides."""
    env = os.environ if env is None else env
    env_ov = _env_overrides(env)
    data: dict[str, Any] = {}
    cfg_path: Path | None
    if path is not None:
        cfg_path = Path(path)
        if not cfg_path.is_file():
            raise FileNotFoundError(f"config file not found: {cfg_path}")
    else:
        mode_hint = str((overrides or {}).get("mode") or env_ov.get("mode") or "emulation")
        cfg_path = find_config(mode_hint, env)
    if cfg_path is not None:
        try:
            loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            raise ValueError(f"{cfg_path}: invalid YAML: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"{cfg_path}: top level must be a mapping")
        data = loaded
    data = _deep_merge(data, env_ov)
    if overrides:
        data = _deep_merge(data, overrides)
    return Config.model_validate(data)
