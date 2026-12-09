"""Unified runner & acceptance report generator for the 10-domain Full-Market Simulation Suite."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = ROOT / "src"
for entry in (str(ROOT), str(SRC_ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from qa.e2e import assert_offline_qa_environment

DOMAIN_MODULES: tuple[str, ...] = (
    "qa.scenarios.fullmarket.domain_01_market_time",
    "qa.scenarios.fullmarket.domain_02_strategy_lifecycle",
    "qa.scenarios.fullmarket.domain_03_order_execution",
    "qa.scenarios.fullmarket.domain_04_position_management",
    "qa.scenarios.fullmarket.domain_05_risk_control",
    "qa.scenarios.fullmarket.domain_06_account_funds",
    "qa.scenarios.fullmarket.domain_07_trading_day_rollover",
    "qa.scenarios.fullmarket.domain_08_persistence_recovery",
    "qa.scenarios.fullmarket.domain_09_ui_operations",
    "qa.scenarios.fullmarket.domain_10_stats_performance",
    "qa.scenarios.fullmarket.continuous_replay",
)


def run_full_suite(
    *,
    work_dir: Path | None = None,
    domains: list[str] | None = None,
    report_path: Path | None = None,
) -> dict[str, Any]:
    assert_offline_qa_environment(block_tqsdk=True)
    owns_tmp = work_dir is None
    base_dir = (
        Path(tempfile.mkdtemp(prefix="ot-fullmarket-suite-"))
        if owns_tmp
        else Path(work_dir).resolve()
    )
    base_dir.mkdir(parents=True, exist_ok=True)

    selected = [
        mod_name
        for mod_name in DOMAIN_MODULES
        if not domains or any(d in mod_name for d in domains)
    ]

    domain_reports: list[dict[str, Any]] = []
    total_pass = 0
    total_fail = 0
    for mod_name in selected:
        mod = importlib.import_module(mod_name)
        sub_dir = base_dir / mod_name.rsplit(".", 1)[-1]
        sub_dir.mkdir(parents=True, exist_ok=True)
        rep = mod.run(sub_dir)
        evidence_report = sub_dir / "evidence" / "report.json"
        if not evidence_report.is_file():
            evidence_report.parent.mkdir(parents=True, exist_ok=True)
            evidence_report.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        domain_reports.append(rep)
        counts = rep.get("counts") or {}
        total_pass += int(counts.get("PASS", 0))
        total_fail += int(counts.get("FAIL", 0))

    summary = {
        "schema_version": "ONLINE_TRADER_FULLMARKET_SUITE_REPORT/1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "status": "PASS" if total_fail == 0 and total_pass > 0 else "FAIL",
        "counts": {"PASS": total_pass, "FAIL": total_fail, "TOTAL": total_pass + total_fail},
        "domains_executed": len(domain_reports),
        "domains": domain_reports,
        "work_dir": str(base_dir),
    }
    if report_path is not None:
        rpath = Path(report_path).resolve()
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run OnlineTrader 10-domain Full-Market Simulation Suite.")
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--domain", action="append", default=None, help="Filter domain module substring (e.g. domain_01)")
    parser.add_argument("--report", type=Path, default=None, help="Optional JSON report output path")
    args = parser.parse_args(argv)
    summary = run_full_suite(work_dir=args.work_dir, domains=args.domain, report_path=args.report)
    print(json.dumps({
        "status": summary["status"],
        "counts": summary["counts"],
        "domains": [
            {"domain": d["domain"], "status": d["status"], "counts": d["counts"], "failure": d["failure"]}
            for d in summary["domains"]
        ],
    }, ensure_ascii=False, indent=2))
    return 0 if summary["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
