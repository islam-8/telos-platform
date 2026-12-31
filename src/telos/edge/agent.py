"""Raspberry Pi / Linux node agent: publishes host health (temperature, load, throttling) to MQTT."""

from __future__ import annotations

import json
import socket
import time

import paho.mqtt.client as mqtt

from telos.bus.mqtt import parse_mqtt_url
from telos.hal.hostsensors import read_host
from telos.log import get_logger

log = get_logger("edge.agent")


def run(url: str, node_id: str | None = None, interval_s: float = 5.0) -> int:
    node = node_id or socket.gethostname()
    p = parse_mqtt_url(url)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"telos-agent-{node}", protocol=mqtt.MQTTv311)
    if p["username"]:
        client.username_pw_set(p["username"], p["password"])
    status_topic = f"telos/v1/node/{node}/status"
    client.will_set(status_topic, json.dumps({"node_id": node, "online": False, "detail": "last will"}), qos=1, retain=True)
    client.reconnect_delay_set(1, 60)
    client.connect_async(p["host"], p["port"], 30)
    client.loop_start()
    client.publish(status_topic, json.dumps({"node_id": node, "online": True}), qos=1, retain=True)
    seq = 0
    try:
        while True:
            seq += 1
            tlm = read_host(node, seq=seq)
            client.publish(f"telos/v1/node/{node}/telemetry", json.dumps(tlm.model_dump(mode="json", exclude={"ts"})), qos=0)
            time.sleep(interval_s)
    except KeyboardInterrupt:
        log.info("interrupted; shutting down")
    finally:
        client.publish(status_topic, json.dumps({"node_id": node, "online": False, "detail": "shutdown"}), qos=1, retain=True)
        client.loop_stop()
        client.disconnect()
    return 0
