"""Minimal, spec-conformant SigMF reader/writer (cf32_le, ci16_le, ci8, cu8)."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

C64 = NDArray[np.complex64]
SIGMF_VERSION = "1.0.0"
_BYTES = {"cf32_le": 8, "ci16_le": 4, "ci8": 2, "cu8": 2}


class SigmfError(ValueError):
    """A SigMF recording is missing, malformed or inconsistent."""


def _paths(base: str | Path) -> tuple[Path, Path]:
    p = Path(base)
    name = p.name
    for suffix in (".sigmf-data", ".sigmf-meta"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    root = p.with_name(name)
    return root.with_name(name + ".sigmf-data"), root.with_name(name + ".sigmf-meta")


def encode(iq: NDArray, datatype: str) -> bytes:
    x = np.asarray(iq, dtype=np.complex64)
    inter = np.empty(2 * len(x), dtype=np.float32)
    inter[0::2], inter[1::2] = x.real, x.imag
    if datatype == "cf32_le":
        return inter.astype("<f4").tobytes()
    if datatype == "ci16_le":
        return np.clip(np.round(inter * 32768.0), -32768, 32767).astype("<i2").tobytes()
    if datatype == "ci8":
        return np.clip(np.round(inter * 128.0), -128, 127).astype(np.int8).tobytes()
    if datatype == "cu8":
        return np.clip(np.round(inter * 127.5 + 127.5), 0, 255).astype(np.uint8).tobytes()
    raise ValueError(f"unsupported SigMF datatype {datatype!r}")


def write(
    base: str | Path,
    iq: NDArray,
    sample_rate: float,
    center_hz: float,
    datatype: str = "cu8",
    annotations: list[dict[str, Any]] | None = None,
    description: str = "",
    extra_global: dict[str, Any] | None = None,
    append: bool = False,
) -> Path:
    """Write (or append to) a recording. Returns the metadata path."""
    data_path, meta_path = _paths(base)
    data_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "ab" if append and data_path.exists() else "wb"
    with data_path.open(mode) as fh:
        fh.write(encode(iq, datatype))
    glob: dict[str, Any] = {
        "core:datatype": datatype,
        "core:sample_rate": float(sample_rate),
        "core:version": SIGMF_VERSION,
        "core:description": description,
        "core:recorder": "telos",
        "core:license": "https://creativecommons.org/licenses/by/4.0/",
    }
    glob.update(extra_global or {})
    meta = {
        "global": glob,
        "captures": [
            {
                "core:sample_start": 0,
                "core:frequency": float(center_hz),
                "core:datetime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            }
        ],
        "annotations": annotations or [],
    }
    meta_path.write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    return meta_path


@dataclass
class SigmfDataset:
    base: Path
    meta: dict[str, Any]
    datatype: str
    sample_rate: float
    center_hz: float
    n_samples: int
    annotations: list[dict[str, Any]] = field(default_factory=list)
    _mm: Any = None

    @property
    def dbfs_to_dbm(self) -> float | None:
        v = self.meta.get("global", {}).get("telos:dbfs_to_dbm")
        return None if v is None else float(v)

    @property
    def duration_s(self) -> float:
        return self.n_samples / self.sample_rate

    def read(self, start: int, count: int) -> C64:
        """Read ``count`` samples starting at ``start`` (wraps around the end of the recording)."""
        if self.n_samples == 0:
            raise ValueError("empty recording")
        start %= self.n_samples
        if start + count <= self.n_samples:
            return self._slice(start, count)
        first = self._slice(start, self.n_samples - start)
        parts = [first]
        remaining = count - len(first)
        while remaining > 0:
            take = min(remaining, self.n_samples)
            parts.append(self._slice(0, take))
            remaining -= take
        return np.concatenate(parts)

    def _slice(self, start: int, count: int) -> C64:
        raw = self._mm[2 * start : 2 * (start + count)]
        if self.datatype == "cf32_le":
            f = raw.astype(np.float32)
        elif self.datatype == "ci16_le":
            f = raw.astype(np.float32) / 32768.0
        elif self.datatype == "ci8":
            f = raw.astype(np.float32) / 128.0
        else:  # cu8
            f = (raw.astype(np.float32) - 127.5) / 127.5
        return (f[0::2] + 1j * f[1::2]).astype(np.complex64)

    def close(self) -> None:
        self._mm = None


def open_dataset(base: str | Path) -> SigmfDataset:
    """Open a recording for reading; every structural problem is reported as :class:`SigmfError`."""
    data_path, meta_path = _paths(base)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SigmfError(f"cannot read {meta_path}: {exc}") from exc
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError
        raise SigmfError(f"{meta_path} is not valid JSON: {exc}") from exc
    if not isinstance(meta, dict) or not isinstance(meta.get("global"), dict):
        raise SigmfError(f"{meta_path} has no 'global' object")
    g = meta["global"]
    datatype = g.get("core:datatype")
    if datatype not in _BYTES:
        raise SigmfError(f"unsupported SigMF datatype {datatype!r}")
    try:
        sample_rate = float(g["core:sample_rate"])
    except (KeyError, TypeError, ValueError) as exc:
        raise SigmfError("core:sample_rate is missing or not a number") from exc
    if not math.isfinite(sample_rate) or sample_rate <= 0:
        raise SigmfError(f"core:sample_rate must be positive and finite, got {sample_rate}")
    caps = meta.get("captures") or [{}]
    try:
        center_hz = float(caps[0].get("core:frequency", 0.0))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise SigmfError("captures[0].core:frequency is not a number") from exc
    try:
        size = data_path.stat().st_size
    except OSError as exc:
        raise SigmfError(f"cannot read {data_path}: {exc}") from exc
    n = size // _BYTES[datatype]
    if n == 0:
        raise SigmfError(f"{data_path} contains no complete samples")
    dtype = np.dtype({"cf32_le": "<f4", "ci16_le": "<i2", "ci8": "i1", "cu8": "u1"}[datatype])
    mm = np.memmap(data_path, dtype=dtype, mode="r", shape=(2 * n,))
    annotations = meta.get("annotations", [])
    return SigmfDataset(
        base=data_path.with_suffix(""),
        meta=meta,
        datatype=datatype,
        sample_rate=sample_rate,
        center_hz=center_hz,
        n_samples=n,
        annotations=list(annotations) if isinstance(annotations, list) else [],
        _mm=mm,
    )
