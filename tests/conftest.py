from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from telos.config import Config
from telos.sim.datasets import ensure_data


@pytest.fixture(scope="session")
def data_dir(tmp_path_factory: pytest.TempPathFactory) -> str:
    """Emulation data set (short capture + PCAP), generated once per test session."""
    d = str(tmp_path_factory.mktemp("telos-data"))
    ensure_data(Config(data_dir=d, scenario={"capture_s": 4.0}))
    return d


@pytest.fixture()
def emu_cfg(data_dir: str) -> Config:
    return Config(data_dir=data_dir, scenario={"capture_s": 4.0, "name": "quiet"}, phy={"probe": {"frames_per_tick": 2}})
