"""Generate the provisioned Grafana dashboards (deploy/grafana/dashboards/*.json) from code."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

DS = {"type": "prometheus", "uid": "prometheus"}
ROYAL, GOLD = "#4169E1", "#F0B92A"


class Board:
    def __init__(self, uid: str, title: str, description: str) -> None:
        self.doc: dict[str, Any] = {
            "uid": uid, "title": title, "description": description, "tags": ["telos"], "timezone": "browser",
            "schemaVersion": 39, "version": 1, "refresh": "5s", "time": {"from": "now-15m", "to": "now"},
            "editable": True, "graphTooltip": 1, "templating": {"list": []}, "annotations": {"list": []}, "panels": [],
        }
        self._id = 0

    def _panel(self, kind: str, title: str, x: int, y: int, w: int, h: int, targets: list[tuple[str, str]], unit: str,
               extra: dict[str, Any] | None = None, defaults: dict[str, Any] | None = None) -> None:
        self._id += 1
        p: dict[str, Any] = {
            "id": self._id, "type": kind, "title": title, "datasource": DS, "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "targets": [{"datasource": DS, "expr": e, "legendFormat": legend, "refId": chr(65 + i)} for i, (e, legend) in enumerate(targets)],
            "fieldConfig": {"defaults": {"unit": unit, **(defaults or {})}, "overrides": []},
            "options": {},
        }
        if kind == "timeseries":
            p["fieldConfig"]["defaults"]["custom"] = {"lineWidth": 2, "fillOpacity": 12, "showPoints": "never", "spanNulls": True}
            p["options"] = {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi", "sort": "desc"}}
        else:
            p["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}, "colorMode": "value", "graphMode": "area"}
        if extra:
            p["options"].update(extra)
        self.doc["panels"].append(p)

    def ts(self, title: str, x: int, y: int, w: int, h: int, targets: list[tuple[str, str]], unit: str = "short", **d: Any) -> None:
        self._panel("timeseries", title, x, y, w, h, targets, unit, defaults=d or None)

    def stat(self, title: str, x: int, y: int, w: int, h: int, expr: str, unit: str = "short", thresholds: list[tuple[float | None, str]] | None = None, legend: str = "") -> None:
        steps = [{"color": c, "value": v} for v, c in (thresholds or [(None, ROYAL)])]
        self._panel("stat", title, x, y, w, h, [(expr, legend)], unit, defaults={"thresholds": {"mode": "absolute", "steps": steps}, "color": {"mode": "thresholds"}})

    def save(self, out: Path) -> Path:
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{self.doc['uid']}.json"
        path.write_text(json.dumps(self.doc, indent=2) + "\n", encoding="utf-8")
        return path


def overview() -> Board:
    b = Board("telos-overview", "TELOS / RF, link and AI loop", "Spectrum occupancy, link quality, link adaptation and AI decisions")
    G, R, Y = "green", "red", "yellow"
    b.stat("Link SINR", 0, 0, 4, 4, "telos_link_sinr_db", "dB", [(None, R), (8, Y), (15, G)])
    b.stat("MCS", 4, 0, 4, 4, "telos_link_mcs", "short")
    b.stat("Voice MOS", 8, 0, 4, 4, "telos_net_voice_mos", "short", [(None, R), (3.2, Y), (3.8, G)])
    b.stat("Active alarms", 12, 0, 4, 4, "sum(telos_alarms_active)", "short", [(None, G), (1, Y), (3, R)])
    b.stat("Link up", 16, 0, 4, 4, "telos_link_up", "short", [(None, R), (1, G)])
    b.stat("Controller", 20, 0, 4, 4, 'telos_link_control{mode="ai"}', "short", [(None, Y), (1, G)], "1 = AI in control")
    b.ts("Channel power vs noise floor", 0, 4, 12, 8, [("telos_phy_channel_power_dbm", "ch {{channel}} power"), ("telos_phy_channel_noise_dbm", "ch {{channel}} floor")], "dBm")
    b.ts("Interference above noise (active alarm source)", 12, 4, 12, 8, [("telos_phy_channel_excess_db", "ch {{channel}}")], "dB")
    b.ts("SINR estimate, probe SNR and EVM", 0, 12, 12, 8, [("telos_link_sinr_db", "link SINR"), ("telos_probe_snr_db", "probe SNR"), ("-telos_probe_evm_db", "-EVM")], "dB")
    b.ts("Selected MCS and NR-equivalent CQI", 12, 12, 12, 8, [("telos_link_mcs", "MCS"), ("telos_link_cqi", "CQI")], "short", drawStyle="line", lineInterpolation="stepAfter")
    b.ts("BLER (experienced) and probe FER", 0, 20, 12, 8, [("telos_link_bler_effective", "BLER"), ("telos_probe_fer_ratio", "probe FER")], "percentunit")
    b.ts("PHY rate and expected goodput capacity", 12, 20, 12, 8, [("telos_link_phy_rate_bps", "PHY rate"), ("telos_link_capacity_bps", "capacity after HARQ")], "bps")
    b.ts("AI decisions by agent", 0, 28, 12, 8, [("sum by (agent, status) (increase(telos_ai_decisions_total[1m]))", "{{agent}} {{status}}")], "short")
    b.ts("Anomaly score and oscillator error", 12, 28, 12, 8, [("telos_ai_anomaly_score", "anomaly score"), ("telos_phy_ppm_estimate", "oscillator error (ppm)")], "short")
    return b


def transport() -> Board:
    b = Board("telos-transport", "TELOS / transport and SDN", "Per-path throughput, loss, delay, queueing and SDN weights")
    b.ts("Delivered throughput per path", 0, 0, 12, 8, [("telos_net_path_delivered_bps", "{{path}} delivered"), ("telos_net_path_capacity_bps", "{{path}} capacity")], "bps")
    b.ts("Offered vs delivered (total)", 12, 0, 12, 8, [("sum(telos_net_path_offered_bps)", "offered"), ("telos_net_goodput_bps", "goodput")], "bps")
    b.ts("Loss ratio per path", 0, 8, 8, 8, [("telos_net_path_loss_ratio", "{{path}}")], "percentunit")
    b.ts("One-way delay (mean and p95)", 8, 8, 8, 8, [("telos_net_path_delay_ms", "{{path}} mean"), ("telos_net_path_delay_p95_ms", "{{path}} p95")], "ms")
    b.ts("Jitter", 16, 8, 8, 8, [("telos_net_path_jitter_ms", "{{path}}")], "ms")
    b.ts("Voice MOS (E-model) and SLO burn rate", 0, 16, 12, 8, [("telos_net_voice_mos", "MOS"), ('telos_slo_burn_rate{window="fast"}', "burn fast"), ('telos_slo_burn_rate{window="slow"}', "burn slow")], "short")
    b.ts("SDN weights by class", 12, 16, 12, 8, [("telos_net_path_weight_ratio", "{{class}} on {{path}}")], "percentunit", drawStyle="line", lineInterpolation="stepAfter")
    b.ts("Per-class delivered throughput", 0, 24, 12, 8, [("sum by (class) (telos_net_class_delivered_bps)", "{{class}}")], "bps")
    b.ts("Queue backlog and utilisation", 12, 24, 12, 8, [("telos_net_path_queue_bytes", "{{path}} queue (B)"), ("telos_net_path_utilization_ratio * 100", "{{path}} utilisation (%)")], "short")
    return b


def operations() -> Board:
    b = Board("telos-ops", "TELOS / operations and nodes", "Alarms, SLOs, embedded node health, platform self-monitoring and the 5G core")
    b.stat("Critical", 0, 0, 4, 4, 'telos_alarms_active{severity="critical"}', "short", [(None, "green"), (1, "red")])
    b.stat("Major", 4, 0, 4, 4, 'telos_alarms_active{severity="major"}', "short", [(None, "green"), (1, "orange")])
    b.stat("Minor + warning", 8, 0, 4, 4, '(telos_alarms_active{severity="minor"} + telos_alarms_active{severity="warning"})', "short", [(None, "green"), (1, "yellow")])
    b.stat("Voice SLI", 12, 0, 6, 4, 'telos_slo_sli_ratio{slo="voice"}', "percentunit", [(None, "red"), (0.9, "yellow"), (0.95, "green")])
    b.stat("Error budget left", 18, 0, 6, 4, 'telos_slo_error_budget_remaining_ratio{slo="voice"}', "percentunit", [(None, "red"), (0.2, "yellow"), (0.5, "green")])
    b.ts("Alarm transitions", 0, 4, 12, 8, [("sum by (cause, state) (increase(telos_alarm_events_total[5m]))", "{{cause}} {{state}}")], "short")
    b.ts("Active alarms by severity", 12, 4, 12, 8, [("telos_alarms_active", "{{severity}}")], "short")
    b.ts("Node temperature", 0, 12, 8, 8, [("telos_node_temperature_celsius", "{{node}}")], "celsius")
    b.ts("Node supply voltage", 8, 12, 8, 8, [("telos_node_battery_volts", "{{node}}")], "volt")
    b.ts("Node CPU and Wi-Fi RSSI", 16, 12, 8, 8, [("telos_node_cpu_percent", "{{node}} CPU %"), ("telos_node_rssi_dbm", "{{node}} RSSI dBm")], "short")
    b.ts("Service tick duration (p95)", 0, 20, 12, 8, [("histogram_quantile(0.95, sum by (le, service) (rate(telos_service_tick_seconds_bucket[1m])))", "{{service}}")], "s")
    b.ts("SDR health", 12, 20, 12, 8, [("telos_phy_overflows_total", "overflows"), ("telos_phy_device_connected", "connected"), ("telos_phy_tx_denied_total", "TX denied")], "short")
    b.ts("5G core (Open5GS) KPIs", 0, 28, 12, 8, [("telos_core5g_registered_ues", "registered UEs"), ("telos_core5g_pdu_sessions", "PDU sessions"), ("telos_core5g_reachable", "reachable")], "short")
    return b


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=Path("deploy/grafana/dashboards"))
    a = ap.parse_args(argv)
    for board in (overview(), transport(), operations()):
        print("wrote", board.save(a.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
