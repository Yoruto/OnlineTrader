import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from online_trader.accounts import AccountStore
from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.contracts.codec import canonical_bytes
from online_trader.errors import TraderError
from online_trader.runtime.desktop_bootstrap import build_start_request, compile_start_scope, timed_start_trigger
from tests.test_accounts import MemoryVault


class DesktopBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = AccountStore(self.root / 'accounts', vault=MemoryVault())
        state = self.store.initialize_simulation_accounts({
            'simnow_username': 'offline-sn-bootstrap', 'simnow_password': 'offline-sn-secret',
            'kq_username': 'offline-kq-bootstrap', 'kq_password': 'offline-kq-secret'})
        self.row = self.store.get(state['selected_id'])
        self.profile = load_confirmed_baseline()[0]
        self.now = datetime(2026, 11, 12, 12, 55, tzinfo=timezone.utc)

    def request(self, **kwargs):
        return build_start_request(self.store, self.row['account_id'], self.profile, now=self.now, **kwargs)

    def metadata(self, request):
        codes = [s['code'] for s in self.profile.to_record()['settings']['symbols']]
        return {'provider': request['provider'], 'trading_day': '2026-11-13',
            'last_completed_day': '2026-11-12', 'observed_at_utc': '2026-11-12T12:55:00Z',
            'instruments': {code: {'multiplier': '10'} for code in codes},
            'calendar': {'schema_version': 'TRADING_CALENDAR/1', 'calendar_id': 'offline-calendar',
                'calendar_version': '1', 'complete': True, 'coverage_from_utc': '2026-11-12T12:00:00Z',
                'coverage_to_utc': '2026-11-13T08:00:00Z', 'contracts': [
                    {'contract_id': code, 'sessions': [
                        {'session_id': 'night', 'trading_day': '2026-11-13', 'open_utc': '2026-11-12T13:00:00Z',
                         'close_utc': '2026-11-12T15:00:00Z', 'is_opening_session': True, 'force_close_at_end': True},
                        {'session_id': 'day', 'trading_day': '2026-11-13', 'open_utc': '2026-11-13T01:00:00Z',
                         'close_utc': '2026-11-13T07:00:00Z', 'is_opening_session': True, 'force_close_at_end': True}]
                    } for code in codes]}}

    def save_request(self, request):
        path = self.root / 'request.json'
        path.write_bytes(canonical_bytes(request))
        return path

    def test_request_is_offline_selected_account_snapshot_without_plaintext_credentials(self):
        with patch.object(self.store.vault, 'get', side_effect=AssertionError('vault not needed')):
            request = self.request()
        self.assertEqual(request['profile_hash'], self.profile.content_hash)
        self.assertEqual(request['account_key'], self.row['account_key'])
        self.assertTrue(request['arm'])
        self.assertEqual(datetime.fromisoformat(request['expires_at_utc']) - self.now, timedelta(minutes=10))
        self.assertNotIn('offline-sn-secret', repr(request))
        self.assertFalse(self.store.ledger_path(self.row).exists())

    def test_scheduled_bootstrap_uses_same_confirmed_request_and_checks_session(self):
        request = self.request(timed_trigger='2026-11-12_night')
        self.assertEqual(timed_start_trigger(self.profile,self.now), request['timed_trigger'])
        self.assertIsNone(timed_start_trigger(self.profile,self.now-timedelta(minutes=1)))
        self.assertEqual(timed_start_trigger(self.profile,self.now+timedelta(minutes=60,seconds=59)), request['timed_trigger'])
        self.assertIsNone(timed_start_trigger(self.profile,self.now+timedelta(minutes=61)))
        evidence = self.metadata(request)
        self.assertEqual(timed_start_trigger(self.profile,self.now,metadata=evidence),request['timed_trigger'])
        missing = copy.deepcopy(evidence)
        for entry in missing['calendar']['contracts']:
            entry['sessions'].pop(0)
        self.assertIsNone(timed_start_trigger(self.profile, self.now, metadata=missing))

    def test_scope_uses_live_multipliers_per_contract_limits_and_original_zero_repair(self):
        request = self.request()
        grant, effective, calendar, details = compile_start_scope(request, self.store, self.metadata(request), now=self.now)
        self.assertEqual(grant.account_key, self.row['account_key'])
        self.assertEqual(grant.value['trading_days'], ['2026-11-13'])
        self.assertFalse(grant.value['resume_entries_on_day_change'])
        self.assertEqual(grant.value['not_after_utc'], '2026-11-13T07:00:00Z')
        self.assertEqual(grant.value['schema_version'], 'SIMNOW_DSV_DESKTOP/1')
        self.assertEqual(grant.value['daily_targets_per_contract'], 200)
        self.assertNotIn('opening_attempts', grant.value)
        self.assertEqual(grant.value['risk_budget'], '23400')
        white = effective.to_record()['settings']['symbols'][-1]
        self.assertEqual([white[k] for k in ('open_offset', 'stop_offset', 'profit_offset')], ['100', '15', '60'])
        self.assertEqual(self.profile.to_record()['settings']['symbols'][-1]['stop_offset'], '0')
        self.assertEqual(grant.value['profile_hash'], effective.content_hash)
        self.assertFalse(details['existing_plans_changed'])

    def test_invalid_calendar_and_multiplier_facts_never_create_a_scope(self):
        request = self.request()
        original = self.metadata(request)
        cases = []
        value = copy.deepcopy(original); value['calendar']['complete'] = False; cases.append(value)
        value = copy.deepcopy(original); value['calendar']['contracts'].pop(); cases.append(value)
        value = copy.deepcopy(original); value['provider'] = 'TQKQ'; cases.append(value)
        value = copy.deepcopy(original); value['instruments'][next(iter(value['instruments']))]['multiplier'] = '0'; cases.append(value)
        value = copy.deepcopy(original); value['observed_at_utc'] = '2026-11-12T12:30:00Z'; cases.append(value)
        for value in cases:
            with self.subTest(case=value), self.assertRaises(TraderError):
                compile_start_scope(request, self.store, value, now=self.now)

    def test_friday_night_metadata_compiles_one_monday_cabinet_day_without_rollover_authority(self):
        from datetime import date
        from online_trader.runtime.startup_metadata import build_metadata
        instant = datetime(2026, 11, 13, 12, 55, tzinfo=timezone.utc)
        request = build_start_request(self.store, self.row['account_id'], self.profile, now=instant)
        codes = [s['code'] for s in self.profile.to_record()['settings']['symbols']]
        dates = {date(2026, 11, 12): True, date(2026, 11, 13): True,
                 date(2026, 11, 14): False, date(2026, 11, 15): False, date(2026, 11, 16): True}
        quotes = {code: {'expired': False, 'ins_class': 'FUTURE', 'instrument_id': code,
                        'volume_multiple': 10, 'trading_time': {
                            'day': [['09:00:00', '11:30:00'], ['13:30:00', '15:00:00']],
                            'night': [['21:00:00', '23:00:00']]}} for code in codes}
        metadata = build_metadata(dates, quotes, codes, now=instant, provider=self.row['provider'])
        grant, _, calendar, _ = compile_start_scope(request, self.store, metadata, now=instant)
        self.assertEqual(grant.value['trading_days'], ['2026-11-16'])
        self.assertEqual(grant.value['not_before_utc'], '2026-11-13T12:55:00Z')
        self.assertEqual(grant.value['not_after_utc'], '2026-11-16T12:00:00Z')
        self.assertFalse(grant.value['resume_entries_on_day_change'])
        self.assertEqual({s['trading_day'] for row in calendar.to_record()['contracts'] for s in row['sessions']},
                         {'2026-11-16'})

    def test_user_selected_account_change_invalidates_prepared_request(self):
        request = self.request()
        state = self.store.read()
        other = next(r for r in state['accounts'] if r['provider'] == 'TQKQ')
        self.store.change('select', expected_revision=state['revision'], account_id=other['account_id'])
        with self.assertRaises(TraderError):
            compile_start_scope(request, self.store, self.metadata(request), now=self.now)

    def test_bootstrap_controller_shutdown_detaches_stuck_worker_within_timeout(self):
        import threading
        import time
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication
        from online_trader.desktop.runtime_bootstrap import (
            BootstrapController,
            _DETACHED_BOOTSTRAP_WORKERS,
        )

        app = QApplication.instance() or QApplication([])
        release = threading.Event()
        started = threading.Event()

        class _BlockingWorker(QThread):
            def run(self):
                started.set()
                release.wait(timeout=5.0)

        controller = BootstrapController(self.root)
        blocking = _BlockingWorker(controller)
        blocking.phase_changed = controller.worker.phase_changed
        blocking.ready = controller.worker.ready
        blocking.failed = controller.worker.failed
        blocking.cancelled = controller.worker.cancelled
        controller.worker = blocking
        try:
            blocking.start()
            self.assertTrue(started.wait(timeout=2.0))
            t0 = time.monotonic()
            controller.shutdown(timeout_ms=80)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5)
            self.assertIsNone(blocking.parent())
            self.assertIn(blocking, _DETACHED_BOOTSTRAP_WORKERS)
        finally:
            release.set()
            self.assertTrue(blocking.wait(2000))
            for _ in range(5):
                app.processEvents()
            self.assertNotIn(blocking, _DETACHED_BOOTSTRAP_WORKERS)


if __name__ == '__main__':
    unittest.main()
