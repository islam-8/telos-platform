#!/usr/bin/env python3
"""Mutation testing for TELOS: inject small faults into the source and check that the tests notice.

For each target module the tool parses the file, enumerates mutation sites (flipped comparisons, swapped arithmetic and
boolean operators, removed ``not``, negated ``if`` conditions, changed constants, dropped ``raise``/``continue``/``break``,
``return value`` replaced by ``return None``), applies them one at a time to a *copy* of the package and runs that module's
focused tests against the copy. A mutant is **killed** if the tests fail (or time out) and **survives** if they pass.

A survivor is either a gap in the tests (add a test) or an equivalent mutant (no observable difference); equivalents are
recorded with a justification in ``qa/mutation_exceptions.json``. The run fails if any unexplained survivor remains below
the required score. The source tree is never modified.

Usage::

    python qa/mutation_test.py                         # all targets, sampled mutants
    python qa/mutation_test.py --only safety --all     # every mutant of one module
    python qa/mutation_test.py --list                  # show the targets and site counts
"""

from __future__ import annotations

import argparse
import ast
import copy
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "telos"
EXCEPTIONS = ROOT / "qa" / "mutation_exceptions.json"


@dataclass(frozen=True)
class Target:
    name: str
    path: str  # relative to src/telos
    tests: tuple[str, ...]  # pytest arguments, relative to the repository root
    keyword: str = ""


TARGETS: tuple[Target, ...] = (
    Target("safety", "safety.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_core.py", "tests/fault/test_protocol_faults.py", "tests/recovery/test_recovery.py"),
           "interlock or kill or audit or duty or restart or nonsensical"),
    Target("topics", "bus/topics.py", ("tests/unit/test_core.py", "tests/fuzz/test_fuzz.py"), "topic or event or parse or bus"),
    Target("plan", "plan.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_core.py", "tests/unit/test_dsp_phy.py"), "plan or channel"),
    Target("fec", "dsp/fec.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_dsp_phy.py", "tests/fuzz/test_fuzz.py"), "fec or interleav or viterbi or scrambl or crc or punctur or payload_length or ieee"),
    Target("runner", "transport/runner.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_transport.py", "tests/fault/test_input_faults.py", "tests/fuzz/test_fuzz.py"),
           "runner or command"),
    Target("controller", "transport/controller.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_transport.py", "tests/recovery/test_recovery.py"),
           "controller or backend or sdn or failover or weights"),
    Target("guardrails", "ai/guardrails.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_telemetry_ai.py", "tests/fault/test_protocol_faults.py", "tests/fuzz/test_fuzz.py"),
           "guard or canary or forged or qoe or quality"),
    Target("amc", "ran/amc.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_net_ran.py", "tests/unit/test_telemetry_ai.py", "tests/fuzz/test_fuzz.py"),
           "amc or olla or bandit or estimator or link_adapt or adaptation"),
    Target("slo", "telemetry/slo.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_telemetry_ai.py", "tests/fuzz/test_fuzz.py"), "slo"),
    Target("serial", "hal/serialnode.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_hal.py", "tests/fuzz/test_fuzz.py", "tests/recovery/test_recovery.py"),
           "serial or tlm or port"),
    Target("sigmf", "hal/sigmf.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_hal.py", "tests/fault/test_input_faults.py", "tests/fuzz/test_fuzz.py"),
           "sigmf or recording or replay or full_scale"),
    Target("calibration", "dsp/calibration.py", ("tests/unit/test_edge_cases.py", "tests/unit/test_dsp_phy.py", "tests/fault/test_input_faults.py"),
           "calibration or dc or imbalance or tone or ppm or noise_floor or gain or image or measurement"),
)


# ------------------------------------------------------------------------------------------- mutation operators
_COMPARE = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
            ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}
_BINOP = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Div, ast.Div: ast.Mult, ast.LShift: ast.RShift, ast.RShift: ast.LShift}


@dataclass
class Site:
    index: int
    line: int
    description: str
    original: str
    apply: Callable[[ast.AST], None]
    node_path: tuple[int, ...]
    line_text: str = ""


def _walk(tree: ast.AST) -> Iterator[tuple[ast.AST, tuple[int, ...]]]:
    """Depth-first walk yielding (node, path of child indexes) so a site can be found again in a deep copy."""
    stack: list[tuple[ast.AST, tuple[int, ...]]] = [(tree, ())]
    while stack:
        node, path = stack.pop()
        yield node, path
        children = list(ast.iter_child_nodes(node))
        for i in range(len(children) - 1, -1, -1):
            stack.append((children[i], (*path, i)))


def _resolve(tree: ast.AST, path: tuple[int, ...]) -> ast.AST:
    node = tree
    for i in path:
        node = list(ast.iter_child_nodes(node))[i]
    return node


