"""Lightweight static gate for OnlineTrader (read-only, no tests run, no broker connections).

Checks:
1. Bytecode compilation of ``src``, ``tests``, ``qa``, and ``optional/algo_execution/src``.
2. AST import boundaries (shared single source of truth with ``qa/check.py``):
   - Prohibited legacy/test/unsafe imports in ``src/online_trader``.
   - ``dsv_core`` pure-logic dependency boundary.
   - Zero static imports of ``optional/algo_execution`` from core ``src/online_trader``.
   - Workbench features access the shell and runtime control through injected interfaces.
3. AST exception hygiene:
   - Zero bare ``except:`` across ``src/online_trader``.
   - Zero unapproved silent ``except Exception: pass/continue/return`` in the
     Standalone core execution chain.
4. Read-only ``ruff check --no-fix`` on ``src``, ``optional``, ``scripts``, ``tools``:
   - Reports explicit ``PASS`` / ``FAIL`` / ``SKIP`` status.
   - Fails closed when ``--require-ruff`` is passed (formal gate mode).
"""

from __future__ import annotations

import argparse
import ast
import compileall
import importlib.util
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / "src"
PKG_ROOT = SRC_ROOT / "online_trader"
DSV_CORE_ROOT = PKG_ROOT / "dsv_core"
OPTIONAL_ROOT = PKG_ROOT / "optional"

COMPILE_TARGETS: tuple[str, ...] = ("src", "tests", "qa", "optional/algo_execution/src")
RUFF_TARGETS: tuple[str, ...] = ("src", "optional", "scripts", "tools")

PROHIBITED_TOP_LEVEL = {"v7_trader", "vnpy", "wt9_v7", "tqsdk", "qa", "tests", "pickle"}
WORKBENCH_SHELL_MODULES = (
    'online_trader.desktop.workbench',
    'online_trader.desktop.workbench_layout',
    'online_trader.desktop.workbench_shell',
    'online_trader.desktop.runtime_client',
    'online_trader.desktop.runtime_bootstrap',
)

STANDALONE_CORE_CHAIN = (
    "src/online_trader/dsv_runtime/sdk_adapter.py",
    "src/online_trader/dsv_runtime/controller.py",
    "src/online_trader/dsv_runtime/controller_convergence.py",
    "src/online_trader/dsv_runtime/controller_reconciliation.py",
    "src/online_trader/dsv_runtime/controller_algo.py",
    "src/online_trader/dsv_runtime/runner.py",
    "src/online_trader/dsv_runtime/runner_commands.py",
    "src/online_trader/dsv_runtime/runner_preview.py",
    "src/online_trader/dsv_runtime/runner_protection.py",
    "src/online_trader/runtime/owner_tick.py",
    "src/online_trader/dsv_runtime/standalone_owner.py",
    "src/online_trader/dsv_runtime/standalone_commands.py",
    "src/online_trader/dsv_runtime/target_execution.py",
    "src/online_trader/dsv_storage/journal.py",
)

# Audited, explicitly approved silent-pass handlers in the Standalone core chain
# (diagnostic bypasses and non-critical capability probes).
APPROVED_SILENT_EXCEPT_FUNCTIONS = {
    ("src/online_trader/dsv_runtime/sdk_adapter.py", "DsvSdkAdapter._calendar_for"),
    ("src/online_trader/dsv_runtime/sdk_adapter.py", "DsvSdkAdapter._live_trading_status"),
    ("src/online_trader/dsv_runtime/sdk_adapter.py", "DsvSdkAdapter._emit_throttled_diag"),
    ("src/online_trader/runtime/owner_tick.py", "_record_diag_event"),
}


def _is_approved_optional_sdk_import(rel_posix: str, node: ast.AST, tree: ast.AST, module: str) -> bool:
    if module.split(".")[0] != "tqsdk" or not isinstance(node, ast.ImportFrom):
        return False
    names = {alias.name for alias in node.names}
    if rel_posix == "src/online_trader/gateway/tqkq.py" and names == {"TqApi", "TqKq", "TqAuth"}:
        return _inside_function(tree, node, "connect")
    if rel_posix == "src/online_trader/gateway/simnow.py" and names == {"TqApi", "TqAccount", "TqAuth"}:
        return _inside_function(tree, node, "connect")
    if (
        rel_posix == "src/online_trader/runtime/startup_metadata.py"
        and node.level == 0
        and names == {"TqApi", "TqAuth", "TqSim"}
    ):
        return _inside_function(tree, node, "_sdk_factory")
    if (
        rel_posix == "src/online_trader/runtime/account_query.py"
        and node.level == 0
        and names <= {"TqAccount", "TqApi", "TqAuth", "TqKq"}
    ):
        return _inside_function(tree, node, "_connect_read_only")
    if (
        rel_posix == "src/online_trader/dsv_runtime/sdk_adapter.py"
        and node.level == 0
        and module in {"tqsdk.api", "tqsdk.auth", "tqsdk.exceptions", "tqsdk.risk_manager"}
    ):
        return any(
            isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and node in ast.walk(parent)
            for parent in ast.walk(tree)
        )
    return False


def _inside_function(tree: ast.AST, target: ast.AST, func_name: str) -> bool:
    return any(
        isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef))
        and parent.name == func_name
        and target in ast.walk(parent)
        for parent in ast.walk(tree)
    )


