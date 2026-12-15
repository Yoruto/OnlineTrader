"""Unit tests for Standalone account report math, missing-day coverage, and GUI caching."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import QApplication, QFileDialog

from online_trader.desktop.reports import StandaloneReportsPanel
from online_trader.desktop.workbench import WorkbenchWindow
from online_trader.runtime.account_cache import BrokerHistoryWriter, initialize_cache, read_account_days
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
                for day, pre_bal, bal in [("2026-11-09", "100000", "102000"), ("2026-11-11", "102000", "105000")]:
                    funds = {"trading_day": day, "pre_balance": pre_bal, "balance": bal, "available": "85000", "margin": "20000"}
                    db.execute(
                        "INSERT INTO historical_funds(trading_day, source_name, payload_json, observed_at_utc)"
                        " VALUES(?,?,?,?)",
                        (day, "SIMNOW_CTP_SETTLEMENT", json.dumps(funds, sort_keys=True), f"{day}T07:00:00Z"),
                    )
                    db.execute(
                        "INSERT INTO history_sync_status(trading_day, category, status, source_name, record_count, reason, updated_at_utc)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (day, "FUNDS", "COMPLETE", "SIMNOW_CTP_SETTLEMENT", 1, None, f"{day}T07:00:00Z"),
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

    def test_daily_excel_export_merges_live_session_trades_and_orders_before_settlement(self):
        import tempfile
        import xml.etree.ElementTree as ET
        import zipfile
        from pathlib import Path
        from online_trader.runtime.export import export_standalone_daily_report

        live_snapshot = {
            "account_key": "SIM:SIMNOW:fake91",
            "trading_day": "2026-12-09",
            "status": "READY",
            "observed_at_utc": "2026-12-09T07:21:02Z",
            "funds": {
                "pre_balance": "20006344.32",
                "balance": "20006568.82",
                "available": "20006568.82",
                "margin": "0",
                "close_profit": "245",
                "position_profit": "0",
                "float_profit": "0",
                "commission": "20.5",
                "risk_ratio": "0",
                "deposit": "0",
                "withdraw": "0",
            },
            "trades": [
                {
                    "trading_day": "2026-12-09",
                    "trade_id": "13545",
                    "order_id": "otdsv-ru-1",
                    "contract_id": "SHFE.ru2705",
                    "direction": "BUY",
                    "offset": "OPEN",
                    "quantity": 1,
                    "price": "20165",
                    "commission": "3.0",
                    "source_time_ns": "1796735040000000000",
                },
                {
                    "trading_day": "2026-12-09",
                    "trade_id": "20594",
                    "order_id": "otdsv-ru-2",
                    "contract_id": "SHFE.ru2705",
                    "direction": "SELL",
                    "offset": "CLOSETODAY",
                    "quantity": 1,
                    "price": "20125",
                    "commission": "0",
                    "source_time_ns": "1796735318000000000",
                },
                {
                    "trading_day": "2026-12-09",
                    "trade_id": "37548",
                    "order_id": "otdsv-y-1",
                    "contract_id": "DCE.y2705",
                    "direction": "SELL",
                    "offset": "OPEN",
                    "quantity": 1,
                    "price": "8241",
                    "commission": "2.5",
                    "source_time_ns": "1796736522000000000",
                },
                {
                    "trading_day": "2026-12-09",
                    "trade_id": "61279",
                    "order_id": "otdsv-y-2",
                    "contract_id": "DCE.y2705",
                    "direction": "BUY",
                    "offset": "CLOSE",
                    "quantity": 1,
                    "price": "8205",
                    "commission": "1.25",
                    "source_time_ns": "1796738465000000000",
                },
            ],
            "orders": [
                {
                    "trading_day": "2026-12-09",
                    "order_id": "otdsv-ru-1",
                    "contract_id": "SHFE.ru2705",
                    "direction": "BUY",
                    "offset": "OPEN",
                    "quantity": 1,
                    "remaining": 0,
                    "limit_price": "20165",
                    "status": "FINISHED",
                    "last_msg": "全部成交",
                    "source_time_ns": "1796735040000000000",
                },
            ],
        }
        report = build_standalone_report(
            "SIM:SIMNOW:fake91",
            live_snapshot=live_snapshot,
        )
        self.assertEqual(len(report["trades"]), 4)
        self.assertEqual(len(report["orders"]), 1)
        self.assertEqual(report["trades"][0]["source_label"], "当前会话")
        self.assertEqual(report["overview"]["open_qty"], 2)
        self.assertEqual(report["overview"]["close_qty"], 2)

        with tempfile.TemporaryDirectory() as tmp:
            xlsx = Path(tmp) / "日报_2026-12-09.xlsx"
            saved = export_standalone_daily_report(report, xlsx, "2026-12-09", overwrite=True)
            self.assertTrue(saved.is_file())
            with zipfile.ZipFile(saved) as zf:
                wb = ET.fromstring(zf.read("xl/workbook.xml"))
                ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                sheet_names = [el.attrib["name"] for el in wb.findall(".//m:sheet", ns)]
                self.assertEqual(sheet_names, ["交易日报", "按品种", "交易明细", "委托明细", "每日权益"])
                # Sheet 3 is 交易明细: 1 header row + 4 trade rows
                trade_sheet = ET.fromstring(zf.read("xl/worksheets/sheet3.xml"))
                trade_rows = trade_sheet.findall(".//m:sheetData/m:row", ns)
                self.assertEqual(len(trade_rows), 5)
                trade_xml = zf.read("xl/worksheets/sheet3.xml").decode("utf-8")
                self.assertIn("SHFE.ru2705", trade_xml)
                self.assertIn("DCE.y2705", trade_xml)
                self.assertIn("2026-12-08 21:04:00", trade_xml)
                self.assertIn("当前会话", trade_xml)
                # Sheet 4 is 委托明细: 1 header row + 1 order row
                order_sheet = ET.fromstring(zf.read("xl/worksheets/sheet4.xml"))
                self.assertEqual(len(order_sheet.findall(".//m:sheetData/m:row", ns)), 2)

        # Fallback to view['trades'] converts strategy direction LONG/SHORT + effect OPEN/REDUCE to 买/卖
        view_only = build_standalone_report(
            "SIM:SIMNOW:fake91",
            view={
                "account_metrics": {"trading_day": "2026-12-09", "balance": "20006568.82"},
                "trades": [
                    {
                        "trading_day": "2026-12-09",
                        "contract_id": "DCE.y2705",
                        "direction": "SHORT",
                        "effect": "OPEN",
                        "offset_kind": "OPEN",
                        "quantity": 1,
                        "price": "8241",
                        "native_trade_id": "37548",
                        "source_time_ns": "1796736522000000000",
                    },
                    {
                        "trading_day": "2026-12-09",
                        "contract_id": "DCE.y2705",
                        "direction": "SHORT",
                        "effect": "REDUCE",
                        "offset_kind": "CLOSE",
                        "quantity": 1,
                        "price": "8205",
                        "native_trade_id": "61279",
                        "source_time_ns": "1796738465000000000",
                    },
                ],
            },
        )
        by_id = {row["trade_id"]: row for row in view_only["trades"]}
        self.assertEqual((by_id["37548"]["side"], by_id["37548"]["offset"]), ("卖", "开仓"))
        self.assertEqual((by_id["61279"]["side"], by_id["61279"]["offset"]), ("买", "平仓"))

        # Once official SYNCED settlement arrives for 2026-12-09, it supersedes live_snapshot without duplicates
        synced_report = build_standalone_report(
            "SIM:SIMNOW:fake91",
            trade_records=[
                {
                    "trading_day": "2026-12-09",
                    "status": "SYNCED",
                    "fact": {
                        "trade_id": "13545",
                        "contract_id": "SHFE.ru2705",
                        "direction": "BUY",
                        "offset": "OPEN",
                        "quantity": 1,
                        "price": "20165",
                        "commission": "3.0",
                    },
                },
            ],
            live_snapshot=live_snapshot,
        )
        self.assertEqual(len(synced_report["trades"]), 1)
        self.assertEqual(synced_report["trades"][0]["source_label"], "官方结算单")


class StandaloneReportsPanelCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_panel_caches_full_report_across_filter_changes(self):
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

        window = StandaloneReportsPanel(provider, run_export=lambda *_args, **_kwargs: True)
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

    def test_workbench_reports_tab_refreshes_on_show_after_background_history_sync(self):
        from concurrent.futures import Future

        account = "DEV:tab-show-reports"
        hist_day = "2026-11-09"
        today = "2026-11-10"
        trade_rows = [
            {
                "trading_day": hist_day,
                "contract_id": "DCE.p2701",
                "direction": "BUY",
                "offset": "OPEN",
                "trade_id": "trade-hist-1",
                "order_id": "ord-hist-1",
                "quantity": 2,
                "price": "8320",
                "commission": 4.0,
            },
            {
                "trading_day": hist_day,
                "contract_id": "DCE.p2701",
                "direction": "SELL",
                "offset": "CLOSE",
                "trade_id": "trade-hist-2",
                "order_id": "ord-hist-2",
                "quantity": 2,
                "price": "8350",
                "commission": 4.0,
            },
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "account-history.db"
            export_path = tmp_path / "tab-report.json"
            settings = QSettings(str(tmp_path / "workbench.ini"), QSettings.Format.IniFormat)
            writer = BrokerHistoryWriter(db_path, account, "TQ_SIMNOW")
            try:
                done = Future()
                writer.submit_day_results(
                    hist_day,
                    source_name="SIMNOW_CTP_SETTLEMENT",
                    results={
                        "FUNDS": ("COMPLETE", [{
                            "trading_day": hist_day, "pre_balance": "100000", "balance": "106000",
                            "available": "90000", "margin": "16000",
                        }], None),
                        "TRADES": ("COMPLETE", trade_rows, None),
                    },
                    result_future=done,
                )
                done.result(timeout=5.0)
            finally:
                writer.close()

            with (
                patch("online_trader.desktop.workbench.workbench_preferences", return_value=settings),
                patch("online_trader.desktop.runtime_client.client.RuntimeClientCoordinator.start"),
                patch("online_trader.desktop.runtime_client.client.RuntimeClientCoordinator.close"),
                patch("online_trader.runtime.startup_metadata.read_contract_catalog", return_value=["DCE.p2701"]),
            ):
                window = WorkbenchWindow("Standalone.Reports.ShowRefresh", runtime_view=True)
                try:
                    dashboard = window.dashboard
                    ah = dashboard.account_history
                    rp = dashboard.reports_panel
                    queued: list[dict] = []
                    ah._enqueue = queued.append

                    window.show()
                    self.app.processEvents()
                    self.assertFalse(rp.isVisible())
                    self.assertEqual(rp._report["trades"], [])

                    view = {
                        "view_schema": "workbench/1",
                        "account_key": account,
                        "kernel_boot_id": "boot-report-tab-1",
                        "checkpoint_event_seq": "1",
                        "entry_authority": "DISARMED",
                        "execution_scope": "ONLINE_SIMULATION",
                        "configuration": {
                            "rule_set_id": "DSV_TARGET_EXECUTION",
                            "config_revision": "1",
                            "scoped_contracts": ["DCE.p2701"],
                            "strategy_symbols": [],
                            "cancel_on_stop": True,
                        },
                        "connection": {
                            "broker_connected": True,
                            "synchronized": True,
                            "fault": False,
                            "recovery_required": False,
                            "storage_failed": False,
                            "clock_fault": None,
                            "pending_transactions": 0,
                        },
                        "markets": [{
                            "contract_id": "DCE.p2701",
                            "fresh": True,
                            "trading_day": today,
                            "last": "1054",
                        }],
                        "cycles": [],
                        "orders": [],
                        "trades": [],
                        "blocks": [],
                        "commands": [],
                        "policies": [{"policy_id": "auth-1", "policy_kind": "AUTHORITY"}],
                        "truncated": False,
                    }
                    window._boot = "boot-report-tab-1"
                    window.view = view
                    window._stale = False
                    window.render_view()
                    ah.ensure_account_history()

                    while queued:
                        req = queued.pop(0)
                        if req.get("kind") == "account":
                            continue
                        params = req["parameters"]
                        value = read_account_days(
                            db_path,
                            account,
                            from_day=params["from_day"],
                            to_day=params["to_day"],
                            section=params["section"],
                            cursor=params["cursor"],
                            limit=200,
                        )
                        ah.apply_account_history({
                            "request_id": req["request_id"],
                            "section": req["section"],
                            "history_generation": req["history_generation"],
                            "history_binding": req["history_binding"],
                            "value": value,
                        })
                    self.app.processEvents()

                    # Background history updated while user stayed on Home: hidden panel skipped refresh
                    self.assertFalse(rp.isVisible())
                    self.assertEqual(len(ah.account_history_records["trades"]), 2)
                    self.assertEqual(rp._report["trades"], [])

                    # Switch directly via tabs to '订单与成交' -> '对账与报表'
                    order_section = next(
                        page for page, sub in dashboard.sections.items() if sub is dashboard.order_sections
                    )
                    dashboard.order_sections.setCurrentWidget(dashboard.reports_tab)
                    dashboard.tabs.setCurrentWidget(order_section)
                    self.app.processEvents()

                    self.assertTrue(rp.isVisible())
                    self.assertEqual(
                        {row["trade_id"] for row in rp._report["trades"]},
                        {"trade-hist-1", "trade-hist-2"},
                    )
                    self.assertEqual(rp.tables["trades"].rowCount(), 2)
                    self.assertIn("成交 2 笔", rp.summary_label.text())

                    # ShowEvent while exporting must not overwrite active export status
                    rp._exporting = True
                    rp.status_label.setText("正在导出文件…")
                    rp.showEvent(QShowEvent())
                    self.assertEqual(rp.status_label.text(), "正在导出文件…")
                    rp._exporting = False

                    def _sync_export(task, *, on_success, on_error, on_busy=None):
                        saved = task()
                        on_success(saved)
                        return True

                    rp._run_export = _sync_export
                    with patch.object(QFileDialog, "getSaveFileName", return_value=(str(export_path), "JSON (*.json)")):
                        rp.export("json")
                    exported = json.loads(export_path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        {row["trade_id"] for row in exported["trades"]},
                        {"trade-hist-1", "trade-hist-2"},
                    )
                finally:
                    window._runtime_shutdown_verified = True
                    window._closing = True
                    window.close()
                    worker = window.dashboard.quote_worker
                    if worker is not None:
                        self.assertTrue(worker.wait(5_000))
                    window._finalize_diagnostic_sink(clean_shutdown=True)
                    dispose_widget(window)
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
