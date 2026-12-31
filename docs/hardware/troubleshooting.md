# Troubleshooting runbook

Start with the same four commands every time; they localise most faults in a minute.

```bash
telos detect-hw                      # what TELOS sees (SDRs, serial boards, NICs, driver problems)
telos validate                       # which link of the chain fails
curl -s localhost:8080/healthz       # per-service error counters and the SDR connection state
journalctl -u telos -n 100 --no-pager   # (systemd install)   or:   docker compose logs --tail=100 telos
```

Collect for a bug report: `telos --version`, `telos detect-hw`, `lsusb`, `dmesg | tail -50`, `SoapySDRUtil --find` and the output
of `telos validate --json`. Redact credentials from configuration files.

## Device not found or permission denied

| Symptom | Cause | Fix |
|---------|-------|-----|
| `telos detect-hw` lists no radio; `lsusb` does not show it | Cable, hub or power | Use a data-capable cable and a powered hub; try another port; check `dmesg` for USB resets. |
| `lsusb` shows the radio, `SoapySDRUtil --find` does not | Driver module missing | `sudo ./scripts/install-drivers-ubuntu.sh`; confirm `SoapySDRUtil --info` lists the `rtlsdr`, `hackrf`, `uhd` or `plutosdr` module. |
| `usb_claim_interface error -6` (RTL-SDR) | The Linux DVB-T driver claimed the dongle | `sudo cp deploy/udev/blacklist-rtl-dvb.conf /etc/modprobe.d/ && sudo modprobe -r dvb_usb_rtl28xxu rtl2832 rtl2830`; re-plug or reboot. |
| `Permission denied` / `LIBUSB_ERROR_ACCESS` | udev rules or groups missing | Install `deploy/udev/99-telos-sdr.rules`, `sudo udevadm control --reload && sudo udevadm trigger`, add your user to `plugdev`, log in again, re-plug. |
| `SoapySDR Python bindings: no` | Virtual environment hides the system package | Recreate the venv with `python3 -m venv --system-site-packages .venv` (the installer and the hardware image do this) and `pip install -e .`. |
| PlutoSDR not found | No SoapyPlutoSDR build, or the USB network link is down | `git submodule update --init third_party/SoapyPlutoSDR` and rerun the driver installer; `ping 192.168.2.1`; `iio_info -u ip:192.168.2.1`; use `soapy_args: "driver=plutosdr,uri=ip:192.168.2.1"`. |
| USRP not found | FPGA images missing | `sudo uhd_images_downloader`, then `uhd_find_devices`. |
| HackRF: `hackrf_open() failed` | Old firmware or a held-open session | `hackrf_info`; close other programs; update with `hackrf_spiflash -w` (use the firmware matching your host library). |
| Container cannot see the radio | USB not passed through | Use the hardware compose profile (it maps `/dev/bus/usb`); the `slim` image has no radio drivers (`FLAVOR=hw` is required). |
| `rtl_tcp` driver cannot connect | Server not running, firewall, wrong address | `ss -ltn \| grep 1234` on the mast host; allow only the TELOS host; check `phy.device.rtltcp_host/port`. |

## Sample drops, overflows and wrong sample rate

Symptoms: `telos validate --only stream` fails with overflows, `PhyHealth.overflows_total` climbs, the
`sdr-overflow` alarm ("Receiver failure") raises, spectrum frames freeze or the PPM estimate jumps.

1. **USB bandwidth.** Use a USB 3 port or a powered hub directly on the host, a short good cable, and never another busy
   device on the same hub. RTL-SDR dongles drop samples above about 2.4 MS/s regardless of the host.
2. **Host load.** The PHY service needs a steady core. Check `top`; stop other heavy processes; on a Raspberry Pi use the
   64-bit OS with an adequate PSU (look for `Throttled` in `/api/v1/nodes` host telemetry: under-voltage throttles the CPU).
3. **Sample rate.** Keep `phy.sample_rate` at the radio's tested rate (RTL-SDR 2.0-2.4 MS/s, Pluto 2-4 MS/s over USB 2,
   USRP up to 10-20 MS/s on a USB 3 host) and shrink `phy.block_s` only if latency matters. A larger `phy.nfft` costs CPU.
4. **Wrong rate reported.** `telos validate --only stream` compares the measured rate with the configured one; a radio that
   silently rounds the rate (some drivers accept only specific values) needs a supported value in the config.
5. **Governor.** Use the `performance` CPU governor on a lab host: `sudo cpupower frequency-set -g performance`.

## No FM stations or weak spectrum

* Use a telescopic dipole extended to a quarter of the wavelength (about 75 cm at 100 MHz), outside a metal room, away from
  USB 3 hubs and switching supplies (they radiate broadband noise).
* Raise `phy.gain_db` stepwise (20, 30, 40). If every channel rises together or the spectrum looks flat and high, the
  front end is overloaded; lower the gain and add an FM notch or attenuator.
* Make sure the tuner reaches the band: an RTL-SDR covers 88-108 MHz, a Pluto does not (325 MHz minimum without the
  extended-range setting). Use another radio or skip the FM check and use the 433 MHz loopback.
* Check the calibration file is for this radio; a stale `rx.json` shifts levels and the PPM correction.

## Frequency error and clock drift

