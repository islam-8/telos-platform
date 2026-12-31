#!/usr/bin/env bash
# Record real TCP/IP traffic from the Linux kernel stack (HTTP downloads of several sizes over a 1500-byte-MTU loopback)
# into data/pcap/reference/loopback_http.pcap. The capture contains genuine handshakes, windowing, ACK clocking and teardown;
# replay it with  traffic.source: pcap / traffic.pcap_paths: [data/pcap/reference/loopback_http.pcap].
# Usage: sudo scripts/record-reference-traffic.sh
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "error: run with sudo (raw capture + loopback MTU)" >&2; exit 1; }
cd "$(dirname "$0")/.."
command -v tcpdump >/dev/null || { echo "error: tcpdump is required" >&2; exit 1; }
command -v curl >/dev/null || { echo "error: curl is required" >&2; exit 1; }
command -v ethtool >/dev/null || { echo "error: ethtool is required (segmentation offloads must be off so frames are wire-sized)" >&2; exit 1; }

out=data/pcap/reference/loopback_http.pcap
mkdir -p "$(dirname "$out")"
work=$(mktemp -d)
mtu=$(cat /sys/class/net/lo/mtu)
cleanup() {
  ip link set dev lo mtu "$mtu" 2>/dev/null || true
  ethtool -K lo tso on gso on gro on >/dev/null 2>&1 || true
  kill "${srv:-}" "${dump:-}" 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT

head -c 20000 /dev/urandom > "$work/small.bin"
head -c 150000 /dev/urandom > "$work/medium.bin"
head -c 600000 /dev/urandom > "$work/large.bin"
ip link set dev lo mtu 1500
ethtool -K lo tso off gso off gro off lro off >/dev/null 2>&1 || true   # capture MTU-sized segments, not 64 kB GSO super-frames
python3 -m http.server 8765 --bind 127.0.0.1 --directory "$work" >/dev/null 2>&1 &
srv=$!
sleep 1
tcpdump -i lo -U -w "$out" "tcp port 8765" >/dev/null 2>&1 &
dump=$!
sleep 1
for round in 1 2 3; do
  pids=()
  curl -s -o /dev/null http://127.0.0.1:8765/large.bin & pids+=($!)
  curl -s -o /dev/null http://127.0.0.1:8765/medium.bin & pids+=($!)
  for _ in 1 2 3 4 5; do curl -s -o /dev/null http://127.0.0.1:8765/small.bin; done
  wait "${pids[@]}"          # only the downloads: the server and tcpdump keep running
  sleep "$round"
done
sleep 1
kill "$dump" 2>/dev/null || true
wait "$dump" 2>/dev/null || true
echo "wrote $out ($(du -h "$out" | cut -f1))"
