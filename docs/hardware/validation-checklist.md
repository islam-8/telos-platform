# Live signal and packet validation checklist

Run this after [setup-and-calibration.md](setup-and-calibration.md). Each check proves one link of the chain with a *real*
signal or packet, in the order in which failures are easiest to localise. `telos validate` runs the same checks and exits
non-zero if any fails; add `--json` for machine-readable output.

```bash
telos validate                                   # all checks that apply to the configuration
telos validate --only stream spectrum fm         # selected checks
telos validate --only nic --nic eth0
telos validate --only mqtt --mqtt-url mqtt://localhost:1883
telos validate --only serial --serial /dev/ttyACM0
telos validate --only pcap --pcap data/pcap/reference/loopback_http.pcap
telos validate --only loopback                   # needs an armed interlock, conducted set-up only
```

Result states: `PASS`, `FAIL` (with a hint naming the likely cause and the next command), `SKIP` (not applicable, for example no
transmitter configured).

## A. Radio path

| # | Check | How | Pass criterion | If it fails |
|---|-------|-----|----------------|-------------|
| A1 | Detection | `telos detect-hw` | Radio listed; recommended mode `hardware` | [troubleshooting: device not found](troubleshooting.md#device-not-found-or-permission-denied) |
| A2 | Streaming | `telos validate --only stream` | Measured rate equals the configured sample rate, valid (non-zero) samples, **zero overflows** over 4 x 0.25 s | [overflows](troubleshooting.md#sample-drops-overflows-and-wrong-sample-rate) |
| A3 | Spectrum | `telos validate --only spectrum` | Noise density reported in dBm/Hz, close to the thermal floor of -174 plus the receiver noise figure (typically -170 to -165 with a terminated, calibrated input); channels with interference are named | [calibration](setup-and-calibration.md#5-calibration) |
| A4 | Over-the-air proof (FM) | `telos validate --only fm` (antenna connected, tuner covers 88-108 MHz) | At least 2 stations found; strongest has a stereo-pilot SNR above 15 dB | [no FM stations](troubleshooting.md#no-fm-stations-or-weak-spectrum) |
| A5 | Frequency accuracy | `telos calibrate ppm --ref-hz <known tone>` | Residual below 0.5 ppm after the closed loop | [clock drift](troubleshooting.md#frequency-error-and-clock-drift) |
| A6 | Conducted TX to RX loopback | Section 3 of the wiring guide, then `telos validate --only loopback` | 5 of 5 frames decoded; reported SNR consistent with the link budget (a few dB) | [loopback fails](troubleshooting.md#loopback-frames-do-not-decode) |

The FM check is the single most informative test of antenna, tuner, driver, sample path and DSP: it demodulates a real
broadcast and measures the 19 kHz stereo pilot.

## B. Network and embedded nodes

| # | Check | How | Pass criterion |
|---|-------|-----|----------------|
| B1 | Live packets | `telos validate --only nic --nic eth0` (root or `CAP_NET_RAW`; generate traffic or ping through the interface) | Packets captured; IPv4/IPv6/TCP/UDP flows parsed |
| B2 | Broker | `telos validate --only mqtt --mqtt-url ...` | Publish/subscribe round trip within 5 s |
| B3 | ESP32 node | Power the node; `mosquitto_sub -t 'telos/v1/node/+/telemetry' -v` | One JSON record per second; `/api/v1/nodes` shows it online |
| B4 | Serial MCU | `telos validate --only serial --serial /dev/ttyACM0` | At least one valid `$TLM` frame; the rejected count stays at (or very near) zero |
| B5 | Reference traffic | `telos validate --only pcap --pcap data/pcap/reference/loopback_http.pcap` | All records parse as IP packets |

## C. End-to-end in hardware mode

Start `telos run --mode hardware` and check:

| # | Observation | Source | Expected |
|---|-------------|--------|----------|
| C1 | Services healthy | `curl -s localhost:8080/readyz` and `curl -s localhost:8080/healthz` | `/readyz` returns HTTP 200 `{"ready": true}` once a spectrum frame and a link report exist; `/healthz` reports `"status": "ok"` with no degraded service or SDR |
| C2 | Spectrum is live and calibrated | console, `curl -s localhost:8080/api/v1/spectrum` | Four channels with `power_dbm`, `noise_dbm`, `excess_db` |
| C3 | Link report | `/api/v1/link` | `up: true`, an MCS and CQI matching the measured SNR |
| C4 | Metrics | `curl -s localhost:8080/metrics \| head` | `telos_*` series present; Prometheus target UP |
| C5 | Interference reaction | Add a strong in-band signal (generator through the combiner, or a wide-band burst source) on the active channel | Within seconds: an `Interference` alarm (raised at 6 dB excess), then an AI decision `set_channel` to a clean allowed channel (`/api/v1/decisions`), voice MOS restored; two or fewer channel changes (no oscillation) |
| C6 | Path failover (kernel data plane) | Degrade path A: a deep fade of the RF link, or `ip netns exec telos-a ip link set veth-a down` in the lab namespace | `Loss of signal` / `Packet loss` alarms correlated to one root cause (`/api/v1/incidents`); a `set_path_weights` decision moves voice to path B and fails back after the link is stable |
| C7 | Clock drift | With `phy.reference_beacon_hz` set, let the radio warm up (or detune `phy.ppm` by a few ppm) | A `Frequency drift` alarm (raised at 3 ppm, cleared at 1.5 ppm) while the AFC applies small, damped `set_ppm` corrections |
| C8 | Safe default | `curl -s localhost:8080/api/v1/tx` | `armed: false` unless you deliberately armed it |

Keep the output of `telos validate --json` and of `telos verify` next to your calibration file as the acceptance record
of the installation.
