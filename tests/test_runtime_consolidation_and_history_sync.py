"""Focused offline unit tests covering Stages 1-6 of Runtime consolidation and history sync."""

from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from online_trader.accounts import WindowsVault
from online_trader.configuration.dsv import DsvProfile
from online_trader.contracts.codec import canonical_bytes
from online_trader.dsv_runtime.market_permissions import evaluate_market_permissions
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.sdk_native_facts import (
    explicit_broker_trading_day,
    normalize_position_entry,
)
from online_trader.errors import TraderError
from online_trader.gateway.native_days import native_day
from online_trader.runtime.account_cache import (
    BrokerHistoryWriter,
    broker_report,
    read_account_days,
    read_history_sync_status,
)
from online_trader.runtime.history_sync import (
    AccountChannelUnavailableSource,
    AccountHistorySyncWorker,
    compute_recent_trading_days,
)
from online_trader.runtime.instance import CLOCK_ACTIVITY_SDDL, runtime_owner_exists
from online_trader.runtime.instance_registry import (
    RuntimeInstanceRegistration,
    read_runtime_instance,
)
from online_trader.runtime.portable_config import PlaintextCredentialProvider
from online_trader.scheduling.calendar import TradingCalendar
from online_trader.transport.named_pipe import PipeListener, connect as pipe_connect
from online_trader.update_install import atomic_json, launch_managed


def _sample_profile() -> DsvProfile:
    from qa.target_owner.offline_runtime import profile as single_contract_profile

    return single_contract_profile()


def _inferred_calendar() -> TradingCalendar:
    return TradingCalendar.from_record({
        'schema_version': 'TRADING_CALENDAR/1',
        'calendar_id': 'test-inferred',
        'calendar_version': '1',
        'complete': False,
        'coverage_from_utc': '2026-11-13T00:00:00Z',
        'coverage_to_utc': '2026-11-13T10:00:00Z',
        'contracts': [{
            'contract_id': 'SHFE.rb2701',
            'sessions': [{
                'session_id': '2026-11-13-day-0',
                'trading_day': '2026-11-13',
                'open_utc': '2026-11-13T01:00:00Z',
                'close_utc': '2026-11-13T03:30:00Z',
                'is_opening_session': True,
                'force_close_at_end': True,
            }],
        }],
    })


