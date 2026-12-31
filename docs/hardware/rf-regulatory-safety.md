# RF regulatory and safety notes

This is engineering guidance, not legal advice. Radio rules differ by country (in Egypt the National Telecom Regulatory
Authority, NTRA, administers spectrum; in the EU national regulators apply ETSI rules; in the US the FCC). **You are
responsible for operating within the law where you are.** When in doubt, do not transmit.

## Receive-only is the default and the recommended mode

* TELOS ships with `tx.enabled: false`. In that state no code path can transmit: the SDR back ends refuse every
  transmit request.
* Receiving is generally lawful, but some jurisdictions restrict *decoding or disclosing* content of private
  communications. TELOS never demodulates private services. The only content it decodes is its own OFDM link and, for the
  validation checklist, the 19 kHz stereo pilot of FM *broadcast* stations (a public service).
* Passive packet capture (`traffic.capture_iface`) sees whatever crosses the interface. Capture only networks you own or
  are authorised to monitor, and treat captures as sensitive data.

## The transmit interlock

Transmission requires **all** of the following; failing any one denies the burst and writes a record to the audit log
(`tx.audit_log`, default `logs/tx_audit.jsonl`, one JSON object per decision):

| # | Requirement | Config / environment |
|---|-------------|----------------------|
| 1 | Transmit enabled in the configuration | `tx.enabled: true` (only valid in `mode: hardware`) |
| 2 | Second key in the environment | `TELOS_ALLOW_TX=1` (set `tx.require_env_key: false` only if you have another gate) |
| 3 | The whole emission inside an allow-list | `tx.allowlist_hz` (default 433.05-434.79 MHz); the burst edges `centre +- bandwidth/2` must lie inside one range |
| 4 | Gain at or below an operator ceiling | explicit `tx.gain_db` and `tx.max_gain_db`; both required when enabled |
| 5 | A declared conducted set-up *or* a licence acknowledgement | `tx.conducted_only: true` with `tx.attenuation_db >= tx.min_attenuation_db` (50 dB), or `tx.licensed_ack: "<licence reference>"` |
| 6 | Burst length limit | `tx.max_burst_s` (default 0.25 s) |
| 7 | Duty-cycle limit over a sliding 10 s window | `tx.max_duty_cycle` (default 10 %) |
| 8 | Kill switch not engaged | `POST /api/v1/control/tx/kill` latches the interlock until restart |

`GET /api/v1/tx` reports the state (`armed`, `killed`, counters, last denial). The only transmit-capable back end (the
SoapySDR driver) calls the interlock before every burst; every other back end (replay, `rtl_tcp`) raises `TxNotSupported`.

`tx.attenuation_db` is a *declaration*. It is only as truthful as your measurement: build the chain, measure it, write down
the measured value.

## What is safe to do

**Always safe in principle**: receiving with an antenna; the conducted loopback of
[wiring-and-rf-chain.md](wiring-and-rf-chain.md) section 3 inside a shielded enclosure, at levels low enough that leakage is
negligible, with the antennas disconnected.

**Needs a licence or explicit national authorisation**: any transmission into an antenna, at any power, outside the
licence-exempt rules that apply to you; any transmission in aeronautical, maritime, emergency, public-safety, cellular
or navigation bands. TELOS refuses these (the allow-list ends at the ISM/SRD sub-band by default), but the allow-list is
yours to edit: **do not widen it to bands you are not licensed for**.

**Never**: jamming or intentionally interfering with licensed services, transmitting on GNSS bands, replaying
captured signals of third-party services, or transmitting with a damaged or missing attenuator chain.

### The default 433 MHz allow-list

433.05-434.79 MHz is a short-range-device (SRD) / ISM sub-band in many regions (ITU Region 1), usually subject to a low
radiated-power limit (typically 10 mW ERP) and a duty-cycle cap, and shared with amateur radio in some countries. The
defaults (10 % duty, bursts under 0.25 s) follow that style of rule, but **the exact conditions are national**. Confirm them
with your regulator before using an antenna; the conducted bench avoids the question by keeping the signal in the cable.

## Shielded and cabled bench testing

* Put the transmitter, combiner and receivers inside a shielded enclosure; use double-shielded cables and tight SMA
  connections. At 433 MHz a loose connector or an open SMA port can radiate.
* Total attenuation from TX to RX must keep the receiver input far below its damage level (see the level budget in
  the wiring guide). Do the sum before you connect.
* Verify leakage: with the TX armed and the box closed, an antenna and receiver one metre away should see nothing above
  the noise floor (`telos validate --only spectrum`).
* Terminate every unused port and keep the bias tee off.
* Keep the audit log with the bench records.

## Equipment safety

* **Overload**: RTL-SDR and Pluto inputs are damaged above about +10 dBm; HackRF can output about +15 dBm. Attenuate
  first.
* **Bias tee / DC**: never connect a bias-tee output to attenuators, splitters, generators or a transmitter.
* **ESD**: touch ground before handling radios and SMA ports; keep radios in anti-static bags.
* **Batteries**: use protected LiPo cells with a correct voltage divider on the ESP32 ADC (max 3.3 V at the pin). Never
  leave a charging LiPo unattended.
* **Mains**: the bench runs from a fused, switched strip. Antennas are not to be erected near power lines.
* **Heat**: SDRs run warm; keep ventilation, and allow warm-up before calibration.

## Network SDR

`rtl_tcp` has **no authentication or encryption**: anyone who can reach the port can read your raw radio stream and
retune your radio. If you use a remote dongle (`deploy/systemd/telos-rtltcp.service`):

* bind it to a trusted interface or a VPN address only (never `0.0.0.0` on an open network);
* firewall the port (allow only the TELOS host);
* or tunnel it (`ssh -L 1234:127.0.0.1:1234 pi@mast`) / run it over WireGuard.

The TELOS API token (`TELOS_API_TOKEN`, or `TELOS_API_TOKEN_FILE` for Docker/Kubernetes secrets) protects every
state-changing API call; set it before exposing the API beyond localhost. The default MQTT configuration listens on
loopback only; use `mosquitto.auth.conf` with per-node credentials and ACLs before opening the broker to a LAN.

## Data and privacy

Telemetry, spectrum, PCAP captures and logs may contain sensitive information about your environment. Keep `data/`,
`logs/`, `calibration/` and `secrets/` out of version control (they are in `.gitignore`), and review any capture before
sharing it. The reference PCAP in `data/pcap/reference/` is a capture of TELOS's own loopback test traffic.
