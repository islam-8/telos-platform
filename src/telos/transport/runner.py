"""Command execution for kernel/OVS programming: list-form only (never a shell), validated, recordable.

External commands are started with fixed argument vectors and never through a shell (see docs/testing-and-quality.md).
"""

from __future__ import annotations

import re
import subprocess  # nosec B404
from dataclasses import dataclass, field

from telos.log import get_logger

log = get_logger("transport.runner")
IFACE_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,32}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/=,+%@-]{1,256}$")
# the only token that may carry spaces, braces and a semicolon: an nftables base-chain definition
NFT_CHAIN_RE = re.compile(r"^\{ type (filter|route) hook (prerouting|output|forward|input|postrouting) priority -?[0-9]+ ; \}$")


class CommandError(RuntimeError):
    def __init__(self, args: list[str], rc: int, err: str) -> None:
        super().__init__(f"{' '.join(args)} -> rc={rc}: {err.strip()}")
        self.args_list, self.rc, self.err = args, rc, err


@dataclass
class Result:
    rc: int
    out: str = ""
    err: str = ""


@dataclass
class Runner:
    """Executes ``argv`` lists. With ``dry_run`` nothing is executed; ``history`` records every call."""

    dry_run: bool = False
    timeout_s: float = 10.0
    prefix: list[str] = field(default_factory=list)  # e.g. ['ip', 'netns', 'exec', 'telos-a']
    history: list[list[str]] = field(default_factory=list)
    responses: dict[tuple[str, ...], Result] = field(default_factory=dict)  # canned results (tests)

    def run(self, argv: list[str], check: bool = True) -> Result:
        for a in argv:
            if not isinstance(a, str) or not (TOKEN_RE.match(a) or NFT_CHAIN_RE.match(a)):
                raise ValueError(f"refusing argument {a!r}")
        self.history.append(list(argv))
        key = tuple(argv)
        argv = [*self.prefix, *argv]
        if key in self.responses:
            res = self.responses[key]
        elif self.dry_run:
            res = Result(0)
        else:
            try:
                # no shell; arguments are fixed or validated
                cp = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout_s, check=False)  # nosec B603
            except FileNotFoundError as exc:
                raise CommandError(argv, 127, f"{argv[0]}: command not found") from exc
            except subprocess.TimeoutExpired as exc:
                raise CommandError(argv, 124, "timed out") from exc
            res = Result(cp.returncode, cp.stdout, cp.stderr)
        if check and res.rc != 0:
            raise CommandError(argv, res.rc, res.err)
        return res


def check_iface(name: str) -> str:
    if not IFACE_RE.match(name):
        raise ValueError(f"invalid interface name {name!r}")
    return name
