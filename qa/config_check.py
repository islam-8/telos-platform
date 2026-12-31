#!/usr/bin/env python3
"""Parse every YAML and JSON file in the repository and validate every TELOS configuration against the schema."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".git", "venv", ".venv", "node_modules", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache", "third_party"}


def files(*suffixes: str):
    for p in sorted(ROOT.rglob("*")):
        if p.is_file() and p.suffix in suffixes and not SKIP & set(p.relative_to(ROOT).parts):
            yield p


def main() -> int:
    from telos.config import load_config

    errors, count = [], 0
    for p in files(".yaml", ".yml"):
        count += 1
        try:
            list(yaml.safe_load_all(p.read_text(encoding="utf-8")))
        except yaml.YAMLError as exc:
            errors.append(f"{p.relative_to(ROOT)}: {exc}")
    for p in files(".json"):
        count += 1
        try:
            json.loads(p.read_text(encoding="utf-8"))
        except ValueError as exc:
            errors.append(f"{p.relative_to(ROOT)}: {exc}")
    for p in sorted((ROOT / "configs").glob("telos.*.yaml")):
        try:
            load_config(p, env={})
        except (ValueError, OSError) as exc:
            errors.append(f"{p.relative_to(ROOT)}: {exc}")
    for line in errors:
        print(line)
    print(f"configuration files: {count} parsed, {len(errors)} problem(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
