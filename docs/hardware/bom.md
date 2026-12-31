# Bill of materials

TELOS runs without any hardware (emulation mode). Everything below is optional and only needed for **hardware mode**.
Prices are indicative 2026 street prices in USD for planning only; verify availability, local import rules and
distributor stock before ordering. Part numbers are examples of known-good parts, not endorsements.

Every tier uses the same software and the same `configs/telos.hardware.yaml`; only the radio changes
(`phy.device.soapy_args`, `phy.sample_rate`, `phy.channels.*`).

## Tier 1 - Budget receive-only lab (about USD 110-170)

Receive-only is the safest and cheapest way to exercise the PHY, spectrum, interference-hop and fault pipelines on real
radio signals (FM broadcast, ISM-band activity, aircraft and weather transmissions).

| # | Item | Qty | Indicative price | Why |
|---|------|----:|-----------------:|-----|
| 1 | RTL-SDR Blog V4 (RTL2832U + R828D, 1 ppm TCXO, SMA) | 1 | 35-45 | Wideband receiver, 24 MHz - 1.766 GHz, stable to 2.4 MS/s. Detected through the `rtlsdr` SoapySDR module or `rtl_tcp`. |
| 2 | Telescopic dipole antenna kit with SMA adapter (usually bundled) | 1 | 0-25 | FM broadcast and 433 MHz receive. Cut the elements to a quarter wave (about 17 cm at 433 MHz, 75 cm at 100 MHz). |
| 3 | Raspberry Pi 5 (4-8 GB) + 27 W USB-C PSU + 64 GB A2 microSD or NVMe | 1 | 75-110 | Edge host/gateway. A Pi 4 (4 GB) also works at 2.4 MS/s. Any x86 Linux box works too. |
| 4 | ESP32 DevKitC (ESP32-WROOM-32E) + USB cable | 1 | 6-12 | Wi-Fi/MQTT telemetry node (`firmware/esp32-node`). |
| 5 | 50 ohm SMA terminator (DC-3 GHz) | 2 | 6-10 | Needed for the DC/IQ and noise-floor calibration steps. |

Limitations of tier 1: no transmit, so no conducted loopback test; the PPM reference is an FM station pilot or the
TCXO of the V4 instead of a laboratory source.

## Tier 2 - Lab loopback and calibration bench (about USD 650-950)

Adds a transmit-capable radio, a calibrated signal source and the attenuators needed for the safe conducted loopback
described in [wiring-and-rf-chain.md](wiring-and-rf-chain.md).

| # | Item | Qty | Indicative price | Why |
|---|------|----:|-----------------:|-----|
| 1 | HackRF One (1 MHz - 6 GHz, half-duplex, 20 MS/s, 8-bit) **or** ADALM-PLUTO (AD9363, 325 MHz - 3.8 GHz, full duplex, 12-bit) | 1 | 230-340 | TX source for the loopback and the interferer. The Pluto is full duplex and has the better ADC; the HackRF covers more spectrum. |
| 2 | RTL-SDR Blog V4 (as tier 1) as the independent receiver | 1 | 35-45 | Second radio so TX and RX never share a front end (`phy.device.tx_soapy_args`). |
| 3 | tinySA Ultra spectrum analyser / signal generator (0.1 MHz - 5.3 GHz) | 1 | 130-160 | Calibrated tone for the gain map and PPM check; independent view of what the loopback really radiates. |
| 4 | SMA fixed attenuators, DC-6 GHz, 2 W: 30 dB x2, 20 dB x2, 10 dB x2, 3 dB x2 | 1 set | 30-50 | Build at least 50 dB of conducted attenuation between TX and RX (enforced by the interlock). |
| 5 | 2-way SMA power splitter/combiner, 0.5-3 GHz, 50 ohm | 2 | 18-30 | Combine signal + interferer into one RX; split one signal to RX and the analyser. |
| 6 | SMA male-male cables, RG-316 or RG-174, 30 cm, double-shielded | 6 | 15-25 | Short, shielded cables keep the loopback conducted. |
| 7 | Shielded enclosure: aluminium die-cast box or RF-tight tin with SMA bulkhead feed-throughs | 1 | 25-60 | Contains the radios and the combiner so the cabled bench does not radiate. |
| 8 | SMA bulkhead (female-female) adapters and SMA terminators | 6 | 15-25 | Unused ports must be terminated. |
| 9 | 433 MHz quarter-wave antenna, SMA, plus a FM broadcast dipole | 1 each | 10-20 | Over-the-air receive checks (never connected while a TX is armed). |
| 10 | SAW band-pass filter 433.92 MHz (optional) | 1 | 8-15 | Improves selectivity in dense urban RF. |
| 11 | Powered USB 3.0 hub (individual port switching) | 1 | 25-40 | Separate, clean power for two radios; allows power-cycling a single device. |
| 12 | Second USB Ethernet adapter (Gigabit) and a 5-port unmanaged switch | 1 each | 25-45 | A real second NIC for the transport and live-capture checks. |
| 13 | STM32 Nucleo-F446RE (or L476RG) | 1 | 15-22 | RF front-end node over the ST-LINK virtual COM port (`firmware/serial-node`). |
| 14 | Items from tier 1 (Pi, ESP32, terminators) | - | 100-170 | - |

