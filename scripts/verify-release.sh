#!/usr/bin/env bash
# Release gate: lint, types, tests and the closed-loop acceptance run from a clean environment.
# Usage: scripts/verify-release.sh [archive.zip|archive.tar.gz]   (default: the current checkout)
set -euo pipefail
src=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

if [[ $# -ge 1 ]]; then
  case "$1" in
    *.zip) unzip -q "$1" -d "$work" ;;
    *) tar -xzf "$1" -C "$work" ;;
  esac
  root=$(find "$work" -maxdepth 2 -name pyproject.toml -printf '%h\n' | head -n1)
else
  root="$src"
fi
cd "$root"

python3 -m venv "$work/venv"
# shellcheck disable=SC1091
source "$work/venv/bin/activate"
pip install --quiet --upgrade pip
if [[ -f requirements/lock-dev-py312.txt ]] && python -c 'import sys; sys.exit(0 if sys.version_info[:2]==(3,12) else 1)'; then
  pip install --quiet -r requirements/lock-dev-py312.txt
  pip install --quiet --no-deps -e .
else
  pip install --quiet -e ".[dev]"
fi

echo "== ruff";   ruff check src tests
echo "== mypy";   mypy src
echo "== shell";  for f in scripts/*.sh deploy/netns/*.sh deploy/docker/entrypoint.sh; do bash -n "$f"; done
if command -v shellcheck >/dev/null; then shellcheck scripts/*.sh deploy/netns/*.sh deploy/docker/entrypoint.sh; fi
echo "== pytest"; pytest -q -m "not netns"
echo "== acceptance"; telos verify --quick
echo "release gate passed"
