"""Synthetic embedded-node fleet (ESP32 mast node, Raspberry Pi gateway, STM32 RF front-end) for emulation."""

from __future__ import annotations

import threading

import numpy as np

from telos.models import NodeTelemetry
from telos.sim.scenario import ScenarioEngine

PPM_PER_C = 0.45  # uncompensated crystal drift of low-cost SDR oscillators
T_REF_C = 35.0


class SyntheticFleet:
    def __init__(self, seed: int = 3, scenario: ScenarioEngine | None = None, base_ppm: float = 2.5) -> None:
        self.rng = np.random.default_rng(seed)
        self.scenario = scenario
        self.base_ppm = base_ppm
        self._seq = {"esp32-mast": 0, "rpi-gw": 0, "stm32-rf": 0}
        self._pa_temp = 36.0
        self._lock = threading.Lock()

    @property
    def sdr_temperature_c(self) -> float:
        with self._lock:
            return self._pa_temp

    def ppm_error(self, _t: float = 0.0) -> float:
        """Oscillator error of the emulated SDR as a function of the RF front-end temperature."""
        return self.base_ppm + PPM_PER_C * (self.sdr_temperature_c - T_REF_C)

    def step(self, now: float, t_rel: float, link_util: float, dt: float = 1.0) -> list[NodeTelemetry]:
        r = self.rng
        out: list[NodeTelemetry] = []
        # ESP32 on the mast: solar-charged Li-ion cell, diurnal-ish temperature
        self._seq["esp32-mast"] += 1
        out.append(NodeTelemetry(
            ts=now, node_id="esp32-mast", kind="esp32", seq=self._seq["esp32-mast"], uptime_s=t_rel + 86400,
            temp_c=float(27 + 4 * np.sin(2 * np.pi * t_rel / 300) + r.normal(0, 0.15)),
            vbat_v=float(3.88 + 0.12 * np.sin(2 * np.pi * t_rel / 400) + r.normal(0, 0.005)),
            rssi_dbm=float(-58 + r.normal(0, 1.2)), extra={"heap_free": 182_000 + int(r.integers(-800, 800))},
        ))
        # Raspberry Pi gateway: temperature follows CPU load which follows traffic
        cpu = float(np.clip(18 + 45 * link_util + r.normal(0, 2.0), 1, 100))
        self._seq["rpi-gw"] += 1
        out.append(NodeTelemetry(
            ts=now, node_id="rpi-gw", kind="rpi", seq=self._seq["rpi-gw"], uptime_s=t_rel + 172800,
            temp_c=float(44 + 0.28 * cpu + r.normal(0, 0.3)), cpu_pct=cpu, mem_pct=float(41 + r.normal(0, 0.4)),
            extra={"undervoltage_now": 0.0, "throttled_now": 0.0},
        ))
        # STM32 RF front-end: PA temperature relaxes towards a load- and fault-dependent target
        extra = self.scenario.temp_offset_c(t_rel, "stm32-rf") if self.scenario else 0.0
        target = 36.0 + 4.0 * link_util + extra
        with self._lock:
            self._pa_temp += (target - self._pa_temp) * (1 - np.exp(-dt / 12.0))
            temp = self._pa_temp
        self._seq["stm32-rf"] += 1
        out.append(NodeTelemetry(
            ts=now, node_id="stm32-rf", kind="stm32", seq=self._seq["stm32-rf"], uptime_s=t_rel + 3600,
            temp_c=float(temp + r.normal(0, 0.1)), vbat_v=float(5.02 + r.normal(0, 0.01)),
            extra={"pa_bias_ma": float(112 + 1.8 * (temp - 36) + r.normal(0, 0.5))},
        ))
        return out
