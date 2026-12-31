#!/usr/bin/env bash
# Safe lab data plane for hardware mode: two network namespaces joined by two veth pairs.
#
#   ns telos-a (site A, traffic source, TELOS programs tc/nft/ip here)         ns telos-b (site B, sink)
#     veth-a 10.99.1.1/30  ================ path A (RF-driven netem) ================  veth-a-p 10.99.1.2/30
#     veth-b 10.99.2.1/30  ================ path B (backup)          ================  veth-b-p 10.99.2.2/30
#                                                                                      lo 10.99.9.1/32 (sink address)
#
# Usage: sudo deploy/netns/setup-lab-netns.sh up|down|status
set -euo pipefail

NS_A=${NS_A:-telos-a}
NS_B=${NS_B:-telos-b}

need_root() {
  [[ $EUID -eq 0 ]] || { echo "error: run as root (sudo)" >&2; exit 1; }
}

up() {
  need_root
  if ip netns list | grep -qw "$NS_A"; then
    echo "namespaces already exist (run 'down' first to rebuild)"
    return 0
  fi
  ip netns add "$NS_A"
  ip netns add "$NS_B"
  local spec tag net
  for spec in "a:1" "b:2"; do
    tag=${spec%%:*}
    net=${spec##*:}
    ip link add "veth-${tag}" netns "$NS_A" type veth peer name "veth-${tag}-p" netns "$NS_B"
    ip -n "$NS_A" addr add "10.99.${net}.1/30" dev "veth-${tag}"
    ip -n "$NS_A" link set "veth-${tag}" up
    ip -n "$NS_B" addr add "10.99.${net}.2/30" dev "veth-${tag}-p"
    ip -n "$NS_B" link set "veth-${tag}-p" up
  done
  ip -n "$NS_A" link set lo up
  ip -n "$NS_B" link set lo up
  ip -n "$NS_B" addr add 10.99.9.1/32 dev lo
  ip netns exec "$NS_A" sysctl -qw net.ipv4.fib_multipath_hash_policy=1
  ip netns exec "$NS_A" sysctl -qw net.ipv4.conf.all.rp_filter=0
  ip netns exec "$NS_B" sysctl -qw net.ipv4.conf.all.rp_filter=0
  ip -n "$NS_A" route add 10.99.9.1/32 via 10.99.1.2 dev veth-a   # unmarked traffic; TELOS installs per-class tables
  if ip netns exec "$NS_A" tc qdisc add dev veth-a root netem delay 1ms 2>/dev/null; then
    ip netns exec "$NS_A" tc qdisc del dev veth-a root
  else
    echo "warning: this kernel has no sch_netem; RF-driven shaping (transport.linux.use_netem) will not work" >&2
  fi
  echo "lab ready: ns $NS_A <-> ns $NS_B over veth-a (10.99.1.0/30) and veth-b (10.99.2.0/30); sink 10.99.9.1"
  echo "try:  sudo ip netns exec $NS_A ping -c 3 -I veth-a 10.99.1.2"
}

down() {
  need_root
  ip netns del "$NS_A" 2>/dev/null || true
  ip netns del "$NS_B" 2>/dev/null || true
  echo "lab removed"
}

status() {
  if ! ip netns list | grep -qw "$NS_A"; then
    echo "lab is down"
    return 0
  fi
  ip -n "$NS_A" -br addr
  ip -n "$NS_B" -br addr
  ip netns exec "$NS_A" ip rule show
  ip netns exec "$NS_A" tc -s qdisc show 2>/dev/null || true
}

case "${1:-status}" in
  up) up ;;
  down) down ;;
  status) status ;;
  *) echo "usage: $0 up|down|status" >&2; exit 2 ;;
esac
