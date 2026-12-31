// TELOS ESP32 telemetry node.
//
// Publishes a JSON telemetry record every TELOS_PUBLISH_MS to  telos/v1/node/<id>/telemetry  and keeps a retained
// online/offline status (with a broker-side last will) on  telos/v1/node/<id>/status. The platform stamps the arrival time,
// so the node needs no real-time clock. Commands arrive on  telos/v1/node/<id>/cmd  (see onMessage).
//
// Wiring (optional battery monitor): battery+ -> 100k -> GPIO34 -> 100k -> GND  (a 1:2 divider; set TELOS_VBAT_DIVIDER otherwise).
// Build flags (platformio.ini): TELOS_WIFI_SSID, TELOS_WIFI_PASSWORD, TELOS_MQTT_HOST are required.

#include <Arduino.h>
#include <PubSubClient.h>
#include <WiFi.h>

#if !defined(TELOS_WIFI_SSID) || !defined(TELOS_WIFI_PASSWORD) || !defined(TELOS_MQTT_HOST)
#error "Set TELOS_WIFI_SSID, TELOS_WIFI_PASSWORD and TELOS_MQTT_HOST in the environment before building (see platformio.ini)"
#endif
#ifndef TELOS_MQTT_PORT
#define TELOS_MQTT_PORT 1883
#endif
#ifndef TELOS_PUBLISH_MS
#define TELOS_PUBLISH_MS 1000
#endif
#ifndef TELOS_VBAT_PIN
#define TELOS_VBAT_PIN 34  // ADC1_CH6; set to -1 when no battery monitor is fitted
#endif
#ifndef TELOS_VBAT_DIVIDER
#define TELOS_VBAT_DIVIDER 2.0f
#endif

static WiFiClient net;
static PubSubClient mqtt(net);
static char nodeId[40];
static char topicTelemetry[96];
static char topicStatus[96];
static char topicCmd[96];
static uint32_t seq = 0;
static uint32_t publishMs = TELOS_PUBLISH_MS;
static uint32_t lastPublish = 0;
static uint32_t nextMqttAttempt = 0;
static uint32_t mqttBackoffMs = 2000;

static void buildIdentity() {
#ifdef TELOS_NODE_ID
  snprintf(nodeId, sizeof nodeId, "%s", TELOS_NODE_ID);
#else
  uint8_t mac[6];
  WiFi.macAddress(mac);
  snprintf(nodeId, sizeof nodeId, "esp32-%02x%02x%02x", mac[3], mac[4], mac[5]);
#endif
  snprintf(topicTelemetry, sizeof topicTelemetry, "telos/v1/node/%s/telemetry", nodeId);
  snprintf(topicStatus, sizeof topicStatus, "telos/v1/node/%s/status", nodeId);
  snprintf(topicCmd, sizeof topicCmd, "telos/v1/node/%s/cmd", nodeId);
}

// Commands are tiny JSON objects, e.g. {"cmd":"reboot"} or {"cmd":"interval","ms":2000}
static void onMessage(char *topic, uint8_t *payload, unsigned int length) {
  (void)topic;
  char buf[96];
  const unsigned int n = length < sizeof(buf) - 1 ? length : sizeof(buf) - 1;
  memcpy(buf, payload, n);
  buf[n] = '\0';
  if (strstr(buf, "\"reboot\"") != nullptr) {
    delay(100);
    ESP.restart();
  } else if (strstr(buf, "\"interval\"") != nullptr) {
    const char *ms = strstr(buf, "\"ms\"");
    const char *colon = ms != nullptr ? strchr(ms, ':') : nullptr;
    const long v = colon != nullptr ? atol(colon + 1) : 0;
    if (v >= 200 && v <= 3600000) {
      publishMs = static_cast<uint32_t>(v);
    }
  }
}

static void ensureWifi() {
  if (WiFi.status() == WL_CONNECTED) {
    return;
  }
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(TELOS_WIFI_SSID, TELOS_WIFI_PASSWORD);
  const uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 15000) {
    delay(250);
  }
}

static void ensureMqtt() {
  if (mqtt.connected() || WiFi.status() != WL_CONNECTED || millis() < nextMqttAttempt) {
    return;
  }
  char will[96];
  snprintf(will, sizeof will, "{\"node_id\":\"%s\",\"online\":false,\"detail\":\"last will\"}", nodeId);
#if defined(TELOS_MQTT_USER) && defined(TELOS_MQTT_PASSWORD)
  const bool ok = mqtt.connect(nodeId, TELOS_MQTT_USER, TELOS_MQTT_PASSWORD, topicStatus, 1, true, will);
#else
  const bool ok = mqtt.connect(nodeId, topicStatus, 1, true, will);
#endif
  if (!ok) {
    nextMqttAttempt = millis() + mqttBackoffMs;
    mqttBackoffMs = mqttBackoffMs < 30000 ? mqttBackoffMs * 2 : 30000;
    return;
  }
  mqttBackoffMs = 2000;
  char up[96];
  snprintf(up, sizeof up, "{\"node_id\":\"%s\",\"online\":true}", nodeId);
  mqtt.publish(topicStatus, up, true);
  mqtt.subscribe(topicCmd);
}

static void publishTelemetry() {
  char buf[320];
  int n = snprintf(buf, sizeof buf, "{\"node_id\":\"%s\",\"kind\":\"esp32\",\"seq\":%lu,\"uptime_s\":%lu,\"temp_c\":%.2f,\"rssi_dbm\":%d",
                   nodeId, static_cast<unsigned long>(seq++), static_cast<unsigned long>(millis() / 1000UL), temperatureRead(), WiFi.RSSI());
#if TELOS_VBAT_PIN >= 0
  n += snprintf(buf + n, sizeof buf - n, ",\"vbat_v\":%.3f", analogReadMilliVolts(TELOS_VBAT_PIN) * TELOS_VBAT_DIVIDER / 1000.0f);
#endif
  snprintf(buf + n, sizeof buf - n, ",\"extra\":{\"heap_free\":%lu}}", static_cast<unsigned long>(ESP.getFreeHeap()));
  mqtt.publish(topicTelemetry, buf);
}

void setup() {
  Serial.begin(115200);
  WiFi.mode(WIFI_STA);
  buildIdentity();
  mqtt.setServer(TELOS_MQTT_HOST, TELOS_MQTT_PORT);
  mqtt.setBufferSize(384);
  mqtt.setCallback(onMessage);
  Serial.printf("TELOS node %s -> %s:%d\n", nodeId, TELOS_MQTT_HOST, TELOS_MQTT_PORT);
}

void loop() {
  ensureWifi();
  ensureMqtt();
  mqtt.loop();
  if (mqtt.connected() && millis() - lastPublish >= publishMs) {
    lastPublish = millis();
    publishTelemetry();
  }
  delay(5);
}
