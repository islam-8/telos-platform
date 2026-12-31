#!/usr/bin/env bash
# Hardware mode, native (recommended for USB radios): detect, then run against configs/telos.hardware.yaml.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ -d .venv ]] || scripts/bootstrap.sh
# shellcheck disable=SC1091
source .venv/bin/activate
telos detect-hw
echo
echo "Starting TELOS in hardware mode (receive-only unless tx.enabled and TELOS_ALLOW_TX=1 are both set)."
exec telos run --mode hardware --config "${TELOS_CONFIG:-configs/telos.hardware.yaml}" "$@"
