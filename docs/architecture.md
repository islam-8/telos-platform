# TELOS architecture

TELOS is a closed-loop telecom intelligence platform. It *senses* a radio link and a data plane, *decides* with a safety-
bounded AI control plane, *acts* on the PHY, RAN and transport layers, and *verifies* that the action helped. The same code
runs against real hardware or against a deterministic emulation; only the bottom layer changes.

## 1. Layers and pillars

```mermaid
flowchart TB
  subgraph HW["Mode: hardware"]
    SDR["SDR via SoapySDR / rtl_tcp"]
    NIC["Live NIC capture + tc/nft/ip"]
    MCU["ESP32 (MQTT), STM32 (UART), Pi sensors"]
  end
  subgraph EM["Mode: emulation"]
    REP["SigMF replay + scenario engine"]
    SIMN["Synthetic traffic / fabric"]
    FLEET["Synthetic node fleet"]
  end
  HW --- HAL
  EM --- HAL
  HAL["HAL: SdrDevice, serial/host readers"] --> PHY
  PHY["PHY service<br/>spectrum, interference typing, OFDM probe, calibration"] --> RAN
  RAN["RAN service<br/>BLER abstraction, HARQ, OLLA/AMC, 5G-core KPIs"] --> FAB
  FAB["Fabric service<br/>LLQ/WFQ data plane, SDN controller, tc/nft/OVS back ends"]
  PHY --> FLT
  RAN --> FLT
  FAB --> FLT
  FLT["Fault service<br/>X.733 alarms, root-cause correlation, SLO burn rate"] --> AI
  AI["AI engine<br/>anomaly, Kalman forecast, AMC bandit, channel selection,<br/>traffic engineering, AFC, guardrails + canary rollback"]
  AI -- "ctl/action/{phy,ran,fabric}" --> PHY
  AI -- "ctl/action" --> RAN
  AI -- "ctl/action" --> FAB
  PHY & RAN & FAB & FLT & AI --> API["API + operator console<br/>REST, WebSocket, Prometheus /metrics"]
```

| Pillar | Package | Role |
|--------|---------|------|
| PHY / SDR | `telos.hal`, `telos.dsp`, `telos.services.phy` | Capture, calibrate, channelise; OFDM modem with convolutional FEC; spectrum analysis and interference classification (`cw`, `swept`, `narrowband`, `bursty`, `wideband`); AFC reference measurement |
| RAN | `telos.ran`, `telos.services.ran` | Link abstraction `BLER(SNR, MCS)` fitted on the real modem; HARQ statistics; OLLA link adaptation; 3GPP NR CQI vocabulary; Open5GS/other 5G-core KPI adapter; LEO pass geometry for the satellite scenario |
| Transport / SDN | `telos.transport`, `telos.net`, `telos.services.fabric` | Packet-level data plane (policed low-latency queue + weighted fair queueing), SDN controller with per-class path weights and dwell protection, Linux kernel and Open vSwitch back ends, PCAP replay and passive flow analysis |
| Telemetry and fault management | `telos.telemetry`, `telos.services.faults` | Rule-based alarms with hysteresis and flap damping, root-cause correlation, SLO burn-rate evaluation, Prometheus exposition, Grafana dashboards and Alertmanager rules |
| AI control plane | `telos.ai`, `telos.services.ai` | Streaming anomaly ensemble, Kalman forecaster, Bayesian link-adaptation bandit, interference-aware channel selector, explainable traffic engineer, AFC, guardrails |
| Embedded edge | `telos.hal.serialnode`, `telos.edge`, `firmware/` | ESP32 firmware over MQTT, STM32/Arduino/Pico over UART, Raspberry Pi host sensors |

## 2. Services and the bus

Every component is a `Service` with a `tick(now)` method. A tick reads the latest inputs from the in-process publish/subscribe
bus (`LocalBus`, MQTT-style wildcards, retained messages), does its work and publishes outputs. `Service.run_tick` isolates
failures: an exception increments the service's error counter, is logged and published as a metric, and never stops the
platform or the other services.

The platform runs in two clock modes with identical code:

* **Live** (`telos run`): a wall-clock loop at `tick_s` (default 1 s), one asyncio task, with the API in the same process.
* **Stepped** (`telos run --stepped N`, tests, `telos verify`, `telos bench`): a simulated clock advanced explicitly, so
  scenarios are fast and bit-for-bit repeatable.

