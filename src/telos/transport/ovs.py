"""Open vSwitch data-plane back end: DSCP-classified flows steered through weighted ``select`` groups."""

from __future__ import annotations

from telos.net.packets import CLASS_NAMES
from telos.transport.controller import BackendError, Weights
from telos.transport.linuxtc import DSCP_BY_CLASS
from telos.transport.runner import CommandError, Runner, check_iface

OF = "OpenFlow13"


class OvsBackend:
    name = "ovs"

    def __init__(self, bridge: str, port_of: dict[str, int], runner: Runner) -> None:
        """``port_of`` maps path name -> OpenFlow port number on ``bridge``."""
        self.bridge = check_iface(bridge)
        self.port_of = port_of
        self.runner = runner
        self.group_ids = {c: i + 1 for i, c in enumerate(CLASS_NAMES)}
        self._groups_exist: set[str] = set()

    def group_spec(self, cls: str, row: dict[str, float]) -> str:
        buckets = [
            f"bucket=weight:{max(1, round(w * 100))},output:{self.port_of[p]}"
            for p, w in row.items()
            if w > 1e-6 and p in self.port_of
        ]
        if not buckets:
            raise BackendError(f"no usable path for class {cls!r}")
        return f"group_id={self.group_ids[cls]},type=select," + ",".join(buckets)

    def flow_specs(self) -> list[str]:
        specs = [
            f"priority=200,ip,ip_dscp={DSCP_BY_CLASS['voice']},actions=group:{self.group_ids['voice']}",
            f"priority=100,ip,ip_dscp={DSCP_BY_CLASS['interactive']},actions=group:{self.group_ids['interactive']}",
            f"priority=10,ip,actions=group:{self.group_ids['bulk']}",
        ]
        return specs

    def apply_weights(self, weights: Weights) -> None:
        r = self.runner
        try:
            for cls, row in weights.items():
                spec = self.group_spec(cls, row)
                verb = "mod-group" if cls in self._groups_exist else "add-group"
                r.run(["ovs-ofctl", "-O", OF, verb, self.bridge, spec])
                self._groups_exist.add(cls)
            for flow in self.flow_specs():
                r.run(["ovs-ofctl", "-O", OF, "add-flow", self.bridge, flow])
        except (CommandError, KeyError, ValueError) as exc:
            raise BackendError(str(exc)) from exc
