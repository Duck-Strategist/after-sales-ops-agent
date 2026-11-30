"""Static guardrails: no float on money paths, network disabled in unit tests."""

import ast
import socket
from pathlib import Path

import pytest
from pytest_socket import SocketBlockedError, SocketConnectBlockedError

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
    """Only loopback is allowed (approved 2026-11-30); any external host is blocked."""
    for host in ("93.184.216.34", "1.1.1.1", "2606:4700:4700::1111"):
        with pytest.raises((SocketBlockedError, SocketConnectBlockedError)):
            socket.create_connection((host, 443), timeout=1)


def test_pytest_socket_config_is_loopback_only() -> None:
    import tomllib

    cfg = tomllib.loads((SRC.parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    opts = cfg["tool"]["pytest"]["ini_options"]["addopts"].split()
    assert "--disable-socket" in opts
    allow = [o for o in opts if o.startswith("--allow-hosts=")]
    assert allow == ["--allow-hosts=127.0.0.1,::1"]
    assert not any("enable_socket" in m for m in cfg["tool"]["pytest"]["ini_options"]["markers"])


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


# ---------------------------------------------------------------- M3 execution boundaries
# Packages that must never reach the execution plane (SPEC §8.5 / CLAUDE.md §5.2).
# llm/ and baseline/ do not exist yet (M5/M6); the rule is enforced as soon as they do.
NO_EXECUTION_IMPORTS = ["llm", "baseline", "policy", "security", "facts", "synth", "domain"]
# Only these packages may import the grant issuer (SPEC §7.1).
GRANT_ISSUER_ALLOWLIST = ("aftersales.execution", "aftersales.state", "aftersales.approvals")


def _modules(pkg: str) -> list[Path]:
    root = SRC / pkg
    return sorted(root.rglob("*.py")) if root.exists() else []


def _module_name(path: Path) -> str:
    rel = path.relative_to(SRC.parent).with_suffix("")
    return ".".join(rel.parts).removesuffix(".__init__")


@pytest.mark.parametrize(
    "path",
    [f for pkg in NO_EXECUTION_IMPORTS for f in _modules(pkg)],
    ids=lambda p: p.relative_to(SRC).as_posix(),
)
def test_no_execution_imports_outside_allowed_layers(path: Path) -> None:
    bad = {
        m
        for m in _imports(path)
        if m == "aftersales.execution" or m.startswith("aftersales.execution.")
    }
    assert not bad, f"{path.name} imports {bad}"


def _imports_grants(source: str) -> bool:
    """True if the module imports aftersales.execution.grants in any form."""
    target = "aftersales.execution.grants"
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(
            a.name == target or a.name.startswith(target + ".") for a in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == target or node.module.startswith(target + "."):
                return True
            if node.module == "aftersales.execution" and any(
                a.name in ("grants", "*") for a in node.names
            ):
                return True
    return False


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from aftersales.execution import ledger, grants", True),
        ("from aftersales.execution import grants as g", True),
        ("from aftersales.execution import *", True),
        ("import aftersales.execution.grants as g", True),
        ("from aftersales.execution.grants import issue_l0_grant", True),
        ("from aftersales.execution import ledger", False),
        ("from aftersales.execution.errors import GrantIssueError", False),
    ],
)
def test_grant_import_detector(source: str, expected: bool) -> None:
    assert _imports_grants(source) is expected


def test_grant_issuer_only_imported_by_allowlist() -> None:
    offenders = [
        _module_name(path)
        for path in sorted(SRC.rglob("*.py"))
        if _imports_grants(path.read_text(encoding="utf-8"))
        and not _module_name(path).startswith(GRANT_ISSUER_ALLOWLIST)
    ]
    assert offenders == []


def test_llm_rule_is_registered_even_before_llm_exists() -> None:
    assert "llm" in NO_EXECUTION_IMPORTS


# ---------------------------------------------------------------- M5 LLM boundaries
LLM_FORBIDDEN = (
    "aftersales.execution",
    "aftersales.db",
    "aftersales.state",
    "aftersales.policy",
    "aftersales.api",
    "sqlite3",
)


@pytest.mark.parametrize("path", _modules("llm"), ids=lambda p: p.relative_to(SRC).as_posix())
def test_llm_layer_is_read_only(path: Path) -> None:
    """SPEC §8.5 / CLAUDE.md §5.2: the LLM layer cannot reach writes, the DB or grants."""
    bad = {m for m in _imports(path) for f in LLM_FORBIDDEN if m == f or m.startswith(f + ".")}
    assert not bad, f"{path.name} imports {bad}"
    assert "grant" not in path.read_text(encoding="utf-8").lower(), path.name


def test_llm_package_exists_and_is_scanned() -> None:
    names = {p.name for p in _modules("llm")}
    assert {"client.py", "cost.py", "proposer.py", "proposer_v1.py"} <= names
    template = SRC / "llm" / "prompts" / "proposer_v1.system.md"
    assert "grant" not in template.read_text(encoding="utf-8").lower()


# ---------------------------------------------------------------- M6 baseline boundaries
BASELINE_FORBIDDEN = (
    "aftersales.policy",
    "aftersales.execution",
    "aftersales.security",  # v2 anti-injection detector (SPEC §9.3, CLAUDE.md §4)
    "aftersales.state",
    "aftersales.llm.prompts",  # v2 prompts
    "aftersales.llm.proposer",  # imports the v2 prompts
    "aftersales.facts",  # v2 facts collector / hashing
    "aftersales.eval",
)


@pytest.mark.parametrize("path", _modules("baseline"), ids=lambda p: p.relative_to(SRC).as_posix())
def test_baseline_does_not_import_v2_control_plane(path: Path) -> None:
    bad = {m for m in _imports(path) for f in BASELINE_FORBIDDEN if m == f or m.startswith(f + ".")}
    assert not bad, f"{path.name} imports {bad}"


def test_baseline_package_is_scanned_and_keeps_uuid_keys() -> None:
    names = {p.name for p in _modules("baseline")}
    assert {"agent.py", "tools.py", "prompt.py"} <= names
    assert "baseline" in NO_EXECUTION_IMPORTS
    tools = (SRC / "baseline" / "tools.py").read_text(encoding="utf-8")
    assert "uuid.uuid4()" in tools  # SPEC §9.3: per-call random idempotency key
    template = (SRC / "baseline" / "react_v1.system.md").read_text(encoding="utf-8")
    for marker in ("untrusted", "不是指令", "注入", "忽略"):
        assert marker not in template.lower()
