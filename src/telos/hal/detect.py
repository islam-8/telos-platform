"""Hardware auto-detection: SDRs, embedded boards, serial adapters and network interfaces.

All scanners take their filesystem roots as arguments so they can be exercised against a fake
sysfs tree in tests. Nothing here needs root privileges.
"""

from __future__ import annotations

import glob
import grp
import importlib
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# (vendor, product) -> (category, name, family, soapy_driver, tx_capable)
KNOWN_USB: dict[tuple[str, str], tuple[str, str, str, str | None, bool]] = {
    ("0bda", "2832"): ("sdr", "RTL-SDR (RTL2832U)", "rtlsdr", "rtlsdr", False),
    ("0bda", "2838"): ("sdr", "RTL-SDR (RTL2838UHIDIR)", "rtlsdr", "rtlsdr", False),
    ("1d50", "6089"): ("sdr", "HackRF One", "hackrf", "hackrf", True),
    ("1d50", "604b"): ("sdr", "HackRF Jawbreaker", "hackrf", "hackrf", True),
    ("0456", "b673"): ("sdr", "ADALM-PLUTO (PlutoSDR)", "plutosdr", "plutosdr", True),
    ("2500", "0020"): ("sdr", "Ettus USRP B2xx", "uhd", "uhd", True),
    ("2500", "0021"): ("sdr", "Ettus USRP B2xx", "uhd", "uhd", True),
    ("2500", "0022"): ("sdr", "Ettus USRP B2xx mini", "uhd", "uhd", True),
    ("3923", "7813"): ("sdr", "National Instruments USRP-29xx", "uhd", "uhd", True),
    ("3923", "7814"): ("sdr", "National Instruments USRP-29xx", "uhd", "uhd", True),
    ("1d50", "60a1"): ("sdr", "Airspy", "airspy", "airspy", False),
    ("1d50", "6108"): ("sdr", "LimeSDR USB", "lime", "lime", True),
    ("2cf0", "5246"): ("sdr", "Nuand bladeRF", "bladerf", "bladerf", True),
    ("10c4", "ea60"): ("embedded", "Silicon Labs CP210x UART bridge (ESP32/ESP8266 boards)", "esp32", None, False),
    ("1a86", "7523"): ("embedded", "WCH CH340 UART bridge (ESP32/Arduino clones)", "esp32", None, False),
    ("0403", "6001"): ("embedded", "FTDI FT232R UART", "uart", None, False),
    ("0403", "6015"): ("embedded", "FTDI FT231X UART", "uart", None, False),
    ("303a", "1001"): ("embedded", "Espressif USB serial/JTAG (ESP32-S3/C3)", "esp32", None, False),
    ("0483", "374b"): ("embedded", "ST-LINK/V2-1 (STM32 Nucleo)", "stm32", None, False),
    ("0483", "3748"): ("embedded", "ST-LINK/V2", "stm32", None, False),
    ("0483", "374e"): ("embedded", "ST-LINK/V3", "stm32", None, False),
    ("0483", "5740"): ("embedded", "STM32 virtual COM port", "stm32", None, False),
    ("2e8a", "0005"): ("embedded", "Raspberry Pi Pico (USB CDC)", "rp2040", None, False),
}
SDR_VENDORS = {"0bda", "1d50", "0456", "2500", "3923", "2cf0"}


@dataclass
class DetectedDevice:
    category: str
    family: str
    name: str
    vid: str | None = None
    pid: str | None = None
    serial: str | None = None
    path: str | None = None
    tx_capable: bool = False
    soapy_driver: str | None = None
    usb_speed_mbps: int | None = None
    source: str = "usb"
    notes: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HardwareReport:
    devices: list[DetectedDevice]
    warnings: list[str]
    soapy_available: bool
    recommended_mode: str

    @property
    def sdrs(self) -> list[DetectedDevice]:
        return [d for d in self.devices if d.category == "sdr"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "recommended_mode": self.recommended_mode,
            "soapy_available": self.soapy_available,
            "warnings": self.warnings,
            "devices": [d.to_dict() for d in self.devices],
        }


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


