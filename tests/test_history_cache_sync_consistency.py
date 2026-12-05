"""Offline tests for #66/#82/#68 history cache capture ordering, merge, and read-only readers."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from queue import Queue
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner
from online_trader.runtime.account_cache import (
    BrokerHistoryWriter,
    _open_readonly,
    broker_report,
    initialize_cache,
    read_account_days,
    recent_history,
)
from online_trader.runtime.owner_tick import execute_owner_tick
from qa.target_owner.offline_runtime import DAY, OfflineAdapter, profile


def _snapshot(
    account_key: str,
    *,
    snapshot_id: str,
    balance: str,
    complete: bool = True,
    source_epoch: int = 1,
    trading_day: str = DAY,
) -> dict:
    return {
        'account_key': account_key,
        'snapshot_id': snapshot_id,
        'trading_day': trading_day,
        'gateway_identity': 'offline-gateway',
        'source_epoch': source_epoch,
        'complete': complete,
        'funds': {'balance': balance, 'available': balance, 'margin': '0', 'commission': '0'},
        'positions': [],
        'orders': [],
        'trades': [],
    }


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError('Timed out waiting for history cache condition')
        time.sleep(0.01)


class HistoryCacheConsistencyTests(unittest.TestCase):
    def test_older_regular_queued_before_newer_priority_does_not_overwrite_funds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:hist-order'
            initialize_cache(db_path, account_key, 'OFFLINE')
            writer = BrokerHistoryWriter(db_path, account_key, 'OFFLINE')
            try:
                gate = threading.Event()
                orig_connect = sqlite3.connect
                first_blocked = threading.Event()

                def gated_connect(*args, **kwargs):
                    if not first_blocked.is_set() and 'mode=ro' not in str(args[0]):
                        first_blocked.set()
                        gate.wait(timeout=2.0)
                    return orig_connect(*args, **kwargs)

                # Seed initial write that pauses worker inside sqlite open.
                with patch('online_trader.runtime.account_cache.sqlite3.connect', side_effect=gated_connect):
                    writer.offer(_snapshot(account_key, snapshot_id='seed', balance='100000'), capture_seq=1)
                    _wait_until(first_blocked.is_set)
                    # While worker is busy, queue an older regular snapshot (seq=2) then a newer priority (seq=3).
                    writer.offer(
                        _snapshot(account_key, snapshot_id='reg-old', balance='111111'),
                        priority=False,
                        capture_seq=2,
                        sync_token='reg-2',
                    )
                    writer.offer(
                        _snapshot(account_key, snapshot_id='prio-new', balance='222222'),
                        priority=True,
                        sync_token='prio-3',
                        capture_seq=3,
                    )
                    gate.set()

                _wait_until(lambda: writer.has_completed_sync('prio-3'))
                _wait_until(lambda: writer.sync_outcome('reg-2')['status'] == 'STALE_SKIPPED')

                report = broker_report(db_path, account_key)
                self.assertEqual(report['daily'][0]['balance'], '222222')
                days = read_account_days(db_path, account_key, from_day=DAY, to_day=DAY, section='funds')
                self.assertEqual(days['records'][0]['fact']['balance'], '222222')
            finally:
                writer.close()

    def test_stale_snapshot_offered_after_newer_complete_commit_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:hist-stale'
            writer = BrokerHistoryWriter(db_path, account_key, 'OFFLINE')
            try:
                writer.offer(
                    _snapshot(account_key, snapshot_id='s-10', balance='300000'),
                    priority=True,
                    sync_token='tok-10',
                    capture_seq=10,
                )
                _wait_until(lambda: writer.has_completed_sync('tok-10'))

                writer.offer(
                    _snapshot(account_key, snapshot_id='s-5', balance='150000'),
                    priority=False,
                    sync_token='tok-5',
                    capture_seq=5,
                )
                _wait_until(lambda: (writer.sync_outcome('tok-5') or {}).get('status') == 'STALE_SKIPPED')
                self.assertFalse(writer.has_completed_sync('tok-5'))
                self.assertEqual(broker_report(db_path, account_key)['daily'][0]['balance'], '300000')
            finally:
                writer.close()

    def test_compatible_priority_requests_coalesce_and_complete_all_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:hist-merge'
            writer = BrokerHistoryWriter(db_path, account_key, 'OFFLINE')
            try:
                gate = threading.Event()
                in_write = threading.Event()
                orig_connect = sqlite3.connect

                def blocked_connect(*args, **kwargs):
                    if not in_write.is_set() and 'mode=ro' not in str(args[0]):
                        in_write.set()
                        gate.wait(timeout=2.0)
                    return orig_connect(*args, **kwargs)

                with patch('online_trader.runtime.account_cache.sqlite3.connect', side_effect=blocked_connect):
                    writer.offer(_snapshot(account_key, snapshot_id='s-1', balance='100000'), capture_seq=1)
                    _wait_until(in_write.is_set)
                    writer.offer(
                        _snapshot(account_key, snapshot_id='s-2', balance='200000'),
                        priority=True,
                        sync_token='tok-a',
                        capture_seq=2,
                    )
                    writer.offer(
                        _snapshot(account_key, snapshot_id='s-3', balance='250000'),
                        priority=True,
                        sync_token='tok-b',
                        capture_seq=3,
                    )
                    gate.set()

                _wait_until(lambda: writer.has_completed_sync('tok-a') and writer.has_completed_sync('tok-b'))
                self.assertEqual(writer.sync_outcome('tok-a')['status'], 'COMMITTED')
                self.assertEqual(writer.sync_outcome('tok-b')['status'], 'COMMITTED')
                self.assertEqual(broker_report(db_path, account_key)['daily'][0]['balance'], '250000')
            finally:
                writer.close()

    def test_incompatible_malformed_priority_does_not_clobber_valid_pending_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:hist-overflow'
            errors: list[Exception] = []
            writer = BrokerHistoryWriter(db_path, account_key, 'OFFLINE', on_error=errors.append)
            try:
                gate = threading.Event()
                in_write = threading.Event()
                orig_connect = sqlite3.connect

                def blocked_connect(*args, **kwargs):
                    if not in_write.is_set() and 'mode=ro' not in str(args[0]):
                        in_write.set()
                        gate.wait(timeout=2.0)
                    return orig_connect(*args, **kwargs)

                with patch('online_trader.runtime.account_cache.sqlite3.connect', side_effect=blocked_connect):
                    writer.offer(_snapshot(account_key, snapshot_id='s-1', balance='100000'), capture_seq=1)
                    _wait_until(in_write.is_set)
                    writer.offer(
                        _snapshot(account_key, snapshot_id='s-2', balance='210000'),
                        priority=True,
                        sync_token='valid-tok',
                        capture_seq=2,
                    )
                    writer.offer(
                        {'bad': True},
                        priority=True,
                        sync_token='bad-tok',
                        capture_seq=3,
                    )
                    gate.set()

                _wait_until(lambda: writer.has_completed_sync('valid-tok'))
                _wait_until(lambda: (writer.sync_outcome('bad-tok') or {}).get('status') == 'FAILED')
                self.assertEqual(broker_report(db_path, account_key)['daily'][0]['balance'], '210000')
                self.assertTrue(errors)
            finally:
                writer.close()

    def test_failed_priority_write_preserves_committed_data_and_valid_pending_regular(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:hist-fail-preserve'
            errors: list[Exception] = []
            writer = BrokerHistoryWriter(db_path, account_key, 'OFFLINE', on_error=errors.append)
            try:
                writer.offer(
                    _snapshot(account_key, snapshot_id='s-1', balance='100000'),
                    priority=False,
                    sync_token='seed-ok',
                    capture_seq=1,
                )
                _wait_until(lambda: writer.has_completed_sync('seed-ok'))

                gate = threading.Event()
                in_write = threading.Event()
                orig_connect = sqlite3.connect

                def blocked_connect(*args, **kwargs):
                    if not in_write.is_set() and 'mode=ro' not in str(args[0]):
                        in_write.set()
                        gate.wait(timeout=2.0)
                    return orig_connect(*args, **kwargs)

                with patch('online_trader.runtime.account_cache.sqlite3.connect', side_effect=blocked_connect):
                    writer.offer(
                        _snapshot(account_key, snapshot_id='s-2', balance='120000'),
                        priority=False,
                        sync_token='reg-2',
                        capture_seq=2,
                    )
                    _wait_until(in_write.is_set)
                    writer.offer(
                        {'bad': True},
                        priority=True,
                        sync_token='bad-prio',
                        capture_seq=4,
                    )
                    writer.offer(
                        _snapshot(account_key, snapshot_id='s-3', balance='130000'),
                        priority=False,
                        sync_token='reg-3',
                        capture_seq=3,
                    )
                    gate.set()

                _wait_until(lambda: (writer.sync_outcome('bad-prio') or {}).get('status') == 'FAILED')
                _wait_until(lambda: writer.has_completed_sync('reg-3'))
                self.assertEqual(broker_report(db_path, account_key)['daily'][0]['balance'], '130000')
            finally:
                writer.close()

    def test_readonly_connections_reject_writes_and_coexist_with_wal_writer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:hist-ro'
            writer = BrokerHistoryWriter(db_path, account_key, 'OFFLINE')
            try:
                writer.offer(
                    _snapshot(account_key, snapshot_id='ro-1', balance='500000'),
                    priority=True,
                    sync_token='ro-tok',
                    capture_seq=1,
                )
                _wait_until(lambda: writer.has_completed_sync('ro-tok'))

                with closing(_open_readonly(db_path)) as ro_db:
                    self.assertEqual(ro_db.execute('PRAGMA query_only').fetchone()[0], 1)
                    with self.assertRaises(sqlite3.OperationalError):
                        ro_db.execute("DELETE FROM broker_snapshots")

                hist = recent_history(db_path, account_key)
                self.assertEqual(hist['observations'][0]['funds']['balance'], '500000')
                days = read_account_days(db_path, account_key, from_day=DAY, to_day=DAY, section='funds')
                self.assertEqual(days['records'][0]['fact']['balance'], '500000')
                report = broker_report(db_path, account_key)
                self.assertEqual(report['daily'][0]['balance'], '500000')
            finally:
                writer.close()


class OwnerTickCoalescedSyncTests(unittest.TestCase):
    def _make_owner(self, tmpdir: str):
        root = Path(tmpdir)
        prof = profile()
        account_key = 'DEV:tick-sync'
        binding = StandaloneOwnerBinding(
            account_key=account_key,
            provider='OFFLINE',
            boot_id='boot-tick-1',
            runtime_lock=SimpleNamespace(matches=lambda: True),  # type: ignore[arg-type]
            account_lock=SimpleNamespace(matches=lambda key: key == account_key),  # type: ignore[arg-type]
        )
        adapter = OfflineAdapter(Queue(), profile=prof)
        session = DsvSession(
            root / 'session.sqlite',
            account_key=account_key,
            provider='OFFLINE',
            trading_day=DAY,
            profile=prof,
            port=adapter,
        )
        conn_state = {'calls': 0, 'balance': '333000', 'connected': True}

        class FakeConnection:
            read_only = False
            source_epoch = 1

            @property
            def broker_connected(self):
                return conn_state['connected']

            def complete(self):
                return conn_state['connected']

            def snapshot(self):
                conn_state['calls'] += 1
                return _snapshot(
                    account_key,
                    snapshot_id=f"snap-{conn_state['calls']}",
                    balance=conn_state['balance'],
                )

        owner = StandaloneDsvOwner(
            session, adapter, FakeConnection(), prof, binding, configuration_revision='1',
        )
        return owner, conn_state

    def test_scheduled_and_manual_sync_due_together_share_one_capture_and_complete_both(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            owner, conn_state = self._make_owner(tmpdir=tmp)
            db_path = Path(tmp) / 'account-history.db'
            writer = BrokerHistoryWriter(db_path, owner.account_key, 'OFFLINE')
            try:
                owner._history_sync_requested = True
                fake_slot = (DAY, '15:00')
                loop_state = {'last_history_capture': time.monotonic()}
                binding = SimpleNamespace(boot_id=owner.boot_id, account_key=owner.account_key)
                with (
                    patch.object(owner, 'step', return_value={'type': 'ROUND'}),
                    patch(
                        'online_trader.runtime.owner_tick._scheduled_history_slot',
                        side_effect=lambda ls: None if fake_slot in ls.get('daily_history_sync_done', ()) else fake_slot,
                    ),
                ):
                    execute_owner_tick(
                        owner,
                        binding=binding,
                        current_trading_day=lambda: DAY,
                        is_complete=lambda: True,
                        history_writer=writer,
                        status_path=Path(tmp) / 'status.json',
                        diagnostics_path=Path(tmp) / 'diag.json',
                        loop_state=loop_state,
                    )
                    self.assertEqual(conn_state['calls'], 1)
                    self.assertEqual(owner.last_account_capture_seq(), 1)
                    manual_tokens = list(loop_state['pending_manual_sync_tokens'])
                    self.assertEqual(len(manual_tokens), 1)
                    _wait_until(
                        lambda: writer.has_completed_sync(fake_slot) and writer.has_completed_sync(manual_tokens[0]),
                    )
                    execute_owner_tick(
                        owner,
                        binding=binding,
                        current_trading_day=lambda: DAY,
                        is_complete=lambda: True,
                        history_writer=writer,
                        status_path=Path(tmp) / 'status.json',
                        diagnostics_path=Path(tmp) / 'diag.json',
                        loop_state=loop_state,
                    )
                    self.assertIn(fake_slot, loop_state['daily_history_sync_done'])
                    self.assertEqual(loop_state['pending_manual_sync_tokens'], [])
            finally:
                writer.close()
                owner.session.close()

    def test_reusable_snapshot_keeps_capture_seq_and_transient_none_preserves_requests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            owner, conn_state = self._make_owner(tmpdir=tmp)
            db_path = Path(tmp) / 'account-history.db'
            writer = BrokerHistoryWriter(db_path, owner.account_key, 'OFFLINE')
            try:
                first = owner.reusable_account_snapshot(max_age_seconds=5.0)
                self.assertIsNotNone(first)
                self.assertEqual(owner.last_account_capture_seq(), 1)
                second = owner.reusable_account_snapshot(max_age_seconds=5.0)
                self.assertIs(second, first)
                self.assertEqual(owner.last_account_capture_seq(), 1)

                conn_state['connected'] = False
                owner._history_sync_requested = True
                fake_slot = (DAY, '02:30')
                loop_state = {'last_history_capture': 0.0}
                binding = SimpleNamespace(boot_id=owner.boot_id, account_key=owner.account_key)
                with (
                    patch.object(owner, 'step', return_value={'type': 'ROUND'}),
                    patch(
                        'online_trader.runtime.owner_tick._scheduled_history_slot',
                        side_effect=lambda ls: None if fake_slot in ls.get('daily_history_sync_done', ()) else fake_slot,
                    ),
                ):
                    execute_owner_tick(
                        owner,
                        binding=binding,
                        current_trading_day=lambda: DAY,
                        is_complete=lambda: True,
                        history_writer=writer,
                        status_path=Path(tmp) / 'status.json',
                        diagnostics_path=Path(tmp) / 'diag.json',
                        loop_state=loop_state,
                    )
                    self.assertEqual(loop_state['pending_scheduled_slot'], fake_slot)
                    self.assertEqual(len(loop_state['pending_manual_sync_tokens']), 1)

                    conn_state['connected'] = True
                    conn_state['balance'] = '444000'
                    execute_owner_tick(
                        owner,
                        binding=binding,
                        current_trading_day=lambda: DAY,
                        is_complete=lambda: True,
                        history_writer=writer,
                        status_path=Path(tmp) / 'status.json',
                        diagnostics_path=Path(tmp) / 'diag.json',
                        loop_state=loop_state,
                    )
                    manual_tok = loop_state['pending_manual_sync_tokens'][0]
                    _wait_until(
                        lambda: writer.has_completed_sync(fake_slot) and writer.has_completed_sync(manual_tok),
                    )
                    self.assertEqual(broker_report(db_path, owner.account_key)['daily'][0]['balance'], '444000')
            finally:
                writer.close()
                owner.session.close()


if __name__ == '__main__':
    unittest.main()
