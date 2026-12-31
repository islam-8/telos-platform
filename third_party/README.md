# Third-party components (git submodules)

TELOS does not copy third-party source into this repository. The components that are not available as packages are pinned
git submodules; their code stays under its own licence and is only built or executed as a separate program.

| Path | Upstream | Pinned version | Commit | Licence | Used for |
|------|----------|----------------|--------|---------|----------|
| `third_party/SoapyPlutoSDR` | https://github.com/pothosware/SoapyPlutoSDR | `soapy-plutosdr-0.2.4` | `0046115838a3c024e5f5869701c45a8d85060d6e` | LGPL-2.1 | ADALM-PLUTO driver for SoapySDR (hardware mode) |
| `third_party/UERANSIM` | https://github.com/aligungr/UERANSIM | `v3.2.8` | `ca1a66fffe282767bb08618af9f848e3b68ea47b` | AGPL-3.0 | 5G gNB/UE simulator for the reference lab |
| `third_party/srsRAN_Project` | https://github.com/srsran/srsRAN_Project | `release_25_10` | `d2f4b70dda8e2c557d5b05a0ac5f92dbddda19bc` | AGPL-3.0 | 5G core (Open5GS) docker setup for the reference lab |

```bash
git submodule update --init third_party/SoapyPlutoSDR                       # PlutoSDR support
git submodule update --init third_party/UERANSIM third_party/srsRAN_Project  # 5G lab
```

The submodules are optional: the platform, its tests and emulation mode do not need them.
See `../THIRD_PARTY_LICENSES.md` for the licence audit of every dependency.
