"""Static guardrails: no float on money paths, network disabled in unit tests."""

import ast
import socket
from pathlib import Path

import pytest
from pytest_socket import SocketBlockedError

SRC = Path(__file__).resolve().parents[2] / "src" / "aftersales"
MONEY_PATHS = ["domain", "db", "synth"]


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
