"""Prometheus exposition: bus events -> labelled gauges/counters (one private registry per platform)."""

from __future__ import annotations

from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from telos import __version__
from telos import models as m
from telos.bus.local import LocalBus
from telos.bus.topics import T, topic_matches

INTERFERER_KINDS = ("none", "cw", "narrowband", "swept", "bursty", "wideband")
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


class MetricsHub:
    def __init__(self, bus: LocalBus, mode: str, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        r = self.registry
        g = lambda name, doc, labels=(): Gauge(f"telos_{name}", doc, labels, registry=r)  # noqa: E731
        self.info = Gauge("telos_build_info", "Build information", ["version", "mode"], registry=r)
        self.info.labels(__version__, mode).set(1)
        self.ch_power = g("phy_channel_power_dbm", "Channel power", ["channel"])
        self.ch_noise = g("phy_channel_noise_dbm", "Channel noise floor", ["channel"])
        self.ch_excess = g("phy_channel_excess_db", "Channel power above the noise floor", ["channel"])
        self.ch_duty = g("phy_channel_duty_ratio", "Fraction of time the channel is above threshold", ["channel"])
        self.ch_interferer = g("phy_channel_interferer", "1 for the detected interferer class", ["channel", "kind"])
        self.noise_density = g("phy_noise_density_dbm_hz", "Noise power spectral density")
        self.active_channel = g("phy_active_channel", "Link channel in use")
        self.ppm_est = g("phy_ppm_estimate", "Oscillator error estimated from the reference beacon")
        self.phy_overflows = g("phy_overflows_total", "SDR overflow count")
        self.phy_connected = g("phy_device_connected", "SDR streaming")
        self.tx_bursts = g("phy_tx_bursts_total", "Transmitted bursts")
        self.tx_denied = g("phy_tx_denied_total", "Transmit requests denied by the interlock")
        self.p_snr = g("probe_snr_db", "SNR measured on probe frames")
        self.p_evm = g("probe_evm_db", "EVM measured on probe frames")
        self.p_fer = g("probe_fer_ratio", "Probe frame error ratio")
        self.p_cfo = g("probe_cfo_hz", "Carrier frequency offset measured on probe frames")
        self.l_sinr = g("link_sinr_db", "Link SINR estimate")
        self.l_mcs = g("link_mcs", "Selected MCS")
        self.l_cqi = g("link_cqi", "NR-equivalent CQI")
        self.l_bler = g("link_bler_effective", "First-transmission BLER experienced")
        self.l_rate = g("link_phy_rate_bps", "PHY rate of the selected MCS")
        self.l_cap = g("link_capacity_bps", "Expected goodput capacity after HARQ")
        self.l_up = g("link_up", "Link availability")
        self.l_ctl = g("link_control", "Active MCS controller", ["mode"])
        pl = ["path"]
        cl = ["path", "class"]
        self.n_del = g("net_path_delivered_bps", "Delivered throughput", pl)
        self.n_off = g("net_path_offered_bps", "Offered load", pl)
        self.n_cap = g("net_path_capacity_bps", "Path capacity", pl)
        self.n_loss = g("net_path_loss_ratio", "Path loss ratio", pl)
        self.n_delay = g("net_path_delay_ms", "Mean one-way delay", pl)
        self.n_p95 = g("net_path_delay_p95_ms", "95th percentile one-way delay", pl)
        self.n_jit = g("net_path_jitter_ms", "Delay variation", pl)
        self.n_queue = g("net_path_queue_bytes", "Queue backlog", pl)
        self.n_util = g("net_path_utilization_ratio", "Utilisation", pl)
        self.n_up = g("net_path_up", "Path availability", pl)
        self.c_del = g("net_class_delivered_bps", "Per-class delivered throughput", cl)
        self.c_loss = g("net_class_loss_ratio", "Per-class loss ratio", cl)
        self.c_delay = g("net_class_delay_ms", "Per-class mean delay", cl)
        self.weight = g("net_path_weight_ratio", "SDN weight", ["class", "path"])
        self.mos = g("net_voice_mos", "Estimated voice MOS (E-model)")
        self.goodput = g("net_goodput_bps", "Total delivered throughput")
        nl = ["node"]
        self.nd_temp = g("node_temperature_celsius", "Node temperature", nl)
        self.nd_vbat = g("node_battery_volts", "Node battery voltage", nl)
        self.nd_rssi = g("node_rssi_dbm", "Node Wi-Fi RSSI", nl)
        self.nd_cpu = g("node_cpu_percent", "Node CPU load", nl)
        self.nd_up = g("node_online", "Node telemetry freshness", nl)
        self.core_up = g("core5g_reachable", "5G core metrics reachable")
        self.core_ues = g("core5g_registered_ues", "Registered UEs")
        self.core_sess = g("core5g_pdu_sessions", "PDU sessions")
        self.alarms_active = g("alarms_active", "Active alarms", ["severity"])
        self.alarm_events = Counter("telos_alarm_events_total", "Alarm transitions", ["cause", "severity", "state"], registry=r)
        self.slo_sli = g("slo_sli_ratio", "SLI", ["slo"])
        self.slo_budget = g("slo_error_budget_remaining_ratio", "Error budget remaining", ["slo"])
        self.slo_burn = g("slo_burn_rate", "Burn rate", ["slo", "window"])
        self.ai_decisions = Counter("telos_ai_decisions_total", "AI decisions", ["agent", "kind", "status"], registry=r)
        self.ai_anomaly = g("ai_anomaly_score", "Anomaly score")
        self.tick_seconds = Histogram(
            "telos_service_tick_seconds", "Service tick duration", ["service"], registry=r,
            buckets=(0.001, 0.005, 0.02, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
        )
        self.tick_errors = Counter("telos_service_errors_total", "Service tick failures", ["service"], registry=r)
        self._active: dict[str, str] = {}  # alarm id -> severity
        self._handlers: list[tuple[str, Any]] = [
            (T.SPECTRUM, self._spectrum), (T.PROBE, self._probe), (T.PHY_HEALTH, self._health), (T.LINK, self._link),
            (T.NETKPI, self._net), (T.NODE_TLM_ALL, self._node), (T.NODE_STATUS_ALL, self._node_status),
            (T.CORE5G, self._core), (T.ALARM, self._alarm), (T.SLO, self._slo), (T.DECISION, self._decision),
            (T.ANOMALY, self._anomaly),
        ]
        self._subs = [bus.subscribe(p, h) for p, h in self._handlers]
        self._known_nodes: set[str] = set()

    def render(self) -> bytes:
        return generate_latest(self.registry)

    # ------------------------------------------------------------------ handlers
    def _spectrum(self, _t: str, e: m.SpectrumFrame) -> None:
        for c in e.channels:
            i = str(c.id)
            self.ch_power.labels(i).set(c.power_dbm)
            self.ch_noise.labels(i).set(c.noise_dbm)
            self.ch_excess.labels(i).set(c.excess_db)
            self.ch_duty.labels(i).set(c.duty)
            for k in INTERFERER_KINDS:
                self.ch_interferer.labels(i, k).set(1.0 if c.interferer == k else 0.0)
        self.noise_density.set(e.noise_density_dbm_hz)
        self.active_channel.set(e.active_channel)
        if e.ppm_est is not None:
            self.ppm_est.set(e.ppm_est)

    def _probe(self, _t: str, e: m.ProbeReport) -> None:
        self.p_fer.set(e.fer)
        for gauge, val in ((self.p_snr, e.snr_db), (self.p_evm, e.evm_db), (self.p_cfo, e.cfo_hz)):
            if val is not None:
                gauge.set(val)

    def _health(self, _t: str, e: m.PhyHealth) -> None:
        self.phy_overflows.set(e.overflows_total)
        self.phy_connected.set(1.0 if e.connected else 0.0)
        self.tx_bursts.set(e.tx_bursts)
        self.tx_denied.set(e.tx_denied)

    def _link(self, _t: str, e: m.LinkReport) -> None:
        self.l_sinr.set(e.sinr_db)
        self.l_mcs.set(e.mcs)
        self.l_cqi.set(e.cqi)
        self.l_bler.set(e.bler_eff)
        self.l_rate.set(e.phy_rate_bps)
        self.l_cap.set(e.capacity_bps)
        self.l_up.set(1.0 if e.up else 0.0)
        for mode in ("local", "ai"):
            self.l_ctl.labels(mode).set(1.0 if e.control == mode else 0.0)

    def _net(self, _t: str, e: m.NetKpi) -> None:
        for name, p in e.paths.items():
            self.n_del.labels(name).set(p.delivered_bps)
            self.n_off.labels(name).set(p.offered_bps)
            self.n_cap.labels(name).set(p.capacity_bps)
            self.n_loss.labels(name).set(p.loss_ratio)
            self.n_delay.labels(name).set(p.mean_delay_ms)
            self.n_p95.labels(name).set(p.p95_delay_ms)
            self.n_jit.labels(name).set(p.jitter_ms)
            self.n_queue.labels(name).set(p.queue_bytes)
            self.n_util.labels(name).set(p.utilization)
            self.n_up.labels(name).set(1.0 if p.up else 0.0)
            for cname, c in p.classes.items():
                self.c_del.labels(name, cname).set(c.delivered_bps)
                self.c_loss.labels(name, cname).set(c.loss_ratio)
                self.c_delay.labels(name, cname).set(c.mean_delay_ms)
        for cname, row in e.weights.items():
            for pname, w in row.items():
                self.weight.labels(cname, pname).set(w)
        if e.voice_mos is not None:
            self.mos.set(e.voice_mos)
        self.goodput.set(e.goodput_bps)

    def _node(self, _t: str, e: m.NodeTelemetry) -> None:
        self._known_nodes.add(e.node_id)
        for gauge, val in ((self.nd_temp, e.temp_c), (self.nd_vbat, e.vbat_v), (self.nd_rssi, e.rssi_dbm), (self.nd_cpu, e.cpu_pct)):
            if val is not None:
                gauge.labels(e.node_id).set(val)

    def _node_status(self, _t: str, e: m.NodeStatus) -> None:
        self.nd_up.labels(e.node_id).set(1.0 if e.online else 0.0)

    def _core(self, _t: str, e: m.CoreKpi) -> None:
        self.core_up.set(1.0 if e.reachable else 0.0)
        if e.registered_ues is not None:
            self.core_ues.set(e.registered_ues)
        if e.pdu_sessions is not None:
            self.core_sess.set(e.pdu_sessions)

    def _alarm(self, _t: str, e: m.Alarm) -> None:
        first = e.id not in self._active and e.state == "raised"
        if e.state == "raised":
            self._active[e.id] = e.severity
        else:
            self._active.pop(e.id, None)
        if first or e.state == "cleared":
            self.alarm_events.labels(e.cause, e.severity, e.state).inc()
        counts = dict.fromkeys(("critical", "major", "minor", "warning", "indeterminate"), 0)
        for sev in self._active.values():
            counts[sev] = counts.get(sev, 0) + 1
        for sev, n in counts.items():
            self.alarms_active.labels(sev).set(n)

    def _slo(self, _t: str, e: m.SloReport) -> None:
        self.slo_sli.labels(e.name).set(e.sli)
        self.slo_budget.labels(e.name).set(e.error_budget_remaining)
        self.slo_burn.labels(e.name, "fast").set(e.burn_rate_fast)
        self.slo_burn.labels(e.name, "slow").set(e.burn_rate_slow)

    def _decision(self, _t: str, e: m.Decision) -> None:
        self.ai_decisions.labels(e.agent, e.kind, e.status).inc()

    def _anomaly(self, _t: str, e: m.AnomalyReport) -> None:
        self.ai_anomaly.set(e.score)

    def close(self) -> None:
        for s in self._subs:
            s.cancel()


__all__ = ["CONTENT_TYPE", "MetricsHub", "topic_matches"]