class Stage1LifecycleAndUpdaterTests(unittest.TestCase):
    def test_clock_activity_acl_excludes_authenticated_users(self) -> None:
        self.assertNotIn(';;;AU)', CLOCK_ACTIVITY_SDDL)
        self.assertIn(';;;OW)', CLOCK_ACTIVITY_SDDL)
        self.assertIn(';;;BA)', CLOCK_ACTIVITY_SDDL)
        self.assertIn(';;;SY)', CLOCK_ACTIVITY_SDDL)

    def test_runtime_owner_exists_uses_registry_and_never_acquires_runtime_lock(self) -> None:
        fake_record = {
            'schema_version': 'ONLINE_TRADER_RUNTIME_INSTANCE/1',
            'instance_id': 'inst-1',
            'pid': os.getpid(),
            'process_started_ns': None,
            'pipe': r'\\.\pipe\test-probe',
            'account_key': 'DEV:acct',
            'account_alias': '模拟',
            'masked_login': '1***9',
            'runtime_root': 'C:/tmp',
        }
        with (
            patch('online_trader.runtime.instance.RuntimeLock', side_effect=AssertionError('must not acquire lock')),
            patch('online_trader.runtime.instance_registry.read_runtime_instance', return_value=fake_record),
            patch('online_trader.runtime.instance.pid_alive', return_value=True),
        ):
            self.assertTrue(runtime_owner_exists())

    def test_instance_registration_persists_process_identity_and_phase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / 'runtime-instance.json'
            store = SimpleNamespace(directory=Path(tmp))
            selected = {
                'account_key': 'DEV:acct-reg',
                'alias': '测试账户',
                'masked_login': 'u***1',
            }
            with patch('online_trader.runtime.instance_registry.registry_path', return_value=reg_path):
                with RuntimeInstanceRegistration(
                    store, selected, r'\\.\pipe\ot-reg', boot_id='runtime-boot-1', startup_phase='STARTING',
                ) as reg:
                    rec = read_runtime_instance()
                    self.assertIsNotNone(rec)
                    self.assertEqual(rec['boot_id'], 'runtime-boot-1')
                    self.assertEqual(rec['startup_phase'], 'STARTING')
                    self.assertEqual(rec['pid'], os.getpid())
                    if sys.platform == 'win32':
                        self.assertIsInstance(rec['process_started_ns'], int)
                    reg.update_phase('RUNNING')
                    rec2 = read_runtime_instance()
                    self.assertEqual(rec2['startup_phase'], 'RUNNING')
                self.assertIsNone(read_runtime_instance())

    def test_launch_managed_releases_launcher_lock_before_process_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'OnlineTrader.exe').write_bytes(b'exe')
            atomic_json(root / 'update-source.json', {
                'host': 'jihulab.com', 'project_id': 389806, 'channel': 'preview',
                'portable_version': '0.1.0.dev50',
            })
            atomic_json(root / 'active.json', {'version': '0.1.0.dev50'})
            lock_held = {'value': False}
            lock_during_wait: list[bool] = []

            @contextmanager
            def tracked_lock(*_args, **_kwargs):
                lock_held['value'] = True
                try:
                    yield
                finally:
                    lock_held['value'] = False

            class FakeProc:
                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

                def poll(self):
                    return 0

                def wait(self):
                    lock_during_wait.append(lock_held['value'])
                    return 0

            with (
                patch('online_trader.update_install.launcher_lock', tracked_lock),
                patch('online_trader.update_install.runtime_lease', lambda *_a, **_kw: nullcontext()),
                patch('online_trader.update_install.subprocess.Popen', return_value=FakeProc()),
            ):
                rc = launch_managed(root, [], portable_version='0.1.0.dev50')
            self.assertEqual(rc, 0)
            self.assertEqual(lock_during_wait, [False])


class Stage2PositionSnapshotTests(unittest.TestCase):
    def test_normalize_position_entry_validates_buckets_and_freezes(self) -> None:
        valid = SimpleNamespace(
            pos_long=3, pos_short=1,
            pos_long_today=1, pos_long_his=2,
            pos_short_today=1, pos_short_his=0,
            volume_long_frozen=1, volume_long_frozen_today=1, volume_long_frozen_his=0,
            open_price_long=7500.0, open_price_short=7510.0,
        )
        entry, consistent = normalize_position_entry('SHFE.ag2702', valid)
        self.assertTrue(consistent)
        self.assertEqual(entry['long_qty'], 3)
        self.assertEqual(entry['long_today'], 1)
        self.assertEqual(entry['long_historical'], 2)
        self.assertEqual(entry['long_frozen_qty'], 1)

        mismatch = SimpleNamespace(
            pos_long=3, pos_short=0,
            pos_long_today=1, pos_long_his=1,
            pos_short_today=0, pos_short_his=0,
        )
        entry2, consistent2 = normalize_position_entry('SHFE.ag2702', mismatch)
        self.assertFalse(consistent2)
        self.assertIsNotNone(entry2)
        self.assertFalse(entry2['buckets_consistent'])


