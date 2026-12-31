#!/usr/bin/env bash
# 5G reference lab: Open5GS 5GC (srsRAN Project docker build, pinned submodule) + UERANSIM gNB/UE (pinned submodule).
# The core's KPIs feed TELOS (path B). Needs Docker with the compose plugin and a Linux host with /dev/net/tun.
# Usage: scripts/5g-lab.sh up|down|status|ping
set -euo pipefail
cd "$(dirname "$0")/.."

SRS=third_party/srsRAN_Project/docker
CORE=(docker compose -p telos5g --env-file "$SRS/open5gs/open5gs.env" -f "$SRS/docker-compose.yml")
UE=(docker compose -p telos5g -f deploy/5g/docker-compose.ueransim.yml)

need_submodules() {
  for sm in third_party/srsRAN_Project third_party/UERANSIM; do
    if [[ -z "$(ls -A "$sm" 2>/dev/null)" ]]; then
      git submodule update --init --depth 1 "$sm"
    fi
  done
}

connect_telos() {
  local c
  for c in telos-prometheus-1 telos-telos-emulation-1; do
    if docker inspect "$c" >/dev/null 2>&1; then
      docker network connect telos5g_ran "$c" 2>/dev/null || true
    fi
  done
  printf '[{"targets": ["10.53.1.2:9091"], "labels": {"nf": "open5gs"}}]\n' > deploy/prometheus/file_sd/5g.json
}

case "${1:-status}" in
  up)
    need_submodules
    "${CORE[@]}" up -d --build 5gc
    "${UE[@]}" up -d --build
    connect_telos
    echo "5GC + gNB + UE started. Run TELOS against it with:"
    echo "  TELOS_CONFIG=/app/configs/telos.5g.yaml docker compose --env-file env/emulation.env --profile emulation up -d --force-recreate telos-emulation"
    echo "  scripts/5g-lab.sh ping    # traffic through the UE's PDU session"
    ;;
  down)
    "${UE[@]}" down 2>/dev/null || true
    "${CORE[@]}" down 2>/dev/null || true
    printf '[]\n' > deploy/prometheus/file_sd/5g.json
    ;;
  ping)
    docker exec telos5g-ue ping -I uesimtun0 -c 5 10.45.0.1
    ;;
  status)
    docker ps --filter "name=telos5g" --filter "name=open5gs" --format 'table {{.Names}}\t{{.Status}}'
    docker exec telos5g-ue nr-cli --dump 2>/dev/null || true
    ;;
  *)
    echo "usage: $0 up|down|status|ping" >&2
    exit 2
    ;;
esac
