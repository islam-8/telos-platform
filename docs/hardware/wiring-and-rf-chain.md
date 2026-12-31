# Wiring, RF chain and topology

All diagrams are plain text so they render everywhere. Reference designators (`A1`, `ATT1`, ...) are used in the
setup, calibration and validation guides.

## 1. System topology

```
                        +-------------------------------------------------------------+
                        |                      TELOS host (Pi 5 / x86)                  |
 RF                     |  telos run --mode hardware                                    |
 ----                   |                                                               |
 antenna / bench ---SDR---USB---> PHY service --> RAN --> AI engine --> Fabric --------+--- eth0/veth ---> uplinks
                        |              |             |        |            |         |        (tc/netem, nft, ip rules)
 ESP32 (Wi-Fi) --MQTT---+--> Mosquitto +-------------+--------+------------+         |
 STM32 (UART)  --/dev/ttyACMx--> serial reader       Faults / SLO / Prometheus /metrics
 Pi host sensors (sysfs) ------> host reader         API :8080  (console, REST, WebSocket)
                        +-------------------------------------------------------------+
                                  |                      |                |
                              Prometheus:9090        Grafana:3000    Alertmanager:9093
```

| Link | Medium | Direction | Config key |
|------|--------|-----------|-----------|
| SDR to host | USB 2.0/3.0 | IQ in (and IQ out for a TX radio) | `phy.device.*` |
| Remote RTL-SDR | TCP `rtl_tcp` (port 1234) | IQ in | `phy.device.driver: rtltcp` |
| ESP32 node | Wi-Fi, MQTT 3.1.1 | telemetry in | `bus.mqtt_url`, firmware build flags |
| STM32/Arduino/Pico node | UART/USB CDC, 115200 8N1, `$TLM` frames | telemetry in | `nodes.serial_ports` |
| Host sensors | sysfs/procfs | telemetry in | `nodes.host_sensors` |
| Live traffic | AF_PACKET on a NIC | packets in (passive) | `traffic.capture_iface` |
| Data plane | veth/NIC | policy routing, shaping | `transport.linux.*` |
| Observability | HTTP | metrics, alerts | `deploy/prometheus`, `deploy/grafana` |

## 2. Receive-only RF chain (field or bench)

```
 ANT1 ----[ F1 optional SAW 433.92 MHz ]----[ LNA1 optional ]----> SDR1 RX (SMA)
 (quarter-wave,                                                    |
  or FM dipole)                                          USB 3.0 --+--> host
```

* Keep the bias tee **off** unless LNA1 is an active antenna that explicitly needs it.
* No transmitter is connected to this chain. `tx.enabled: false` (the default) keeps the software receive-only too.
* Typical levels: FM broadcast -50 to -20 dBm at the antenna port; 433 MHz telemetry -110 to -70 dBm. Use `gain_db`
  20-40 on an RTL-SDR; lower it if `telos validate --only spectrum` reports a clipped (all-channels-high) spectrum.

## 3. Conducted lab loopback (the only supported way to transmit)

Two independent radios inside one shielded box. SDR1 transmits, SDR2 receives, and a second source (the interferer) is
combined with the signal so the interference-hop loop can be exercised with real RF.

```
                      +------------------------- shielded enclosure --------------------------+
                      |                                                                       |
  SDR1 (TX)  TX SMA --+--[ ATT1 30 dB ]--[ ATT2 30 dB ]--+                                      |
  HackRF/Pluto        |                                  |                                      |
                      |                               [ SPL1 2-way combiner ]--[ ATT3 10 dB ]--+--> SDR2 RX SMA
  SDR3 (interferer)   |                                  |                    (RTL-SDR/Pluto)  |
  or tinySA gen. -----+--[ ATT4 20 dB ]------------------+                                      |
                      |                                                                       |
                      |   unused ports -> 50 ohm terminators (T1..Tn)                          |
                      +-----------------------------------------------------------------------+
                                       |  USB / Ethernet through filtered feed-throughs
                                     host
```

### Level budget

Total conducted attenuation from SDR1 TX to SDR2 RX = `ATT1 + ATT2 + SPL1 insertion (about 3.5 dB) + ATT3` and must be at
least `tx.min_attenuation_db` (50 dB by default). With the example above: 30 + 30 + 3.5 + 10 = **73.5 dB**.

```
 P_rx(dBm) = P_tx(dBm) - A_total(dB) - A_cables(dB, about 0.5)
```

| Quantity | Value | Where |
|----------|-------|-------|
| Wanted RX level at SDR2 | about -85 dBm | matches `link.tx_power_dbm - link.fixed_loss_db` = -25 - 60 |
| TX level to aim for | P_rx + 73.5 + 0.5 = about -11 dBm at the SDR1 connector | set the radio gain so a power meter/tinySA reads this at the SDR1 port |
| Maximum RX input | below -30 dBm (all radios) | a wrong gain setting must never exceed this |
| Interferer level at SDR2 | -70 to -60 dBm | produces the 10-20 dB excess the detector reports |

