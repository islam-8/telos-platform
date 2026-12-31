"""Event schemas exchanged over the TELOS bus (versioned, JSON-serialisable)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = 1


class Event(BaseModel):
    model_config = ConfigDict(extra="ignore")
    ts: float = 0.0
    v: int = SCHEMA_VERSION


# --------------------------------------------------------------------- PHY / RF


class NarrowbandDetection(BaseModel):
    offset_hz: float
    bw_hz: float
    prominence_db: float
    power_dbm: float


class ChannelStat(BaseModel):
    id: int
    center_hz: float
    bw_hz: float
    power_dbm: float
    noise_dbm: float
    excess_db: float
    duty: float = 1.0
    interferer: str = "none"
    narrowband: list[NarrowbandDetection] = Field(default_factory=list)


class SpectrumFrame(Event):
    center_hz: float
    sample_rate: float
    rbw_hz: float
    f0_offset_hz: float
    df_hz: float
    psd_dbm: list[float]
    noise_density_dbm_hz: float
    channels: list[ChannelStat]
    active_channel: int
    overflows: int = 0
    ppm_est: float | None = None
    beacon_dbm: float | None = None
    device: str = ""
    block_samples: int = 0


class ProbeReport(Event):
    channel: int
    mcs: int
    frames: int
    ok: int
    fer: float
    snr_db: float | None = None
    evm_db: float | None = None
    cfo_hz: float | None = None
    ber_pre_fec: float | None = None
    rx_power_dbm: float | None = None
    source: Literal["modem", "none"] = "modem"
    detail: str = ""


class PhyHealth(Event):
    device: str
    driver: str
    mode: str
    connected: bool = True
    sample_rate: float = 0.0
    center_hz: float = 0.0
    gain_db: float | None = None
    ppm_applied: float = 0.0
    reads: int = 0
    overflows_total: int = 0
    read_errors_total: int = 0
    tx_enabled: bool = False
    tx_bursts: int = 0
    tx_denied: int = 0


class EmuTruth(Event):
    """Ground truth that only exists in emulation (never published in hardware mode)."""

    channel: int
    sinr_db: float
    rsl_dbm: float
    interference_dbm: float
    noise_dbm: float
    fading_db: float = 0.0


# --------------------------------------------------------------------- RAN


class LinkReport(Event):
    link_id: str = "A"
    channel: int
    mcs: int
    cqi: int
    sinr_db: float
    snr_est_db: float | None = None
    rsl_dbm: float | None = None
    bler_target: float
    bler_eff: float
    harq_mean_tx: float = 1.0
    residual_loss: float = 0.0
    phy_rate_bps: float
    capacity_bps: float
    control: Literal["local", "ai"] = "local"
    up: bool = True


class CoreKpi(Event):
    source: str
    reachable: bool
    registered_ues: float | None = None
    pdu_sessions: float | None = None
    gtp_in_pps: float | None = None
    gtp_out_pps: float | None = None
    metrics: dict[str, float] = Field(default_factory=dict)


# --------------------------------------------------------------------- Transport


class ClassKpi(BaseModel):
    offered_bps: float = 0.0
    delivered_bps: float = 0.0
    loss_ratio: float = 0.0
    mean_delay_ms: float = 0.0
    p95_delay_ms: float = 0.0
    jitter_ms: float = 0.0
    packets: int = 0


class PathKpi(BaseModel):
    path: str
    up: bool = True
    capacity_bps: float = 0.0
    offered_bps: float = 0.0
    delivered_bps: float = 0.0
    loss_ratio: float = 0.0
    mean_delay_ms: float = 0.0
    p95_delay_ms: float = 0.0
    jitter_ms: float = 0.0
    queue_bytes: int = 0
    utilization: float = 0.0
    classes: dict[str, ClassKpi] = Field(default_factory=dict)


class NetKpi(Event):
    paths: dict[str, PathKpi]
    weights: dict[str, dict[str, float]]
    voice_mos: float | None = None
    goodput_bps: float = 0.0
    offered_bps: float = 0.0
    loss_ratio: float = 0.0
    backend: str = "sim"


class TrafficLive(Event):
    """Passive measurements from a live capture (hardware mode)."""

    iface: str
    throughput_bps: dict[str, float]
    active_flows: int = 0
    rtp_streams: int = 0
    rtp_loss_ratio: float = 0.0
    rtp_jitter_ms: float = 0.0
    tcp_retrans_ratio: float = 0.0
    tcp_rtt_ms: float | None = None


# --------------------------------------------------------------------- Telemetry / faults


class NodeTelemetry(Event):
    node_id: str
    kind: str = "unknown"
    seq: int = 0
    uptime_s: float = 0.0
    temp_c: float | None = None
    vbat_v: float | None = None
    rssi_dbm: float | None = None
    cpu_pct: float | None = None
    mem_pct: float | None = None
    extra: dict[str, float | str] = Field(default_factory=dict)


class NodeStatus(Event):
    node_id: str
    online: bool
    detail: str = ""


Severity = Literal["critical", "major", "minor", "warning", "indeterminate", "cleared"]
EventType = Literal[
    "communicationsAlarm", "qualityOfServiceAlarm", "equipmentAlarm", "environmentalAlarm", "processingErrorAlarm"
]


class Alarm(Event):
    """ITU-T X.733 style alarm record."""

    id: str
    key: str
    entity: str
    cause: str
    severity: Severity
    event_type: EventType
    state: Literal["raised", "cleared"]
    text: str
    raised_at: float
    metric: str | None = None
    value: float | None = None
    threshold: float | None = None
    root_cause_id: str | None = None
    incident: str | None = None


class SloReport(Event):
    name: str
    objective: float
    sli: float
    error_budget_remaining: float
    burn_rate_fast: float
    burn_rate_slow: float
    breached: bool


# --------------------------------------------------------------------- AI / control


class AnomalyReport(Event):
    score: float
    flagged: bool
    contributors: dict[str, float] = Field(default_factory=dict)
    model: str = "ensemble"


DecisionStatus = Literal["applied", "rejected", "rolled_back", "pending", "confirmed"]


class Decision(Event):
    id: str
    agent: str
    kind: str
    target: str
    params: dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""
    expected_gain: float | None = None
    status: DecisionStatus = "pending"
    reason: str = ""
    features: dict[str, float] = Field(default_factory=dict)


class Action(Event):
    id: str
    target: Literal["phy", "ran", "fabric"]
    command: str
    params: dict[str, Any] = Field(default_factory=dict)
    ttl_s: float = 10.0
    issued_by: str = "ai"


class Ack(Event):
    action_id: str
    target: str
    command: str
    ok: bool
    detail: str = ""
