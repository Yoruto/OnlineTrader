'''Focused regression tests for month-stop history restoration.

These tests exercise the production restore/rebuild functions with a deterministic
settlement-cache fixture. They intentionally do not connect to a broker or infer
that settlement trades are strategy-owned. Calendar completeness is an explicit
contract under test: missing cache rows must not silently become trading days.
'''
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.dsv_core.month_stop import observe_month_stop
from online_trader.dsv_runtime.month_stop_history import (
    day_loss_points,
    rebuild_stop_days,
    restore_month_stop_history,
)


CONTRACT = 'DCE.p2701'
STOP_OFFSET = '20'
MAX_NET_LOSS_STOPS = 2


def _round_trip(day, *, buy=100, sell=60, quantity=1, contract=CONTRACT):
    '''One flat buy/sell round trip with a realized average loss of buy - sell.'''
    return [
        {
            'trading_day': day,
            'contract_id': contract,
            'direction': 'BUY',
            'quantity': quantity,
            'price': str(buy),
        },
        {
            'trading_day': day,
            'contract_id': contract,
            'direction': 'SELL',
            'quantity': quantity,
            'price': str(sell),
        },
    ]


def _session(*, month_stop_days=2):
    return SimpleNamespace(
        _trade={
            'month_stop_days': month_stop_days,
            'max_net_loss_stops': MAX_NET_LOSS_STOPS,
        },
        _symbols={CONTRACT: {'stop_offset': STOP_OFFSET}},
        _state={'symbols': {CONTRACT: {'stop_days': [], 'month_stop': None}}},
        _journal=None,
    )


class DayLossPointsTests(unittest.TestCase):
    def test_flat_round_trip_returns_average_realized_loss_per_lot(self):
        self.assertEqual(day_loss_points(_round_trip('2026-11-27', quantity=3)), 40)

    def test_unbalanced_or_invalid_trades_are_not_provable(self):
        self.assertIsNone(day_loss_points(_round_trip('2026-11-27')[:1]))
        malformed = _round_trip('2026-11-27')
        malformed[0]['price'] = 'not-a-price'
        self.assertIsNone(day_loss_points(malformed))


class RebuildStopDaysTests(unittest.TestCase):
    def test_only_fully_synced_flat_days_reach_the_stop_threshold(self):
        trades = (
            _round_trip('2026-11-25')
            + _round_trip('2026-11-26')
            + _round_trip('2026-11-27', sell=90)
            + _round_trip('2026-11-28')
        )
        statuses = {
            '2026-11-25': 'COMPLETE',
            '2026-11-26': 'RUNNING',
            '2026-11-27': 'COMPLETE',
            '2026-11-28': 'COMPLETE',
        }
        self.assertEqual(
            rebuild_stop_days(
                trades,
                statuses,
                stop_offset=STOP_OFFSET,
                max_net_loss_stops=MAX_NET_LOSS_STOPS,
                contract_id=CONTRACT,
            ),
            ['2026-11-25', '2026-11-28'],
        )

    def test_other_contract_trades_do_not_enter_this_contract_stop_history(self):
        trades = _round_trip('2026-11-27', contract='SHFE.rb2701')
        self.assertEqual(
            rebuild_stop_days(
                trades,
                {'2026-11-27': 'COMPLETE'},
                stop_offset=STOP_OFFSET,
                max_net_loss_stops=MAX_NET_LOSS_STOPS,
                contract_id=CONTRACT,
            ),
            [],
        )


