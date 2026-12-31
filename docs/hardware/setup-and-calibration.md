# Hardware setup, driver installation and calibration

This guide takes a clean Linux machine to a calibrated, validated TELOS hardware-mode installation. Follow it in order;
each stage has a pass criterion. Wiring is in [wiring-and-rf-chain.md](wiring-and-rf-chain.md), the live proof of each link
is in [validation-checklist.md](validation-checklist.md), and safety rules are in [rf-regulatory-safety.md](rf-regulatory-safety.md).

Supported hosts: Ubuntu / Zorin OS 22.04 and 24.04, Raspberry Pi OS Bookworm (64-bit), any x86-64 or arm64 Linux with
Python 3.10-3.12.

## 1. Install TELOS

```bash
git clone --recurse-submodules https://github.com/islam-8/telos-platform.git   # submodules are only needed for the Pluto driver and the 5G lab
cd telos-platform
./scripts/bootstrap.sh          # venv + pinned dependencies + emulation data + self-check
source .venv/bin/activate
telos run --stepped 15 --scenario quiet     # emulation smoke test, no hardware needed
```

`bootstrap.sh` installs the exact tested versions from `requirements/lock-dev-py312.txt` on Python 3.12 and the ranges in
`pyproject.toml` otherwise. Pass criterion: the last command ends with `up=True` on the link line and `alarms active: []`.

## 2. Install the radio drivers (Ubuntu / Zorin / Debian / Raspberry Pi OS)

```bash
sudo ./scripts/install-drivers-ubuntu.sh
# log out and back in (group membership), re-plug the radio
```

The script installs SoapySDR, the RTL-SDR, HackRF and UHD modules, `libiio`, builds **SoapyPlutoSDR from the pinned git
submodule** (`third_party/SoapyPlutoSDR`, there is no distribution package), installs the udev rules
(`deploy/udev/99-telos-sdr.rules`), blacklists the Linux DVB-T drivers and adds you to the `plugdev` and `dialout` groups.

### RTL-SDR kernel driver

The Linux DVB-T driver (`dvb_usb_rtl28xxu`) claims RTL2832U dongles and makes `librtlsdr` fail with
`usb_claim_interface error -6`. The installer writes `/etc/modprobe.d/blacklist-rtl-dvb.conf` and unloads the modules
(`sudo modprobe -r dvb_usb_rtl28xxu rtl2832 rtl2830`). Reboot, or run `sudo update-initramfs -u`, if the dongle is still
claimed. TELOS detects this condition and prints the same instruction (`telos detect-hw`).

### Radio-specific notes

| Radio | Driver module | `soapy_args` example | Notes |
|-------|---------------|----------------------|-------|
| RTL-SDR (V3/V4, any RTL2832U) | `soapysdr-module-rtlsdr` | `driver=rtlsdr` | Use at most 2.4 MS/s; keep the bias tee off. |
| HackRF One | `soapysdr-module-hackrf` | `driver=hackrf` | Half duplex: use a second radio for the receiver during loopback. Gain scale: LNA 0-40 dB, VGA 0-62 dB, TX VGA 0-47 dB. |
| ADALM-PLUTO | SoapyPlutoSDR (built from submodule) | `driver=plutosdr,uri=ip:192.168.2.1` (USB) | Full duplex. Update firmware to a current release for the RF range you need. |
| USRP B2xx | `soapysdr-module-uhd` | `driver=uhd,type=b200` | Run `sudo uhd_images_downloader` once for the FPGA images. |
| Remote RTL-SDR | none (network) | `phy.device.driver: rtltcp` | Run `telos-rtltcp.service` on the mast host; read the network-SDR section of the safety guide first. |

## 3. Detect the hardware

```bash
SoapySDRUtil --find           # raw driver view
telos detect-hw               # TELOS view: SDRs, MCU boards, serial adapters, NICs
telos detect-hw --help
```

Pass criterion: your radio is listed, `SoapySDR Python bindings: yes` and `recommended mode: hardware`. If the Python
bindings are missing in a virtual environment, recreate it with `--system-site-packages` (the distribution package
`python3-soapysdr` installs the bindings system-wide; `scripts/install-systemd.sh` and the hardware image do this).

## 4. Configure

Edit `configs/telos.hardware.yaml` (or copy it). The settings you must review:

