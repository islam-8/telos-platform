"""MQTT bridge: mirrors selected LocalBus topics to/from an external broker (Mosquitto).

Messages carry an ``_o`` origin tag so a process never re-ingests its own publications.
Foreign publishers (ESP32 firmware, other TELOS processes) are accepted without the tag.
"""

from __future__ import annotations

import json
import ssl
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlparse

from telos import models as m
from telos.bus.local import LocalBus, Subscription
from telos.bus.topics import parse_event
from telos.log import get_logger

log = get_logger("mqtt")

MQTT_ORIGIN = "mqtt"


def parse_mqtt_url(url: str) -> dict[str, Any]:
    u = urlparse(url)
    if u.scheme not in ("mqtt", "mqtts", "tcp", "ssl"):
        raise ValueError(f"unsupported MQTT URL scheme: {u.scheme!r}")
    if not u.hostname:
        raise ValueError("MQTT URL needs a host")
    tls = u.scheme in ("mqtts", "ssl")
    return {
        "host": u.hostname,
        "port": u.port or (8883 if tls else 1883),
        "username": unquote(u.username) if u.username else None,
        "password": unquote(u.password) if u.password else None,
        "tls": tls,
    }


def _default_client_factory(client_id: str) -> Any:
    import paho.mqtt.client as mqtt

    return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, protocol=mqtt.MQTTv311)


class MqttBridge:
    def __init__(
        self,
        bus: LocalBus,
        url: str,
        *,
        client_id: str = "telos",
        publish_patterns: list[str] | None = None,
        subscribe_patterns: list[str] | None = None,
        client_factory: Callable[[str], Any] | None = None,
        qos: int = 0,
    ) -> None:
        self.bus = bus
        self.params = parse_mqtt_url(url)
        self.client_id = client_id
        self.origin = f"{client_id}-{int(time.time() * 1000) % 100000}"
        self.publish_patterns = publish_patterns if publish_patterns is not None else ["telos/v1/#"]
        self.subscribe_patterns = subscribe_patterns or []
        self.qos = qos
        self.client = (client_factory or _default_client_factory)(self.origin)
        self.connected = threading.Event()
        self.tx_count = 0
        self.rx_count = 0
        self.rx_rejected = 0
        self._subs: list[Subscription] = []
        self._started = False

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._started:
            return
        c = self.client
        if self.params["username"]:
            c.username_pw_set(self.params["username"], self.params["password"])
        if self.params["tls"]:
            c.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        c.reconnect_delay_set(min_delay=1, max_delay=30)
        for pattern in self.publish_patterns:
            self._subs.append(self.bus.subscribe(pattern, self._forward, skip_origin=MQTT_ORIGIN))
        c.connect_async(self.params["host"], self.params["port"], keepalive=30)
        c.loop_start()
        self._started = True

    def stop(self) -> None:
        for s in self._subs:
            s.cancel()
        self._subs.clear()
        if self._started:
            try:
                self.client.disconnect()
            finally:
                self.client.loop_stop()
        self._started = False
        self.connected.clear()

    # ------------------------------------------------------------------ callbacks
    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        ok = getattr(reason_code, "is_failure", None)
        failed = ok if isinstance(ok, bool) else (reason_code not in (0, None))
        if failed:
            log.warning("MQTT connect refused: %s", reason_code)
            return
        self.connected.set()
        for pattern in self.subscribe_patterns:
            client.subscribe(pattern, qos=self.qos)
        log.info("MQTT connected to %s:%s (subscribed to %d patterns)", self.params["host"], self.params["port"], len(self.subscribe_patterns))

    def _on_disconnect(self, client: Any, userdata: Any, *args: Any) -> None:
        self.connected.clear()
        log.warning("MQTT disconnected")

    def _on_message(self, client: Any, userdata: Any, msg: Any) -> None:
        try:
            payload = json.loads(bytes(msg.payload).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("payload is not a JSON object")
            if payload.pop("_o", None) == self.origin:
                return
            event = parse_event(msg.topic, payload)
            if event is None:
                self.rx_rejected += 1
                return
            if isinstance(event, m.NodeTelemetry) and not event.ts:
                event.ts = time.time()  # MCU nodes without an RTC are stamped on receipt
            self.rx_count += 1
            self.bus.publish(msg.topic, event, origin=MQTT_ORIGIN)
        except Exception as exc:  # malformed or foreign payloads must not kill the network thread
            self.rx_rejected += 1
            log.debug("rejected MQTT message on %s: %s", getattr(msg, "topic", "?"), exc)

    # ------------------------------------------------------------------ outbound
    def _forward(self, topic: str, event: Any) -> None:
        if not isinstance(event, m.Event):
            return
        doc = event.model_dump(mode="json")
        doc["_o"] = self.origin
        retain = topic.endswith("/status")
        self.client.publish(topic, json.dumps(doc, separators=(",", ":")), qos=self.qos, retain=retain)
        self.tx_count += 1
