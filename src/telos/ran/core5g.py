"""5G core KPI adapter: scrapes Open5GS (or any) Prometheus endpoints and turns them into :class:`CoreKpi` events."""

from __future__ import annotations

import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable

from telos.models import CoreKpi

_LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eE]+|NaN|\+Inf|-Inf)(?:\s+\d+)?$")

DEFAULT_METRIC_MAP: dict[str, list[str]] = {
    "registered_ues": ["fivegs_amffunction_rm_registeredsubnbr"],
    "pdu_sessions": ["fivegs_smffunction_sm_sessionnbr", "ues_active"],
    "gtp_in": ["fivegs_ep_n3_gtp_indatapktn3upf"],
    "gtp_out": ["fivegs_ep_n3_gtp_outdatapktn3upf"],
}


def parse_prometheus_text(text: str) -> dict[str, float]:
    """Sum samples per metric name (labels collapsed); comments and malformed lines are ignored."""
    out: dict[str, float] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        try:
            v = float(m.group(3))
        except ValueError:
            continue
        if v != v or v in (float("inf"), float("-inf")):
            continue
        out[m.group(1)] = out.get(m.group(1), 0.0) + v
    return out


def require_http_url(url: str) -> str:
    """Only HTTP and HTTPS endpoints may be scraped (never ``file://`` or other local schemes)."""
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"metrics URL must use http or https, got {url!r}")
    return url


def _fetch(url: str, timeout: float) -> str:
    require_http_url(url)
    # scheme checked above
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # nosec B310
        return resp.read().decode("utf-8", errors="replace")


class Core5gAdapter:
    def __init__(
        self,
        urls: list[str],
        timeout: float = 1.5,
        metric_map: dict[str, list[str]] | None = None,
        fetch: Callable[[str, float], str] = _fetch,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.urls = urls
        self.timeout = timeout
        self.map = metric_map or DEFAULT_METRIC_MAP
        self._fetch = fetch
        self._clock = clock
        self._prev: tuple[float, float, float] | None = None  # time, gtp_in, gtp_out

    def poll(self) -> CoreKpi:
        merged: dict[str, float] = {}
        errors = 0
        for url in self.urls:
            try:
                for k, v in parse_prometheus_text(self._fetch(url, self.timeout)).items():
                    merged[k] = merged.get(k, 0.0) + v
            except Exception:
                errors += 1
        now = self._clock()
        if errors == len(self.urls) or not merged:
            return CoreKpi(ts=now, source=",".join(self.urls), reachable=False)

        def pick(key: str) -> float | None:
            for name in self.map.get(key, []):
                if name in merged:
                    return merged[name]
            return None

        gin, gout = pick("gtp_in"), pick("gtp_out")
        in_pps = out_pps = None
        if gin is not None and gout is not None:
            if self._prev is not None and now > self._prev[0]:
                dt = now - self._prev[0]
                in_pps = max(gin - self._prev[1], 0.0) / dt
                out_pps = max(gout - self._prev[2], 0.0) / dt
            self._prev = (now, gin, gout)
        return CoreKpi(
            ts=now,
            source=",".join(self.urls),
            reachable=True,
            registered_ues=pick("registered_ues"),
            pdu_sessions=pick("pdu_sessions"),
            gtp_in_pps=in_pps,
            gtp_out_pps=out_pps,
            metrics={k: v for k, v in merged.items() if k.startswith(("fivegs_", "ues_", "gtp_", "bearers_"))},
        )