@unittest.skipUnless(sys.platform == 'win32', 'Named pipe lifecycle tests require Windows')
class Stage3NamedPipeLifecycleTests(unittest.TestCase):
    def test_listener_close_interrupts_accept_and_connection_close_drains_recv(self) -> None:
        for idx in range(5):
            name = f'ot-stage3-{uuid4().hex[:12]}-{idx}'
            listener = PipeListener(name, validator=lambda _msg: None)
            errors: list[Exception] = []

            def accept_loop() -> None:
                try:
                    listener.accept(timeout=5.0)
                except TraderError as exc:
                    errors.append(exc)

            thread = threading.Thread(target=accept_loop, daemon=True)
            thread.start()
            time.sleep(0.03)
            started = time.monotonic()
            listener.close()
            thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertTrue(any(getattr(err, 'code', None) == 'E_PIPE_CLOSED' for err in errors))

        # Connected client/server concurrent recv + close drain without hang or double-close.
        name = f'ot-stage3-conn-{uuid4().hex[:12]}'
        with PipeListener(name, validator=lambda _msg: None) as listener:
            accepted: list = []

            def server_accept() -> None:
                accepted.append(listener.accept(timeout=5.0))

            t_acc = threading.Thread(target=server_accept, daemon=True)
            t_acc.start()
            client = pipe_connect(name, timeout=5.0, validator=lambda _msg: None)
            t_acc.join(timeout=2.0)
            server = accepted[0]
            recv_err: list[Exception] = []

            def blocking_recv() -> None:
                try:
                    server.recv(timeout=5.0)
                except TraderError as exc:
                    recv_err.append(exc)

            t_recv = threading.Thread(target=blocking_recv, daemon=True)
            t_recv.start()
            time.sleep(0.03)
            t0 = time.monotonic()
            server.close()
            server.close()  # Idempotent close must never fail.
            t_recv.join(timeout=2.0)
            client.close()
            self.assertFalse(t_recv.is_alive())
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertEqual(server._owner.state, 'CLOSED')
            self.assertEqual(server._owner.inflight, 0)
            self.assertTrue(recv_err)