### Topics (schema version 1, JSON)

| Topic | Event | Producer |
|-------|-------|----------|
| `telos/v1/phy/spectrum` | `SpectrumFrame` (calibrated PSD, per-channel power/noise/excess, interferer type) | PHY |
| `telos/v1/phy/probe` | `ProbeReport` (modem SNR, EVM, CFO, pre-FEC BER, frame errors) | PHY |
| `telos/v1/phy/health` | `PhyHealth` (driver, connection, overflows, TX counters) | PHY |
| `telos/v1/ran/link` | `LinkReport` (MCS, CQI, SINR, BLER, HARQ, goodput capacity, control source) | RAN |
| `telos/v1/ran/core5g` | `CoreKpi` (registered UEs, PDU sessions, GTP rates) | RAN |
| `telos/v1/net/kpi` | `NetKpi` (per-path and per-class throughput, loss, delay, jitter; voice MOS) | Fabric |
| `telos/v1/net/live` | `TrafficLive` (passive NIC measurements, hardware mode) | Fabric |
| `telos/v1/fault/alarm` | `Alarm` (X.733 fields, root-cause link) | Faults |
| `telos/v1/slo/report` | `SloReport` (SLI, error budget, fast/slow burn rate) | Faults |
| `telos/v1/ai/anomaly` | `AnomalyReport` | AI |
| `telos/v1/ai/decision` | `Decision` (agent, rationale, status applied/rejected/rolled_back/confirmed) | AI |
| `telos/v1/ctl/action/{phy,ran,fabric}` | `Action` (command, parameters, TTL) | AI, API |
| `telos/v1/ctl/ack` | `Ack` | PHY, RAN, Fabric |
| `telos/v1/node/<id>/telemetry`, `.../status` | `NodeTelemetry`, `NodeStatus` | nodes |
| `telos/v1/emu/truth` | `EmuTruth` (ground truth; emulation only, never published in hardware mode) | PHY (emulation) |

Events are validated pydantic models (`telos.models`). Foreign publishers are accepted only if their payload validates for the
topic; malformed or unknown payloads are counted and dropped (they cannot crash the bridge).

### MQTT bridge

`MqttBridge` mirrors selected topics to and from Mosquitto. Each outbound message carries an origin tag so a process never
re-ingests its own publications; inbound topics are limited to node telemetry/status by default. Nodes without a real-time
clock are stamped on arrival. Reconnection is automatic with exponential back-off.

## 3. The closed loop

```
 sense                 decide                         act                          verify
 spectrum, probe  -->  anomaly + forecast  -->  guardrails.check  -->  Action on bus  -->  canary window
 link, KPIs, nodes     agents propose:          (validation, dwell,      PHY: set_channel,    QoE compared with the
                       - set_channel            rate limit, bounds)      set_ppm               pre-action baseline;
                       - set_path_weights       rejected actions are      RAN: AI MCS override  worse -> inverse action
                       - AI MCS override        logged with the reason    Fabric: path weights  (rollback), better -> confirm
                       - set_ppm (AFC)
```

* **Link adaptation** is two-layered. The local controller (OLLA) always runs; the AI bandit supplies an MCS override with a
  time-to-live. If the AI plane goes silent the override expires and OLLA keeps the link serving traffic (verified in the
  acceptance suite: "fail-safe").
* **Channel selection** weighs measured excess power and interferer type, learned penalties for channels that failed, hysteresis and a
  dwell time, and only chooses among `phy.allowed_channels`. A canary window watches the voice QoE after a hop and reverts a bad hop.
* **Traffic engineering** assigns per-class path weights from predicted path quality, with fail-back hysteresis so voice does not
  flap between paths.
* **AFC** measures the oscillator error from a reference beacon in a guard gap between channels and applies damped `set_ppm`
  corrections; because they are non-disruptive they are exempt from the disruptive-action rate limit.
* **Guardrails** validate every parameter, enforce per-kind dwell times, a global actions-per-minute budget and canary rollback; an
  `emergency` flag is available only to the traffic engineer when MOS collapses, and still passes parameter validation.

Everything the AI does is explainable: each decision carries the agent, rationale, expected gain, features and final status, and
is available at `/api/v1/decisions` and in the console.

## 4. Fault management

