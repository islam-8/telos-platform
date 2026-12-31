#!/bin/sh
# Dispatch to the telos CLI for known sub-commands, otherwise run the given command (shell, python, ...).
set -eu
case "${1:-run}" in
  run|service|detect-hw|gen-data|calibrate|validate|record|verify|bench|dashboards|gen-bler|node-sim|edge-agent|config)
    exec telos "$@" ;;
  *)
    exec "$@" ;;
esac
