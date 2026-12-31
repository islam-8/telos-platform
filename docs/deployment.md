# Deployment guide

TELOS deploys four ways. All use the same configuration schema (`telos config` prints the validated effective configuration).

| Profile | Command | Use |
|---------|---------|-----|
| Native, emulation | `./scripts/bootstrap.sh && telos run` | Development, demonstrations, CI |
| Native, hardware | `./scripts/run-hardware.sh` or `sudo scripts/install-systemd.sh` | Radios on USB, field gateway |
| Docker Compose | `make up-emulation` / `make up-hardware` | Full stack with broker and observability |
| Distributed | `telos service <name>` per process, over MQTT | Several hosts (site A / site B), microservice layout |

## 1. Configuration model

* YAML file < environment < command-line overrides. Files: `configs/telos.emulation.yaml`, `telos.hardware.yaml`, `telos.compose.yaml`,
  `telos.distributed.yaml`, `telos.5g.yaml`. Unknown keys are rejected (a typo fails fast, it never silently does nothing).
* `MODE=hardware|emulation` (or `TELOS_MODE`) switches the mode at run time; `TELOS_CONFIG` selects a file.

| Variable | Effect |
|----------|--------|
| `MODE` / `TELOS_MODE` | `emulation` (default) or `hardware` |
| `TELOS_CONFIG` | Path of the configuration file (otherwise `configs/telos.<mode>.yaml`, `/app/configs`, `/etc/telos`) |
| `TELOS_BUS_URL` | MQTT broker URL (`mqtt://host:1883`, `mqtts://...` for TLS) |
| `TELOS_TICK_S`, `TELOS_LOG_LEVEL`, `TELOS_SCENARIO`, `TELOS_DATA_DIR` | Tick period, log level, emulation scenario, data directory |
| `TELOS_API_HOST`, `TELOS_API_PORT` | API bind address |
| `TELOS_API_TOKEN` or `TELOS_API_TOKEN_FILE` | Bearer token for every state-changing API call |
| `TELOS_ALLOW_TX=1` | Second key of the transmit interlock (hardware mode only) |

Emulation scenarios: `quiet`, `interference-hop`, `link-outage`, `ntn-pass`, `thermal-drift`, `storm`
(`telos run --scenario NAME`); events can also be injected live through `POST /api/v1/scenario/inject`.

## 2. Native install

```bash
./scripts/bootstrap.sh                 # venv, exact pinned dependencies (Python 3.12) or ranges, emulation data, smoke test
source .venv/bin/activate
telos run                              # console and API on http://127.0.0.1:8080/
telos run --stepped 60 --scenario interference-hop     # deterministic, fast, no server
telos verify                           # closed-loop acceptance (39 checks)
telos bench --steps 20000 --out docs/benchmarks.md
```

### As a service (field gateway)

```bash
sudo ./scripts/install-systemd.sh      # user 'telos', /opt/telos venv, /etc/telos config, hardened unit
sudoedit /etc/telos/telos.hardware.yaml
sudoedit /etc/telos/telos.env          # TELOS_API_TOKEN=..., (TELOS_ALLOW_TX=1 only for a deliberate bench)
sudo systemctl enable --now telos
journalctl -u telos -f
```

