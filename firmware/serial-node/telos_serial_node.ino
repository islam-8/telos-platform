// TELOS serial telemetry node for STM32duino / Arduino / RP2040 / ESP32: one NMEA-style line per second on the UART.
//
//   $TLM,<node>,<seq>,<uptime_s>,<temp_c>,<vbat_v>,<rssi_dbm>*HH      (HH = XOR of the characters between '$' and '*')
//
// Empty fields mean "not available". The Raspberry Pi / PC running TELOS reads it with  nodes.serial_ports: [{port: /dev/ttyACM0}].
// Sensors: a TMP36 on TEMP_PIN (10 mV/C, 500 mV offset) and the supply through a 1:2 divider on VBAT_PIN.

#ifndef NODE_ID
#define NODE_ID "stm32-rf"
#endif
#ifndef TEMP_PIN
#define TEMP_PIN A0
#endif
#ifndef VBAT_PIN
#define VBAT_PIN A1
#endif
#ifndef ADC_VREF
#if defined(ARDUINO_ARCH_AVR)
#define ADC_VREF 5.0f
#else
#define ADC_VREF 3.3f
#endif
#endif
#ifndef ADC_MAX
#if defined(ARDUINO_ARCH_AVR)
#define ADC_MAX 1023.0f
#else
#define ADC_MAX 4095.0f
#endif
#endif
#ifndef VBAT_DIVIDER
#define VBAT_DIVIDER 2.0f
#endif

static uint32_t seq = 0;

// Fixed-point formatting keeps this portable to AVR, where printf has no float support.
static void fmt(char *out, size_t cap, float value, int decimals) {
  long scale = 1;
  for (int i = 0; i < decimals; i++) {
    scale *= 10;
  }
  long scaled = lroundf(value * scale);
  const char *sign = scaled < 0 ? "-" : "";
  if (scaled < 0) {
    scaled = -scaled;
  }
  snprintf(out, cap, "%s%ld.%0*ld", sign, scaled / scale, decimals, scaled % scale);
}

static uint8_t checksum(const char *s) {
  uint8_t c = 0;
  while (*s) {
    c ^= static_cast<uint8_t>(*s++);
  }
  return c;
}

void setup() {
  Serial.begin(115200);
#if defined(ARDUINO_ARCH_STM32) || defined(ARDUINO_ARCH_RP2040) || defined(ARDUINO_ARCH_ESP32)
  analogReadResolution(12);
#endif
}

void loop() {
  const float volts = analogRead(TEMP_PIN) * (ADC_VREF / ADC_MAX);
  const float tempC = (volts - 0.5f) * 100.0f;
  const float vbat = analogRead(VBAT_PIN) * (ADC_VREF / ADC_MAX) * VBAT_DIVIDER;
  char t[16];
  char v[16];
  char body[96];
  fmt(t, sizeof t, tempC, 2);
  fmt(v, sizeof v, vbat, 3);
  snprintf(body, sizeof body, "TLM,%s,%lu,%lu,%s,%s,", NODE_ID, static_cast<unsigned long>(seq++), static_cast<unsigned long>(millis() / 1000UL), t, v);
  Serial.print('$');
  Serial.print(body);
  Serial.print('*');
  if (checksum(body) < 16) {
    Serial.print('0');
  }
  Serial.println(checksum(body), HEX);
  delay(1000);
}
