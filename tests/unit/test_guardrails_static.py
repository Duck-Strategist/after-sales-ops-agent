"""Static guardrails: no float on money paths, network disabled in unit tests."""

import ast
import socket
from pathlib import Path

import pytest
from pytest_socket import SocketBlockedError

SRC = Path(__file__).resolve().parents[2] / "src" / "aftersales"
MONEY_PATHS = ["domain", "db", "synth", "facts", "policy", "security"]


def _py_files() -> list[Path]:
    files: list[Path] = []
    for sub in MONEY_PATHS:
        files.extend(sorted((SRC / sub).rglob("*.py")))
    return files


@pytest.mark.parametrize("path", _py_files(), ids=lambda p: p.relative_to(SRC).as_posix())
def test_no_float_on_money_paths(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, float):
            problems.append(f"float literal at line {node.lineno}")
        elif isinstance(node, ast.Name) and node.id == "float":
            problems.append(f"'float' used at line {node.lineno}")
        elif isinstance(node, ast.BinOp | ast.AugAssign) and isinstance(node.op, ast.Div):
            problems.append(f"true division at line {node.lineno}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"random", "uniform", "gauss", "total_seconds"}
        ):
            problems.append(f"float-producing call .{node.func.attr}() at line {node.lineno}")
    assert not problems, f"{path.name}: {problems}"


def test_network_is_disabled() -> None:
    with pytest.raises(SocketBlockedError):
        socket.create_connection(("127.0.0.1", 9), timeout=1)


def test_gitattributes_forces_lf_for_committed_artifacts() -> None:
    root = SRC.parents[1]
    text = (root / ".gitattributes").read_text(encoding="utf-8")
    assert "* text=auto eol=lf" in text
    assert "*.jsonl text eol=lf" in text


# ---------------------------------------------------------------- M2 purity / boundaries
def _imports(path: Path) -> set[str]:
    mods: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


PURE_PACKAGES = ["policy", "security"]
FORBIDDEN_IN_PURE = (
    "sqlite3",
    "aftersales.db",
    "aftersales.facts.collector",
    "aftersales.synth",
    "aftersales.eval",
    "datetime",
    "time",
    "os",
    "socket",
    "httpx",
    "openai",
)


@pytest.mark.parametrize(
    "path",
    [f for pkg in PURE_PACKAGES for f in sorted((SRC / pkg).rglob("*.py"))],
    ids=lambda p: p.relative_to(SRC).as_posix(),
)
def test_policy_and_detector_are_pure(path: Path) -> None:
    """PolicyEngine / detector: no I/O, no DB, no clock, no network (SPEC §5.1)."""
    bad = {m for m in _imports(path) for f in FORBIDDEN_IN_PURE if m == f or m.startswith(f + ".")}
    assert not bad, f"{path.name} imports {bad}"
    text = path.read_text(encoding="utf-8")
    assert ".now(" not in text and "open(" not in text


def test_facts_layer_never_calls_wall_clock() -> None:
    for path in sorted((SRC / "facts").rglob("*.py")):
        assert "datetime.now" not in path.read_text(encoding="utf-8"), path.name
