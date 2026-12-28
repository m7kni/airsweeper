"""Catch scope drift when a suite starts importing a previously independent module."""

import ast
from collections.abc import Iterator
from functools import cache
from importlib.util import resolve_name
from pathlib import Path

from tests import shares
from tools.ci_scope import jobs


def module(path: str) -> str:
    return path.removeprefix("src/").removesuffix(".py").replace("/", ".").removesuffix(".__init__")


@cache
def imports(name: str, path: Path, bench: bool) -> set[str]:
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    tree = ast.parse(path.read_bytes())
    # The bench command shares CLI startup, but never dispatches a different
    # command. Diagnostics only loads the reader registries for listen/harvest.
    if name in {"airsweeper.cli", "airsweeper.diagnostics", "airsweeper.listen_dmr"}:
        exclude_other_commands(tree, name, bench)

    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    # A submodule import also executes each enclosing package.
    return {prefix for item in found for prefix in parents(item)}


def exclude_other_commands(tree: ast.Module, name: str, bench: bool) -> None:
    for node in ast.walk(tree):
        if name == "airsweeper.cli" and isinstance(node, ast.FunctionDef):
            if not bench and node.name == "bench":
                node.body = []
            if bench and node.col_offset and node.name not in {"__init__", "bench"}:
                node.body = []
        if not bench:
            continue
        if isinstance(node, ast.If):
            test = ast.unparse(node.test)
            if name == "airsweeper.cli" and test.startswith(("values[:", "len(values)")):
                node.body = []
            if name == "airsweeper.diagnostics" and test in {
                "role in ('harvest', 'backfill')",
                "role == 'listen'",
            }:
                node.body = []
        # The short-control detector uses the symbol and header helpers.
        # Only packet and voice decoding enter the offline listen package.
        if (
            name == "airsweeper.listen_dmr"
            and isinstance(node, ast.FunctionDef)
            and node.name in {"_payload", "voice_calls"}
        ):
            node.body = []


def parents(name: str) -> Iterator[str]:
    while name:
        yield name
        name = name.rpartition(".")[0]


def test_scope_includes_imported_modules() -> None:
    sources = {
        module(str(p)): p
        for root in ("src/airsweeper", "tests", "tools")
        for p in Path(root).rglob("*.py")
    }
    # Include registries loaded by name, both subprocess entry points and the
    # test modules actually collected by each invocation.
    generators = {m for m in sources if m.startswith("airsweeper.synth.")}
    detectors = {m for m in sources if m.startswith("airsweeper.detectors.")}
    viewer = {m for m in sources if m.startswith("airsweeper.viewer.")}
    checks = {m for m in sources if m.startswith("tools.viewer.check_")}
    common = {"tests.shares", "tests.conftest"}
    roots = {
        "ordinary": {module(p) for p in shares.files(False, "1/1")} | common,
        "image": {
            "tests.detectors.test_sensors",
            "tests.test_listen_sensors",
            "tests.test_listen_devices",
            "tests.test_listen_home",
            "tests.conftest",
        },
        "browser": checks
        | generators
        | viewer
        | common
        | {
            "tools.viewer.run",
            "tools.viewer.smoke",
            "tools.viewer.share",
            "tests.viewer.test_pointer",
            "tests.viewer.conftest",
            "airsweeper.cli",
        },
        "database": {module(p) for p in shares.files(True, "1/1")}
        | generators
        | detectors
        | viewer
        | common
        | {"tests.viewer.conftest", "airsweeper.cli"},
        "bench": generators | detectors | {"airsweeper.cli", "airsweeper.bench"},
    }
    for job, pending in roots.items():
        seen = set()
        while pending:
            name = pending.pop()
            if name in seen or name not in sources:
                continue
            seen.add(name)
            path = sources[name]
            pending.update(imports(name, path, job == "bench"))
        required = {"browser", "smoke"} if job == "browser" else {job}
        missing = sorted(str(sources[m]) for m in seen if not required & jobs(str(sources[m]), "M"))
        assert not missing, f"{job} imports files the scope would skip: {missing}"
