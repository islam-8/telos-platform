#!/usr/bin/env bash
# Hardware drivers for Ubuntu / Zorin OS 22.04 and 24.04: SoapySDR + radio modules, udev rules, DVB blacklist, groups.
# SoapyPlutoSDR has no Ubuntu package and is built from the pinned git submodule. Usage: sudo scripts/install-drivers-ubuntu.sh
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "error: run with sudo" >&2; exit 1; }
REPO=$(cd "$(dirname "$0")/.." && pwd)
USER_NAME=${SUDO_USER:-}

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3-venv python3-pip git cmake build-essential pkg-config usbutils \
  python3-soapysdr soapysdr-tools libsoapysdr-dev \
  soapysdr-module-rtlsdr soapysdr-module-hackrf soapysdr-module-uhd \
  rtl-sdr hackrf uhd-host libiio-utils libiio-dev libad9361-dev \
  iproute2 iputils-ping nftables mosquitto-clients

install -m 0644 "$REPO/deploy/udev/99-telos-sdr.rules" /etc/udev/rules.d/99-telos-sdr.rules
install -m 0644 "$REPO/deploy/udev/blacklist-rtl-dvb.conf" /etc/modprobe.d/blacklist-rtl-dvb.conf
modprobe -r dvb_usb_rtl28xxu rtl2832 rtl2830 2>/dev/null || true
udevadm control --reload
udevadm trigger

groupadd -f plugdev
groupadd -f dialout
if [[ -n "$USER_NAME" ]]; then
  usermod -aG plugdev,dialout "$USER_NAME"
fi

if [[ ! -f "$REPO/third_party/SoapyPlutoSDR/CMakeLists.txt" ]]; then
  sudo -u "${USER_NAME:-root}" git -C "$REPO" submodule update --init --depth 1 third_party/SoapyPlutoSDR
fi
build=$(mktemp -d)
cmake -S "$REPO/third_party/SoapyPlutoSDR" -B "$build" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr
cmake --build "$build" -j"$(nproc)"
cmake --install "$build"
rm -rf "$build"

echo
echo "Drivers installed. Log out and in again (group membership), re-plug the radio, then verify:"
echo "  SoapySDRUtil --find   &&   telos detect-hw"
echo "USRP B2xx owners: sudo uhd_images_downloader   (FPGA images are downloaded on demand)"
