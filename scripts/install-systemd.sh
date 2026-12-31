#!/usr/bin/env bash
# Install TELOS as a hardened systemd service on a field gateway (Raspberry Pi / x86). Usage: sudo scripts/install-systemd.sh
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "error: run with sudo" >&2; exit 1; }
REPO=$(cd "$(dirname "$0")/.." && pwd)

id telos >/dev/null 2>&1 || useradd --system --home /var/lib/telos --shell /usr/sbin/nologin telos
usermod -aG plugdev,dialout telos 2>/dev/null || true
install -d -o telos -g telos /var/lib/telos /var/log/telos /opt/telos
install -d /etc/telos

python3 -m venv --system-site-packages /opt/telos/venv       # system site packages: SoapySDR bindings
/opt/telos/venv/bin/pip install --quiet --upgrade pip
/opt/telos/venv/bin/pip install --quiet "$REPO"

sed -e 's#^data_dir:.*#data_dir: /var/lib/telos#' \
    -e 's#calibration/rx.json#/var/lib/telos/rx.json#' \
    -e 's#logs/tx_audit.jsonl#/var/log/telos/tx_audit.jsonl#' \
    "$REPO/configs/telos.hardware.yaml" > /etc/telos/telos.hardware.yaml
[[ -f /etc/telos/telos.env ]] || install -m 0600 /dev/null /etc/telos/telos.env
if ! grep -q '^TELOS_API_TOKEN=' /etc/telos/telos.env; then
  echo "TELOS_API_TOKEN=$(head -c 24 /dev/urandom | base64 | tr -d '/+=')" >> /etc/telos/telos.env
fi
install -m 0644 "$REPO/deploy/systemd/telos.service" /etc/systemd/system/telos.service
install -m 0644 "$REPO/deploy/systemd/telos-rtltcp.service" /etc/systemd/system/telos-rtltcp.service
install -m 0644 "$REPO/deploy/systemd/telos-edge-agent.service" /etc/systemd/system/telos-edge-agent.service
[[ -f /etc/telos/rtltcp.env ]] || install -m 0644 "$REPO/deploy/systemd/rtltcp.env" /etc/telos/rtltcp.env
[[ -f /etc/telos/edge-agent.env ]] || install -m 0644 "$REPO/deploy/systemd/edge-agent.env" /etc/telos/edge-agent.env
systemctl daemon-reload

echo "Installed. Review /etc/telos/telos.hardware.yaml (receive-only by default), then:"
echo "  sudo systemctl enable --now telos        # platform (hardware mode)"
echo "  sudo systemctl enable --now telos-rtltcp # only on a remote RTL-SDR field node"
echo "  sudo systemctl enable --now telos-edge-agent  # only on a Raspberry Pi node publishing host health"
echo "API token is in /etc/telos/telos.env (TELOS_API_TOKEN)."