* A constant offset of tens of kHz at 433 MHz is a wrong PPM: run `telos calibrate ppm --ref-hz <known tone>`.
* Slow drift that tracks temperature (RTL-SDR without TCXO drifts several ppm during warm-up): let the radio warm up for
  10-15 minutes before calibrating, set `phy.reference_beacon_hz` and leave the AFC loop enabled, or use a TCXO or GPSDO.
* The `sdr-clock-drift` alarm ("Frequency drift") raises at 3 ppm and clears at 1.5 ppm. The AFC applies damped corrections
  (`set_ppm`), which are not counted as disruptive actions; many corrections in a row mean the reference beacon is absent,
  mis-tuned or inside another signal.
* If the AFC oscillates, check `phy.reference_beacon_hz` points at a clean CW tone in the guard gap between channels.

## Loopback frames do not decode

| Observation | Likely cause | Fix |
|-------------|--------------|-----|
| TX interlock denial in `logs/tx_audit.jsonl` | Requirement not met | Read the `reason` field; every denial names the failed rule (allow-list, gain ceiling, attenuation, burst length, duty cycle, env key). |
| No frames, spectrum shows no carrier | TX not radiating, wrong frequency or gain | Check the TX radio with the tinySA; verify `tx.gain_db`, the antenna/SMA path and that `tx_soapy_args` selects the transmitter. |
| Carrier visible but 0/5 frames decode | Level too low or too high | Target about -85 dBm at the receiver; reduce or increase the TX gain; a level above -30 dBm overloads the front end. |
| Intermittent decoding, high EVM | Frequency offset or clipping | Run the PPM calibration; keep the RX gain so that the wanted signal is below about -30 dBFS. |
| Frames decode with a large systematic SNR error | Wrong dBFS to dBm calibration | Repeat the `gain` calibration with a measured tone. |
| Half-duplex radio loses RX while transmitting | Same device used for TX and RX | Use two radios (`phy.device.tx_soapy_args`). |

## MQTT, ESP32 and serial nodes

* **Broker refuses a node**: with `mosquitto.auth.conf` the node needs credentials and an ACL entry named after its node id
  (`scripts/mqtt-passwd.sh <node-id>`); anonymous access is only enabled in the loopback configuration.
* **Nodes never appear**: the platform must run the MQTT bridge (`bus.mqtt_url`) and subscribe to
  `telos/v1/node/+/telemetry`. Check with `mosquitto_sub -t 'telos/v1/#' -v`.
* **Node shows offline immediately**: the retained status was written by the broker's last will; reconnect the node, or
  check `nodes.stale_s` (default 20 s) against the node's publish interval.
* **ESP32 reboots in a loop**: weak USB power or Wi-Fi credentials missing at build time (the build fails without
  `TELOS_WIFI_SSID`, `TELOS_WIFI_PASSWORD`, `TELOS_MQTT_HOST`).
* **Serial: no frames**: wrong port or baud; `sudo usermod -aG dialout $USER` and log in again; open the port with
  `picocom -b 115200 /dev/ttyACM0` to see the raw `$TLM` lines. Frames with a bad checksum are counted and dropped
  (`telos validate --only serial`).
* **Timestamps wrong across hosts**: MCU telemetry is stamped on receipt; run `chrony` or `systemd-timesyncd` on every
  host in a multi-host (distributed) deployment.

## Kernel data plane

| Symptom | Cause | Fix |
|---------|-------|-----|
| `tc qdisc add ... netem` fails: "Specified qdisc kind is unknown" | `sch_netem` module absent | `sudo modprobe sch_netem` (on cloud kernels install `linux-modules-extra-$(uname -r)`). Without it the RF-driven shaping is unavailable; routing and DSCP marking still work. |
| `Operation not permitted` | Missing capability | Run as root, or give the service `CAP_NET_ADMIN`/`CAP_NET_RAW` (the systemd unit does). |
| Commands rejected by the runner | Allow-list validation | The runner only executes known `ip`/`tc`/`nft`/`ovs` verbs with validated arguments; inspect the log line to see which argument failed. Use `transport.linux.dry_run: true` to see the planned commands. |
| Nothing changes on the real NIC | Working in the namespace | `transport.linux.netns` programs a namespace; set it to `null` to act on the host (only after rehearsing in the lab namespace). |
| Live capture shows no packets | Wrong interface or missing `CAP_NET_RAW` | `ip -br link`; run as root or `setcap cap_net_raw+ep $(readlink -f $(which python3))`. |

## Observability

* **Prometheus target DOWN**: the API must be reachable from the Prometheus container (`host.docker.internal` or the host
  network). For the hardware profile use `deploy/prometheus/prometheus.hardware.yml`.
* **Grafana empty**: datasources and dashboards are provisioned from `deploy/grafana/provisioning`; the default
  credentials are in `env/*.env` (change them before exposing Grafana).
* **No alerts delivered**: Alertmanager posts to `/api/v1/webhooks/alertmanager`; supply the bearer token via the
  `TELOS_API_TOKEN` environment of both services.

## When it still does not work

Run the emulation first (`telos run --stepped 15 --scenario quiet`). If that passes, the software is fine and the fault is
in the radio chain, the host or the configuration; use `telos validate` to find the first failing link and fix that link
before moving on. Open an issue with the bug-report bundle listed at the top.