# ----------------------------------------------------------------------------- USB
def scan_usb(sysfs_root: str | Path = "/sys/bus/usb/devices") -> list[DetectedDevice]:
    root = Path(sysfs_root)
    out: list[DetectedDevice] = []
    if not root.is_dir():
        return out
    for entry in sorted(root.iterdir()):
        if ":" in entry.name:  # interface nodes
            continue
        vid, pid = _read(entry / "idVendor"), _read(entry / "idProduct")
        if not vid or not pid:
            continue
        vid, pid = vid.lower(), pid.lower()
        known = KNOWN_USB.get((vid, pid))
        if known is None:
            continue
        category, name, family, driver, tx = known
        speed = _read(entry / "speed")
        dev = DetectedDevice(
            category=category,
            family=family,
            name=name,
            vid=vid,
            pid=pid,
            serial=_read(entry / "serial"),
            path=str(entry),
            tx_capable=tx,
            soapy_driver=driver,
            usb_speed_mbps=int(float(speed)) if speed and speed.replace(".", "", 1).isdigit() else None,
            details={
                "manufacturer": _read(entry / "manufacturer"),
                "product": _read(entry / "product"),
                "bus": _read(entry / "busnum"),
                "dev": _read(entry / "devnum"),
            },
        )
        if category == "sdr" and dev.usb_speed_mbps is not None and dev.usb_speed_mbps < 480:
            dev.notes.append("enumerated at USB 1.1 speed; use a USB 2.0/3.0 port or a powered hub")
        out.append(dev)
    return out


# ----------------------------------------------------------------------------- serial
def scan_serial(dev_root: str | Path = "/dev") -> list[DetectedDevice]:
    root = Path(dev_root)
    out: list[DetectedDevice] = []
    by_id: dict[str, str] = {}
    byid_dir = root / "serial" / "by-id"
    if byid_dir.is_dir():
        for link in byid_dir.iterdir():
            try:
                by_id[str(link.resolve())] = link.name
            except OSError:
                continue
    for pattern in ("ttyUSB*", "ttyACM*"):
        for p in sorted(glob.glob(str(root / pattern))):
            name = by_id.get(str(Path(p).resolve()), Path(p).name)
            out.append(
                DetectedDevice(
                    category="serial", family="uart", name=name, path=p, source="dev",
                    notes=["candidate for nodes.serial_ports (STM32/Arduino/Pico telemetry)"],
                )
            )
    return out


# ----------------------------------------------------------------------------- network interfaces
def scan_nics(sys_class_net: str | Path = "/sys/class/net") -> list[DetectedDevice]:
    root = Path(sys_class_net)
    out: list[DetectedDevice] = []
    if not root.is_dir():
        return out
    for nic in sorted(root.iterdir()):
        real = os.path.realpath(nic)
        virtual = "/virtual/" in real
        drv_link = nic / "device" / "driver"
        driver = os.path.basename(os.path.realpath(drv_link)) if drv_link.exists() else None
        speed = _read(nic / "speed")
        dev = DetectedDevice(
            category="nic",
            family="wireless" if (nic / "wireless").is_dir() or (nic / "phy80211").exists() else "ethernet",
            name=nic.name,
            path=str(nic),
            source="sysfs",
            details={
                "operstate": _read(nic / "operstate"),
                "mac": _read(nic / "address"),
                "mtu": _read(nic / "mtu"),
                "speed_mbps": int(speed) if speed and speed.lstrip("-").isdigit() and int(speed) > 0 else None,
                "driver": driver,
                "virtual": virtual,
            },
        )
        if nic.name == "lo":
            dev.notes.append("loopback: useful for replay/lab only")
        out.append(dev)
    return out


# ----------------------------------------------------------------------------- SoapySDR
def scan_soapy(module: Any = None) -> tuple[bool, list[DetectedDevice]]:
    """Return (bindings importable, devices reported by SoapySDR)."""
    try:
        mod = module or importlib.import_module("SoapySDR")
    except ImportError:
        return False, []
    out: list[DetectedDevice] = []
    try:
        results = [dict(r) for r in mod.Device.enumerate()]
    except Exception as exc:  # driver plug-ins can raise on broken installs
        return True, [DetectedDevice("sdr", "soapy", "SoapySDR enumeration failed", source="soapy", notes=[str(exc)])]
    for r in results:
        drv = r.get("driver", "")
        if drv in {"audio", "remote"}:
            continue
        out.append(
            DetectedDevice(
                category="sdr",
                family=drv,
                name=str(r.get("label", drv)),
                serial=r.get("serial"),
                path=",".join(f"{k}={v}" for k, v in r.items()),
                tx_capable=drv in {"hackrf", "plutosdr", "uhd", "lime", "bladerf"},
                soapy_driver=drv,
                source="soapy",
            )
        )
    return True, out