class Stage4InferredCalendarAndPermissionTests(unittest.TestCase):
    def test_inferred_calendar_allows_live_session_phase_but_blocks_native_day_proof(self) -> None:
        cal = _inferred_calendar()
        # Authoritative query & native_day must strictly reject complete=False.
        strict = cal.query('SHFE.rb2701', '2026-11-13T01:30:00Z')
        self.assertFalse(strict['complete'])
        self.assertIsNone(strict['is_trading'])
        stamp_ns = str(int(datetime(2026, 11, 13, 1, 30, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000)
        with self.assertRaises(TraderError):
            native_day(cal, 'SHFE.rb2701', stamp_ns)

        # Live session_phase_query resolves present-moment CONTINUOUS with INFERRED source.
        live = cal.session_phase_query('SHFE.rb2701', '2026-11-13T01:30:00Z')
        self.assertFalse(live['complete'])
        self.assertEqual(live['schedule_source'], 'INFERRED')
        self.assertEqual(live['market_phase'], 'CONTINUOUS')
        self.assertTrue(live['is_trading'])

        # Permissions allow open/close/cancel when live quote is valid.
        perm = evaluate_market_permissions(
            contract_id='SHFE.rb2701',
            calendar_phase=live,
            live_trading_status=None,
            has_valid_quote=True,
        )
        self.assertEqual(perm['status_source'], 'QUOTE_TRADING_TIME_INFERRED')
        self.assertTrue(perm['can_open'])
        self.assertTrue(perm['can_close'])
        self.assertTrue(perm['can_cancel'])

    def test_explicit_broker_trading_day_parsing(self) -> None:
        self.assertEqual(explicit_broker_trading_day(SimpleNamespace(trading_day='20261113')), '2026-11-13')
        self.assertEqual(explicit_broker_trading_day(SimpleNamespace(trading_day='2026-11-13')), '2026-11-13')
        self.assertIsNone(explicit_broker_trading_day(SimpleNamespace(trading_day='bad-day')))


class Stage5AuthorityAndAsyncHotAddTests(unittest.TestCase):
    def test_single_config_revision_authority_and_domain_command_receipt_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'ledger.db'
            prof = _sample_profile()
            session = DsvSession(
                db_path, account_key='DEV:stage5', provider='OFFLINE',
                trading_day='2026-11-13', profile=prof, port=None,
            )
            try:
                self.assertEqual(session.config_revision, '1')
                # Simulate Tx1-only domain command receipt (crash before RUNTIME_COMMAND written).
                session._journal._db.execute(
                    "INSERT INTO receipts VALUES('COMMAND', ?, ?, ?)",
                    ('cmd-tx1-only', 'a' * 64, canonical_bytes({'state_after_digest': 'b' * 64})),
                )
                session._journal._db.execute(
                    'UPDATE scope SET payload=? WHERE id=1',
                    (canonical_bytes({
                        'account_key': 'DEV:stage5',
                        'owner_mode': 'STANDALONE',
                        'runtime_boot_id': 'boot-1',
                    }),),
                )
                session._journal._db.commit()
                # PR-4: Owner queries its own in-process Journal for Tx1-only domain receipts.
                from types import SimpleNamespace
                from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner

                fake_owner = SimpleNamespace(session=session, account_key='DEV:stage5')
                receipt = StandaloneDsvOwner.query_workbench_receipt(fake_owner, 'cmd-tx1-only')
                self.assertEqual(receipt['status'], 'COMMITTED')
                self.assertEqual(receipt['command_id'], 'cmd-tx1-only')
            finally:
                session.close()

    def test_journal_allows_monotonic_runtime_receipt_progress_and_blocks_terminal_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'ledger.db'
            prof = _sample_profile()
            session = DsvSession(
                db_path, account_key='DEV:stage5-prog', provider='OFFLINE',
                trading_day='2026-11-13', profile=prof, port=None,
            )
            try:
                digest = hashlib.sha256(b'payload').hexdigest()
                cmd = {'command_id': 'cmd-hot-1', 'operation': 'SAVE_DSV_PARAMETERS'}
                r1 = {'command_id': 'cmd-hot-1', 'payload_hash': digest, 'status': 'COMMITTED', 'receipt_revision': '1'}
                r2 = {'command_id': 'cmd-hot-1', 'payload_hash': digest, 'status': 'SUCCEEDED', 'receipt_revision': '2'}
                r3 = {'command_id': 'cmd-hot-1', 'payload_hash': digest, 'status': 'FAILED', 'receipt_revision': '3'}
                session.record_runtime_command_receipt(cmd, r1)
                session.record_runtime_command_receipt(cmd, r2, allow_progress=True)
                stored = session.runtime_command_receipt('cmd-hot-1')
                self.assertEqual(stored['receipt']['status'], 'SUCCEEDED')
                with self.assertRaises(TraderError):
                    session.record_runtime_command_receipt(cmd, r3, allow_progress=True)
            finally:
                session.close()


class Stage6HistorySyncAndCredentialTests(unittest.TestCase):
    def test_compute_recent_trading_days_strictly_uses_calendar_not_natural_days(self) -> None:
        self.assertIsNone(compute_recent_trading_days('2026-11-16', None))
        self.assertIsNone(compute_recent_trading_days('2026-11-16', []))
        cal_days = ['2026-11-09', '2026-11-10', '2026-11-11', '2026-11-12', '2026-11-13', '2026-11-16']
        # Strictly excludes current trading day 2026-11-16 (T-1 and earlier only).
        self.assertEqual(compute_recent_trading_days('2026-11-16', cal_days, count=5), ('2026-11-09', '2026-11-13'))

    def test_single_writer_history_sync_worker_isolation_and_passive_order_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'SIM:KQ:' + '2' * 16
            writer = BrokerHistoryWriter(db_path, account_key, 'TQKQ')
            self.addCleanup(writer.close)

            class MixedSource:
                source_name = 'SIM_ACCOUNT_TEST'

                def fetch_days(self, days, *, account_key, provider):
                    out = {}
                    for day in days:
                        if day == '2026-11-12':
                            out[day] = {
                                'TRADES': ('COMPLETE', [{
                                    'trading_day': '2026-11-12', 'trade_id': 't-hist-1', 'order_id': 'o-hist-1',
                                    'contract_id': 'DCE.p2701', 'direction': 'BUY', 'offset': 'OPEN',
                                    'quantity': 2, 'price': '1010', 'source_time_ns': '1700000000000000000',
                                }], None),
                                'POSITIONS': ('COMPLETE', [], None),  # Must become COMPLETE_EMPTY.
                                'FUNDS': ('FAILED', [], 'funds endpoint offline'),
                            }
                        else:
                            out[day] = {
                                'TRADES': ('COMPLETE_EMPTY', [], None),
                                'POSITIONS': ('COMPLETE_EMPTY', [], None),
                                'FUNDS': ('COMPLETE_EMPTY', [], None),
                            }
                    return out

            done = threading.Event()
            worker = AccountHistorySyncWorker(
                writer, account_key=account_key, provider='TQKQ',
                source=MixedSource(),
                trading_days_calendar=('2026-11-10', '2026-11-12', '2026-11-13'),
                current_trading_day='2026-11-13',
                on_complete=lambda _res: done.set(),
            )
            self.addCleanup(worker.close)
            started, err = worker.request_range_sync('2026-11-10', '2026-11-13')
            self.assertTrue(started)
            self.assertIsNone(err)
            self.assertTrue(done.wait(timeout=5.0))
            writer.close()

            status_map = read_history_sync_status(db_path, account_key)
            self.assertEqual(status_map['TRADES']['status'], 'COMPLETE')
            self.assertEqual(status_map['TRADES']['record_count'], 1)
            self.assertEqual(status_map['POSITIONS']['status'], 'COMPLETE_EMPTY')
            self.assertEqual(status_map['FUNDS']['status'], 'PARTIAL')
            self.assertEqual(status_map['FUNDS']['failed_days'], ['2026-11-12'])

            trades_page = read_account_days(
                db_path, account_key, from_day='2026-11-10', to_day='2026-11-13', section='trades',
            )
            self.assertEqual(len(trades_page['records']), 1)
            self.assertEqual(trades_page['records'][0]['fact']['trade_id'], 't-hist-1')
            self.assertEqual(trades_page['sync_status']['POSITIONS']['status'], 'COMPLETE_EMPTY')

            rep = broker_report(db_path, account_key)
            self.assertEqual(len(rep['trades']), 1)

            with closing(sqlite3.connect(db_path)) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertNotIn('observed_orders', tables)
            self.assertNotIn('broker_snapshots', tables)
            self.assertNotIn('history_coverage', tables)

    def test_unavailable_source_marks_unavail_honestly(self) -> None:
        source = AccountChannelUnavailableSource(provider='TQ_SIMNOW')
        res = source.fetch_days(
            ['2026-11-12'], account_key='SIM:TQ_SIMNOW:1', provider='TQ_SIMNOW',
        )
        status, rows, reason = res['2026-11-12']['FUNDS']
        self.assertEqual(status, 'UNAVAILABLE')
        self.assertEqual(rows, [])
        self.assertTrue(reason)

    def test_plaintext_and_windows_credential_providers_mask_repr(self) -> None:
        provider = PlaintextCredentialProvider()
        provider.add('acct:trade', 'user1', 'super-secret-password')
        self.assertEqual(provider.backend_kind, 'PLAINTEXT_FILE')
        self.assertFalse(provider.supports_write)
        self.assertNotIn('super-secret-password', repr(provider))
        self.assertEqual(provider.get('acct:trade')['password'], 'super-secret-password')
        with self.assertRaises(TraderError):
            provider.put('acct:trade', 'user1', 'new-pass')
        with self.assertRaises(TraderError):
            provider.delete('acct:trade')
        self.assertEqual(WindowsVault.backend_kind, 'WINDOWS_VAULT')
        self.assertTrue(WindowsVault.supports_write)


if __name__ == '__main__':
    unittest.main()