Companion units: `telos-rtltcp.service` (a remote RTL-SDR for the `rtltcp` driver; read the network-SDR section of the
[safety guide](hardware/rf-regulatory-safety.md#network-sdr)) and `telos-edge-agent.service` (host telemetry from a Raspberry Pi to
MQTT).

## 3. Docker Compose

```bash
./scripts/gen-secrets.sh               # creates secrets/telos_api_token (mode 0600); or: make secrets
docker compose --env-file env/emulation.env --profile emulation up --build     # no hardware
docker compose --env-file env/hardware.env  --profile hardware  up --build     # SDR on USB, real NICs
```

Services: `mosquitto` (broker), `prometheus`, `alertmanager`, `grafana`, `telos-emulation` or `telos-hardware`, and `node-sim`
(synthetic ESP32 telemetry) in the emulation profile. Everything binds to `127.0.0.1` by default; set `MQTT_BIND` and
`MOSQUITTO_CONF=mosquitto.auth.conf` before exposing the broker, and change `GRAFANA_ADMIN_PASSWORD` in the env file.

| Endpoint | URL |
|----------|-----|
| Operator console, REST, WebSocket | http://127.0.0.1:8080/ |
| Prometheus | http://127.0.0.1:9090 |
| Alertmanager | http://127.0.0.1:9093 |
| Grafana (dashboards: overview, transport, ops) | http://127.0.0.1:3000 |

Image flavours (`--build-arg FLAVOR=...`): `slim` (default, Python 3.12 on Debian 12: emulation, observability, kernel data-plane
tools) and `hw` (Ubuntu 24.04 with SoapySDR and the RTL-SDR, HackRF and UHD modules; SoapyPlutoSDR is built from the pinned submodule:
`git submodule update --init third_party/SoapyPlutoSDR`). The hardware service uses host networking, `NET_ADMIN`/`NET_RAW` and the USB bus.

## 4. Distributed deployment

Run each service as its own process; they exchange events over MQTT with the same schema as in a single process:

```bash
telos service phy       --config configs/telos.distributed.yaml     # owns the SDR (needs USB)
telos service ran       --config configs/telos.distributed.yaml
telos service fabric    --config configs/telos.distributed.yaml
telos service faults    --config configs/telos.distributed.yaml
telos service ai        --config configs/telos.distributed.yaml
telos service nodes     --config configs/telos.distributed.yaml
telos run               --config configs/telos.distributed.yaml     # API and console for the same broker
```

Synchronise clocks (chrony) across hosts; MCU telemetry is stamped on receipt, everything else carries the producer's time.

## 5. Observability

* **Prometheus** scrapes `/metrics` (`deploy/prometheus/prometheus.{emulation,hardware}.yml`) and loads the alert rules in
  `deploy/prometheus/rules/telos.rules.yml`: `LinkSinrLow`, `LinkDown`, `LinkBlerSustained`, `InterferenceDetected`, `PathLossHigh`,
  `VoiceMosLow`, `VoiceSloFastBurn`, `BackupPathDown`, `TelosDown`, `ServiceTickErrors`, `SdrDisconnected`, `NodeOverTemperature`,
  `NodeOffline`.
* **Alertmanager** forwards to `POST /api/v1/webhooks/alertmanager`, which turns external alerts into TELOS alarms (so they appear in
  incidents and root-cause correlation).
* **Grafana** is provisioned from `deploy/grafana/provisioning`; dashboards are generated by `telos.tools.make_dashboards`
  (`make dashboards`) so they stay in sync with the metric names.
* **Health**: `/healthz` (per-service errors, SDR state), `/readyz` (ready once spectrum and link data exist), container `HEALTHCHECK`.

## 6. 5G reference lab (optional)

An Open5GS core (srsRAN Project's docker setup, pinned submodule) and a UERANSIM gNB/UE (pinned submodule) provide real 5G core KPIs;
TELOS scrapes the core's Prometheus endpoint and gates path B on the PDU-session state.

```bash
git submodule update --init third_party/srsRAN_Project third_party/UERANSIM
make 5g-up            # scripts/5g-lab.sh up: core + gNB + UE, requires Docker and /dev/net/tun
TELOS_CONFIG=/app/configs/telos.5g.yaml docker compose --env-file env/emulation.env --profile emulation up -d --force-recreate telos-emulation
scripts/5g-lab.sh ping
make 5g-down
```

Licence note: srsRAN Project and UERANSIM are AGPL-3.0 and are used only as separately executed, unmodified components pulled in as
submodules; nothing from them is linked into or copied into TELOS (see `THIRD_PARTY_LICENSES.md`).

## 7. Operations

| Task | How |
|------|-----|
| Upgrade | `git pull && ./scripts/bootstrap.sh` (native) or rebuild the image; the configuration schema rejects removed keys, so check `telos config` after upgrading |
| Backups | `calibration/rx.json` (per radio), `logs/tx_audit.jsonl`, your configuration, Prometheus/Grafana volumes |
| Capture field IQ and traffic for replay | `telos record iq --seconds 10 --out data/iq/field` (SigMF) and `telos record pcap --iface eth0 --seconds 30 --out data/pcap/field.pcap` (see `telos record --help`), then `phy.device.driver: replay` with `phy.device.replay_path` |
| Rotate the API token | delete `secrets/telos_api_token`, run `./scripts/gen-secrets.sh`, restart the stack |
| Release check | `make release-check` (clean-room lint, types, tests and acceptance from an exported archive) |
