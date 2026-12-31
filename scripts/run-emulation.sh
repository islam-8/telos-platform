#!/usr/bin/env bash
# One command to see the platform working with no hardware: Docker stack if available, native run otherwise.
set -euo pipefail
cd "$(dirname "$0")/.."
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1 && [[ "${NATIVE:-0}" != 1 ]]; then
  scripts/gen-secrets.sh
  exec docker compose --env-file env/emulation.env --profile emulation up --build
fi
echo "Docker not available (or NATIVE=1): running natively."
[[ -d .venv ]] || scripts/bootstrap.sh
# shellcheck disable=SC1091
source .venv/bin/activate
exec telos run --mode emulation "$@"
