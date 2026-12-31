"""Topic namespace and wildcard matching (MQTT semantics: ``+`` one level, ``#`` the rest)."""

from __future__ import annotations

from typing import Any

from telos import models as m

PREFIX = "telos/v1"


class T:
    SPECTRUM = f"{PREFIX}/phy/spectrum"
    PROBE = f"{PREFIX}/phy/probe"
    PHY_HEALTH = f"{PREFIX}/phy/health"
    LINK = f"{PREFIX}/ran/link"
    CORE5G = f"{PREFIX}/ran/core5g"
    NETKPI = f"{PREFIX}/net/kpi"
    TRAFFIC_LIVE = f"{PREFIX}/net/live"
    ALARM = f"{PREFIX}/fault/alarm"
    SLO = f"{PREFIX}/slo/report"
    ANOMALY = f"{PREFIX}/ai/anomaly"
    DECISION = f"{PREFIX}/ai/decision"
    ACK = f"{PREFIX}/ctl/ack"
    TRUTH = f"{PREFIX}/emu/truth"
    NODE_TLM_ALL = f"{PREFIX}/node/+/telemetry"
    NODE_STATUS_ALL = f"{PREFIX}/node/+/status"

    @staticmethod
    def node_telemetry(node_id: str) -> str:
        return f"{PREFIX}/node/{node_id}/telemetry"

    @staticmethod
    def node_status(node_id: str) -> str:
        return f"{PREFIX}/node/{node_id}/status"

    @staticmethod
    def action(target: str) -> str:
        return f"{PREFIX}/ctl/action/{target}"


TOPIC_MODELS: list[tuple[str, type[m.Event]]] = [
    (T.SPECTRUM, m.SpectrumFrame),
    (T.PROBE, m.ProbeReport),
    (T.PHY_HEALTH, m.PhyHealth),
    (T.LINK, m.LinkReport),
    (T.CORE5G, m.CoreKpi),
    (T.NETKPI, m.NetKpi),
    (T.TRAFFIC_LIVE, m.TrafficLive),
    (T.ALARM, m.Alarm),
    (T.SLO, m.SloReport),
    (T.ANOMALY, m.AnomalyReport),
    (T.DECISION, m.Decision),
    (T.ACK, m.Ack),
    (T.TRUTH, m.EmuTruth),
    (T.NODE_TLM_ALL, m.NodeTelemetry),
    (T.NODE_STATUS_ALL, m.NodeStatus),
    (f"{PREFIX}/ctl/action/+", m.Action),
]


def topic_matches(pattern: str, topic: str) -> bool:
    if pattern == topic:
        return True
    p = pattern.split("/")
    t = topic.split("/")
    for i, seg in enumerate(p):
        if seg == "#":
            return i == len(p) - 1
        if i >= len(t):
            return False
        if seg != "+" and seg != t[i]:
            return False
    return len(p) == len(t)


def model_for_topic(topic: str) -> type[m.Event] | None:
    for pattern, model in TOPIC_MODELS:
        if topic_matches(pattern, topic):
            return model
    return None


def parse_event(topic: str, payload: dict[str, Any]) -> m.Event | None:
    model = model_for_topic(topic)
    if model is None:
        return None
    return model.model_validate(payload)
