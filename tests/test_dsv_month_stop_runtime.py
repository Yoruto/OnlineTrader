"""Real runner methods and Journal; no AccountLock constructor, SDK or orders.

A no-order controller double accepts EMPTY native/effect lists only. Entry-rule
calls are explicitly mocked in the routing tests. This is not a broker test.
"""

import copy
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
from threading import get_ident
import unittest
from unittest.mock import patch

from online_trader.dsv_core.business_statistics import MONTH_STOP_REASON, reduce_stops
from online_trader.dsv_runtime.runner import DsvSession, initial_state
from online_trader.dsv_storage.journal import Journal
from online_trader.errors import TraderError


CODE = 'DCE.p2701'
DAY = '2026-11-13'
DAYS = ['2026-11-10', '2026-11-11', '2026-11-12', DAY, '2026-11-16']


class NoOrderController:
    def accept_native(self, state, facts):
        if facts:
            raise AssertionError('This fixture must not consume broker facts')

    def plan_maintenance(self, state, row, market, *, wall_time=None, mono_time=None):
        return []

    def plan_protective(self, state, item):
        if item.row.get('position') is not None:
            raise AssertionError('This fixture has no executable market')
        return []

    def plan_opening(self, state, item):
        if item.row.get('position') is not None:
            raise AssertionError('This fixture has no executable market')
        return []

    def _observe_algo_market_pause(self, state, position, market):
        pass

    def settle(self, state, row, market=None):
        pass

    def dispatch(self, state, effects):
        if effects:
            raise AssertionError('This fixture must not dispatch')

    def plan(self, *args):
        raise AssertionError('This fixture has no executable market')


class MonthRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'facts.db'
        self.scope = {'account_key': 'DEV:month-observation', 'provider': 'OFFLINE',
                      'trading_day': DAY, 'configuration_id': 'unchanged-profile'}
        self.runtime = self.owner(initial_state(DAY, [CODE]))
        self.addCleanup(lambda: self.runtime._journal.close())

    def owner(self, initial):
        runtime = DsvSession.__new__(DsvSession)
        runtime._owner = get_ident()
        runtime._closed = runtime._failed = runtime._busy = False
        runtime._sdk_port = None
        runtime._algo_supervisor = None
        runtime._scope = self.scope
        runtime._symbols = {CODE: {'stop_offset': '20'}}
        runtime._trade = {'month_stop_days': 4, 'max_net_loss_stops': 2,
                          'continuation_entry': False, 'cont_stop_day_stop': True}
        runtime._controller = NoOrderController()
        runtime._journal = Journal(self.path, self.scope, initial)
        runtime._state = runtime._journal.load()
        return runtime

    def row(self):
        return self.runtime._state['symbols'][CODE]

    def save(self):
        with self.runtime._journal.transaction():
            self.runtime._journal.save(self.runtime._state)

    def round(self, day=DAY):
        seq = self.runtime._state['sequence'] + 1
        frame = {'id': f'round-{seq}', 'sequence': seq, 'session_id': 'source-session',
                 'monotonic_ms': str(seq * 1000), 'wall_time': day + 'T01:10:00Z',
                 'trading_day': day, 'trading_days': DAYS + ['2026-12-01'],
                 'synchronized': True, 'native': [], 'sync_orders': [],
                 'market': [{'contract_id': CODE, 'long_qty': 0, 'short_qty': 0, 'ticks': [],
                             'opening_session': True, 'session_open': day + 'T01:00:00Z',
                             'session_close': day + 'T02:15:00Z'}]}
        return self.runtime.apply_round(frame), frame

    def test_roll_day_clears_day_stop_but_keeps_month_history(self):
        row = self.row()
        row.update(day_stop=True, day_stop_reason=MONTH_STOP_REASON, month_stop='2026-11', stop_days=DAYS[:4])
        self.runtime._roll_day(self.runtime._state, '2026-11-16')
        self.runtime._update_stops(row, CODE, '2026-11-16', {'stop_offset': '20'}, DAYS)
        self.assertTrue(row['day_stop'])
        self.assertEqual(row['day_stop_reason'], MONTH_STOP_REASON)
        self.assertEqual(row['month_stop'], '2026-11')
        self.assertEqual(row['stop_days'], DAYS[:4])

    def test_apply_round_sets_month_gate_before_entry_evaluation(self):
        self.runtime._state['running'] = True
        self.row().update(month_stop='2026-11', day_stop=False, day_stop_reason=None)
        observed = []

        def evaluate(state, row, market, frame, spec, *, timing=None, all_markets=None):
            observed.append((row['day_stop'], row['day_stop_reason']))
            return []

        with patch.object(self.runtime, '_evaluate_symbol', side_effect=evaluate):
            self.round()
        self.assertEqual(observed, [(True, MONTH_STOP_REASON)])

    def test_month_marker_is_reduced_to_a_day_gate_before_entry_evaluation(self):
        self.runtime._state['running'] = True
        self.row()['month_stop'] = '2026-11'
        self.runtime._update_stops(self.row(), CODE, DAY, {'stop_offset': '20'}, DAYS)
        self.assertTrue(self.row()['day_stop'])
        self.assertEqual(self.row()['day_stop_reason'], MONTH_STOP_REASON)

    def test_month_marker_does_not_bypass_user_stop(self):
        self.row()['month_stop'] = '2026-11'
        result = self.runtime._evaluate_symbol(self.runtime._state, self.row(),
                                              {'contract_id': CODE, 'tick': None}, {}, {})
        self.assertEqual(result[0]['reason'], 'USER_STOPPED')

    def test_current_day_loss_updates_month_stop_in_single_reducer(self):
        row = self.row()
        row.update(net_loss='40', stop_days=DAYS[:3])
        self.runtime._update_stops(row, CODE, DAY, {'stop_offset': '20'}, DAYS)
        self.assertTrue(row['day_stop'])
        self.assertEqual(row['stop_days'], DAYS[:4])
        self.assertEqual(row['month_stop'], '2026-11')
        self.assertEqual(row['day_stop_reason'], MONTH_STOP_REASON)

    def test_first_new_day_round_records_previous_loss_before_reset(self):
        self.row().update(net_loss='40', stop_days=DAYS[:3])
        self.round('2026-11-16')
        self.assertEqual(self.row()['stop_days'], DAYS[:4])
        self.assertEqual(self.row()['month_stop'], '2026-11')
        self.assertEqual(self.row()['net_loss'], '0')
        self.assertTrue(self.row()['day_stop'])
        self.assertEqual(self.row()['day_stop_reason'], MONTH_STOP_REASON)

    def test_subsequent_round_keeps_month_stop_active_until_month_changes(self):
        self.row().update(day_stop=True, day_stop_reason=MONTH_STOP_REASON,
                          net_loss='40', month_stop='2026-11', stop_days=DAYS[:4])
        self.round('2026-11-16')
        self.round('2026-11-16')
        self.assertTrue(self.row()['day_stop'])
        self.assertEqual(self.row()['day_stop_reason'], MONTH_STOP_REASON)
        self.assertEqual(self.row()['month_stop'], '2026-11')

    def test_current_day_independent_loss_still_stops(self):
        row = self.row()
        row.update(month_stop='2026-11', net_loss='40')
        self.runtime._update_stops(row, CODE, DAY, {'stop_offset': '20'}, DAYS)
        self.assertTrue(row['day_stop'])
        self.assertEqual(row['day_stop_reason'], MONTH_STOP_REASON)

    def test_existing_stop_reason_is_not_overwritten_by_post_phase(self):
        row = self.row()
        row.update(month_stop='2026-11', net_loss='40', day_stop=True, day_stop_reason=MONTH_STOP_REASON)
        self.runtime._update_stops(row, CODE, DAY, {'stop_offset': '20'}, DAYS)
        self.assertEqual(row['day_stop_reason'], MONTH_STOP_REASON)

    def test_disabled_month_rule_does_not_restore_day_stop(self):
        self.runtime._trade['month_stop_days'] = 0
        self.row().update(month_stop='2026-11', day_stop=False)
        self.round()
        self.assertFalse(self.row()['day_stop'])
        self.assertEqual(self.row()['month_stop'], '2026-11')

    def test_rolling_stop_window_can_trigger_across_month_boundary(self):
        result = reduce_stops(
            CODE, '2026-12-01', loss=Decimal('40'), stop_streak=0, continuation_stopped=False,
            day_stopped=False, day_stopped_reason=None,
            history=['2026-11-30'], month_stop='2026-11',
            calendar=['2026-11-30', '2026-12-01'], stop_offset='20',
            trade={'month_stop_days': 2, 'max_net_loss_stops': 2,
                   'continuation_entry': False, 'cont_stop_day_stop': True},
        )
        self.assertEqual(result['state']['stop_days'], ['2026-11-30', '2026-12-01'])
        self.assertEqual(result['state']['month_stop'], '2026-12')
        self.assertTrue(result['state']['day_stopped'])
        self.assertEqual(result['state']['day_stopped_reason'], MONTH_STOP_REASON)

    def test_cross_month_clear_occurs_in_next_observation_not_in_roll(self):
        self.row().update(month_stop='2026-11')
        self.round('2026-12-01')
        self.assertIsNone(self.row()['month_stop'])
        self.assertFalse(self.row()['day_stop'])
        self.assertIsNone(self.row()['day_stop_reason'])

    def test_disabled_rule_does_not_clear_marker_during_roll(self):
        self.runtime._trade['month_stop_days'] = 0
        self.row().update(month_stop='2026-11')
        self.round('2026-12-01')
        self.round('2026-12-01')
        self.assertEqual(self.row()['month_stop'], '2026-11')

    def test_journal_reopen_keeps_same_day_stop_and_month_marker(self):
        self.row().update(net_loss='40', stop_days=DAYS[:3])
        self.round()
        self.runtime._journal.close()
        self.runtime = self.owner(initial_state(DAY, [CODE]))
        self.assertTrue(self.row()['day_stop'])
        self.assertEqual(self.row()['month_stop'], '2026-11')
        self.round()
        self.assertTrue(self.row()['day_stop'])

    def test_journal_reopen_after_day_roll_keeps_month_stop_gate(self):
        self.row().update(net_loss='40', stop_days=DAYS[:3])
        self.round('2026-11-16')
        self.runtime._journal.close()
        self.runtime = self.owner(initial_state(DAY, [CODE]))
        self.round('2026-11-16')
        self.assertTrue(self.row()['day_stop'])
        self.assertEqual(self.row()['stop_days'], DAYS[:4])

    def test_duplicate_round_uses_original_receipt_without_double_observation(self):
        self.row().update(net_loss='40', stop_days=DAYS[:3])
        first, frame = self.round()
        before = copy.deepcopy(self.runtime._state)
        second = self.runtime.apply_round(copy.deepcopy(frame))
        self.assertEqual(first, second)
        self.assertEqual(before, self.runtime._state)
        count = self.runtime._journal._db.execute("SELECT COUNT(*) FROM events WHERE kind='ROUND'").fetchone()[0]
        self.assertEqual(count, 1)

    def test_failed_required_save_rolls_back_monthly_observation(self):
        self.row().update(net_loss='40', stop_days=DAYS[:3])
        self.save()
        before = self.runtime._journal.load()
        with patch.object(self.runtime._journal, 'save_checkpoint', side_effect=sqlite3.OperationalError('disk fixture')):
            with self.assertRaises(TraderError):
                self.round()
        self.assertEqual(before, self.runtime._journal.load())
        self.assertEqual(before, self.runtime._state)
        self.assertTrue(self.runtime._failed)
        self.assertEqual(self.runtime._journal._db.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 0)

    def test_roll_does_not_erase_unknown_order_or_owned_exit(self):
        row = self.row()
        row.update(month_stop='2026-11', position={'owned': 3, 'exit_target': 0, 'children': ['unknown']})
        unknown = {'child_order_id': 'unknown', 'send_state': 'UNKNOWN', 'original_qty': 2, 'filled_qty': 0}
        self.runtime._state['orders']['unknown'] = copy.deepcopy(unknown)
        self.runtime._roll_day(self.runtime._state, '2026-11-16')
        self.assertEqual(self.runtime._state['orders']['unknown'], unknown)
        self.assertEqual(row['position']['owned'], 3)
        self.assertEqual(row['position']['exit_target'], 0)
        self.assertFalse(self.runtime._state['synchronized'])

    def test_consecutive_loss_day_stop_or_gate_and_monthly_stop_linkage(self):
        from online_trader.dsv_core.business_statistics import (
            NET_LOSS_REASON,
            STREAK_LOSS_REASON,
            daily_loss_stop_evaluation,
        )

        cal = ('2026-11-11', '2026-11-12', '2026-11-13')
        base_trade = {
            'max_net_loss_stops': 2,
            'month_stop_days': 2,
            'continuation_entry': True,
            'cont_stop_day_stop': False,
            'consecutive_loss_stop_enabled': True,
            'max_consecutive_loss_stops': 2,
        }
        # 1) 2 consecutive losses (24 pts < 15 * 2 = 30 net threshold) -> OR-gate triggers streak day stop & records stop_days!
        ev = daily_loss_stop_evaluation(loss=Decimal('24'), stop_streak=2, stop_offset=Decimal('15'), trade=base_trade)
        self.assertFalse(ev['net_loss_triggered'])
        self.assertTrue(ev['streak_triggered'])

        r1 = reduce_stops(
            'CZCE.OI701', '2026-11-12', loss=Decimal('24'), stop_streak=2,
            continuation_stopped=False, day_stopped=False, day_stopped_reason=None,
            history=['2026-11-11'], month_stop=None, stop_offset=Decimal('15'),
            trade=base_trade, calendar=cal,
        )
        self.assertFalse(r1['allow_new_entries'])
        self.assertTrue(r1['state']['day_stopped'])
        self.assertEqual(r1['state']['day_stopped_reason'], MONTH_STOP_REASON)
        self.assertEqual(r1['state']['stop_days'], ['2026-11-11', '2026-11-12'])
        self.assertEqual(r1['state']['month_stop'], '2026-11')

        # Single-day streak stop below monthly threshold still records trading_day with streak reason
        r_single = reduce_stops(
            'CZCE.OI701', '2026-11-12', loss=Decimal('24'), stop_streak=2,
            continuation_stopped=False, day_stopped=False, day_stopped_reason=None,
            history=[], month_stop=None, stop_offset=Decimal('15'),
            trade=base_trade, calendar=cal,
        )
        self.assertTrue(r_single['state']['day_stopped'])
        self.assertEqual(r_single['state']['day_stopped_reason'], STREAK_LOSS_REASON.format(count=2))
        self.assertEqual(r_single['state']['stop_days'], ['2026-11-12'])
        self.assertIsNone(r_single['state']['month_stop'])

        # 2) Toggle disabled -> 2 consecutive losses below net threshold do NOT stop day or record monthly stop_days
        disabled_trade = dict(base_trade, consecutive_loss_stop_enabled=False)
        r_off = reduce_stops(
            'CZCE.OI701', '2026-11-12', loss=Decimal('24'), stop_streak=2,
            continuation_stopped=False, day_stopped=False, day_stopped_reason=None,
            history=[], month_stop=None, stop_offset=Decimal('15'),
            trade=disabled_trade, calendar=cal,
        )
        self.assertTrue(r_off['allow_new_entries'])
        self.assertFalse(r_off['state']['day_stopped'])
        self.assertEqual(r_off['state']['stop_days'], [])

        # 3) Net-loss multiple still triggers independently on 1 trade >= 30 pts even when streak=1
        r_pts = reduce_stops(
            'CZCE.OI701', '2026-11-12', loss=Decimal('30'), stop_streak=1,
            continuation_stopped=False, day_stopped=False, day_stopped_reason=None,
            history=[], month_stop=None, stop_offset=Decimal('15'),
            trade=disabled_trade, calendar=cal,
        )
        self.assertTrue(r_pts['state']['day_stopped'])
        self.assertEqual(r_pts['state']['day_stopped_reason'], NET_LOSS_REASON.format(threshold='30'))
        self.assertEqual(r_pts['state']['stop_days'], ['2026-11-12'])

    def test_session_two_consecutive_losses_below_net_threshold_trigger_day_and_month_stop(self):
        row = self.row()
        # stop_offset=20, max_net_loss_stops=2 -> 40pt net threshold; 2 consecutive losses of 24pt (<40pt) trigger day & month history!
        row.update(net_loss='24', stop_streak=2, stop_days=DAYS[:3])
        self.runtime._trade.update(consecutive_loss_stop_enabled=True, max_consecutive_loss_stops=2)
        self.runtime._update_stops(row, CODE, DAY, {'stop_offset': '20'}, DAYS)
        self.assertTrue(row['day_stop'])
        self.assertEqual(row['stop_days'], DAYS[:4])
        self.assertEqual(row['month_stop'], '2026-11')

        # Roll day clears day_stop while preserving updated stop_days and month_stop!
        self.runtime._roll_day(self.runtime._state, '2026-11-16')
        self.assertFalse(row['day_stop'])
        self.assertEqual(row['stop_days'], DAYS[:4])
        self.assertEqual(row['month_stop'], '2026-11')


if __name__ == '__main__':
    unittest.main()