def _excluded_ids(tree: ast.AST) -> set[int]:
    """Nodes whose mutation is meaningless: docstrings, annotations, log calls, exception/f-string messages, ``__all__``."""
    skip: set[int] = set()

    def mark(n: ast.AST) -> None:
        for sub in ast.walk(n):
            skip.add(id(sub))

    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            mark(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for a in [*node.args.args, *node.args.kwonlyargs, *node.args.posonlyargs]:
                if a.annotation is not None:
                    mark(a.annotation)
            if node.returns is not None:
                mark(node.returns)
        if isinstance(node, ast.AnnAssign):
            mark(node.annotation)
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ("log", "logger", "logging"):
                mark(node)
        if isinstance(node, ast.JoinedStr):
            mark(node)
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            mark(node)
    return skip


def find_sites(source: str) -> list[Site]:
    tree = ast.parse(source)
    lines = source.splitlines()
    skip = _excluded_ids(tree)
    sites: list[Site] = []

    def add(node: ast.AST, path: tuple[int, ...], description: str, apply: Callable[[ast.AST], None]) -> None:
        line = getattr(node, "lineno", 0)
        if 0 < line <= len(lines) and "pragma: no mutate" in lines[line - 1]:
            return
        original = ast.get_source_segment(source, node) or ast.unparse(node)
        text = lines[line - 1].strip() if 0 < line <= len(lines) else ""
        sites.append(Site(len(sites), line, description, " ".join(original.split())[:90], apply, path, text))

    for node, path in _walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Compare):
            for k, op in enumerate(node.ops):
                new = _COMPARE.get(type(op))
                if new:
                    add(node, path, f"compare {type(op).__name__}->{new.__name__}",
                        lambda n, k=k, new=new: n.ops.__setitem__(k, new()))  # type: ignore[attr-defined]
        elif isinstance(node, (ast.BinOp, ast.AugAssign)) and type(node.op) in _BINOP:
            new_op = _BINOP[type(node.op)]
            add(node, path, f"arithmetic {type(node.op).__name__}->{new_op.__name__}",
                lambda n, new_op=new_op: setattr(n, "op", new_op()))
        elif isinstance(node, ast.BoolOp):
            new_bool = ast.Or if isinstance(node.op, ast.And) else ast.And
            add(node, path, f"boolean {type(node.op).__name__}->{new_bool.__name__}",
                lambda n, new_bool=new_bool: setattr(n, "op", new_bool()))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            add(node, path, "remove not", lambda n: setattr(n, "op", ast.UAdd()) if False else None)
            sites[-1].apply = _remove_not
        elif isinstance(node, ast.If):
            add(node.test, (*path, 0), "negate if condition", lambda n: None)
            sites[-1].apply = _negate
        elif isinstance(node, ast.Constant) and node.value is not None and not isinstance(node.value, (str, bytes)):
            old = node.value
            if isinstance(old, bool):
                value: object = not old
            elif isinstance(old, int):
                value = old + 1
            elif isinstance(old, float):
                value = old * 2 if old else 1.0
            else:
                continue
            add(node, path, f"constant {old!r}->{value!r}", lambda n, value=value: setattr(n, "value", value))
        elif isinstance(node, (ast.Raise, ast.Continue, ast.Break)):
            add(node, path, f"drop {type(node).__name__.lower()}", lambda n: None)
            sites[-1].apply = _drop_statement
        elif isinstance(node, ast.Return) and node.value is not None and not (
                isinstance(node.value, ast.Constant) and node.value.value is None):
            add(node, path, "return None", lambda n: setattr(n, "value", ast.Constant(None)))
    return sites


def _negate(node: ast.AST) -> None:
    inner = copy.deepcopy(node)
    node.__class__ = ast.UnaryOp  # type: ignore[assignment]
    node.__dict__.clear()
    node.op = ast.Not()  # type: ignore[attr-defined]
    node.operand = inner  # type: ignore[attr-defined]
    ast.copy_location(node, inner)


def _remove_not(node: ast.AST) -> None:
    operand = node.operand  # type: ignore[attr-defined]
    node.__class__ = operand.__class__
    node.__dict__.clear()
    node.__dict__.update(operand.__dict__)


def _drop_statement(node: ast.AST) -> None:
    node.__class__ = ast.Pass  # type: ignore[assignment]
    node.__dict__ = {k: v for k, v in node.__dict__.items() if k in ("lineno", "col_offset", "end_lineno", "end_col_offset")}


def mutate_source(source: str, site: Site) -> str:
    tree = ast.parse(source)
    site.apply(_resolve(tree, site.node_path))
    ast.fix_missing_locations(tree)
    return ast.unparse(tree) + "\n"


def key_of(target: Target, site: Site) -> str:
    """Exception key: module, mutation and the whole source line, so an excuse never covers a different statement."""
    return f"{target.name}|{site.description}|{site.line_text}"


