#!/usr/bin/env bash
# Native install: virtual environment + TELOS + the emulation data set, then a quick self-check.
set -euo pipefail
cd "$(dirname "$0")/.."

PY=${PYTHON:-python3}
VENV=${VENV:-.venv}
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { echo "error: Python 3.10+ is required" >&2; exit 1; }

"$PY" -m venv "$VENV"
# shellcheck disable=SC1091
source "$VENV/bin/activate"
python -m pip install --quiet --upgrade pip

if python -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)' && [[ -f requirements/lock-dev-py312.txt ]]; then
  pip install --quiet -r requirements/lock-dev-py312.txt   # exact, tested versions
  pip install --quiet --no-deps -e .
else
  pip install --quiet -e ".[dev]"
fi

telos gen-data
telos run --stepped 15 --scenario quiet
echo
echo "Ready. Activate with:  source $VENV/bin/activate"
echo "  telos run                      # console on http://127.0.0.1:8080/ (emulation mode)"
echo "  telos verify                   # closed-loop acceptance tests"
echo "  telos detect-hw                # what hardware is attached?"
