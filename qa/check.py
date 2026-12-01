"""Independent offline check gate, with immutable machine-readable run evidence."""

from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
from pathlib import Path
import platform
import sqlite3
import sys
import unittest
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from online_trader import __version__
from scripts.static_gate import check_ast_boundaries, check_compile, run_ruff_check


def main():
    output=ROOT/"output/checks"/(datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex[:8])
    output.mkdir(parents=True)
    sources=sorted((ROOT/"src").rglob("*.py"))+sorted((ROOT/"src/online_trader/resources").glob("*"))
    before={str(path.relative_to(ROOT)):hashlib.sha256(path.read_bytes()).hexdigest() for path in sources if path.is_file()}
    validation_files=sorted((ROOT/'tests').rglob('*.py'))+sorted((ROOT/'qa').rglob('*.py'))+[
        ROOT/'scripts/check.ps1',ROOT/'scripts/static_gate.py',ROOT/'pyproject.toml',ROOT/'requirements-core.lock',
        ROOT/'requirements-desktop.lock',ROOT/'requirements-build.lock']+sorted((ROOT/'docs').glob('spec-*.json'))
    if (ROOT/'requirements-dev.lock').exists():
        validation_files.append(ROOT/'requirements-dev.lock')
    validation_before={str(path.relative_to(ROOT)):hashlib.sha256(path.read_bytes()).hexdigest() for path in validation_files}
    violations=check_ast_boundaries(ROOT)
    def _matches_digest(path, digest):
        raw = path.read_bytes()
        return hashlib.sha256(raw).hexdigest() == digest or hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() == digest
    manifest=json.loads((ROOT/"docs/spec-source.json").read_text(encoding="utf-8"))
    workbench=json.loads((ROOT/"docs/spec-extension-workbench.json").read_text(encoding="utf-8"))
    extended=workbench.get("extends_copied_resources",{})
    for source,digest in extended.items():
        if manifest["copied_specification_resources"].get(source)!=digest or Path(source).name not in workbench["resources"]:
            violations.append("extension-source-drift:"+source)
    for source,digest in manifest["copied_specification_resources"].items():
        actual=ROOT/"src/online_trader/resources"/Path(source).name
        if source in extended:
            digest=workbench["resources"].get(Path(source).name)
        if not _matches_digest(actual, digest):violations.append("spec-resource-drift:"+source)
    for manifest_name in ("spec-extension-dsv-protection.json","spec-extension-dsv-execution.json","spec-extension-dsv-online.json","spec-extension-workbench.json"):
        extension=json.loads((ROOT/"docs"/manifest_name).read_text(encoding="utf-8"))
        for name,digest in extension["resources"].items():
            actual=ROOT/"src/online_trader/resources"/name
            if not _matches_digest(actual, digest):violations.append("extension-resource-drift:"+name)
    compiled=check_compile(ROOT)
    ruff_status, ruff_code = run_ruff_check(require_ruff=True, root=ROOT)
    suite=unittest.defaultTestLoader.discover(str(ROOT/"tests"))
    with (output/"check.log").open("w",encoding="utf-8") as stream:
        result=unittest.TextTestRunner(stream=stream,verbosity=2).run(suite)
    after={str(path.relative_to(ROOT)):hashlib.sha256(path.read_bytes()).hexdigest() for path in sources if path.is_file()}
    validation_after={str(path.relative_to(ROOT)):hashlib.sha256(path.read_bytes()).hexdigest() for path in validation_files}
    passed=bool(result.testsRun and result.wasSuccessful() and not result.skipped and not result.expectedFailures
                and not result.unexpectedSuccesses and compiled and ruff_code==0 and not violations and before==after and validation_before==validation_after)
    report={"status":"passed" if passed else "failed","product_version":__version__,"scope":"offline native calendar-bound order/fill days, cross-day pending-fact consumption, cycle/target/bucket close reservations and final send checks plus prior accounts/workbench/DSV/G2/Windows IPC; zero SDK connections or real orders; no cross-day online send, online acceptance, performance or durability claim",
        "python":sys.version,"platform":platform.platform(),"sqlite":sqlite3.sqlite_version,
        "dependencies":{n:importlib.metadata.version(n) for n in ["jsonschema","referencing","PySide6"]},
        "tests":result.testsRun,"failures":len(result.failures),"errors":len(result.errors),"skipped":len(result.skipped),
        "compile_passed":compiled,"ruff_status":ruff_status,"ruff_passed":ruff_code==0,"boundary_violations":violations,"source_stable":before==after,"source_sha256":after,
        "validation_stable":validation_before==validation_after,"validation_sha256":validation_after}
    (output/"result.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"{report['status']}: {result.testsRun} tests; {len(result.failures)} failures; {len(result.errors)} errors; {len(result.skipped)} skipped")
    print(output/"result.json")
    if not passed:
        print((output/"check.log").read_text(encoding="utf-8"))
    return 0 if passed else 1


if __name__=="__main__":raise SystemExit(main())
