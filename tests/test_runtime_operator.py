"""Direct Owner Workbench command contract & TrustedClientGuard tests (PR-4)."""

import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner
from online_trader.errors import TraderError
from online_trader.runtime.operator_api import (
    WORKBENCH_OPERATIONS,
    WORKBENCH_PROTOCOL,
    validate_workbench_wire,
)
from online_trader.runtime.processes import TrustedClientGuard, process_creation_time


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

    def test_trusted_client_guard_enforces_pid_and_detects_pid_reuse(self):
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


if __name__ == '__main__':
    unittest.main()
