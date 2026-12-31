#!/usr/bin/env bash
# Static analysis and quality audit. Every accepted exception is documented in docs/testing-and-quality.md.
# Usage: qa/audit.sh            # full audit (pip-audit needs network access)
#        qa/audit.sh --offline  # skip the dependency vulnerability lookup
set -euo pipefail
cd "$(dirname "$0")/.."
offline=0
[[ "${1:-}" == "--offline" ]] && offline=1
failures=()
step() {
  local name="$1"
  shift
  printf '\n== %s\n' "$name"
  if "$@"; then echo "PASS  $name"; else
    echo "FAIL  $name"
    failures+=("$name")
  fi
}
no_stubs() {
  ! grep -rnE 'TODO|FIXME|XXX|HACK|NotImplementedError|raise NotImplemented' \
    --include='*.py' --include='*.sh' --include='*.yaml' --include='*.yml' --include='*.cpp' --include='*.ino' \
    src tests scripts deploy configs firmware
}
no_empty_dirs() {
  local found
  found=$(find . -type d -empty -not -path './.git*' -not -path '*/__pycache__*' -not -path '*cache*')
  [[ -z "$found" ]] || { echo "$found"; return 1; }
}
step "ruff (lint)" ruff check src tests qa
step "mypy (types)" mypy src qa
step "bandit (security)" bandit -q -r src qa -ll
step "bandit (all severities, application code)" bandit -q -r src
step "vulture (dead code)" vulture
step "complexity (no function of rank E or F)" bash -c '[[ -z "$(radon cc src -n E -s)" ]] || { radon cc src -n E -s; exit 1; }'
step "shellcheck" bash -c 'shellcheck scripts/*.sh qa/*.sh deploy/netns/*.sh deploy/docker/entrypoint.sh'
step "byte-compile" python -m compileall -q src tests qa
step "YAML, JSON and TELOS configurations" python qa/config_check.py
step "documentation links" python qa/docs_check.py
step "no TODO / stub markers" no_stubs
step "no empty directories" no_empty_dirs
if ((offline)); then
  echo "SKIP  pip-audit (offline)"
else
  step "pip-audit (known vulnerabilities in pinned runtime dependencies)" pip-audit --progress-spinner off --disable-pip --no-deps -r requirements/lock-py312.txt
fi
printf '\n'
if ((${#failures[@]})); then
  printf 'AUDIT FAILED: %s\n' "${failures[*]}"
  exit 1
fi
echo "AUDIT PASSED"