class RestoreMonthStopHistoryTests(unittest.TestCase):
    def restore_with(self, *, trading_day, day_status, trades, month_stop_days=2):
        session = _session(month_stop_days=month_stop_days)
        with patch(
            'online_trader.dsv_runtime.month_stop_history.read_settlement_trades',
            return_value={'day_status': day_status, 'trades': trades},
        ) as read:
            result = restore_month_stop_history(
                session,
                history_path='unused-history.db',
                account_key='DEV:month-stop-test',
                trading_day=trading_day,
            )
        return session, result, read

    def test_first_day_of_new_month_does_not_restore_previous_month_marker(self):
        # The T-1 cache ends in November. Its November streak must not be labelled
        # as a December month stop merely because the newest cached day is November.
        days = {'2026-11-26': 'COMPLETE', '2026-11-27': 'COMPLETE'}
        trades = _round_trip('2026-11-26') + _round_trip('2026-11-27')
        session, result, _ = self.restore_with(
            trading_day='2026-12-01', day_status=days, trades=trades,
        )
        self.assertEqual(result['status'], 'RESTORED')
        row = session._state['symbols'][CONTRACT]
        self.assertIsNone(row['month_stop'])
        # DSV keeps the rolling stop-day history across month boundaries.
        self.assertEqual(row['stop_days'], ['2026-11-26', '2026-11-27'])

    def test_rolling_stop_window_can_span_month_boundary_like_dsv(self):
        trade = {'month_stop_days': 3, 'max_net_loss_stops': MAX_NET_LOSS_STOPS}
        calendar = ['2026-11-26', '2026-11-27', '2026-11-30', '2026-12-01']
        history = ['2026-11-26', '2026-11-27', '2026-11-30']
        result = observe_month_stop(
            '2026-12-01', loss='0', stop_offset=STOP_OFFSET, trade=trade,
            history=history, month_stop='2026-11', day_stopped=True,
            day_stopped_reason='MONTH_STOP', calendar=calendar,
        )
        self.assertIsNone(result['month_stop'])
        self.assertEqual(result['stop_days'], history)

    def test_current_month_stop_can_complete_rolling_window_with_prior_month_days(self):
        trade = {'month_stop_days': 3, 'max_net_loss_stops': MAX_NET_LOSS_STOPS}
        calendar = ['2026-11-26', '2026-11-27', '2026-11-30', '2026-12-01']
        history = ['2026-11-26', '2026-11-27']
        result = observe_month_stop(
            '2026-12-01', loss='40', stop_offset=STOP_OFFSET, trade=trade,
            history=history, month_stop='2026-11', day_stopped=True,
            day_stopped_reason='MONTH_STOP', calendar=calendar,
        )
        self.assertEqual(result['month_stop'], '2026-12')
        self.assertEqual(result['stop_days'], ['2026-11-26', '2026-11-27', '2026-12-01'])

    def test_explicit_failed_sync_day_breaks_a_streak(self):
        days = {
            '2026-11-26': 'COMPLETE',
            '2026-11-27': 'FAILED',
            '2026-11-30': 'COMPLETE',
        }
        trades = _round_trip('2026-11-26') + _round_trip('2026-11-30')
        session, _, _ = self.restore_with(
            trading_day='2026-12-01', day_status=days, trades=trades,
        )
        self.assertIsNone(session._state['symbols'][CONTRACT]['month_stop'])

    def test_two_consecutive_confirmed_stop_days_restore_month_marker(self):
        days = {'2026-11-26': 'COMPLETE', '2026-11-27': 'COMPLETE'}
        trades = _round_trip('2026-11-26') + _round_trip('2026-11-27')
        session, result, _ = self.restore_with(
            trading_day='2026-11-30', day_status=days, trades=trades,
        )
        self.assertEqual(result['status'], 'RESTORED')
        self.assertEqual(session._state['symbols'][CONTRACT]['month_stop'], '2026-11')

    def test_restore_is_deterministic_across_repeated_fresh_sessions(self):
        days = {'2026-11-26': 'COMPLETE', '2026-11-27': 'COMPLETE'}
        trades = _round_trip('2026-11-26') + _round_trip('2026-11-27')
        first, _, _ = self.restore_with(
            trading_day='2026-11-30', day_status=days, trades=trades,
        )
        second, _, _ = self.restore_with(
            trading_day='2026-11-30', day_status=days, trades=trades,
        )
        self.assertEqual(
            first._state['symbols'][CONTRACT],
            second._state['symbols'][CONTRACT],
        )

    def test_disabled_month_stop_skips_history_read(self):
        session = _session(month_stop_days=0)
        with patch(
            'online_trader.dsv_runtime.month_stop_history.read_settlement_trades'
        ) as read:
            result = restore_month_stop_history(
                session,
                history_path='unused-history.db',
                account_key='DEV:month-stop-test',
                trading_day='2026-12-01',
            )
        self.assertEqual(result, {'status': 'SKIPPED'})
        read.assert_not_called()


if __name__ == '__main__':
    unittest.main()
