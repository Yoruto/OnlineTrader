"""PR-3 acceptance tests for official-settlement-only account-history.db (Schema v2)."""

from concurrent.futures import Future
from contextlib import closing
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


    def test_account_history_refresh_replaces_removed_trades_and_preserves_on_failure(self) -> None:
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

        from online_trader.desktop.workbench_ui.account_history import AccountHistoryPanel

        app = QApplication.instance() or QApplication([])
        day = '2026-12-04'
        today = '2026-12-08'
        account = 'SIM:SIMNOW:refresh-replace'
        trade_a = {
            'trading_day': day,
            'contract_id': 'DCE.p2701',
            'direction': 'BUY',
            'offset': 'OPEN',
            'trade_id': 'trade-A',
            'quantity': 2,
            'price': '8320',
            'commission': 5.0,
        }
        trade_b = {
            'trading_day': day,
            'contract_id': 'DCE.p2701',
            'direction': 'SELL',
            'offset': 'CLOSE',
            'trade_id': 'trade-B',
            'quantity': 2,
            'price': '8350',
            'commission': 5.0,
        }

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'account-history.db'
            settings = QSettings(str(Path(tmp) / 'ui.ini'), QSettings.Format.IniFormat)
            parent = QWidget()
            queued: list[dict] = []
            view = {
                'account_key': account,
                'kernel_boot_id': 'boot-1',
                'markets': [{'fresh': True, 'trading_day': today}],
            }
            panel = AccountHistoryPanel(
                parent,
                settings=settings,
                get_view=lambda: view,
                get_account_key=lambda: account,
                is_runtime=lambda: True,
                is_closing=lambda: False,
                enqueue=queued.append,
                reconcile=lambda: None,
                notify=lambda _msg: None,
                on_updated=lambda: None,
            )
            panel.build_orders(QVBoxLayout())
            panel.build_trades(QVBoxLayout())

            def _drain_requests(*, limit: int = 200) -> None:
                while queued:
                    req = queued.pop(0)
                    if req.get('kind') == 'account':
                        continue
                    params = req['parameters']
                    value = read_account_days(
                        path,
                        account,
                        from_day=params['from_day'],
                        to_day=params['to_day'],
                        section=params['section'],
                        cursor=params['cursor'],
                        limit=limit,
                    )
                    panel.apply_account_history(
                        {
                            'request_id': req['request_id'],
                            'section': req['section'],
                            'history_generation': req['history_generation'],
                            'history_binding': req['history_binding'],
                            'value': value,
                        }
                    )

            writer = BrokerHistoryWriter(path, account, 'TQ_SIMNOW')
            try:
                commit_future = Future()
                writer.submit_day_results(
                    day,
                    source_name='SIMNOW_CTP_SETTLEMENT',
                    results={
                        'TRADES': ('COMPLETE', [trade_a, trade_b], None),
                        'FUNDS': ('COMPLETE', [{'trading_day': day, 'balance': '100000'}], None),
                    },
                    result_future=commit_future,
                )
                commit_future.result(timeout=5.0)
                panel.request_account_history(force=True)
                _drain_requests(limit=1)  # Exercise multi-page staging & commit
                app.processEvents()
                self.assertEqual(
                    {row['trade_id'] for row in panel.standalone_report_data()['trades']},
                    {'trade-A', 'trade-B'},
                )
                self.assertEqual(panel.account_history_trades.rowCount(), 2)

                # Revised settlement removes trade-B; refresh must atomically replace prior view
                commit_future = Future()
                writer.submit_day_results(
                    day,
                    source_name='SIMNOW_CTP_SETTLEMENT',
                    results={
                        'TRADES': ('COMPLETE', [trade_a], None),
                        'FUNDS': ('COMPLETE', [{'trading_day': day, 'balance': '100000'}], None),
                    },
                    result_future=commit_future,
                )
                commit_future.result(timeout=5.0)
                panel.request_account_history(force=True)
                _drain_requests(limit=1)
                app.processEvents()
                panel_ids = [row['trade_id'] for row in panel.standalone_report_data()['trades']]
                cache_ids = [
                    row['trade_id']
                    for row in load_standalone_report_from_cache(path, account, from_day=day, to_day=day)['trades']
                ]
                self.assertEqual(panel_ids, ['trade-A'])
                self.assertEqual(cache_ids, ['trade-A'])
                self.assertEqual(panel.account_history_trades.rowCount(), 1)

                # Mid-pagination failure (page 1 succeeds, page 2 fails) must drop staged page 1
                # and preserve the last committed complete view (['trade-A']) without pollution.
                trade_c = dict(trade_b, trade_id='trade-C')
                commit_future = Future()
                writer.submit_day_results(
                    day,
                    source_name='SIMNOW_CTP_SETTLEMENT',
                    results={
                        'TRADES': ('COMPLETE', [trade_a, trade_c], None),
                        'FUNDS': ('COMPLETE', [{'trading_day': day, 'balance': '100000'}], None),
                    },
                    result_future=commit_future,
                )
                commit_future.result(timeout=5.0)
                panel.request_account_history(force=True)
                page1_req = next(req for req in queued if req.get('section') == 'trades')
                queued.clear()
                page1_val = read_account_days(
                    path,
                    account,
                    from_day=page1_req['parameters']['from_day'],
                    to_day=page1_req['parameters']['to_day'],
                    section='trades',
                    cursor=None,
                    limit=1,
                )
                self.assertIsNotNone(page1_val['next_cursor'])
                panel.apply_account_history(
                    {
                        'request_id': page1_req['request_id'],
                        'section': 'trades',
                        'history_generation': page1_req['history_generation'],
                        'history_binding': page1_req['history_binding'],
                        'value': page1_val,
                    }
                )
                page2_req = next(req for req in queued if req['section'] == 'trades')
                queued.clear()
                panel.fail_account_history(
                    {
                        'request_id': page2_req['request_id'],
                        'section': 'trades',
                        'history_generation': page2_req['history_generation'],
                        'history_binding': page2_req['history_binding'],
                        'code': 'E_STORAGE',
                    }
                )
                self.assertEqual(panel.account_history_error, 'E_STORAGE')
                self.assertNotIn('trades', panel._staged_history_records)
                self.assertEqual([row['trade_id'] for row in panel.standalone_report_data()['trades']], ['trade-A'])
            finally:
                panel.reset()
                writer.close()

    def test_e2e_runner_persists_missing_evidence_report_json(self) -> None:
        import json
        from types import SimpleNamespace
        from unittest import mock
        from qa.scenarios.fullmarket.common import make_domain_report
        from qa.test_runner import _execute_e2e_scenarios

        fake_report = make_domain_report(
            '00_SYNTHETIC',
            [
                {
                    'case_id': 'S-01',
                    'domain': '00_SYNTHETIC',
                    'title': 'ok',
                    'priority': 'P0',
                    'status': 'PASS',
                    'detail': {'v': 1},
                }
            ],
        )
        fake_module = SimpleNamespace(run=lambda _work_dir: fake_report)
        with tempfile.TemporaryDirectory() as tmp:
            e2e_work = Path(tmp) / 'e2e'
            with (
                mock.patch('qa.e2e.runner._load_scenario_module', return_value=fake_module),
                mock.patch('qa.e2e.assert_offline_qa_environment', return_value=None),
            ):
                results = _execute_e2e_scenarios(('fullmarket/domain_00_synthetic.py',), e2e_work)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]['status'], 'PASS')
            report_file = Path(results[0]['report_path'])
            self.assertTrue(report_file.is_file())
            written = json.loads(report_file.read_text(encoding='utf-8'))
            self.assertEqual(written['scenario'], 'FULLMARKET-00_SYNTHETIC')
            self.assertEqual(written['cases'][0]['case_id'], 'S-01')

if __name__ == '__main__':
    unittest.main()
