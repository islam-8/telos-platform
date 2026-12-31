# Third-party software and licences

TELOS is MIT-licensed (see `LICENSE`). Everything below is **consumed, never copied**: no third-party source file is vendored into this
repository. Each component enters through exactly one of four mechanisms, and every version is pinned.

| Mechanism | Where it is pinned | Used for |
|---|---|---|
| Python packages (pip) | `pyproject.toml` ranges, exact versions in `requirements/lock-py312.txt` and `lock-dev-py312.txt` | runtime libraries, test and lint tooling |
| Docker images | tags in `docker-compose.yml` and `deploy/docker/Dockerfile` | broker, metrics, alerting, dashboards, base images |
| Distribution packages (apt) | package names in `deploy/docker/Dockerfile` and `scripts/install-drivers-ubuntu.sh` (Ubuntu 22.04/24.04) | SDR drivers and SoapySDR modules |
| Git submodules | commit SHAs recorded in the repository tree (`.gitmodules` + gitlinks) | components that have no distribution package or that are built from source |

## Git submodules (pinned commits)

| Path | Upstream | Pinned to | Licence | Used by |
|---|---|---|---|---|
| `third_party/SoapyPlutoSDR` | https://github.com/pothosware/SoapyPlutoSDR | `soapy-plutosdr-0.2.4` = `0046115838a3c024e5f5869701c45a8d85060d6e` | LGPL-2.1 | hardware image / `install-drivers-ubuntu.sh`: SoapySDR module for the ADALM-PLUTO (no Ubuntu 24.04 package exists) |
| `third_party/UERANSIM` | https://github.com/aligungr/UERANSIM | `v3.2.8` = `ca1a66fffe282767bb08618af9f848e3b68ea47b` | AGPL-3.0 | 5G reference lab: gNB/UE simulator, built by `deploy/5g/Dockerfile.ueransim` |
| `third_party/srsRAN_Project` | https://github.com/srsran/srsRAN_Project | `release_25_10` = `d2f4b70dda8e2c557d5b05a0ac5f92dbddda19bc` | AGPL-3.0 | 5G reference lab: the project's own Docker build of an Open5GS 5G core (`docker/`) |

Initialise with `git submodule update --init` (or only the one you need). The 5G lab submodules are optional and are not needed for emulation or
hardware mode.

## Python runtime dependencies (exact versions in `requirements/lock-py312.txt`)

| Package | Pinned | Licence (SPDX) | Role |
|---|---|---|---|
| numpy | 2.5.5 | BSD-3-Clause | arrays and FFTs for all DSP |
| scipy | 1.18.1 | BSD-3-Clause | filters, resampling, correlation, curve fitting |
| scikit-learn | 1.9.1 | BSD-3-Clause | Isolation Forest in the anomaly ensemble |
| joblib, threadpoolctl | 1.6.0, 3.7.0 | BSD-3-Clause | scikit-learn dependencies |
| pydantic, pydantic-core | 2.14.4, 2.50.5 | MIT | typed configuration and event schemas |
| annotated-types, typing-extensions, typing-inspection | pinned | MIT, PSF-2.0, MIT | pydantic dependencies |
| fastapi | 0.165.2 | MIT | REST/WebSocket API |
| starlette | pinned | BSD-3-Clause | ASGI toolkit under FastAPI |
| uvicorn | 0.55.0 | BSD-3-Clause | ASGI server |
| websockets, httptools, uvloop, watchfiles, python-dotenv, h11, click | pinned | BSD-3-Clause / MIT / Apache-2.0 (uvloop dual) | uvicorn[standard] extras |
| anyio, idna, sniffio | pinned | MIT, BSD-3-Clause, MIT OR Apache-2.0 | async plumbing |
| prometheus-client | 0.26.0 | Apache-2.0 | metrics exposition |
| paho-mqtt | 2.2.0 | EPL-2.0 OR BSD-3-Clause (EDL-1.0) | MQTT client for the bridge and edge agents |
| PyYAML | 6.0.3 | MIT | configuration and alarm-rule files |
| pyserial | 3.5 | BSD-3-Clause | serial telemetry from MCU nodes |
| psutil | 7.2.2 | BSD-3-Clause | host health telemetry |

numpy and scipy wheels bundle OpenBLAS (BSD-3-Clause) and the GCC runtime libraries (GPL-3.0 with the GCC Runtime Library Exception); their own
licence files travel inside the wheels.

## Development and test tooling (`requirements/lock-dev-py312.txt`)

