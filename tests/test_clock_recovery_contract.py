from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from online_trader.dsv_runtime.migration import migrate_time_copy
from online_trader.dsv_storage.journal import Journal
from online_trader.errors import TraderError
from online_trader.runtime.instance import AccountLock
from online_trader.scheduling.clock import ClockSample
from online_trader.scheduling.timers import due_check, recover_timer, timer_record


class TimerRecoveryTests(unittest.TestCase):
    def test_monotonic_values_from_another_boot_are_not_compared(self):
        start = ClockSample('2026-11-13T01:40:00Z', '1000', 'a' * 32)
        restarted = ClockSample('2026-11-13T01:41:01Z', '20000000000000', 'b' * 32)
        timer = timer_record('ENTRY_CONFIRM', 'entry-1', 'submit-1', start, 60, strict=True)
        self.assertIsNone(due_check(timer, restarted, 'entry-1'))
        self.assertEqual(recover_timer(timer, restarted, None), 'TIMER_RECOVERY_UNCERTAIN')
        self.assertEqual(timer['start_mono_ns'], '1000')
        self.assertIsNone(due_check(timer, restarted, 'entry-1'))

    def test_proved_utc_elapsed_is_rebased_conservatively(self):
        first = ClockSample('2026-11-13T01:40:00Z', '20000000000000', 'a' * 32)
        current = ClockSample('2026-11-13T01:41:00.010Z', '0', 'b' * 32)
        timer = timer_record('ENTRY_CONFIRM', 'entry-1', 'submit-1', first, 60,
                             strict=True, utc_error_ns='5000000')
        self.assertEqual(recover_timer(timer, current, '5000000'), 'TIMER_REBASED')
        self.assertIsNone(due_check(timer, current, 'entry-1'))
        progressed = ClockSample(current.now_utc, '1', current.clock_epoch)
        self.assertIsNone(due_check(timer, progressed, 'entry-2'))
        event = due_check(timer, progressed, 'entry-1')
        self.assertEqual((event['start_event_id'], event['lateness_ns']), ('submit-1', '1'))