| Key | Meaning | Guidance |
|-----|---------|----------|
| `phy.device.driver` | `auto`, `soapy`, `rtltcp`, `replay` | `auto` tries a local SoapySDR radio first, then `rtl_tcp`. |
| `phy.device.soapy_args` | SoapySDR device string | Needed when more than one radio is attached. |
| `phy.device.tx_soapy_args` | separate TX radio | Required for loopback with a half-duplex radio. |
| `phy.center_hz`, `phy.sample_rate` | capture window | RTL-SDR: 2.4 MS/s. The channel plan must fit inside `0.98 x sample_rate`. |
| `phy.channels.*` | number, spacing and width of the link channels | `link_fs` = channel sample rate; occupied bandwidth = `link_fs x 52/64`. |
| `phy.allowed_channels` | channels the AI may select | Keep these inside `tx.allowlist_hz` so hopping never leaves the permitted band. |
| `phy.reference_beacon_hz` | absolute frequency of a CW beacon in a guard gap | Enables the AFC loop; leave `null` without a beacon. |
| `phy.calibration_file` | calibration written by `telos calibrate` | Loaded automatically when present. |
| `transport.backend` | `sim` or `linux` | `linux` programs tc/nft/ip inside `transport.linux.netns`. |
| `nodes.serial_ports` / `nodes.host_sensors` | MCU and Raspberry Pi telemetry | See section 8. |
| `bus.mqtt_url` | Mosquitto URL | ESP32 nodes publish here. |
| `tx.*` | transmit interlock | Leave disabled until section 7. |

Print the validated effective configuration with `telos config --config configs/telos.hardware.yaml`; configuration errors
fail fast with the offending key.

## 5. Calibration

Calibration writes `calibration/rx.json` (path from `phy.calibration_file`). Each step is independent and re-runnable;
results of earlier steps are kept. Always let the radio warm up for 10-15 minutes first.

```bash
telos calibrate dc-iq noise                         # needs only a 50 ohm terminator
telos calibrate ppm --ref-hz 433920000              # needs a reference tone of known absolute frequency
telos calibrate gain --known-dbm -50 --gains 10 20 30 40   # needs a tone of known level at the SDR input
telos calibrate dc-iq ppm gain noise --yes          # everything, without bench-setup prompts
telos calibrate --replay                            # demonstration against the emulation capture
```

| Step | Bench set-up | What is measured and applied | Pass criterion |
|------|--------------|------------------------------|----------------|
| `ppm` | Reference tone (generator or GPSDO-locked) into the SDR; `--ref-hz` is its absolute frequency. By default the radio is tuned 100 kHz below it (`--ppm-center-hz` overrides). | Oscillator error in ppm from a windowed, interpolated FFT of one million samples; applied to the radio and re-measured twice (closed loop). Stored as `ppm`. | Residual below 0.5 ppm |
| `dc-iq` | 50 ohm terminator on the RX port, antenna removed. | Mean (DC offset) and second-order IQ imbalance; stored as `dc_real`, `dc_imag` and a 2x2 correction matrix applied to every block. | Gain imbalance below 3 dB, phase error below 15 degrees |
| `gain` | CW tone of known level (`--known-dbm`, measured *at the SDR input*, after attenuators) at `centre + --tone-offset` (default +100 kHz). | dBFS to dBm offset for each gain in `--gains`; the spectrum service interpolates between them so every power reading is in calibrated dBm. | Guidance: offsets within about 3 dB of each other for a linear front end (the step records, it does not reject) |
| `noise` | 50 ohm terminator. | Noise floor (dBFS) for each gain, recorded in the calibration file for reference. | Guidance: the noise floor rises monotonically with gain |

Procedure tips:

* Measure the tone level *after* the attenuators, with the tinySA or a power meter, not from the generator's dial.
* The PPM correction is a ratio: re-run it after changing the tuning band or after the radio warms up by more than 10 C.
* For the PPM step without a generator, use the carrier of a strong FM broadcast station as `--ref-hz` (accuracy about
  1-2 ppm); with a GPSDO or a calibrated generator the residual is limited by the tone, not by the method.
* Keep `calibration/rx.json` with the radio: it is only valid for that device.

After calibration, `phy.calibration_file` is picked up on the next start. Verify with the validation checklist
(spectrum noise density and the loopback SNR).

## 6. First run in hardware mode