pytest (MIT), pytest-asyncio (Apache-2.0), pytest-timeout (MIT), httpx (BSD-3-Clause), httpcore (BSD-3-Clause), ruff (MIT), mypy (MIT),
mypy-extensions (MIT), types-PyYAML / types-psutil / types-pyserial (Apache-2.0). None is imported by the runtime package.

## Container images (tags pinned in `docker-compose.yml`)

| Image | Tag | Licence | Role |
|---|---|---|---|
| eclipse-mosquitto | 2.0.18 | EPL-2.0 OR EDL-1.0 | MQTT broker for node telemetry and event mirroring |
| prom/prometheus | v2.55.1 | Apache-2.0 | time-series store, alert rules |
| prom/alertmanager | v0.27.0 | Apache-2.0 | alert routing (webhook back into TELOS) |
| grafana/grafana | 11.3.0 | AGPL-3.0 | dashboards |
| python | 3.12-slim-bookworm | PSF-2.0 (Python), Debian packages under their own licences | `slim` image base |
| ubuntu | 24.04 / 22.04 | Ubuntu packages under their own licences | `hw` image base, UERANSIM build |

## Distribution packages for hardware mode (Ubuntu 22.04/24.04, `apt`)

| Package(s) | Upstream licence | Role |
|---|---|---|
| python3-soapysdr, soapysdr-tools, libsoapysdr-dev (SoapySDR) | BSL-1.0 | vendor-neutral SDR API used by `telos.hal.soapy` |
| soapysdr-module-rtlsdr (SoapyRTLSDR) | MIT | RTL-SDR support in SoapySDR |
| soapysdr-module-hackrf (SoapyHackRF) | MIT | HackRF support in SoapySDR |
| soapysdr-module-uhd (SoapyUHD), uhd-host | GPL-3.0 | USRP support in SoapySDR |
| rtl-sdr (librtlsdr, `rtl_tcp`, `rtl_test`) | GPL-2.0 | RTL-SDR driver and the network server our `rtl_tcp` client talks to |
| hackrf (libhackrf, `hackrf_info`) | GPL-2.0 | HackRF driver and tools |
| libiio-utils, libiio-dev, libad9361-dev | LGPL-2.1 | PlutoSDR transport used by SoapyPlutoSDR |
| iproute2, nftables, iputils-ping, openvswitch-common | GPL-2.0 and compatible | Linux data-plane programming and measurement (called as external programs) |

## 5G reference lab (optional)

Open5GS (AGPL-3.0) is built by the srsRAN Project's Docker setup; UERANSIM (AGPL-3.0) is built from its submodule. Both run as separate
containers and are reached only over the network (NGAP/GTP-U, Prometheus HTTP).

## Compatibility analysis

* **Our code is MIT; every Python dependency is permissive** (BSD-3-Clause, MIT, Apache-2.0, PSF-2.0, and the EPL-2.0/BSD-3 dual licence of paho-mqtt,
  which we take under BSD-3-Clause). Importing them into an MIT program imposes no copyleft obligation.
* **Copyleft components are never linked into TELOS.** GPL, LGPL and AGPL programs (rtl-sdr tools, UHD, iproute2, nftables, Open5GS, UERANSIM, srsRAN,
  Grafana) run as separate processes or containers and talk to TELOS through sockets, command lines or the plug-in boundary of SoapySDR. This is
  aggregation, not a derivative work. We chose a TCP `rtl_tcp` client (`telos.hal.rtltcp`, original code) rather than importing `pyrtlsdr` (GPL-3.0)
  for exactly this reason.
* **SoapySDR plug-in modules** are loaded at run time by the BSL-licensed SoapySDR library. Modules under GPL/LGPL stay separate works; the
  combination is assembled by the user's package manager, not distributed by this repository.
* **LGPL-2.1 (SoapyPlutoSDR, libiio):** built unmodified from the pinned submodule into the `hw` image. Anyone who *redistributes* that image must
  offer the corresponding source (the pinned submodule commit satisfies this) and keep the licence notices.
* **AGPL-3.0 (Grafana, Open5GS, UERANSIM, srsRAN):** the network-service clause concerns users who *modify* the program and let others interact with it.
  TELOS runs them unmodified. If you modify them, publish your changes.
* **No binaries are redistributed by this repository.** Images and drivers are fetched from their upstream registries and package archives by the
  user's tools at build time.
* Hardware firmware blobs (for example USRP FPGA images fetched by `uhd_images_downloader`) are licensed by their vendors and are not part of this repository.

*Licence identifiers were checked against each upstream repository's licence file and the installed Python package metadata when this release was
prepared; consult the upstream project for the authoritative text.*
