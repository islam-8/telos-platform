"""REST + WebSocket API, Prometheus endpoint and the operator console."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import os
import time
from pathlib import Path
from typing import Any

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from telos import __version__
from telos import models as m
from telos.bus.topics import T
from telos.hal.detect import detect_all
from telos.services.platform import Platform
from telos.telemetry.metrics import CONTENT_TYPE

STATIC = Path(__file__).with_name("static")
SEVERITY_MAP = {"critical": "critical", "major": "major", "warning": "warning", "info": "warning"}


class InjectRequest(BaseModel):
    kind: str = Field(pattern="^(interferer|blockage|path_outage|fan_failure)$")
    duration_s: float | None = Field(30.0, gt=0, le=3600)
    params: dict[str, Any] = Field(default_factory=dict)


class ChannelRequest(BaseModel):
    channel: int = Field(ge=0, le=15)


class PathRequest(BaseModel):
    traffic_class: str = Field(pattern="^(voice|interactive|bulk|all)$")
    path: str = Field(min_length=1, max_length=16)


class AiRequest(BaseModel):
    enabled: bool


def _dump(e: Any) -> Any:
    return e.model_dump(mode="json") if isinstance(e, m.Event) else e


def snapshot(p: Platform) -> dict[str, Any]:
    s = p.state
    decisions = [_dump(d) for d in s.history(T.DECISION)][-200:]
    latest: dict[str, m.Decision] = {}
    for d in s.history(T.DECISION):  # collapse status updates of one decision into its newest state
        latest[d.id] = d
    recent = sorted(latest.values(), key=lambda d: d.ts, reverse=True)[:14]
    fm = p.faults
    nodes = {t.split("/")[-2]: _dump(e) for t, e in s.match(T.NODE_TLM_ALL).items()}
    status = {t.split("/")[-2]: _dump(e) for t, e in s.match(T.NODE_STATUS_ALL).items()}
    return {
        "ts": p.now, "t_rel": p.t_rel, "mode": p.cfg.mode.value, "version": __version__, "site": p.cfg.site.name,
        "scenario": p.cfg.scenario.name if p.scenario else None, "ai_enabled": p.ai_enabled,
        "spectrum": _dump(s.latest(T.SPECTRUM)), "probe": _dump(s.latest(T.PROBE)), "link": _dump(s.latest(T.LINK)),
        "net": _dump(s.latest(T.NETKPI)), "phy": _dump(s.latest(T.PHY_HEALTH)), "anomaly": _dump(s.latest(T.ANOMALY)),
        "slo": _dump(s.latest(T.SLO)), "core5g": _dump(s.latest(T.CORE5G)), "live": _dump(s.latest(T.TRAFFIC_LIVE)),
        "nodes": nodes, "node_status": status,
        "alarms": [_dump(a) for a in (fm.active() if fm else [])],
        "decisions": [_dump(d) for d in recent], "decision_events": len(decisions),
        "tx": p.interlock.status(),
        "stats": {"ai": p.ai.engine.stats if p.ai else {}, "mttr_s": fm.manager.mttr_s() if fm else None},
    }


def resolve_token(token_env: str) -> str | None:
    """Bearer token from ``$TELOS_API_TOKEN`` or a Docker/Kubernetes secret file named by ``$TELOS_API_TOKEN_FILE``."""
    tok = os.environ.get(token_env)
    if tok:
        return tok
    path = os.environ.get(f"{token_env}_FILE")
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8").strip() or None
    return None


def create_app(platform: Platform, token: str | None = None, run_loop: bool = False) -> FastAPI:
    token = token if token is not None else resolve_token(platform.cfg.api.token_env)
    stop = asyncio.Event()
    task: dict[str, asyncio.Task[None]] = {}

    async def lifespan(app: FastAPI):
        if run_loop:
            stop.clear()
            task["loop"] = asyncio.create_task(platform.run_realtime(stop))
        yield
        if run_loop:
            stop.set()
            await task["loop"]
            platform.stop()

    app = FastAPI(title="TELOS", version=__version__, description="Closed-loop telecom intelligence platform", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Never echo the offending input back: it may be binary (which the default handler cannot encode),
        # very large, or sensitive.
        detail = [
            {"loc": [str(x) for x in e.get("loc", ())], "msg": str(e.get("msg", "invalid")), "type": str(e.get("type", "value_error"))}
            for e in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": detail})
    app.state.platform = platform

    def auth(authorization: str | None = Header(default=None)) -> None:
        if not token:
            raise HTTPException(403, f"control API disabled: set {platform.cfg.api.token_env} to enable it")
        supplied = (authorization or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(supplied.encode(), token.encode()):
            raise HTTPException(401, "invalid or missing bearer token")

    # ------------------------------------------------------------------ health / metrics
    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        h = platform.health()
        degraded = [n for n, v in h.items() if v["errors"] > 0 and v["last_error"]]
        phy = platform.state.latest(T.PHY_HEALTH)
        if phy is not None and not phy.connected:
            degraded.append("sdr")
        return {"status": "degraded" if degraded else "ok", "degraded": degraded, "mode": platform.cfg.mode.value,
                "version": __version__, "uptime_s": round(time.time() - platform.started_wall, 1), "services": h}

    @app.get("/readyz")
    def readyz(response: Response) -> dict[str, Any]:
        ready = platform.state.latest(T.SPECTRUM) is not None and platform.state.latest(T.LINK) is not None
        response.status_code = 200 if ready else 503
        return {"ready": ready}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(platform.metrics.render(), media_type=CONTENT_TYPE)

    # ------------------------------------------------------------------ state
    @app.get("/api/v1/state")
    def state() -> dict[str, Any]:
        return snapshot(platform)

    @app.get("/api/v1/spectrum")
    def spectrum() -> Any:
        return _dump(platform.state.latest(T.SPECTRUM)) or JSONResponse({"detail": "no data yet"}, 404)

    @app.get("/api/v1/link")
    def link() -> Any:
        return _dump(platform.state.latest(T.LINK)) or JSONResponse({"detail": "no data yet"}, 404)

    @app.get("/api/v1/net")
    def net() -> Any:
        return _dump(platform.state.latest(T.NETKPI)) or JSONResponse({"detail": "no data yet"}, 404)

    @app.get("/api/v1/nodes")
    def nodes() -> dict[str, Any]:
        return {t.split("/")[-2]: _dump(e) for t, e in platform.state.match(T.NODE_TLM_ALL).items()}

    @app.get("/api/v1/alarms")
    def alarms(active: bool = True, limit: int = Query(100, ge=1, le=500)) -> list[Any]:
        fm = platform.faults
        if fm is None:
            return []
        items = fm.active() if active else fm.manager.history[-limit:]
        return [_dump(a) for a in items][-limit:]

    @app.get("/api/v1/incidents")
    def incidents() -> list[dict[str, Any]]:
        fm = platform.faults
        if fm is None:
            return []
        return [
            {"id": i.id, "root_alarm": i.root_alarm_id, "opened_at": i.opened_at, "closed_at": i.closed_at,
             "duration_s": i.duration_s, "alarms": sorted(i.alarm_ids)}
            for i in fm.manager.incidents.values()
        ]

    @app.get("/api/v1/decisions")
    def decisions(limit: int = Query(50, ge=1, le=500), agent: str | None = None) -> list[Any]:
        items = platform.state.history(T.DECISION)
        if agent:
            items = [d for d in items if d.agent == agent]
        return [_dump(d) for d in items[-limit:]]

    @app.get("/api/v1/slo")
    def slo() -> Any:
        return _dump(platform.state.latest(T.SLO)) or JSONResponse({"detail": "no data yet"}, 404)

    @app.get("/api/v1/tx")
    def tx() -> dict[str, Any]:
        return platform.interlock.status()

    @app.get("/api/v1/devices")
    def devices() -> dict[str, Any]:
        return detect_all().to_dict()

    @app.get("/api/v1/topics")
    def topics() -> dict[str, int]:
        return platform.bus.topics_seen()

    @app.get("/api/v1/scenario")
    def scenario() -> dict[str, Any]:
        if platform.scenario is None:
            return {"name": None, "events": []}
        return {"name": platform.cfg.scenario.name, "events": platform.scenario.describe(platform.t_rel)}

    # ------------------------------------------------------------------ control (token protected)
    @app.post("/api/v1/scenario/inject", dependencies=[Depends(auth)])
    def inject(req: InjectRequest) -> dict[str, Any]:
        if platform.scenario is None:
            raise HTTPException(409, "scenario injection is only available in emulation mode")
        try:
            ev = platform.scenario.inject(req.kind, platform.t_rel, req.duration_s, **req.params)
        except (ValueError, TypeError) as exc:  # TypeError: a parameter name collides with a positional argument
            raise HTTPException(422, str(exc)) from exc
        return ev.to_dict()

    @app.delete("/api/v1/scenario/{event_id}", dependencies=[Depends(auth)])
    def clear_event(event_id: str) -> dict[str, bool]:
        if platform.scenario is None or not platform.scenario.clear(event_id):
            raise HTTPException(404, "no such event")
        return {"cleared": True}

    def _publish_action(target: str, command: str, params: dict[str, Any]) -> m.Action:
        a = m.Action(ts=platform.now, id=f"OPR-{int(time.time() * 1000) % 10_000_000}", target=target, command=command,
                     params=params, ttl_s=15.0, issued_by="operator")
        platform.bus.publish(T.action(target), a)
        return a

    @app.post("/api/v1/control/channel", dependencies=[Depends(auth)])
    def control_channel(req: ChannelRequest) -> dict[str, Any]:
        phy = platform.phy
        if phy is None or req.channel >= phy.plan.count:
            raise HTTPException(422, "channel out of range")
        return _publish_action("phy", "set_channel", {"channel": req.channel}).model_dump(mode="json")

    @app.post("/api/v1/control/path", dependencies=[Depends(auth)])
    def control_path(req: PathRequest) -> dict[str, Any]:
        names = [p.name for p in platform.cfg.transport.paths]
        if req.path not in names:
            raise HTTPException(422, f"path must be one of {names}")
        classes = ["voice", "interactive", "bulk"] if req.traffic_class == "all" else [req.traffic_class]
        weights = {c: {p: (1.0 if p == req.path else 0.0) for p in names} for c in classes}
        return _publish_action("fabric", "set_path_weights", {"weights": weights, "reason": "operator", "emergency": True}).model_dump(mode="json")

    @app.post("/api/v1/control/ai", dependencies=[Depends(auth)])
    def control_ai(req: AiRequest) -> dict[str, bool]:
        platform.ai_enabled = req.enabled
        return {"ai_enabled": platform.ai_enabled}

    @app.post("/api/v1/control/tx/kill", dependencies=[Depends(auth)])
    def tx_kill() -> dict[str, Any]:
        platform.interlock.kill()
        return platform.interlock.status()

    @app.post("/api/v1/webhooks/alertmanager", dependencies=[Depends(auth)])
    async def alertmanager(request: Request) -> dict[str, int]:
        """Ingest Prometheus Alertmanager notifications as external alarms (processing/QoS events)."""
        try:
            doc = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "request body must be JSON") from exc
        alerts = doc.get("alerts") if isinstance(doc, dict) else None
        if not isinstance(alerts, list):
            raise HTTPException(422, "expected an Alertmanager payload with an 'alerts' list")
        n = 0
        for a in alerts:
            if not isinstance(a, dict):
                continue
            raw_labels, raw_ann = a.get("labels"), a.get("annotations")
            labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
            ann: dict[str, Any] = raw_ann if isinstance(raw_ann, dict) else {}
            name = str(labels.get("alertname", "unknown"))[:120]
            fp = str(a.get("fingerprint", name))[:64]
            resolved = a.get("status") == "resolved"
            platform.bus.publish(
                T.ALARM,
                m.Alarm(
                    ts=platform.now, id=f"PRM-{fp}", key=f"prom|{name}|{fp}",
                    entity=f"prom:{str(labels.get('instance', 'cluster'))[:120]}", cause=name,
                    severity="cleared" if resolved else SEVERITY_MAP.get(str(labels.get("severity", "warning")), "minor"),
                    event_type="qualityOfServiceAlarm", state="cleared" if resolved else "raised",
                    text=str(ann.get("summary", name))[:300], raised_at=platform.now,
                ),
            )
            n += 1
        return {"ingested": n}

    # ------------------------------------------------------------------ streaming
    @app.websocket("/ws/stream")
    async def ws_stream(ws: WebSocket) -> None:
        await ws.accept()
        loop = asyncio.get_running_loop()
        queue, sub = platform.bus.subscribe_queue(T.NETKPI, loop, maxsize=4)
        try:
            with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                await ws.send_json(snapshot(platform))
                while True:
                    await queue.get()  # one NetKpi per tick = one frame per tick
                    await ws.send_json(snapshot(platform))
        finally:
            sub.cancel()

    @app.get("/", include_in_schema=False)
    def console() -> FileResponse:
        return FileResponse(STATIC / "console.html", media_type="text/html")

    return app
