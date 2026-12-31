"""Publish synthetic ESP32-style telemetry to an MQTT broker (exercises the real MQTT ingest path without hardware)."""

from __future__ import annotations

import json
import time

import paho.mqtt.client as mqtt

from telos.bus.mqtt import parse_mqtt_url
from telos.log import get_logger
from telos.sim.nodes import SyntheticFleet

log = get_logger("edge.node-sim")


def run(url: str, interval_s: float = 1.0, duration_s: float | None = None) -> int:
    p = parse_mqtt_url(url)
    fleet = SyntheticFleet(seed=21)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="telos-node-sim", protocol=mqtt.MQTTv311)
    if p["username"]:
        client.username_pw_set(p["username"], p["password"])
    for node in ("esp32-mast", "rpi-gw", "stm32-rf"):  # last-will: broker marks a crashed node offline
        client.will_set(f"telos/v1/node/{node}/status", json.dumps({"node_id": node, "online": False, "detail": "last will"}), qos=1, retain=True)
    client.reconnect_delay_set(1, 30)
    client.connect_async(p["host"], p["port"], 30)
    client.loop_start()
    t0 = time.time()
    try:
        while duration_s is None or time.time() - t0 < duration_s:
            t = time.time() - t0
            for tlm in fleet.step(0.0, t, link_util=0.4, dt=interval_s):
                doc = tlm.model_dump(mode="json", exclude={"ts"})  # MCU nodes have no RTC: the platform stamps arrival time
                client.publish(f"telos/v1/node/{tlm.node_id}/telemetry", json.dumps(doc), qos=0)
            time.sleep(interval_s)
    except KeyboardInterrupt:
        log.info("interrupted; shutting down")
    finally:
        client.loop_stop()
        client.disconnect()
    return 0