Declare the *measured* total in the config:

```yaml
tx:
  enabled: true
  gain_db: 0                 # device gain scale of the TX radio
  max_gain_db: 10            # ceiling the interlock enforces
  conducted_only: true
  attenuation_db: 73.5       # measured total attenuation of the cabled path
```

and arm the second key in the shell that starts TELOS: `export TELOS_ALLOW_TX=1`. See
[rf-regulatory-safety.md](rf-regulatory-safety.md) for the complete interlock.

### Assembly rules

1. Build the chain **with the radios unpowered**, from the RX end back to the TX end. Terminate every unused port.
2. Start with the TX radio gain at its minimum and the attenuators in place; check with the tinySA/power meter before
   connecting SDR2.
3. Keep the antennas disconnected during any armed-TX test (nothing radiates through an open SMA port at these levels, but
   do not rely on that).
4. Close the shielded enclosure before arming TX. Unshielded SMA joints leak; at 433 MHz a loose connector is a
   transmitter.
5. Label every attenuator with its measured value.

## 4. Calibration set-ups

| Step | Source | Connection | Command |
|------|--------|------------|---------|
| `ppm` | tinySA generator or GPSDO-locked source at a known absolute frequency (for example 433.920 MHz, -40 dBm) | source -> ATT 20 dB -> SDR RX | `telos calibrate ppm --ref-hz 433920000` |
| `dc-iq` | none | 50 ohm terminator on the RX port, antenna removed | `telos calibrate dc-iq` |
| `gain` | tinySA/generator CW tone of known level at the SDR input (after attenuators) | source -> attenuators -> SDR RX | `telos calibrate gain --known-dbm -50` |
| `noise` | none | 50 ohm terminator | `telos calibrate noise` |

FM broadcast can stand in for the reference tone of the PPM step when no generator is available: pass the stereo
pilot-locked carrier frequency of a strong station as `--ref-hz` (the carrier of a licensed FM station is typically
within a few hundred Hz of nominal; the result is then accurate to about 1-2 ppm at 100 MHz). Re-run at 433 MHz after
changing the tuning because the correction is a ratio.

## 5. Kernel data-plane lab (no hardware needed)

```
 ns telos-a (source, TELOS programs tc/nft/ip here)        ns telos-b (sink)
   veth-a  10.99.1.1/30  ====== path A (RF-driven netem) ======  veth-a-p 10.99.1.2/30
   veth-b  10.99.2.1/30  ====== path B (backup)          ======  veth-b-p 10.99.2.2/30
                                                               lo 10.99.9.1/32 (sink address)
```

Create it with `sudo deploy/netns/setup-lab-netns.sh up` (remove with `down`). It needs only the kernel's veth support;
RF-driven delay/loss shaping additionally needs the `sch_netem` module (`sudo modprobe sch_netem`), see
[troubleshooting.md](troubleshooting.md).

## 6. Embedded node wiring

### ESP32 (firmware/esp32-node)

```
 Battery +  ----[ R1 100k ]----+----[ R2 100k ]---- GND        divider ratio 2.0 (TELOS_VBAT_DIVIDER)
                               +---- GPIO34 (ADC1_CH6, TELOS_VBAT_PIN)
 USB 5 V -> ESP32 DevKit (3V3 regulator)       Wi-Fi -> broker, TCP 1883
```

Every second the node publishes JSON to `telos/v1/node/<id>/telemetry` with the chip temperature (`temp_c`), the Wi-Fi
signal strength (`rssi_dbm`), the battery voltage when a monitor is fitted (`vbat_v`) and the free heap. It keeps a retained
online/offline record on `telos/v1/node/<id>/status` with a broker-side last will, and accepts small JSON commands on
`telos/v1/node/<id>/cmd` (`{"cmd":"reboot"}`, `{"cmd":"interval","ms":2000}`). Leave `TELOS_VBAT_PIN` at -1 when no
battery monitor is fitted. Do not exceed 3.3 V on the ADC pin; with a 4.2 V LiPo the 2:1 divider yields at most 2.1 V.

### STM32 Nucleo / Arduino / Pico (firmware/serial-node)

```
 TMP36 (3V3, GND, Vout) ----------------------------> A0   (temperature, override with -DTEMP_PIN)
 Supply/battery --[ 10k ]--+--[ 10k ]-- GND ----------> A1   (1:2 divider, override with -DVBAT_PIN)
 Nucleo ST-LINK virtual COM port (USB) --------------> host /dev/ttyACM0 (115200 8N1)
```

Each second the node prints one line

```
$TLM,<node>,<seq>,<uptime_s>,<temp_c>,<vbat_v>,<rssi_dbm>*<hh>
```

where `<hh>` is the two-digit hexadecimal XOR of every character between `$` and `*`, and `<rssi_dbm>` is empty on this
firmware (the field exists so a node with an RF front end can fill it). Lines with a bad checksum, a wrong field count
or non-numeric fields are counted and rejected (`telos validate --only serial` reports good and bad frames).
