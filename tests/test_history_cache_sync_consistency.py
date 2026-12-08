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
    MIGRATION_CONFLICT,
    MIGRATION_UNVERIFIED,
    SCHEMA,
    SCHEMA_V1,
    BrokerHistoryWriter,
    _open_readonly,
    broker_report,
    initialize_cache,
    read_account_days,
    read_history_sync_days,
    read_history_sync_status,
)
from online_trader.runtime.history_sync import (
    AccountHistorySyncWorker,
    compute_recent_trading_days,
    resolve_ended_trading_days,
)
from online_trader.runtime.owner_tick import execute_owner_tick


class OfficialSettlementHistoryV2Tests(unittest.TestCase):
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

    def test_v1_to_v2_migration_creates_backup_drops_snapshots_and_marks_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'SIM:SIMNOW:mig'
            with closing(sqlite3.connect(db_path)) as db:
                db.executescript(f'''
                    CREATE TABLE broker_history_scope(
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        schema_version TEXT NOT NULL, account_key TEXT NOT NULL,
                        environment TEXT NOT NULL, provider TEXT NOT NULL, created_at_utc TEXT NOT NULL
                    );
                    INSERT INTO broker_history_scope VALUES(1, '{SCHEMA_V1}', '{account_key}', 'ONLINE_SIM', 'TQ_SIMNOW', '2026-11-01T00:00:00Z');
                    CREATE TABLE broker_snapshots(snapshot_seq INTEGER PRIMARY KEY, snapshot_id TEXT, trading_day TEXT, gateway_identity TEXT, source_epoch INTEGER, observed_at_utc TEXT, complete INTEGER, payload_json TEXT, payload_hash TEXT);
                    CREATE TABLE observed_orders(trading_day TEXT, gateway_identity TEXT, order_id TEXT, state_hash TEXT, payload_json TEXT, observed_at_utc TEXT);
                    CREATE TABLE history_coverage(trading_day TEXT, category TEXT, coverage_state TEXT, source_epoch INTEGER, updated_at_utc TEXT);
                    CREATE TABLE historical_trades(trading_day TEXT, source_name TEXT, trade_id TEXT, payload_json TEXT, observed_at_utc TEXT, PRIMARY KEY (trading_day, source_name, trade_id));
                    CREATE TABLE historical_positions(trading_day TEXT, source_name TEXT, contract_id TEXT, payload_json TEXT, observed_at_utc TEXT, PRIMARY KEY (trading_day, source_name, contract_id));
                    CREATE TABLE historical_funds(trading_day TEXT, source_name TEXT, payload_json TEXT, observed_at_utc TEXT, PRIMARY KEY (trading_day, source_name));
                    CREATE TABLE history_sync_status(category TEXT PRIMARY KEY, status TEXT, from_day TEXT, to_day TEXT, source_name TEXT, record_count INTEGER, reason TEXT, updated_at_utc TEXT);
                ''')
                same_trade = json.dumps({'trading_day': '2026-11-09', 'contract_id': 'SHFE.rb2701', 'direction': 'BUY', 'offset': 'OPEN', 'trade_id': '1', 'price': '3500'}, sort_keys=True)
                # Identical payload from two sources -> idempotent dedup, marked MIGRATION_UNVERIFIED.
                db.execute('INSERT INTO historical_trades VALUES(?,?,?,?,?)', ('2026-11-09', 'SRC_A', '1', same_trade, '2026-11-09T10:00:00Z'))
                db.execute('INSERT INTO historical_trades VALUES(?,?,?,?,?)', ('2026-11-09', 'SRC_B', '1', same_trade, '2026-11-09T10:00:00Z'))
                # Conflicting payload on 2026-11-10 -> never silently overwrite, mark MIGRATION_CONFLICT.
                f1 = json.dumps({'trading_day': '2026-11-10', 'balance': '100000'}, sort_keys=True)
                f2 = json.dumps({'trading_day': '2026-11-10', 'balance': '100500'}, sort_keys=True)
                db.execute('INSERT INTO historical_funds VALUES(?,?,?,?)', ('2026-11-10', 'SRC_A', f1, '2026-11-10T10:00:00Z'))
                db.execute('INSERT INTO historical_funds VALUES(?,?,?,?)', ('2026-11-10', 'SRC_B', f2, '2026-11-10T10:00:00Z'))
                db.commit()

            initialize_cache(db_path, account_key, 'TQ_SIMNOW')
            backup = db_path.with_name('account-history.db.pre-v2.bak')
            self.assertTrue(backup.is_file())

            with closing(sqlite3.connect(db_path)) as db:
                version = db.execute('SELECT schema_version FROM broker_history_scope').fetchone()[0]
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertEqual(version, SCHEMA)
            self.assertNotIn('broker_snapshots', tables)
            self.assertNotIn('observed_orders', tables)
            self.assertNotIn('history_coverage', tables)

            sync_days = {(r['trading_day'], r['category']): r for r in read_history_sync_days(db_path, account_key)}
            self.assertEqual(sync_days[('2026-11-09', 'TRADES')]['reason'], MIGRATION_UNVERIFIED)
            self.assertEqual(sync_days[('2026-11-10', 'FUNDS')]['reason'], MIGRATION_CONFLICT)

            rep = broker_report(db_path, account_key)
            self.assertEqual(len(rep['trades']), 1)
            self.assertEqual(len(rep['daily']), 1)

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