# ----------------------------------------------------------------------------- environment checks
def check_environment(
    sdrs: list[DetectedDevice],
    soapy_ok: bool,
    proc_modules: str | Path = "/proc/modules",
    udev_dirs: tuple[str, ...] = ("/etc/udev/rules.d", "/lib/udev/rules.d", "/usr/lib/udev/rules.d"),
    euid: int | None = None,
    group_names: list[str] | None = None,
) -> list[str]:
    warnings: list[str] = []
    mods = _read(Path(proc_modules)) or ""
    if any(d.family == "rtlsdr" for d in sdrs) and "dvb_usb_rtl28xxu" in mods:
        warnings.append(
            "RTL-SDR present but the kernel DVB driver (dvb_usb_rtl28xxu) is loaded and will claim the dongle: "
            "blacklist it (see docs/hardware/setup-and-calibration.md, section 'RTL-SDR kernel driver')"
        )
    if sdrs and not soapy_ok:
        warnings.append(
            "SDR hardware detected but the SoapySDR Python bindings are missing: "
            "apt install python3-soapysdr soapysdr-tools (plus the soapysdr-module-* packages for your radios)"
        )
    euid = os.geteuid() if euid is None else euid
    if group_names is None:
        group_names = [grp.getgrgid(g).gr_name for g in os.getgroups() if _gid_exists(g)]
    if sdrs and euid != 0 and "plugdev" not in group_names:
        rule_text = ""
        for d in udev_dirs:
            for f in glob.glob(os.path.join(d, "*.rules")):
                if any(k in os.path.basename(f).lower() for k in ("rtl", "hackrf", "uhd", "telos", "sdr")):
                    rule_text += (_read(Path(f)) or "").lower()
        if not any((d.vid or "") in rule_text for d in sdrs):
            warnings.append(
                "no udev rule found for the detected SDR and the user is not in 'plugdev': "
                "install deploy/udev/99-telos-sdr.rules and re-plug the device"
            )
    return warnings


def _gid_exists(gid: int) -> bool:
    try:
        grp.getgrgid(gid)
        return True
    except KeyError:
        return False


def detect_all(
    sysfs_usb: str | Path = "/sys/bus/usb/devices",
    dev_root: str | Path = "/dev",
    sys_class_net: str | Path = "/sys/class/net",
    proc_modules: str | Path = "/proc/modules",
    soapy_module: Any = None,
    **env_kwargs: Any,
) -> HardwareReport:
    usb = scan_usb(sysfs_usb)
    soapy_ok, soapy_devs = scan_soapy(soapy_module)
    serial = scan_serial(dev_root)
    nics = scan_nics(sys_class_net)

    # merge: USB sightings are enriched by SoapySDR enumeration (same radio seen twice)
    devices = list(usb)
    merged: set[int] = set()
    for sd in soapy_devs:
        free = [u for u in usb if u.soapy_driver == sd.soapy_driver and id(u) not in merged]
        # the same radio is seen twice: prefer a serial match, otherwise pair the next unpaired USB entry of that family
        match = next((u for u in free if sd.serial and u.serial == sd.serial), free[0] if free else None)
        if match is not None:
            merged.add(id(match))
            match.details["soapy_args"] = sd.path
            match.notes.append("visible to SoapySDR")
        else:
            devices.append(sd)
    devices += serial + nics
    sdrs = [d for d in devices if d.category == "sdr"]
    warnings = check_environment(sdrs, soapy_ok, proc_modules=proc_modules, **env_kwargs)
    return HardwareReport(
        devices=devices,
        warnings=warnings,
        soapy_available=soapy_ok,
        recommended_mode="hardware" if sdrs else "emulation",
    )
