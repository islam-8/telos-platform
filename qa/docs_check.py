#!/usr/bin/env python3
"""Verify that every relative link and heading anchor in the Markdown documentation resolves."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
FENCE = re.compile(r"^```.*?^```", re.M | re.S)


def slug(heading: str) -> str:
    """GitHub-style anchor for a heading."""
    text = re.sub(r"[`*_]", "", heading.strip().lower())
    text = re.sub(r"[^\w\s-]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    body = FENCE.sub("", path.read_text(encoding="utf-8"))
    return {slug(m.group(1)) for m in re.finditer(r"^#{1,6}\s+(.+?)\s*$", body, re.M)}


def check(root: Path = ROOT) -> list[str]:
    problems = []
    for md in sorted(root.rglob("*.md")):
        if any(part.startswith(".") or part in ("venv", "node_modules") for part in md.relative_to(root).parts[:-1]):
            continue
        body = FENCE.sub("", md.read_text(encoding="utf-8"))
        for target in LINK.findall(body):
            if re.match(r"^[a-z]+:", target):
                continue  # external links are not fetched
            file_part, _, anchor = target.partition("#")
            dest = (md.parent / file_part).resolve() if file_part else md
            if not dest.exists():
                problems.append(f"{md.relative_to(root)}: broken link {target}")
            elif anchor and dest.suffix == ".md" and anchor not in anchors(dest):
                problems.append(f"{md.relative_to(root)}: missing anchor {target}")
    return problems


if __name__ == "__main__":
    found = check()
    for line in found:
        print(line)
    print(f"documentation links: {len(found)} problem(s)")
    sys.exit(1 if found else 0)
