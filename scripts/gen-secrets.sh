#!/usr/bin/env bash
# Create the API bearer token used by the compose stack (kept out of git).
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p secrets
if [[ ! -s secrets/telos_api_token ]]; then
  (umask 077; head -c 24 /dev/urandom | base64 | tr -d '/+=\n' > secrets/telos_api_token)
  echo "created secrets/telos_api_token"
else
  echo "secrets/telos_api_token already exists"
fi
chmod 0644 secrets/telos_api_token   # readable by the non-root container user; the directory itself is git-ignored