# ------------------------------------------------------------------------------------------- execution
def run_tests(target: Target, src_dir: Path, timeout: float) -> str:
    """Return 'survived', 'killed' or 'timeout'."""
    cmd = [sys.executable, "-B", "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", "--timeout=120", "-o", "addopts=",
           *target.tests]
    if target.keyword:
        cmd += ["-k", target.keyword]
    env = {**os.environ, "PYTHONPATH": str(src_dir), "PYTHONDONTWRITEBYTECODE": "1", "TELOS_FUZZ_ITERS": "60"}
    try:
        p = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "timeout"
    if p.returncode == 5:  # no tests collected: the selection is wrong, which must not count as a kill
        raise SystemExit(f"{target.name}: the test selection matched no tests")
    return "survived" if p.returncode == 0 else "killed"


def check_import(src_dir: Path) -> None:
    p = subprocess.run([sys.executable, "-B", "-c", "import telos; print(telos.__file__)"],
                       env={**os.environ, "PYTHONPATH": str(src_dir)}, capture_output=True, text=True, cwd=ROOT)
    if not p.stdout.startswith(str(src_dir)):
        raise SystemExit(f"the mutated copy is not the one imported: {p.stdout or p.stderr}")


def sample(sites: list[Site], limit: int, seed: int) -> list[Site]:
    if limit <= 0 or len(sites) <= limit:
        return sites
    return sorted(random.Random(seed).sample(sites, limit), key=lambda s: s.index)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", action="append", help="target name (repeatable)")
    ap.add_argument("--per-module", type=int, default=30, help="mutants sampled per module (default 30)")
    ap.add_argument("--all", action="store_true", help="run every mutant")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--min-score", type=float, default=0.0, help="fail below this score (killed / non-equivalent)")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--report", type=Path, help="write a JSON report")
    ap.add_argument("--append", action="store_true", help="merge results into an existing --report file")
    args = ap.parse_args(argv)

    targets = [t for t in TARGETS if not args.only or t.name in args.only]
    if not targets:
        ap.error("no such target")
    exceptions = json.loads(EXCEPTIONS.read_text(encoding="utf-8")) if EXCEPTIONS.exists() else {}
    if args.list:
        for t in targets:
            print(f"{t.name:12s} {t.path:28s} sites={len(find_sites((PKG / t.path).read_text()))}")
        return 0

    report: dict[str, dict] = {}
    if args.append and args.report and args.report.exists():
        report = json.loads(args.report.read_text())
    with tempfile.TemporaryDirectory(prefix="telos-mut-") as tmp:
        src_dir = Path(tmp) / "src"
        shutil.copytree(PKG, src_dir / "telos", ignore=shutil.ignore_patterns("__pycache__"))
        check_import(src_dir)
        for t in targets:
            original = (PKG / t.path).read_text(encoding="utf-8")
            sites = find_sites(original)
            chosen = sites if args.all else sample(sites, args.per_module, args.seed)
            t0 = time.monotonic()
            if run_tests(t, src_dir, 900) != "survived":
                raise SystemExit(f"{t.name}: the unmutated code does not pass its test selection")
            baseline = time.monotonic() - t0
            limit = max(30.0, baseline * 4)
            survivors, killed, timeouts = [], 0, 0
            for site in chosen:
                (src_dir / "telos" / t.path).write_text(mutate_source(original, site), encoding="utf-8")
                outcome = run_tests(t, src_dir, limit)
                if outcome == "survived":
                    survivors.append({"line": site.line, "mutation": site.description, "code": site.original,
                                      "key": key_of(t, site), "equivalent": exceptions.get(key_of(t, site))})
                else:
                    killed += 1
                    timeouts += outcome == "timeout"
            (src_dir / "telos" / t.path).write_text(original, encoding="utf-8")
            unexplained = [s for s in survivors if not s["equivalent"]]
            equivalent = len(survivors) - len(unexplained)
            score = killed / max(killed + len(unexplained), 1)
            report[t.name] = {"module": t.path, "sites": len(sites), "run": len(chosen), "killed": killed, "timeouts": timeouts,
                              "equivalent": equivalent, "survivors": unexplained, "score": round(score, 4),
                              "equivalents": [s for s in survivors if s["equivalent"]], "baseline_s": round(baseline, 1)}
            print(f"{t.name:12s} run={len(chosen):3d}/{len(sites):3d} killed={killed:3d} equivalent={equivalent:2d} "
                  f"survived={len(unexplained):2d} score={score:6.1%}  ({time.monotonic() - t0:.0f} s)", flush=True)
            for s in unexplained:
                print(f"    survivor line {s['line']}: {s['mutation']:28s} {s['code']}", flush=True)
            if args.report:
                args.report.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")

    total_k = sum(r["killed"] for r in report.values())
    total_s = sum(len(r["survivors"]) for r in report.values())
    total = total_k / max(total_k + total_s, 1)
    print(f"TOTAL killed={total_k} survived={total_s} score={total:.1%}")
    return 0 if total >= args.min_score else 1


if __name__ == "__main__":
    raise SystemExit(main())
