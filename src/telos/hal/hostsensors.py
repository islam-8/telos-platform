"""Host health telemetry (Raspberry Pi / x86 Linux): CPU temperature, load, memory, throttling flags.

External commands are started with fixed argument vectors and never through a shell (see docs/testing-and-quality.md).
"""

from __future__ import annotations

import glob
import shutil
import subprocess  # nosec B404
import time
from pathlib import Path

import psutil

from telos.models import NodeTelemetry


def cpu_temperature_c(thermal_glob: str = "/sys/class/thermal/thermal_zone*") -> float | None:
    best: float | None = None
    for zone in sorted(glob.glob(thermal_glob)):
        try:
            raw = int((Path(zone) / "temp").read_text().strip())
            kind = (Path(zone) / "type").read_text().strip().lower() if (Path(zone) / "type").exists() else ""
        except (OSError, ValueError):
            continue
        val = raw / 1000.0
        if any(k in kind for k in ("cpu", "soc", "x86_pkg", "acpitz", "thermal")) or best is None:
            best = val if best is None else max(best, val)
    return best


def pi_throttled() -> int | None:
    """Raspberry Pi firmware throttling bit-field (``vcgencmd get_throttled``), if available."""
    exe = shutil.which("vcgencmd")
    if not exe:
        return None
    try:
        # no shell; arguments are fixed or validated
        out = subprocess.run([exe, "get_throttled"], capture_output=True, text=True, timeout=2, check=True).stdout  # nosec B603
        return int(out.strip().split("=")[-1], 16)
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


def read_host(node_id: str = "host", ts: float | None = None, seq: int = 0) -> NodeTelemetry:
    extra: dict[str, float | str] = {}
    throttled = pi_throttled()
    if throttled is not None:
        extra["throttled"] = hex(throttled)
        extra["undervoltage_now"] = float(throttled & 0x1)
        extra["throttled_now"] = float((throttled >> 2) & 0x1)
    battery = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
    return NodeTelemetry(
        ts=time.time() if ts is None else ts,
        node_id=node_id,
        kind="host",
        seq=seq,
        uptime_s=time.time() - psutil.boot_time(),
        temp_c=cpu_temperature_c(),
        vbat_v=None,
        cpu_pct=psutil.cpu_percent(interval=None),
        mem_pct=psutil.virtual_memory().percent,
        extra={**extra, **({"battery_pct": float(battery.percent)} if battery else {})},
    )
