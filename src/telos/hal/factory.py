"""Construct the SDR back end that matches the configuration and the attached hardware."""

from __future__ import annotations

from pathlib import Path

from telos.config import Config, Mode
from telos.hal.base import DeviceNotFound, SdrDevice
from telos.hal.replay import ReplayDevice, ScenarioLayer
from telos.hal.rtltcp import RtlTcpDevice
from telos.hal.soapy import SoapyDevice
from telos.log import get_logger
from telos.safety import TxInterlock

log = get_logger("hal.factory")


def default_capture_path(cfg: Config) -> Path:
    return Path(cfg.data_dir) / "iq" / "scenario.sigmf-data"


def create_sdr(
    cfg: Config,
    interlock: TxInterlock,
    layer: ScenarioLayer | None = None,
    ppm_error=None,
    temperature=None,
) -> SdrDevice:
    dev = cfg.phy.device
    if cfg.mode is Mode.EMULATION or dev.driver == "replay":
        path = Path(dev.replay_path) if dev.replay_path else default_capture_path(cfg)
        return ReplayDevice(path, layer=layer, ppm_error=ppm_error or 0.0, temperature=temperature)
    if dev.driver == "rtltcp":
        return RtlTcpDevice(dev.rtltcp_host, dev.rtltcp_port)
    soapy = SoapyDevice(
        args=dev.soapy_args, tx_args=dev.tx_soapy_args, rx_channel=dev.rx_channel, interlock=interlock
    )
    if dev.driver == "soapy":
        return soapy
    # auto: prefer locally attached radios, then a network rtl_tcp server
    try:
        soapy.open()
        soapy.close()
        return soapy
    except DeviceNotFound as exc:
        log.info("no local SoapySDR device (%s); trying rtl_tcp %s:%s", exc, dev.rtltcp_host, dev.rtltcp_port)
    tcp = RtlTcpDevice(dev.rtltcp_host, dev.rtltcp_port)
    try:
        tcp.open()
        tcp.close()
        return tcp
    except DeviceNotFound as exc:
        raise DeviceNotFound(
            "no SDR found: attach a radio (run `telos detect-hw`), start `rtl_tcp` on a remote host, "
            "or switch to MODE=emulation"
        ) from exc
