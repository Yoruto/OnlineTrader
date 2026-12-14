"""Static, import-free module profile registry for unittest discovery.

This module reads test source with ``ast`` only. It never imports a test module,
so checking registry completeness cannot connect an SDK or start product code.
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
TEST_ROOT = ROOT / "tests"
MANIFEST = ROOT / "qa" / "test_manifest.json"
SCHEMA = "ONLINE_TRADER_TEST_MANIFEST/2"


class RegistryError(ValueError):
    pass


def _dotted(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _module_name(path: Path) -> str:
    return ".".join(path.relative_to(TEST_ROOT).with_suffix("").parts)


def _imports(tree: ast.Module) -> tuple[set[str], set[str]]:
    unittest_modules: set[str] = set()
    testcase_names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "unittest":
                    unittest_modules.add(alias.asname or "unittest")
        elif isinstance(node, ast.ImportFrom) and node.module == "unittest":
            for alias in node.names:
                if alias.name == "TestCase":
                    testcase_names.add(alias.asname or alias.name)
    return unittest_modules, testcase_names


def _is_testcase_base(base: ast.expr, modules: set[str], names: set[str]) -> bool:
    if isinstance(base, ast.Name):
        return base.id in names
    if isinstance(base, ast.Attribute) and base.attr == "TestCase":
        owner = _dotted(base.value)
        return owner in modules or owner in {f"{module}.case" for module in modules}
    return False


def _case_methods(tree: ast.Module, modules: set[str], names: set[str]) -> dict[str, list[str]]:
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    class_by_name = {node.name: node for node in classes}
    if len(class_by_name) != len(classes):
        raise RegistryError("Duplicate test class name in module")
    testcase_classes: set[str] = set()
    methods: dict[str, set[str]] = {}
    for node in classes:
        case_methods = [
            child.name for child in node.body
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            and child.name.startswith("test")
        ]
        if len(set(case_methods)) != len(case_methods):
            raise RegistryError(f"Duplicate test method in class {node.name}")
        methods[node.name] = set(case_methods)

    changed = True
    while changed:
        changed = False
        for node in classes:
            if node.name in testcase_classes:
                continue
            if any(
                _is_testcase_base(base, modules, names)
                or (isinstance(base, ast.Name) and base.id in testcase_classes)
                for base in node.bases
            ):
                testcase_classes.add(node.name)
                changed = True

    # unittest discovers inherited ``test*`` methods too. Resolve local test
    # base classes to preserve those IDs without importing their modules.
    def inherited(class_name: str, seen: set[str] | None = None) -> set[str]:
        seen = set() if seen is None else seen
        if class_name in seen or class_name not in class_by_name:
            return set()
        seen.add(class_name)
        node = class_by_name[class_name]
        result = set(methods[class_name])
        for base in node.bases:
            if isinstance(base, ast.Name) and base.id in class_by_name:
                result.update(inherited(base.id, seen))
        return result

    output: dict[str, list[str]] = {}
    for class_name in sorted(testcase_classes):
        names_for_class = inherited(class_name)
        if names_for_class:
            output[class_name] = sorted(names_for_class)
    return output


def _case_overrides(tree: ast.Module, classes: dict[str, list[str]]) -> dict[str, dict[str, object]]:
    class_nodes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    overrides: dict[str, dict[str, object]] = {}

    def platform_when_true(condition: ast.AST) -> list[str] | None:
        if not isinstance(condition, ast.Compare) or len(condition.ops) != 1 or len(condition.comparators) != 1:
            return None
        left, right = condition.left, condition.comparators[0]
        left_name, right_name = _dotted(left), _dotted(right)
        if isinstance(left, ast.Constant) and isinstance(left.value, str):
            left_name = left.value
        if isinstance(right, ast.Constant) and isinstance(right.value, str):
            right_name = right.value
        if {left_name, right_name} == {"sys.platform", "win32"}:
            true_platform = ["Windows"]
        elif {left_name, right_name} == {"os.name", "nt"}:
            true_platform = ["Windows"]
        else:
            return None
        if isinstance(condition.ops[0], ast.Eq):
            return true_platform
        if isinstance(condition.ops[0], ast.NotEq):
            return ["Linux"]
        return None

    for class_name, methods in classes.items():
        node = class_nodes[class_name]
        class_decorators = node.decorator_list
        for method in methods:
            method_node = next((child for child in node.body
                                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                                and child.name == method), None)
            method_decorators = [] if method_node is None else method_node.decorator_list
            decorators = class_decorators + method_decorators
            text = " ".join(_dotted(item) for item in decorators)
            row: dict[str, object] = {}
            allowed_platforms: list[str] | None = None
            for decorator in decorators:
                if not isinstance(decorator, ast.Call) or not decorator.args:
                    continue
                decorator_name = _dotted(decorator.func).split(".")[-1]
                if decorator_name not in {"skipUnless", "skipIf"}:
                    continue
                true_platforms = platform_when_true(decorator.args[0])
                if true_platforms is None:
                    continue
                if decorator_name == "skipUnless":
                    decorator_platforms = true_platforms
                else:
                    decorator_platforms = [name for name in ("Windows", "Linux") if name not in true_platforms]
                allowed_platforms = (decorator_platforms if allowed_platforms is None else
                                     [name for name in allowed_platforms if name in decorator_platforms])
            if allowed_platforms is not None:
                row["platform"] = allowed_platforms
            if "find_spec" in text and "PySide6" in text:
                row["requirements"] = ["PySide6"]
            if row:
                overrides[f"{class_name}.{method}"] = row
    return overrides


def _module_policy(module: str, tree: ast.Module, classes: dict[str, list[str]]) -> dict[str, object]:
    name = module.removeprefix("test_").lower()
    domains: list[str] = []
    if module == "test_target_owner_runtime" or any(part in name for part in ("dsv", "online", "simulation", "strategy", "protection", "kernel")):
        domains.append("trading")
    if any(part in name for part in ("runtime", "desktop", "workbench", "transport", "server", "process", "stream")):
        domains.append("runtime")
    if any(part in name for part in ("account", "broker", "statement", "reconcil", "money", "report")):
        domains.append("account")
    if any(part in name for part in ("clock", "calendar", "schedule")):
        domains.append("clock")
    if any(part in name for part in ("fault", "recovery", "ledger", "storage", "migration")):
        domains.append("recovery")

    profiles: list[str] = []
    if "trading" in domains or "recovery" in domains or "clock" in domains:
        profiles.append("Trading")
    runtime_modules = {
        "test_account_providers", "test_accounts", "test_broker_history_and_lots",
        "test_money_report", "test_money_runtime", "test_reconcile_commands",
        "test_reconciliation", "test_reconciliation_desktop", "test_reconciliation_export",
        "test_report_commands", "test_reporting", "test_session_launch",
        "test_startup_environment", "test_startup_metadata", "test_statement_workflow",
    }
    if "runtime" in domains or module in runtime_modules:
        profiles.append("Runtime")
    if module in {
        "test_values", "test_contracts", "test_configuration_catalog",
        "test_trading_calendar", "test_dsv_risk",
    }:
        profiles.append("Quick")

    requirements: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            requirements.update(alias.name.split(".")[0] for alias in node.names
                                if alias.name.split(".")[0] in {"PySide6", "tqsdk"})
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            if root in {"PySide6", "tqsdk"}:
                requirements.add(root)
    high_cost = any(part in name for part in ("process", "desktop", "workbench", "qt", "visible")) or "PySide6" in requirements
    if not high_cost and "runtime" not in domains and module not in runtime_modules:
        profiles.append("Unit")

    return {
        "profiles": sorted(set(profiles)),
        "requirements": sorted(requirements),
        "case_overrides": _case_overrides(tree, classes),
    }


def discover_case_data(test_root: Path = TEST_ROOT) -> tuple[dict[str, list[str]], dict[str, dict[str, object]]]:
    """Return module -> fully qualified unittest IDs without importing tests."""
    result: dict[str, list[str]] = {}
    policies: dict[str, dict[str, object]] = {}
    files = sorted(test_root.rglob("test*.py"))
    for path in files:
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError) as error:
            raise RegistryError(f"Cannot statically inspect {path}: {error}") from None
        if any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "load_tests"
               for node in tree.body):
            raise RegistryError(f"Dynamic unittest load_tests hook is not supported: {path}")
        modules, names = _imports(tree)
        module = _module_name(path)
        classes = _case_methods(tree, modules, names)
        if not classes:
            continue
        policies[module] = _module_policy(module, tree, classes)
        for class_name, methods in classes.items():
            ids = [f"{module}.{class_name}.{method}" for method in methods]
            if ids:
                result.setdefault(module, []).extend(ids)
    return {module: sorted(ids) for module, ids in sorted(result.items())}, policies


def discover_cases(test_root: Path = TEST_ROOT) -> dict[str, list[str]]:
    return discover_case_data(test_root)[0]


def load_manifest(path: Path = MANIFEST) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RegistryError(f"Cannot read test manifest {path}: {error}") from None
    if value.get("schema_version") != SCHEMA or not isinstance(value.get("modules"), dict):
        raise RegistryError(f"Unsupported or malformed test manifest: {path}")
    return value


def validate_manifest(manifest: dict[str, object], discovered: dict[str, list[str]]) -> list[str]:
    problems: list[str] = []
    if manifest.get("schema_version") != SCHEMA:
        problems.append("unsupported manifest schema version")
    modules = manifest.get("modules")
    if not isinstance(modules, dict):
        return problems + ["manifest modules must be an object"]

    discovered_modules = set(discovered)
    registered_modules = set(modules)
    for module in sorted(registered_modules - discovered_modules):
        problems.append(f"{module}: stale module entry")

    allowed_profiles = {"Unit", "Quick", "Trading", "Runtime"}
    for module, policy in modules.items():
        if not isinstance(policy, dict):
            problems.append(f"{module}: module policy must be an object")
            continue
        if "profiles" not in policy or set(policy) - {"profiles", "platform"}:
            problems.append(f"{module}: only profiles and optional module platform are supported")
        profiles = policy.get("profiles")
        if (
            not isinstance(profiles, list)
            or any(not isinstance(value, str) or value not in allowed_profiles for value in profiles)
            or len(profiles) != len(set(profiles))
        ):
            problems.append(f"{module}: profiles must be a unique array of supported module profiles")
        platforms = policy.get("platform")
        if "platform" in policy and (
            not isinstance(platforms, list)
            or not platforms
            or any(not isinstance(value, str) or value not in {"Windows", "Linux"} for value in platforms)
        ):
            problems.append(f"{module}: platform must be a non-empty Windows/Linux array")
    return problems


def refresh_manifest(manifest: dict[str, object], discovered: dict[str, list[str]],
                     static_policies: dict[str, dict[str, object]]) -> tuple[dict[str, object], list[str]]:
    """Sync module profile entries; individual test IDs are always discovered from AST."""
    old_modules = manifest.get("modules", {})
    assert isinstance(old_modules, dict)
    updated_modules: dict[str, object] = {}
    changes: list[str] = []

    for module in sorted(set(old_modules) | set(discovered)):
        if module not in discovered:
            changes.append(f"REMOVED MODULE {module}")
            continue
        if module not in old_modules:
            updated_modules[module] = {"profiles": list(static_policies[module]["profiles"])}
            changes.append(f"ADDED MODULE {module}")
            continue

        old_policy = old_modules[module] if isinstance(old_modules[module], dict) else {}
        profiles = old_policy.get("profiles")
        if not isinstance(profiles, list):
            profiles = list(static_policies[module]["profiles"])
        policy = {"profiles": sorted(set(profiles))}
        if "platform" in old_policy:
            policy["platform"] = old_policy["platform"]
        updated_modules[module] = policy
        if old_policy != policy:
            changes.append(f"SIMPLIFIED MODULE POLICY {module}")

    return {"schema_version": SCHEMA, "modules": updated_modules}, changes


def serialize_manifest(manifest: dict[str, object]) -> str:
    modules = manifest["modules"]
    assert isinstance(modules, dict)
    lines = [
        "{",
        f'  "schema_version": {json.dumps(SCHEMA)},',
        '  "modules": {',
    ]
    entries = sorted(modules.items())
    for index, (module, policy) in enumerate(entries):
        fields = [f'"profiles": {json.dumps(policy["profiles"], ensure_ascii=False)}']
        if "platform" in policy:
            fields.append(f'"platform": {json.dumps(policy["platform"], ensure_ascii=False)}')
        comma = "," if index + 1 < len(entries) else ""
        lines.append(f'    {json.dumps(module)}: {{{", ".join(fields)}}}{comma}')
    lines.extend(["  }", "}"])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check AST-discovered offline unittest modules and profile metadata.")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--list", action="store_true", help="print static inventory counts")
    parser.add_argument("--show-ids", action="store_true", help="print statically discovered test IDs")
    parser.add_argument("--write-initial-manifest", action="store_true",
                        help="write an initial module profile manifest")
    parser.add_argument("--refresh", action="store_true",
                        help="sync added/removed module profile entries; test IDs are not stored")
    args = parser.parse_args(argv)
    try:
        discovered, policies = discover_case_data()
        if args.show_ids:
            for module, ids in discovered.items():
                for test_id in ids:
                    print(test_id)
            print(f"{sum(map(len, discovered.values()))} statically discovered cases in {len(discovered)} modules")
            return 0
        if args.list:
            print(f"{sum(map(len, discovered.values()))} statically discovered cases in {len(discovered)} modules")
            return 0
        if args.write_initial_manifest:
            if args.manifest.exists():
                raise RegistryError(f"Refusing to overwrite existing manifest: {args.manifest}")
            document = {
                "schema_version": SCHEMA,
                "modules": {
                    module: {"profiles": list(policy["profiles"])}
                    for module, policy in policies.items()
                },
            }
            args.manifest.parent.mkdir(parents=True, exist_ok=True)
            args.manifest.write_text(serialize_manifest(document), encoding="utf-8")
            case_count = sum(map(len, discovered.values()))
            print(
                f"wrote module profiles for {len(discovered)} modules "
                f"({case_count} AST-discovered cases) to {args.manifest}"
            )
            return 0
        if args.refresh:
            manifest = load_manifest(args.manifest)
            refreshed, changes = refresh_manifest(manifest, discovered, policies)
            problems = validate_manifest(refreshed, discovered)
            if problems:
                for problem in problems:
                    print(f"registry error: {problem}", file=sys.stderr)
                return 2
            if refreshed != manifest:
                args.manifest.write_text(
                    serialize_manifest(refreshed), encoding="utf-8"
                )
                for change in changes:
                    print(change)
                print(
                    f"refreshed manifest: {len(discovered)} module profiles; "
                    f"{sum(map(len, discovered.values()))} AST-discovered cases"
                )
            else:
                print(
                    f"manifest already up to date: {len(discovered)} module profiles; "
                    f"{sum(map(len, discovered.values()))} AST-discovered cases"
                )
            return 0
        manifest = load_manifest(args.manifest)
        problems = validate_manifest(manifest, discovered)
    except RegistryError as error:
        print(f"registry error: {error}", file=sys.stderr)
        return 2
    if problems:
        for problem in problems:
            print(f"registry error: {problem}", file=sys.stderr)
        return 2
    case_count = sum(map(len, discovered.values()))
    print(
        f"manifest valid: {len(discovered)} module profiles; "
        f"{case_count} AST-discovered cases"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