@unittest.skipUnless(sys.platform == 'win32', 'Uses the native Windows account owner lock')
class ColdClockMigrationTests(unittest.TestCase):
    def test_copy_preserves_checkpoint_and_rejects_an_active_writer(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        source, target = directory / 'old.db', directory / 'clock.db'
        scope = {'account_key': 'DEV:cold-' + uuid4().hex, 'provider': 'OFFLINE', 'trading_day': '2026-11-13'}
        state = {'trading_day': '2026-11-13', 'submitted_at': '1794531600.0'}
        with closing(Journal(source, scope, state)):
            pass
        with AccountLock(scope['account_key']), self.assertRaises(TraderError):
            migrate_time_copy(source, target)
        self.assertFalse(target.exists())
        receipt = migrate_time_copy(source, target)
        self.assertEqual((receipt['source_schema'], receipt['target_schema'], receipt['minimum_writer']), (2, 3, 3))
        self.assertEqual(receipt['timer_recovery'], 'VERIFY_AFTER_NATIVE_SYNC')
        with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(target)) as migrated:
            self.assertEqual(original.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertEqual(migrated.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertEqual(original.execute('SELECT payload FROM checkpoint').fetchone(),
                             migrated.execute('SELECT payload FROM checkpoint').fetchone())
            self.assertEqual(migrated.execute('SELECT kind FROM events').fetchall(), [('TIME_SCHEMA_MIGRATED',)])
        with self.assertRaises(TraderError):
            migrate_time_copy(source, target)


class ClockFaultAndUnknownOrderDeadlockTests(unittest.TestCase):
    def test_request_reconciliation_breaks_deadlock_when_clock_fault_coexists_with_unknown_order(self):
        from online_trader.dsv_runtime.standalone_commands import translate_workbench_command

        body = {
            'command_id': 'cmd-rec-1',
            'operation': 'REQUEST_RECONCILIATION',
            'scope': {'scope_type': 'ACCOUNT', 'scope_ids': []},
            'parameters': {'requested_scope': 'FULL_ACCOUNT', 'position_cycle_id': None},
            'binding': {'account_key': 'DEV:clk-1', 'kernel_boot_id': 'boot-clk-1', 'config_revision': '1'},
        }
        snapshot_blocked = {
            'scope': {'account_key': 'DEV:clk-1', 'runtime_boot_id': 'boot-clk-1'},
            'clock_recovery_required': 'WALL_CLOCK_DISCONTINUITY',
            'clock_recovery_id': 'round-clk-1',
            'clock_native_reconciled': False,
            'orders': {
                'child-1': {
                    'send_state': 'SEND_POSSIBLE',
                    'cancel_status': None,
                    'terminal_confirmed': False,
                    'reported_fill_qty': 0,
                    'filled_qty': 0,
                },
            },
            'sync_pending_by_contract': {'DCE.p2701': True},
        }
        cmd_reconcile = translate_workbench_command(
            body, snapshot_blocked, runtime_boot_id='boot-clk-1', configuration_revision='1',
        )
        self.assertEqual(cmd_reconcile['action'], 'RECONCILE')

        snapshot_reconciled = dict(snapshot_blocked) | {
            'clock_native_reconciled': True,
            'sync_pending_by_contract': {},
            'orders': {
                'child-1': {
                    'send_state': 'NATIVE_SEEN',
                    'cancel_status': None,
                    'terminal_confirmed': True,
                    'reported_fill_qty': 0,
                    'filled_qty': 0,
                },
            },
        }
        cmd_clock = translate_workbench_command(
            body, snapshot_reconciled, runtime_boot_id='boot-clk-1', configuration_revision='1',
        )
        self.assertEqual(cmd_clock['action'], 'CLOCK_RECOVER')
        self.assertEqual(cmd_clock['clock_recovery_id'], 'round-clk-1')

    def test_clock_recover_returns_explicit_receipt_and_preserves_disarmed(self):
        from queue import Queue
        from threading import get_ident
        from types import SimpleNamespace
        from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
        from online_trader.dsv_runtime.runner import DsvSession
        from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner
        from qa.target_owner.offline_runtime import DAY, OfflineAdapter, profile

        prof = profile()
        account_key = 'DEV:clk-owner'
        boot_id = 'boot-clk-owner'
        with TemporaryDirectory() as tmp:
            adapter = OfflineAdapter(Queue(), profile=prof)
            session = DsvSession(
                Path(tmp) / 'session.db',
                account_key=account_key,
                provider='OFFLINE',
                trading_day=DAY,
                profile=prof,
                port=adapter,
            )
            try:
                session._scope['runtime_boot_id'] = boot_id
                binding = StandaloneOwnerBinding(
                    boot_id, account_key, 'OFFLINE',
                    SimpleNamespace(matches=lambda: True),
                    SimpleNamespace(matches=lambda key: key == account_key),
                )
                conn = SimpleNamespace(broker_connected=True, read_only=False, source_epoch=1, complete=lambda: True)
                owner = StandaloneDsvOwner(session, adapter, conn, prof, binding, '1')
                adapter.check_clock_recovery = lambda _state: None
                session._state['clock_recovery_required'] = 'WALL_CLOCK_DISCONTINUITY'
                session._state['clock_recovery_id'] = 'round-clk-2'
                session._state['clock_native_reconciled'] = True
                session._state['clock_health'] = {'continuous_samples': 2}
                session._state['time_sample'] = {
                    'now_utc': '2026-11-13T01:05:00Z',
                    'monotonic_ns': '1000',
                    'clock_epoch': 'clk-1',
                }

                from online_trader.contracts.codec import payload_hash
                ctx = owner.contexts.issue(
                    'peer-1',
                    'OPERATOR_COMMAND',
                    'REQUEST_RECONCILIATION',
                    account_key,
                    kernel_epoch=str(owner.kernel_epoch),
                    revisions=owner.revisions,
                )
                msg = {
                    'protocol_version': '1.0',
                    'type': 'OperatorCommand',
                    'message_id': 'msg-clk-recover-1',
                    'connection_id': 'conn-1',
                    'correlation_id': None,
                    'sent_at_utc': '2026-11-13T01:05:00Z',
                    'kernel_boot_id': boot_id,
                    'account_key': account_key,
                    'body': {
                        'command_id': 'cmd-clk-recover-1',
                        'operation': 'REQUEST_RECONCILIATION',
                        'scope': {'scope_type': 'ACCOUNT', 'scope_ids': []},
                        'parameters': {'requested_scope': 'FULL_ACCOUNT', 'position_cycle_id': None},
                        'context_id': ctx['context_id'],
                        'expected_revisions': owner.revisions,
                        'kernel_epoch': str(owner.kernel_epoch),
                        'payload_hash': '',
                    },
                }
                msg['body']['payload_hash'] = payload_hash(msg)
                receipt = owner.execute_command(msg, peer_id='peer-1').result()
                self.assertEqual(receipt['status'], 'SUCCEEDED')
                self.assertIn('时钟异常核对已完成', receipt['reason'])
                self.assertFalse(session._state['running'])
                self.assertIsNone(session._state.get('clock_recovery_required'))
            finally:
                session.close()
