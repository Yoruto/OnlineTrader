"""Unit tests for Standalone account report math, missing-day coverage, and GUI caching."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from online_trader.desktop.reports import StandaloneReportsWindow
from online_trader.runtime.account_cache import initialize_cache
from online_trader.runtime.export import (
    build_standalone_report,
    load_standalone_report_from_cache,
    slice_standalone_report,
)
from tests.qt_lifecycle import dispose_widget


class StandaloneReportMathAndCoverageTests(unittest.TestCase):
    def test_period_return_pct_uses_first_day_pre_balance_anchor(self):
        funds_records = [
            {
                "trading_day": "2026-11-09",
                "observed_at_utc": "2026-11-09T07:00:00Z",
                "status": "OBSERVED",
                "fact": {"pre_balance": "100000", "balance": "105000", "available": "80000", "margin": "25000"},
            },
            {
                "trading_day": "2026-11-10",
                "observed_at_utc": "2026-11-10T07:00:00Z",
                "status": "OBSERVED",
                "fact": {"pre_balance": "105000", "balance": "110000", "available": "85000", "margin": "25000"},
            },
        ]
        report = build_standalone_report("DEV:report-math", funds_records=funds_records)
        daily = report["daily"]
        self.assertEqual(len(daily), 2)
        # Day 1: pre_balance=100000, balance=105000 -> today_pnl=5000, cumulative_pnl=5000, period_return_pct=5.00%
        self.assertEqual(daily[0]["today_pnl"], "5000")
        self.assertEqual(daily[0]["cumulative_pnl"], "5000")
        self.assertEqual(daily[0]["period_return_pct"], "5.00%")
        # Day 2: balance=110000 -> cumulative_pnl=10000, period_return_pct=10.00%
        self.assertEqual(daily[1]["cumulative_pnl"], "10000")
        self.assertEqual(daily[1]["period_return_pct"], "10.00%")

        # Sliced report starting on Day 2 re-anchors to Day 2's pre_balance (105000)
        sliced = slice_standalone_report(report, from_day="2026-11-10", to_day="2026-11-10")
        direct = build_standalone_report(
            "DEV:report-math", funds_records=funds_records, from_day="2026-11-10", to_day="2026-11-10",
        )
        self.assertEqual(sliced["daily"], direct["daily"])
        self.assertEqual(sliced["daily"][0]["cumulative_pnl"], "5000")
        self.assertEqual(sliced["daily"][0]["period_return_pct"], "4.76%")

    def test_load_standalone_report_from_cache_populates_missing_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "account-history.db"
            initialize_cache(db_path, "DEV:cache-gap", "TQSDK_SIM")
            with closing(sqlite3.connect(db_path)) as db:
                for seq, (day, pre_bal, bal) in enumerate(
                    [("2026-11-09", "100000", "102000"), ("2026-11-11", "102000", "105000")],
                    start=1,
                ):
                    payload = {
                        "account_key": "DEV:cache-gap",
                        "snapshot_id": f"snap-{seq}",
                        "trading_day": day,
                        "gateway_identity": "gw-1",
                        "source_epoch": 1,
                        "complete": True,
                        "funds": {"pre_balance": pre_bal, "balance": bal, "available": "85000", "margin": "20000"},
                        "positions": [],
                        "orders": [],
                        "trades": [],
                    }
                    raw = json.dumps(payload, sort_keys=True)
                    db.execute(
                        "INSERT INTO broker_snapshots"
                        "(snapshot_id, trading_day, gateway_identity, source_epoch, observed_at_utc, complete, payload_json, payload_hash)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        (f"snap-{seq}", day, "gw-1", 1, f"{day}T07:00:00Z", 1, raw, f"hash-{seq}"),
                    )
                db.commit()

            report = load_standalone_report_from_cache(
                db_path, "DEV:cache-gap", from_day="2026-11-09", to_day="2026-11-12",
            )
            self.assertEqual(report["overview"]["observed_days"], 2)
            self.assertEqual(report["overview"]["incomplete_days"], 0)
            # 2026-11-10 and 2026-11-12 were not observed in [2026-11-09, 2026-11-12]
            self.assertEqual(report["overview"]["missing_days"], 2)
            statuses = {item["trading_day"]: item["status"] for item in report["coverage"]}
            self.assertEqual(statuses["2026-11-09"], "OBSERVED_PARTIAL")
            self.assertEqual(statuses["2026-11-10"], "NOT_OBSERVED")
            self.assertEqual(statuses["2026-11-11"], "OBSERVED_PARTIAL")
            self.assertEqual(statuses["2026-11-12"], "NOT_OBSERVED")

    def test_cashflow_adjusted_pnl_and_return_rate_handling(self):
        # Single day with +50,000 deposit and -2,000 actual trading loss (100k -> 148k)
        funds_with_deposit = [
            {
                "trading_day": "2026-11-09",
                "observed_at_utc": "2026-11-09T07:00:00Z",
                "status": "OBSERVED",
                "fact": {
                    "pre_balance": "100000", "balance": "148000",
                    "deposit": "50000", "withdraw": "0",
                    "available": "120000", "margin": "28000",
                },
            },
            {
                "trading_day": "2026-11-10",
                "observed_at_utc": "2026-11-10T07:00:00Z",
                "status": "OBSERVED",
                "fact": {
                    "pre_balance": "148000", "balance": "141000",
                    "deposit": "0", "withdraw": "10000",
                    "available": "115000", "margin": "26000",
                },
            },
        ]
        report = build_standalone_report("DEV:cashflow", funds_records=funds_with_deposit)
        d1, d2 = report["daily"]
        # Day 1: 148000 - 100000 - 50000 = -2000; non-zero cashflow -> return rate unavailable
        self.assertEqual(d1["net_cashflow"], "50000")
        self.assertEqual(d1["today_pnl"], "-2000")
        self.assertEqual(d1["cumulative_pnl"], "-2000")
        self.assertIsNone(d1["period_return_pct"])
        self.assertEqual(d1["pnl_basis"], "CASHFLOW_ADJUSTED")
        # Day 2: 141000 - 148000 - (-10000) = +3000; cumulative: 141000 - 100000 - (50000 - 10000) = +1000
        self.assertEqual(d2["net_cashflow"], "-10000")
        self.assertEqual(d2["today_pnl"], "3000")
        self.assertEqual(d2["cumulative_pnl"], "1000")
        self.assertIsNone(d2["period_return_pct"])
        self.assertEqual(d2["pnl_basis"], "CASHFLOW_ADJUSTED")

        # Sliced report matches direct build
        sliced = slice_standalone_report(report, from_day="2026-11-10", to_day="2026-11-10")
        direct = build_standalone_report(
            "DEV:cashflow", funds_records=funds_with_deposit, from_day="2026-11-10", to_day="2026-11-10",
        )
        self.assertEqual(sliced["daily"], direct["daily"])
        self.assertEqual(sliced["daily"][0]["cumulative_pnl"], "3000")
        self.assertIsNone(sliced["daily"][0]["period_return_pct"])

        # Zero cashflow explicitly reported -> return rate is computed normally
        funds_zero_cf = [
            {
                "trading_day": "2026-11-09",
                "observed_at_utc": "2026-11-09T07:00:00Z",
                "status": "OBSERVED",
                "fact": {"pre_balance": "100000", "balance": "105000", "deposit": "0", "withdraw": "0"},
            },
        ]
        rep_zero = build_standalone_report("DEV:zero-cf", funds_records=funds_zero_cf)
        self.assertEqual(rep_zero["daily"][0]["today_pnl"], "5000")
        self.assertEqual(rep_zero["daily"][0]["period_return_pct"], "5.00%")
        self.assertEqual(rep_zero["daily"][0]["pnl_basis"], "CASHFLOW_ADJUSTED")

        # Mixed coverage (day 1 has cashflow, day 2 missing) -> do not assume day 2 cashflow is 0
        funds_mixed = [
            funds_with_deposit[0],
            {
                "trading_day": "2026-11-10",
                "observed_at_utc": "2026-11-10T07:00:00Z",
                "status": "OBSERVED",
                "fact": {"pre_balance": "148000", "balance": "150000"},
            },
        ]
        rep_mixed = build_standalone_report("DEV:mixed-cf", funds_records=funds_mixed)
        self.assertIsNone(rep_mixed["daily"][1]["deposit"])
        self.assertIsNone(rep_mixed["daily"][1]["withdraw"])
        self.assertIsNone(rep_mixed["daily"][1]["cumulative_pnl"])
        self.assertIsNone(rep_mixed["daily"][1]["period_return_pct"])
        self.assertEqual(rep_mixed["daily"][1]["pnl_basis"], "MIXED_CASHFLOW_COVERAGE")


class StandaloneReportsWindowCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_window_caches_full_report_across_filter_changes(self):
        funds_records = [
            {
                "trading_day": "2026-11-09",
                "observed_at_utc": "2026-11-09T07:00:00Z",
                "status": "OBSERVED",
                "fact": {"pre_balance": "100000", "balance": "105000", "available": "80000", "margin": "25000"},
            },
            {
                "trading_day": "2026-11-10",
                "observed_at_utc": "2026-11-10T07:00:00Z",
                "status": "OBSERVED",
                "fact": {"pre_balance": "105000", "balance": "110000", "available": "85000", "margin": "25000"},
            },
        ]
        calls = []

        def provider(from_day, to_day):
            calls.append((from_day, to_day))
            return build_standalone_report(
                "DEV:ui-cache", funds_records=funds_records, from_day=from_day, to_day=to_day,
            )

        window = StandaloneReportsWindow(provider)
        try:
            # Initial load calls provider once for full report
            self.assertEqual(calls, [(None, None)])
            self.assertEqual(len(window._report["daily"]), 2)

            # Changing date filter slices cached full report without calling provider again
            idx = window.from_day.findData("2026-11-10")
            window.from_day.setCurrentIndex(idx)
            self.assertEqual(calls, [(None, None)])
            self.assertEqual(len(window._report["daily"]), 1)
            self.assertEqual(window._report["daily"][0]["trading_day"], "2026-11-10")

            # Explicit refresh reloads the full report once
            window.refresh(reload_full=True)
            self.assertEqual(calls, [(None, None), (None, None)])
        finally:
            dispose_widget(window)
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
