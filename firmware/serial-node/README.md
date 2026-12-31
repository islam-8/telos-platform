# Serial telemetry node (STM32 / Arduino / Pico / ESP32 UART)

`telos_serial_node.ino` prints one checksummed `$TLM` line per second. Flash it with the Arduino IDE (STM32duino core for Nucleo boards),
`arduino-cli`, or PlatformIO. Wire a TMP36 to `A0` and the supply through a 1:2 divider to `A1` (override with `-DTEMP_PIN`, `-DVBAT_PIN`).

Frame format and parser: `src/telos/hal/serialnode.py` (`encode_tlm` / `parse_tlm`; the XOR checksum catches corrupted lines).
Test the wiring without the platform: `telos validate --only serial --serial /dev/ttyACM0`.
