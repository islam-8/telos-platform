# syntax=docker/dockerfile:1.7
# TELOS container image. Two flavours, selected with --build-arg FLAVOR:
#   slim (default)  Python 3.12 / Debian 12: emulation mode, observability, kernel data-plane tools (tc, nft, ip, OVS client)
#   hw              Ubuntu 24.04 + SoapySDR with RTL-SDR/HackRF/UHD modules; SoapyPlutoSDR is built from the pinned submodule
#                   (no Ubuntu package exists for it) -> run `git submodule update --init third_party/SoapyPlutoSDR` first
ARG FLAVOR=slim

# ------------------------------------------------------------------------------------------------ slim base
FROM python:3.12-slim-bookworm AS base-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends iproute2 iputils-ping nftables openvswitch-common ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && python -m venv /opt/venv

# ------------------------------------------------------------------------------------------------ SoapyPlutoSDR (hw flavour only)
FROM ubuntu:24.04 AS soapy-pluto
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential cmake pkg-config libsoapysdr-dev libiio-dev libad9361-dev ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY third_party/SoapyPlutoSDR /src/SoapyPlutoSDR
RUN test -f /src/SoapyPlutoSDR/CMakeLists.txt || { echo "ERROR: run 'git submodule update --init third_party/SoapyPlutoSDR' before building the hw image" >&2; exit 1; } \
 && cmake -S /src/SoapyPlutoSDR -B /build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr \
 && cmake --build /build -j"$(nproc)" \
 && DESTDIR=/out cmake --install /build

# ------------------------------------------------------------------------------------------------ hw base
FROM ubuntu:24.04 AS base-hw
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-venv python3-pip python3-soapysdr soapysdr-tools \
      soapysdr-module-rtlsdr soapysdr-module-hackrf soapysdr-module-uhd rtl-sdr hackrf uhd-host \
      libiio0 libiio-utils libad9361-0 usbutils \
      iproute2 iputils-ping nftables openvswitch-common ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=soapy-pluto /out/usr/ /usr/
# system site packages expose the distribution's SoapySDR Python bindings inside the venv
RUN python3 -m venv --system-site-packages /opt/venv

# ------------------------------------------------------------------------------------------------ runtime
FROM base-${FLAVOR} AS runtime
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements/lock-py312.txt requirements/lock-py312.txt
RUN pip install -r requirements/lock-py312.txt
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-deps .
COPY configs ./configs
COPY deploy/docker/entrypoint.sh /usr/local/bin/telos-entrypoint
RUN chmod +x /usr/local/bin/telos-entrypoint \
 && mkdir -p /app/data /app/logs /app/calibration \
 && groupadd -r telos && useradd -r -g telos -u 10001 telos \
 && chown -R telos:telos /app
USER telos
LABEL org.opencontainers.image.title="TELOS" \
      org.opencontainers.image.description="Closed-loop telecom intelligence platform (RF/DSP, RAN, SDN transport, observability, AI)" \
      org.opencontainers.image.licenses="MIT"
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"
ENTRYPOINT ["telos-entrypoint"]
CMD ["run"]