Rules (`telemetry/default_rules.yaml`, extensible per deployment with `alarms.rules_file`) evaluate metrics from the bus with a raise
threshold, a clear threshold (hysteresis), a hold time and flap damping. Alarms are de-duplicated per entity/cause and carry ITU-T
X.733 fields (event type, probable cause, severity). Rules list upstream causes (`caused_by`), so a fade that causes loss, packet
loss and a voice-quality drop produces *one incident* with the root cause linked (`/api/v1/incidents`).
SLOs use two burn-rate windows (fast and slow) in the style of the Google SRE workbook.

## 5. Hardware abstraction and emulation

`hal/factory.py` selects a back end from the configuration and the attached hardware:

| Back end | Class | Used for |
|----------|-------|----------|
| SoapySDR | `SoapyDevice` | RTL-SDR, HackRF, PlutoSDR, USRP, LimeSDR, Airspy, BladeRF; optional separate TX radio |
| `rtl_tcp` | `RtlTcpDevice` | A remote RTL-SDR (network); alignment-safe I/Q ring buffer, reconnect |
| Replay | `ReplayDevice` | A SigMF capture played as if live (emulation, regression, field-captured IQ) |

In **emulation** the scenario engine renders a deterministic IQ capture (the OFDM link through a fading channel plus interferers:
swept, bursty, wideband, narrowband FM) into SigMF, and the whole stack processes it exactly as it would a live radio. The IQ is
synthetic by construction (generated by `telos gen-data`); the PCAP in `data/pcap/reference/` is a **real** kernel TCP capture. The
SigMF format is also what `telos record` writes from real hardware, so a field capture can replace the generated one without any
code change (`phy.device.driver: replay`, `phy.device.replay_path`).

In **hardware** mode the same `PhyService` calibrates and channelises the live stream; the probe link uses the loopback bench or the
real transmitter; and the fabric can drive the Linux kernel data plane.

## 6. Data-plane back ends

| Back end | Config | What it does |
|----------|--------|--------------|
| `sim` | `transport.backend: sim` | Packet-level fabric: policed LLQ for voice (strict priority up to a policed rate) with weighted fair queueing for the other classes; per-path delay, jitter, loss, outage; voice MOS by the ITU-T G.107 E-model |
| `linux` (route) | `transport.backend: linux`, `sdn_backend: route` | Per-path tables, `fwmark` rules, nft DSCP marking; weights programmed as multipath nexthops; RF-driven `tc netem` shaping; ping-based KPI measurement |
| `linux` (ovs) | `sdn_backend: ovs` | DSCP-classified OpenFlow groups with weighted `select` buckets |

Every external command goes through `CommandRunner`: argument lists only (never a shell), allow-listed verbs and validated tokens, optional
network-namespace prefix, dry-run and recording modes.

## 7. Safety and security design

| Concern | Control |
|---------|---------|
| Unintended RF transmission | Receive-only default; seven-part TX interlock with an audit log and a kill switch ([rf-regulatory-safety.md](hardware/rf-regulatory-safety.md)) |
| Wrong AI decisions | Parameter validation, dwell/rate limits, canary rollback, fail-safe local control |
| Command injection | No shell is ever used; verb allow-list; every argument token validated; commands are argument vectors |
| API abuse | Bearer-token auth on every state-changing route (`TELOS_API_TOKEN` / `_FILE`), constant-time comparison, loopback bind by default |
| Broker abuse | Loopback listener by default; authenticated profile with per-node ACLs |
| Process privilege | systemd unit with only `CAP_NET_RAW`/`CAP_NET_ADMIN`, `NoNewPrivileges`, read-only file system, private tmp; the emulation container runs as an unprivileged user; the hardware container runs as root inside the container only because USB device nodes and raw sockets need it (documented in `docker-compose.yml`) |
| Supply chain | Exact dependency pins (`requirements/lock-*.txt`), Dependabot, pinned submodule commits, licences audited in `THIRD_PARTY_LICENSES.md` |

## 8. Extending TELOS

* **New radio**: subclass `SdrDevice` (`hal/base.py`), register it in `hal/factory.py`, add a fake to `tests/fakes.py` and the
  fault/fuzz tests that apply to every back end.
* **New alarm**: add a rule to a YAML file and point `alarms.rules_file` at it; list upstream causes to join an incident.
* **New AI agent**: implement it under `telos/ai`, propose actions only through `engine._propose` so the guardrails apply.
* **New scenario**: add events to `sim/scenario.py`; the acceptance suite in `tools/verify.py` shows how to assert on outcomes.