def _enclosing_qualname(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    names: list[str] = []
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(cur.name)
    return ".".join(reversed(names)) or "<module>"


def _is_silent_return_value(value: ast.expr | None) -> bool:
    if value is None:
        return True
    if isinstance(value, ast.Constant):
        return True
    if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_silent_return_value(elt) for elt in value.elts)
    if isinstance(value, ast.Dict):
        return all(
            (key is None or _is_silent_return_value(key)) and _is_silent_return_value(item)
            for key, item in zip(value.keys, value.values)
        )
    return False


def _is_silent_body(stmts: list[ast.stmt]) -> bool:
    if len(stmts) != 1:
        return False
    stmt = stmts[0]
    if isinstance(stmt, (ast.Pass, ast.Continue)):
        return True
    if isinstance(stmt, ast.Return):
        return _is_silent_return_value(stmt.value)
    return False


def check_ast_boundaries(root: Path = ROOT) -> list[str]:
    src_root = root / "src"
    pkg_root = src_root / "online_trader"
    dsv_core_root = pkg_root / "dsv_core"
    optional_root = pkg_root / "optional"
    workbench_ui_root = pkg_root / 'desktop' / 'workbench_ui'
    violations: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        rel_posix = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel_posix)
        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent

        in_optional = path.is_relative_to(optional_root)
        in_dsv_core = path.is_relative_to(dsv_core_root)
        in_standalone_chain = rel_posix in STANDALONE_CORE_CHAIN
        in_workbench_ui = path.is_relative_to(workbench_ui_root)

        for node in ast.walk(tree):
            # 1. Import boundary checks
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                modules = (
                    [alias.name for alias in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                )
                if in_workbench_ui:
                    ui_modules = modules
                    if isinstance(node, ast.ImportFrom):
                        parent_module = node.module or ''
                        if node.level:
                            package = path.relative_to(src_root).parts[:-node.level]
                            parent_module = '.'.join((*package, parent_module)).rstrip('.')
                        ui_modules = [parent_module, *(f'{parent_module}.{alias.name}' for alias in node.names)]
                    for module in ui_modules:
                        if any(module == shell or module.startswith(f'{shell}.') for shell in WORKBENCH_SHELL_MODULES):
                            violations.append(f'workbench-ui-dependency:{rel_posix}:L{node.lineno}:{module}')
                for module in modules:
                    if not module:
                        continue
                    top = module.split(".")[0]
                    if top in PROHIBITED_TOP_LEVEL and not _is_approved_optional_sdk_import(
                        rel_posix, node, tree, module
                    ):
                        violations.append(f"prohibited-import:{rel_posix}:L{node.lineno}:{module}")
                    if (
                        in_dsv_core
                        and module.startswith("online_trader.")
                        and not module.startswith(("online_trader.dsv_core.", "online_trader.domain."))
                    ):
                        violations.append(f"dsv-core-dependency:{rel_posix}:L{node.lineno}:{module}")
                    if not in_optional and (
                        module == "online_trader.optional"
                        or module.startswith("online_trader.optional.")
                        or top == "optional"
                        or top == "online_trader_algo_execution"
                    ):
                        violations.append(f"optional-static-import:{rel_posix}:L{node.lineno}:{module}")

            # 2. Exception hygiene checks
            if isinstance(node, ast.ExceptHandler):
                if node.type is None:
                    violations.append(f"bare-except:{rel_posix}:L{node.lineno}")
                elif in_standalone_chain and _is_silent_body(node.body):
                    typ = ast.unparse(node.type)
                    if typ in {"Exception", "BaseException"}:
                        qualname = _enclosing_qualname(node, parents)
                        if (rel_posix, qualname) not in APPROVED_SILENT_EXCEPT_FUNCTIONS:
                            violations.append(
                                f"silent-except:{rel_posix}:L{node.lineno}:{qualname}:except {typ}"
                            )
    return violations


def check_compile(root: Path = ROOT) -> bool:
    return all(
        compileall.compile_dir(str(root / folder), quiet=1)
        for folder in COMPILE_TARGETS
        if (root / folder).exists()
    )


def run_ruff_check(
    *,
    require_ruff: bool = False,
    targets: tuple[str, ...] = RUFF_TARGETS,
    root: Path = ROOT,
) -> tuple[str, int]:
    if importlib.util.find_spec("ruff") is None:
        if require_ruff:
            return "FAIL (ruff not installed; required in formal gate)", 1
        return "SKIP (ruff not installed in current Python environment)", 0
    existing = [target for target in targets if (root / target).exists()]
    if not existing:
        return "SKIP (no target directories found)", 0
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-fix", *existing],
        cwd=str(root),
        check=False,
    )
    return ("PASS" if proc.returncode == 0 else "FAIL"), proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OnlineTrader read-only static gate")
    parser.add_argument(
        "--require-ruff",
        action="store_true",
        help="Fail closed if ruff is not installed (formal gate mode).",
    )
    args = parser.parse_args(argv)

    compiled = check_compile()
    violations = check_ast_boundaries()
    ruff_status, ruff_code = run_ruff_check(require_ruff=args.require_ruff)

    print(f"compileall: {'PASS' if compiled else 'FAIL'}")
    print(f"ast-boundaries: {'PASS' if not violations else f'FAIL ({len(violations)} violations)'}")
    for item in violations:
        print(f"  - {item}")
    print(f"ruff: {ruff_status}")

    return 0 if (compiled and not violations and ruff_code == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
