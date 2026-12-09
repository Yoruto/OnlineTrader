"""PR-3 acceptance tests for official-settlement-only account-history.db (Schema v2)."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.runtime.account_cache import (
    BrokerHistoryWriter,
    _open_readonly,
    broker_report,
    read_account_days,
    read_history_sync_days,
    read_history_sync_status,
    _aggregate_category_status,
)
from online_trader.runtime.export import load_standalone_report_from_cache
from online_trader.runtime.history_sync import (
    AccountHistorySyncWorker,
    compute_recent_trading_days,
    resolve_ended_trading_days,
    SimNowCtpHistorySource,
)
from online_trader.runtime.owner_tick import execute_owner_tick


class OfficialSettlementHistoryV2Tests(unittest.TestCase):
    @staticmethod
    def _account_history_panel_for_test():
        from online_trader.desktop.workbench_ui.account_history import AccountHistoryPanel

        panel = AccountHistoryPanel.__new__(AccountHistoryPanel)
        panel.account_history_binding = ("SIM:SIMNOW:history-ui", "boot-1", "2026-11-13")
        panel.account_history_generation = 1
        panel.account_history_pending = set()
        panel.account_history_records = {
            "funds": {("2026-11-12", "SIMNOW", "old"): {"record_id": "old"}},
            "orders": {},
            "trades": {},
        }
        panel.account_history_staging = {}
        panel.account_history_coverage = []
        panel.account_history_sync_status = {}
        panel.account_history_error = None
        panel._accepts_response = lambda _response: True
        panel._render_account_history = lambda: None
        queued = []
        panel._enqueue_account_history = lambda section, cursor: queued.append((section, cursor))
        return panel, queued

    @staticmethod
    def _account_history_response(panel, request_id, records, next_cursor):
        return {
            "request_id": request_id,
            "section": "funds",
            "value": {
                "account_key": panel.account_history_binding[0],
                "schema_version": "ONLINE_TRADER_ACCOUNT_DAY_HISTORY/1",
                "coverage": [],
                "sync_status": {},
                "records": records,
                "next_cursor": next_cursor,
            },
        }

    def test_account_history_refresh_replaces_section_only_after_last_page(self) -> None:
        panel, queued = self._account_history_panel_for_test()
        panel.account_history_pending.add("page-1")
        panel.apply_account_history(self._account_history_response(
            panel, "page-1",
            [{"trading_day": "2026-11-13", "gateway_identity": "SIMNOW", "record_id": "new-1"}],
            "next",
        ))
        self.assertEqual(
            set(panel.account_history_records["funds"]),
            {("2026-11-12", "SIMNOW", "old")},
            "The last good view must remain visible while another page is loading",
        )
        self.assertEqual(queued, [("funds", "next")])

        panel.account_history_pending.add("page-2")
        panel.apply_account_history(self._account_history_response(
            panel, "page-2",
            [{"trading_day": "2026-11-13", "gateway_identity": "SIMNOW", "record_id": "new-2"}],
            None,
        ))
        self.assertEqual(
            set(panel.account_history_records["funds"]),
            {
                ("2026-11-13", "SIMNOW", "new-1"),
                ("2026-11-13", "SIMNOW", "new-2"),
            },
        )
        self.assertNotIn("funds", panel.account_history_staging)

    def test_account_history_empty_refresh_clears_stale_section(self) -> None:
        panel, _queued = self._account_history_panel_for_test()
        panel.account_history_pending.add("empty-page")
        panel.apply_account_history(self._account_history_response(panel, "empty-page", [], None))
        self.assertEqual(panel.account_history_records["funds"], {})

    def test_account_history_failed_refresh_keeps_last_complete_section(self) -> None:
        panel, _queued = self._account_history_panel_for_test()
        previous = dict(panel.account_history_records["funds"])
        panel.account_history_pending.add("page-1")
        panel.apply_account_history(self._account_history_response(
            panel, "page-1",
            [{"trading_day": "2026-11-13", "gateway_identity": "SIMNOW", "record_id": "partial"}],
            "next",
        ))
        panel.account_history_pending.add("page-2")
        panel.fail_account_history({"request_id": "page-2", "section": "funds", "code": "E_STORAGE"})
        self.assertEqual(panel.account_history_records["funds"], previous)
        self.assertNotIn("funds", panel.account_history_staging)
        self.assertEqual(panel.account_history_error, "E_STORAGE")

    def test_e2e_runner_writes_scenario_report_path(self) -> None:
        from qa.test_runner import _execute_e2e_scenarios

        report = {
            "scenario": "FULLMARKET-TEST",
            "status": "PASS",
            "rounds_recorded": 1,
            "counts": {"PASS": 1, "FAIL": 0, "TOTAL": 1},
            "cases": [{"case_id": "D1", "status": "PASS"}],
            "failure": None,
        }
        fake_module = SimpleNamespace(run=lambda _work_dir: report)
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch("qa.e2e.runner._load_scenario_module", return_value=fake_module),
                patch("qa.e2e.assert_offline_qa_environment"),
            ):
                results = _execute_e2e_scenarios(
                    ("fullmarket/domain_01_market_time.py",),
                    Path(tmp),
                )
            self.assertEqual(results[0]["status"], "PASS")
            report_path = Path(results[0]["report_path"])
            self.assertTrue(report_path.is_file())
            self.assertEqual(json.loads(report_path.read_text(encoding="utf-8")), report)

    def test_range_status_is_partial_when_complete_and_unavailable_are_mixed(self) -> None:
        rows = [
            {'trading_day': '2026-11-12', 'status': 'COMPLETE', 'record_count': 2,
             'updated_at_utc': '2026-11-12T10:00:00Z', 'reason': None, 'source_name': 'SIMNOW'},
            {'trading_day': '2026-11-13', 'status': 'UNAVAILABLE', 'record_count': 0,
             'updated_at_utc': '2026-11-13T10:00:00Z', 'reason': '通道不可用', 'source_name': 'TQ'},
        ]
        result = _aggregate_category_status(rows, 'TRADES')
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertIn('2026-11-13', result['reason'])

    def test_simnow_statement_without_date_is_failed_not_complete_empty(self) -> None:
        day = '2026-11-12'
        source = SimNowCtpHistorySource(
            credential_source=object(),
            fetcher=lambda **_kwargs: {
                'ok': True,
                'days': {day: {'statement_day': None, 'trades': [], 'positions': [], 'funds': None}},
            },
        )
        with patch('online_trader.gateway.simnow.credentials', return_value={
            'simnow_username': 'user', 'simnow_password': 'password',
        }):
            result = source.fetch_days([day], account_key='SIM:SIMNOW:test', provider='TQ_SIMNOW')
        for category in ('TRADES', 'POSITIONS', 'FUNDS'):
            self.assertEqual(result[day][category][0], 'FAILED')
            self.assertIn('缺少结算日期', result[day][category][2])

    def test_broker_report_uses_one_wal_snapshot_while_writer_commits(self) -> None:
        day = '2026-11-12'
        account = 'SIM:SIMNOW:wal-snapshot'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'account-history.db'
            writer = BrokerHistoryWriter(path, account, 'TQ_SIMNOW')
            try:
                writer.submit_day_results(
                    day, source_name='SIMNOW_CTP_SETTLEMENT',
                    results={
                        'FUNDS': ('COMPLETE', [{'trading_day': day, 'balance': '100'}], None),
                        'TRADES': ('COMPLETE', [{
                            'trading_day': day, 'contract_id': 'SHFE.rb2701', 'direction': 'BUY',
                            'offset': 'OPEN', 'trade_id': '1', 'quantity': 1, 'price': '10',
                        }], None),
                    },
                )
            finally:
                writer.close()

            real_open = __import__('online_trader.runtime.account_cache', fromlist=['_open_readonly'])._open_readonly

            class InterleavedCursor:
                def __init__(self, cursor):
                    self._cursor = cursor

                def __iter__(self):
                    rows = list(self._cursor)
                    with closing(sqlite3.connect(path)) as concurrent_writer:
                        concurrent_writer.execute(
                            "UPDATE historical_trades SET payload_json=?",
                            ('{"quantity":9,"price":"999"}',),
                        )
                        concurrent_writer.commit()
                    return iter(rows)

            class InterleavedConnection:
                def __init__(self, connection):
                    self._connection = connection

                def execute(self, sql, parameters=()):
                    cursor = self._connection.execute(sql, parameters)
                    if 'FROM historical_funds' in sql:
                        return InterleavedCursor(cursor)
                    return cursor

                def close(self):
                    self._connection.close()

            with patch('online_trader.runtime.account_cache._open_readonly',
                       side_effect=lambda _target: InterleavedConnection(real_open(path))):
                report = broker_report(path, account)
            self.assertEqual(report['daily'][0]['balance'], '100')
            self.assertEqual(report['trades'][0]['quantity'], 1)
            self.assertEqual(report['trades'][0]['price'], '10')

    def test_old_trade_cache_upgrades_and_history_table_distinguishes_zero_fee(self) -> None:
        from PySide6.QtWidgets import QApplication

        from online_trader.desktop.workbench_ui.account_history import ACCOUNT_TRADE_HEADERS, account_trade_cells
        from online_trader.desktop.workbench_ui.tables import populate, table

        app = QApplication.instance() or QApplication([])
        day = '2026-12-08'
        account = 'SIM:SIMNOW:commission-test'
        trade = {'trading_day': day, 'contract_id': 'SHFE.rb2701', 'direction': 'BUY',
                 'offset': 'OPEN', 'trade_id': 'legacy', 'quantity': 1, 'price': '3500'}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'account-history.db'
            writer = BrokerHistoryWriter(path, account, 'TQ_SIMNOW')
            try:
                writer.submit_day_results(day, source_name='SIMNOW_CTP_SETTLEMENT',
                                          results={'TRADES': ('COMPLETE', [trade], None)})
            finally:
                writer.close()
            with closing(sqlite3.connect(path)) as db:
                db.execute('ALTER TABLE historical_trades DROP COLUMN commission')
                db.commit()

            old_report = load_standalone_report_from_cache(path, account, from_day=day, to_day=day)
            self.assertEqual({row['trade_id']: row['commission'] for row in old_report['trades']},
                             {'legacy': None})
            writer = BrokerHistoryWriter(path, account, 'TQ_SIMNOW')
            try:
                with closing(sqlite3.connect(path)) as db:
                    self.assertIn('commission', {row[1] for row in db.execute('PRAGMA table_info(historical_trades)')})
                legacy = read_account_days(path, account, from_day=day, to_day=day, section='trades')['records'][0]
                self.assertIsNone(legacy['fact']['commission'])
                zero = dict(trade, trade_id='zero', commission=0.0)
                paid = dict(trade, trade_id='paid', commission=1234.5)
                writer.submit_day_results(day, source_name='SIMNOW_CTP_SETTLEMENT',
                                          results={'TRADES': ('COMPLETE', [trade, zero, paid], None)})
            finally:
                writer.close()

            page = read_account_days(path, account, from_day=day, to_day=day, section='trades')
            grid = table(ACCOUNT_TRADE_HEADERS)
            populate(grid, (account_trade_cells(row) for row in page['records']))
            app.processEvents()
            fee_col = next(col for col, title in enumerate(ACCOUNT_TRADE_HEADERS) if '手续费' in title)
            self.assertEqual({grid.item(row, 1).text(): grid.item(row, fee_col).text()
                              for row in range(grid.rowCount())},
                             {'legacy': '—', 'zero': '0.00', 'paid': '1234.50'})
            grid.close()
            report = load_standalone_report_from_cache(path, account, from_day=day, to_day=day)
            self.assertEqual({row['trade_id']: row['commission'] for row in report['trades']},
                             {'legacy': None, 'zero': '0', 'paid': '1234.5'})

    def test_trade_primary_key_allows_cross_exchange_and_direction_offset_coexistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'SIM:SIMNOW:key-test'
            writer = BrokerHistoryWriter(db_path, account_key, 'TQ_SIMNOW')
            try:
                trades = [
                    {'trading_day': '2026-11-10', 'contract_id': 'SHFE.rb2701', 'direction': 'BUY', 'offset': 'OPEN', 'trade_id': '100', 'quantity': 1, 'price': '3500'},
                    {'trading_day': '2026-11-10', 'contract_id': 'DCE.m2701', 'direction': 'BUY', 'offset': 'OPEN', 'trade_id': '100', 'quantity': 2, 'price': '3100'},
                    {'trading_day': '2026-11-10', 'contract_id': 'SHFE.rb2701', 'direction': 'SELL', 'offset': 'OPEN', 'trade_id': '100', 'quantity': 1, 'price': '3510'},
                    {'trading_day': '2026-11-10', 'contract_id': 'SHFE.rb2701', 'direction': 'BUY', 'offset': 'CLOSE', 'trade_id': '100', 'quantity': 1, 'price': '3520'},
                ]
                writer.submit_day_results(
                    '2026-11-10',
                    source_name='SIMNOW_CTP_SETTLEMENT',
                    results={'TRADES': ('COMPLETE', trades, None)},
                )
                # Re-submitting identical business keys with updated price must stay idempotent (4 rows, not 8).
                updated = [dict(t) for t in trades]
                updated[0]['price'] = '3505'
                writer.submit_day_results(
                    '2026-11-10',
                    source_name='SIMNOW_CTP_SETTLEMENT',
                    results={'TRADES': ('COMPLETE', updated, None)},
                )
            finally:
                writer.close()

            page = read_account_days(db_path, account_key, from_day='2026-11-10', to_day='2026-11-10', section='trades')
            self.assertEqual(len(page['records']), 4)
            by_key = {
                (r['fact']['contract_id'], r['fact']['direction'], r['fact']['offset'], r['fact']['trade_id']): r['fact']['price']
                for r in page['records']
            }
            self.assertEqual(by_key[('SHFE.rb2701', 'BUY', 'OPEN', '100')], '3505')
            self.assertEqual(by_key[('DCE.m2701', 'BUY', 'OPEN', '100')], '3100')
            self.assertEqual(by_key[('SHFE.rb2701', 'SELL', 'OPEN', '100')], '3510')
            self.assertEqual(by_key[('SHFE.rb2701', 'BUY', 'CLOSE', '100')], '3520')

    def test_contract_id_without_exchange_prefix_is_rejected_and_preserves_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'SIM:SIMNOW:prefix'
            writer = BrokerHistoryWriter(db_path, account_key, 'TQ_SIMNOW')
            try:
                writer.submit_day_results(
                    '2026-11-10',
                    source_name='SIMNOW_CTP_SETTLEMENT',
                    results={'TRADES': ('COMPLETE', [
                        {'trading_day': '2026-11-10', 'contract_id': 'rb2701', 'direction': 'BUY', 'offset': 'OPEN', 'trade_id': '1'},
                    ], None)},
                )
            finally:
                writer.close()
            status = read_history_sync_status(db_path, account_key)
            self.assertEqual(status['TRADES']['status'], 'FAILED')
            rep = broker_report(db_path, account_key)
            self.assertEqual(rep['trades'], [])

    def test_ended_trading_days_exclude_current_day_and_never_guess_mon_fri(self) -> None:
        self.assertEqual(resolve_ended_trading_days(current_trading_day='2026-11-16', trading_days_calendar=None), [])
        self.assertEqual(resolve_ended_trading_days(current_trading_day='2026-11-16', trading_days_calendar=()), [])
        self.assertIsNone(compute_recent_trading_days('2026-11-16', None))
        cal = ('2026-11-12', '2026-11-13', '2026-11-16')
        self.assertEqual(
            resolve_ended_trading_days(current_trading_day='2026-11-16', trading_days_calendar=cal),
            ['2026-11-12', '2026-11-13'],
        )

    def test_duplicate_click_is_rejected_and_full_sync_batches_by_calendar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'SIM:SIMNOW:batch'
            writer = BrokerHistoryWriter(db_path, account_key, 'TQ_SIMNOW')
            gate = threading.Event()
            seen_batches: list[list[str]] = []

            class BatchSource:
                source_name = 'SIMNOW_CTP_SETTLEMENT'
                max_days_per_sync = 2

                def fetch_days(self, days, *, account_key, provider):
                    seen_batches.append(list(days))
                    gate.wait(timeout=3.0)
                    return {
                        d: {
                            'TRADES': ('COMPLETE_EMPTY', [], None),
                            'POSITIONS': ('COMPLETE_EMPTY', [], None),
                            'FUNDS': ('COMPLETE', [{'trading_day': d, 'balance': '100000'}], None),
                        }
                        for d in days
                    }

            done = threading.Event()
            worker = AccountHistorySyncWorker(
                writer,
                account_key=account_key,
                provider='TQ_SIMNOW',
                source=BatchSource(),
                trading_days_calendar=('2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13'),
                current_trading_day='2026-11-13',
                on_complete=lambda _res: done.set(),
            )
            try:
                ok1, _ = worker.request_full_sync()
                self.assertTrue(ok1)
                ok2, reason2 = worker.request_full_sync()
                self.assertFalse(ok2)
                self.assertIn('正在执行', reason2 or '')
                gate.set()
                self.assertTrue(done.wait(timeout=5.0))
            finally:
                worker.close()
                writer.close()

            self.assertEqual(seen_batches, [['2026-11-09', '2026-11-10'], ['2026-11-11', '2026-11-12']])

    def test_readonly_connection_rejects_writes_and_coexists_with_wal_writer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'SIM:SIMNOW:ro'
            writer = BrokerHistoryWriter(db_path, account_key, 'TQ_SIMNOW')
            try:
                writer.submit_day_results(
                    '2026-11-10',
                    source_name='SIMNOW_CTP_SETTLEMENT',
                    results={'FUNDS': ('COMPLETE', [{'trading_day': '2026-11-10', 'balance': '123456'}], None)},
                )
            finally:
                writer.close()

            with closing(_open_readonly(db_path)) as ro:
                with self.assertRaises(sqlite3.OperationalError):
                    ro.execute("DELETE FROM historical_funds")
            rep = broker_report(db_path, account_key)
            self.assertEqual(rep['daily'][0]['balance'], '123456')

    def test_owner_tick_never_touches_history_writer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            owner = SimpleNamespace(
                step=lambda **_kw: {'type': 'ROUND'},
                health_summary=lambda: {'synchronized': True, 'running': False, 'owner_fault_code': None},
                session=SimpleNamespace(_failed=False),
            )
            poison = SimpleNamespace(
                offer=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('must not call offer')),
                submit_day_results=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('must not call submit_day_results')),
            )
            execute_owner_tick(
                owner,
                binding=SimpleNamespace(boot_id='boot-1', account_key='DEV:a'),
                current_trading_day=lambda: '2026-11-13',
                is_complete=lambda: True,
                history_writer=poison,
                status_path=Path(tmp) / 'status.json',
                diagnostics_path=Path(tmp) / 'diag.json',
                loop_state={},
            )

    def test_write_failure_propagates_failed_status_and_recovers_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'SIM:SIMNOW:write-fail'
            writer = BrokerHistoryWriter(db_path, account_key, 'TQ_SIMNOW')
            real_write = writer._write_history_batch
            inject_fail = {'armed': True}

            def flaky_write(batch: dict) -> None:
                statuses = {st for st, _rows, _reason in batch['results'].values()}
                if inject_fail['armed'] and 'RUNNING' not in statuses:
                    raise sqlite3.OperationalError('database is locked')
                real_write(batch)

            writer._write_history_batch = flaky_write  # type: ignore[method-assign]

            class OneDaySource:
                source_name = 'SIMNOW_CTP_SETTLEMENT'

                def fetch_days(self, days, *, account_key, provider):
                    return {
                        d: {
                            'TRADES': ('COMPLETE_EMPTY', [], None),
                            'POSITIONS': ('COMPLETE_EMPTY', [], None),
                            'FUNDS': ('COMPLETE', [{'trading_day': d, 'balance': '200000'}], None),
                        }
                        for d in days
                    }

            completed: list[dict] = []
            done = threading.Event()

            def on_complete(res: dict) -> None:
                completed.append(res)
                done.set()

            worker = AccountHistorySyncWorker(
                writer,
                account_key=account_key,
                provider='TQ_SIMNOW',
                source=OneDaySource(),
                trading_days_calendar=('2026-11-12', '2026-11-13'),
                current_trading_day='2026-11-13',
                on_complete=on_complete,
            )
            try:
                ok1, err1 = worker.request_range_sync('2026-11-12', '2026-11-12')
                self.assertTrue(ok1, err1)
                self.assertTrue(done.wait(timeout=5.0))
                self.assertFalse(worker.running)
                first = completed[-1]
                self.assertEqual(first['status'], 'FAILED')
                self.assertTrue(first['write_failed'])
                self.assertIn('database is locked', first['error'] or '')
                for cat in ('TRADES', 'POSITIONS', 'FUNDS'):
                    self.assertEqual(first['days']['2026-11-12'][cat]['status'], 'FAILED')

                inject_fail['armed'] = False
                done.clear()
                ok2, err2 = worker.request_range_sync('2026-11-12', '2026-11-12')
                self.assertTrue(ok2, err2)
                self.assertTrue(done.wait(timeout=5.0))
                self.assertFalse(worker.running)
                second = completed[-1]
                self.assertEqual(second['status'], 'COMPLETE')
                self.assertFalse(second['write_failed'])
                self.assertEqual(second['days']['2026-11-12']['FUNDS']['status'], 'COMPLETE')
            finally:
                worker.close()
                writer.close()

            rep = broker_report(db_path, account_key)
            self.assertEqual(rep['daily'][0]['balance'], '200000')


if __name__ == '__main__':
    unittest.main()
