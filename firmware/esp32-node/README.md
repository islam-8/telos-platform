# ESP32 telemetry node

Publishes temperature, supply voltage, Wi-Fi RSSI, uptime and free heap to the TELOS MQTT broker once per second.

| Item | Value |
|---|---|
| Boards | any classic ESP32 dev board (ESP32-DevKitC, NodeMCU-32S) |
| Toolchain | PlatformIO (`pip install platformio`), Arduino core for ESP32 2.x via `espressif32@6.9.0` |
| Telemetry topic | `telos/v1/node/<id>/telemetry` (JSON, no timestamp: the platform stamps arrival time) |
| Status topic | `telos/v1/node/<id>/status` (retained; broker publishes the last will if the node dies) |
| Commands | `telos/v1/node/<id>/cmd`: `{"cmd":"reboot"}`, `{"cmd":"interval","ms":2000}` |

```bash
export TELOS_WIFI_SSID='my-network' TELOS_WIFI_PASSWORD='...' TELOS_MQTT_HOST='192.168.1.10'
pio run -t upload && pio device monitor
```

* `TELOS_NODE_ID` overrides the default `esp32-<mac>` identity (the authenticated variant uses the MQTT user name, which the broker ACL
  in `deploy/mosquitto/acl` requires).
* Battery monitor: GPIO34 through a 1:2 divider (two 100 k resistors). Compile with `-DTELOS_VBAT_PIN=-1` if no battery is fitted.
* The internal temperature sensor reads die temperature (a few degrees above ambient and only roughly calibrated); fit a TMP36/DS18B20/BME280
  for ambient readings and extend `publishTelemetry()`.
* Check the wiring of the data path with `telos validate --only mqtt --mqtt-url mqtt://<broker>:1883` and watch the node appear on the console.
