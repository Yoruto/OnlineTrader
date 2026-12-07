"""Direct Owner Workbench command contract & TrustedClientGuard tests (PR-4)."""

from concurrent.futures import Future
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner
from online_trader.errors import TraderError
from online_trader.runtime.control_server import ControlServer
from online_trader.runtime.operator_api import (
    WORKBENCH_OPERATIONS,
    WORKBENCH_PROTOCOL,
    RuntimeWorkbenchClient,
    validate_workbench_wire,
)
from online_trader.runtime.processes import TrustedClientGuard, process_creation_time
from online_trader.transport.workbench_snapshot import read_workbench_publication


class RuntimeOperatorContractTests(unittest.TestCase):
    def request(self, operation='submit', body=None):
        return {'protocol': WORKBENCH_PROTOCOL, 'request_id': 'request-workbench',
                'operation': operation, 'body': {} if body is None else body}

    def test_local_workbench_wire_has_no_operator_or_token(self):
        request = self.request('receipt', {'command_id': 'manual-close-one'})
        validate_workbench_wire(request)
        self.assertNotIn('operator', request)
        self.assertNotIn('token', request)

    def test_retired_operator_wire_is_rejected(self):
        request = self.request('receipt', {'command_id': 'manual-close-one'})
        request.update(operator='desk', token='retired-secret')
        with self.assertRaises(TraderError) as caught:
            validate_workbench_wire(request)
        self.assertEqual(caught.exception.code, 'E_SCHEMA')

    def test_workbench_capabilities_are_a_closed_manual_set(self):
        self.assertEqual(WORKBENCH_OPERATIONS, frozenset({
            'ADOPT_EXTERNAL_POSITION', 'ARM_ENTRIES', 'CANCEL_NATIVE_ACCOUNT',
            'CANCEL_OWNED', 'CANCEL_SELECTED', 'FLATTEN_THEN_STOP', 'MANUAL_CLOSE',
            'MANUAL_CLOSE_ALL', 'MANUAL_OPEN', 'PAUSE_NEW_ENTRIES',
            'REQUEST_RECONCILIATION', 'SAFE_STOP_FOR_MAINTENANCE',
            'SAVE_DSV_PARAMETERS', 'SET_ENTRY_POLICY', 'STOP_DSV_STRATEGY',
        }))

    def test_scheduler_capability_is_rejected_on_owner_directly(self):
        fake_owner = SimpleNamespace(account_key='TQKQ:configured-user', boot_id='boot-1', configuration_revision='1')
        command = {'command_id': 'schedule-denied', 'operation': 'SCHEDULE_STRATEGY',
                   'scope': {'scope_type': 'ACCOUNT', 'scope_ids': ['TQKQ:configured-user']},
                   'parameters': {},
                   'binding': {'account_key': 'TQKQ:configured-user', 'kernel_boot_id': 'boot-1', 'config_revision': '1'}}
        with self.assertRaises(TraderError) as caught:
            StandaloneDsvOwner.submit_workbench_command(fake_owner, command, allowed_operations=WORKBENCH_OPERATIONS)
        self.assertEqual(caught.exception.code, 'E_AUTH')

    def test_trusted_client_guard_enforces_pid_fails_closed_and_detects_reuse(self):
        my_pid = os.getpid()
        self.assertIsNotNone(process_creation_time(my_pid))
        guard = TrustedClientGuard(my_pid)
        self.assertTrue(guard.allows(my_pid))
        # Different PID (not a child of my_pid) is rejected.
        with patch('online_trader.runtime.processes.parent_pid', return_value=1):
            self.assertFalse(guard.allows(my_pid + 99999))
        # Simulated PID reuse (creation time changed) is rejected even for the same PID.
        with patch('online_trader.runtime.processes.process_creation_time', return_value=123456789):
            self.assertFalse(guard.allows(my_pid))
        # Fail-closed: if process_creation_time returns None on first check, deny access!
        fresh_guard = TrustedClientGuard(my_pid)
        with patch('online_trader.runtime.processes.process_creation_time', return_value=None):
            self.assertFalse(fresh_guard.allows(my_pid))

    def test_query_workbench_receipt_tx1_fallback_enforces_whitelist(self):
        # Missing/non-whitelisted operation in domain receipt -> rejected with E_AUTH.
        session_bad = SimpleNamespace(
            runtime_command_receipt=lambda _cid: None,
            command_receipt=lambda _cid: {'state_after_digest': 'a' * 64, 'operation': 'SCHEDULE_STRATEGY'},
        )
        owner_bad = SimpleNamespace(session=session_bad, account_key='DEV:a')
        with self.assertRaises(TraderError) as caught:
            StandaloneDsvOwner.query_workbench_receipt(owner_bad, 'cmd-1', allowed_operations=WORKBENCH_OPERATIONS)
        self.assertEqual(caught.exception.code, 'E_AUTH')

        # Whitelisted operation -> returns COMMITTED with real operation.
        session_ok = SimpleNamespace(
            runtime_command_receipt=lambda _cid: None,
            command_receipt=lambda _cid: {'state_after_digest': 'b' * 64, 'operation': 'ARM_ENTRIES'},
        )
        owner_ok = SimpleNamespace(session=session_ok, account_key='DEV:a')
        receipt = StandaloneDsvOwner.query_workbench_receipt(owner_ok, 'cmd-2', allowed_operations=WORKBENCH_OPERATIONS)
        self.assertEqual(receipt['status'], 'COMMITTED')
        self.assertEqual(receipt['operation'], 'ARM_ENTRIES')

    def test_new_workbench_process_reattaches_and_concurrent_commands_do_not_head_of_line_block(self):
        pipe = 'OT-PR4-Audit-' + uuid4().hex[:12]
        slow_future: Future = Future()
        slow_started = threading.Event()
        stop = threading.Event()

        class _FakeOwner:
            boot_id = 'boot-reattach-1'
            account_key = 'DEV:reattach'
            kernel_epoch = 1
            _pending = ()
            publication_status = {}
            contexts = SimpleNamespace(revoke_peer=lambda _p: None, revoke_all=lambda **_kw: None)

            def snapshot(self):
                return {'projection_seq': 1, 'sequence': 1, 'account_key': self.account_key, 'boot_id': self.boot_id}

            def projection_sequence(self):
                return 1

            def take_committed_views(self):
                return False, []

            def poll(self):
                return None

            def prepare_workbench_publication(self):
                base = {'records': [{'record_type': 'ACCOUNT', 'record_id': self.account_key, 'record_revision': '1'}]}
                view = {
                    'view_schema': 'workbench/1',
                    'account_key': self.account_key,
                    'kernel_boot_id': self.boot_id,
                    'checkpoint_event_seq': '1',
                }
                return lambda: (base, view)

            def preview_workbench_config(self, _body):
                return {'status': 'VALID', 'account_key': self.account_key, 'kernel_boot_id': self.boot_id, 'config_revision': '1'}

            def submit_workbench_command(self, body, **_kw):
                if body.get('command_id') == 'cmd-slow':
                    slow_started.set()
                    return slow_future
                f: Future = Future()
                f.set_result({'command_id': body['command_id'], 'status': 'SUCCEEDED', 'operation': body['operation'], 'account_key': self.account_key})
                return f

        with (
            patch.object(
                ControlServer,
                '_projection',
                return_value={'records': [{'record_type': 'ACCOUNT', 'record_id': 'DEV:reattach', 'record_revision': '1', 'kernel_state': 'MONITORING'}]},
            ),
            patch('online_trader.runtime.control_server.StreamHub.update', return_value={}),
        ):
            server = ControlServer(_FakeOwner(), pipe, trusted_client_pid=None, direct_workbench=True)
            thread = threading.Thread(
                target=server.serve,
                kwargs={'stop_event': stop, 'publish_workbench': True},
                daemon=True,
            )
            thread.start()
            try:
                deadline = time.monotonic() + 3.0
                while read_workbench_publication(pipe, 'DEV:reattach') is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertIsNotNone(read_workbench_publication(pipe, 'DEV:reattach'))

                # 1. Start a slow command in background thread; verify a second fast request completes immediately (no HOL blocking).
                slow_result: list[object] = []

                def _run_slow():
                    try:
                        slow_result.append(RuntimeWorkbenchClient(pipe).request('submit', {
                            'command_id': 'cmd-slow',
                            'operation': 'SAVE_DSV_PARAMETERS',
                            'scope': {'scope_type': 'ACCOUNT', 'scope_ids': ['DEV:reattach']},
                            'parameters': {},
                            'binding': {'account_key': 'DEV:reattach', 'kernel_boot_id': 'boot-reattach-1', 'config_revision': '1'},
                        }))
                    except Exception as exc:
                        slow_result.append(exc)

                slow_t = threading.Thread(target=_run_slow, daemon=True)
                slow_t.start()
                self.assertTrue(slow_started.wait(3.0))

                fast_start = time.monotonic()
                fast_res = RuntimeWorkbenchClient(pipe).request('preview-config', {'profile': {}, 'binding': {}})
                self.assertEqual(fast_res['status'], 'VALID')
                self.assertLess(time.monotonic() - fast_start, 2.0)

                # 2. A brand-new child process (different PID, simulating restarted Workbench or ops CLI) can read & command the same Owner!
                env = os.environ.copy()
                env['PYTHONPATH'] = 'src'
                probe = subprocess.run(
                    [
                        sys.executable, '-X', 'utf8', '-c',
                        f"from online_trader.transport.workbench_snapshot import read_workbench_publication; "
                        f"from online_trader.runtime.operator_api import RuntimeWorkbenchClient; "
                        f"assert read_workbench_publication({pipe!r}, 'DEV:reattach') is not None; "
                        f"r = RuntimeWorkbenchClient({pipe!r}).request('preview-config', {{'profile': {{}}, 'binding': {{}}}}); "
                        f"assert r['status'] == 'VALID'",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(probe.returncode, 0, probe.stderr)

                # Resolve slow command while stopping Owner to also verify clean shutdown drain flushes its receipt.
                slow_future.set_result({'command_id': 'cmd-slow', 'status': 'SUCCEEDED', 'operation': 'SAVE_DSV_PARAMETERS', 'account_key': 'DEV:reattach'})
                stop.set()
                slow_t.join(timeout=3.0)
                self.assertTrue(slow_result and isinstance(slow_result[0], dict) and slow_result[0]['status'] == 'SUCCEEDED', slow_result)
            finally:
                stop.set()
                thread.join(timeout=3.0)


if __name__ == '__main__':
    unittest.main()