```bash
./scripts/run-hardware.sh       # detect, then: telos run --mode hardware --config configs/telos.hardware.yaml
```

Open `http://127.0.0.1:8080/`. Expected within 10 seconds: a live spectrum, four channel cards with measured excess
power, the PHY health card showing the SDR driver, and the link report. The platform is receive-only unless
`tx.enabled` is true *and* `TELOS_ALLOW_TX=1` is exported.

Native install as a service (Raspberry Pi / x86 gateway): `sudo scripts/install-systemd.sh`, then edit
`/etc/telos/telos.hardware.yaml` and `/etc/telos/telos.env` and run `sudo systemctl enable --now telos`. The unit runs as an
unprivileged user with only `CAP_NET_RAW` and `CAP_NET_ADMIN`, a read-only file system and private `/tmp`.

Containers: `docker compose --env-file env/hardware.env --profile hardware up --build` (needs the Pluto submodule for the
`hw` image: `git submodule update --init third_party/SoapyPlutoSDR`). The hardware container uses host networking and
passes `/dev/bus/usb` through.

## 7. Enabling transmit (optional, conducted bench only)

Do not do this before reading [rf-regulatory-safety.md](rf-regulatory-safety.md). Build the chain in
[wiring-and-rf-chain.md](wiring-and-rf-chain.md) section 3, measure the total attenuation, then:

```yaml
phy:
  device:
    soapy_args: "driver=rtlsdr"        # receiver
    tx_soapy_args: "driver=hackrf"     # separate transmitter
tx:
  enabled: true
  gain_db: 0
  max_gain_db: 10
  attenuation_db: 73.5                 # measured
```

```bash
export TELOS_ALLOW_TX=1
telos validate --only loopback
```

The interlock refuses any burst that violates the allow-list, gain ceiling, attenuation declaration, burst length or
duty cycle; every grant and denial is appended to `logs/tx_audit.jsonl`. `POST /api/v1/control/tx/kill` (bearer token)
latches the interlock open until the process restarts.

## 8. Embedded nodes and host sensors

**ESP32** (`firmware/esp32-node`):

```bash
pip install platformio
export TELOS_WIFI_SSID='my-network' TELOS_WIFI_PASSWORD='...' TELOS_MQTT_HOST='192.168.1.10'
cd firmware/esp32-node && pio run -t upload && pio device monitor
```

Credentials are injected from the environment at build time; nothing secret lives in the repository. For an authenticated
broker use `pio run -e esp32dev-auth` with `TELOS_MQTT_USER`/`TELOS_MQTT_PASSWORD`.

**Mosquitto**: the compose stack runs it with `deploy/mosquitto/mosquitto.conf` (loopback only). To accept LAN nodes set
`MQTT_BIND=0.0.0.0` and `MOSQUITTO_CONF=mosquitto.auth.conf` in `env/hardware.env`, then create credentials with
`scripts/mqtt-passwd.sh <user>` (it runs `mosquitto_passwd` from the pinned Mosquitto container image, so Docker is
required); `deploy/mosquitto/acl` limits each node to its own telemetry, status and command topics.

**STM32 / Arduino / Pico**: flash `firmware/serial-node/telos_serial_node.ino`, then set
`nodes.serial_ports: [{port: /dev/ttyACM0, baud: 115200, node_id: stm32-rf}]` and check the wiring with
`telos validate --only serial --serial /dev/ttyACM0`.

**Raspberry Pi gateway**: `nodes.host_sensors: true` reads CPU temperature, load, memory and throttling flags directly;
`telos edge-agent --mqtt-url mqtt://broker:1883` publishes them from a remote Pi.

## 9. Kernel data plane

`transport.backend: linux` shapes a path with `tc netem` from the live RF state and steers traffic classes with
policy routing. Try it safely in the lab namespaces first (no effect on the host network):

```bash
sudo ./deploy/netns/setup-lab-netns.sh up
sudo modprobe sch_netem                     # RF-driven delay/loss shaping needs this module
telos run --mode hardware --config configs/telos.hardware.yaml
sudo ./deploy/netns/setup-lab-netns.sh down
```

Set `transport.linux.dry_run: true` to log the exact `ip`/`tc`/`nft` commands without executing them. Commands are always
executed as an argument list (never through a shell) and are validated against an allow-list.