## Tier 3 - Professional integration lab (about USD 3,500-6,500)

| # | Item | Qty | Indicative price | Why |
|---|------|----:|-----------------:|-----|
| 1 | Ettus USRP B210 (70 MHz - 6 GHz, 2x2, up to 56 MHz) or B205mini-i | 1 | 1,600-2,700 | Full-duplex SDR with UHD support (`driver=uhd`). Use the Pluto-style `sample_rate` of 2-10 MS/s with `channels.count` up to 16. |
| 2 | GPSDO (Leo Bodnar LBE-1420 or similar, 10 MHz / 1PPS) | 1 | 190-420 | Absolute frequency reference for the PPM calibration and the AFC loop. |
| 3 | Programmable RF signal generator or SDR-based test source with calibrated level (e.g. Rigol DSG800 or Siglent SSG3000X-class) | 1 | 1,100-2,500 | Traceable level for the gain calibration. |
| 4 | Step attenuator, 0-110 dB in 1 dB steps, DC-4 GHz | 1 | 150-450 | Reproducible link-budget sweeps (fade tests) with hardware in the loop. |
| 5 | Directional coupler 20 dB and 6-way power combiner | 1 each | 60-120 | Monitor the TX level; build multi-interferer setups. |
| 6 | Calibrated 50 ohm load and SMA/N torque wrench | 1 | 40-90 | Repeatable connections. |
| 7 | Shielded RF test box with filtered USB/Ethernet feed-through | 1 | 250-700 | A proper isolation boundary for conducted tests. |
| 8 | Managed gigabit switch with port mirroring (e.g. 8-port) | 1 | 70-140 | Mirror a port to the capture NIC for passive flow analysis. |
| 9 | Industrial Raspberry Pi 5 / x86 mini-PC with NVMe, PoE+ HAT | 2 | 220-400 | Site A and site B hosts for the distributed profile (`configs/telos.distributed.yaml`). |
| 10 | Cellular core test lab: x86 server with 8 vCPU / 16 GB for Open5GS + UERANSIM, or srsRAN with a USRP | 1 | 600-1,100 | Live 5G core KPIs (`configs/telos.5g.yaml`). |

## Shopping notes

* **Radio power ratings.** An RTL-SDR or Pluto front end is damaged by inputs above roughly +10 dBm. A HackRF can
  output up to about +15 dBm. Never connect a transmitter to a receiver without the attenuator chain in
  [wiring-and-rf-chain.md](wiring-and-rf-chain.md).
* **Attenuator quality.** Use attenuators rated for the power and frequency in use. Cheap unmarked attenuators can
  leak and can have 3-5 dB error; measure the assembled chain (tinySA or a power meter) and declare the measured value
  in `tx.attenuation_db`.
* **USB.** Prefer USB 3 ports and short quality cables; avoid unpowered hubs and cheap extension leads (they cause
  sample drops, see [troubleshooting.md](troubleshooting.md)).
* **Bias tee.** The RTL-SDR Blog V4 has a software-controlled bias tee. Keep it **off**. It puts 4.5 V on the SMA
  centre pin and will damage an attenuator chain, splitter or signal source.
* **Clock reference.** For receive-only work a TCXO (1 ppm) is enough because the AFC loop and `telos calibrate ppm`
  remove the residual error. For absolute frequency work use a GPSDO.
* **Mains safety and ESD.** Use an ESD mat or wrist strap when handling bare radios, and power the bench from a
  switched, fused strip.
