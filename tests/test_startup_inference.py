"""Unit tests for strict Plan B startup target inference."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_runtime.startup_inference import (
    STARTUP_VERDICT_EVIDENCE_PENDING,
    STARTUP_VERDICT_PROVED,
    STARTUP_VERDICT_UNPROVED,
    TRADE_ATTRIBUTION_CONFIRMED_OTHER_DAY,
    TRADE_ATTRIBUTION_CONFIRMED_TODAY,
    TRADE_ATTRIBUTION_UNCONFIRMED,
    _classify_trading_day_attribution,
    infer_startup_symbol_state,
)
from online_trader.errors import TraderError
from online_trader.gateway.native_days import (
    classify_trading_day_attribution,
    native_day,
)
from online_trader.scheduling.calendar import TradingCalendar


DAY = '2026-11-13'
CONTRACT = 'DCE.p2701'


def _day_windows(day=DAY, *, include_night=False):
    windows = []
    if include_night:
        windows.append({
            'trading_day': day,
            'open_utc': '2026-11-12T13:00:00Z',
            'close_utc': '2026-11-12T18:30:00Z',
            'is_opening_session': True,
        })
    windows.append({
        'trading_day': day,
        'open_utc': f'{day}T01:00:00Z',
        'close_utc': f'{day}T02:15:00Z',
        'is_opening_session': not include_night,
    })
    return windows


def _calendar_for_tests():
    return TradingCalendar.from_record({
        'schema_version': 'TRADING_CALENDAR/1',
        'calendar_id': 'startup-inference-tests',
        'calendar_version': '1',
        'complete': True,
        'coverage_from_utc': '2026-11-11T12:55:00Z',
        'coverage_to_utc': '2026-11-16T08:00:01Z',
        'contracts': [{
            'contract_id': CONTRACT,
            'sessions': [
                {
                    'session_id': '2026-11-12-day-0',
                    'trading_day': '2026-11-12',
                    'open_utc': '2026-11-12T01:00:00Z',
                    'close_utc': '2026-11-12T07:00:00Z',
                    'is_opening_session': True,
                    'force_close_at_end': True,
                },
                {
                    'session_id': '2026-11-13-night-0',
                    'trading_day': '2026-11-13',
                    'open_utc': '2026-11-12T13:00:00Z',
                    'close_utc': '2026-11-12T18:30:00Z',
                    'is_opening_session': True,
                    'force_close_at_end': False,
                },
                {
                    'session_id': '2026-11-13-day-0',
                    'trading_day': '2026-11-13',
                    'open_utc': '2026-11-13T01:00:00Z',
                    'close_utc': '2026-11-13T02:15:00Z',
                    'is_opening_session': False,
                    'force_close_at_end': True,
                },
                {
                    'session_id': '2026-11-16-night-0',
                    'trading_day': '2026-11-16',
                    'open_utc': '2026-11-13T13:00:00Z',
                    'close_utc': '2026-11-13T18:30:00Z',
                    'is_opening_session': True,
                    'force_close_at_end': False,
                },
                {
                    'session_id': '2026-11-16-day-0',
                    'trading_day': '2026-11-16',
                    'open_utc': '2026-11-16T01:00:00Z',
                    'close_utc': '2026-11-16T07:00:00Z',
                    'is_opening_session': False,
                    'force_close_at_end': True,
                },
            ],
        }],
    })


def _spec_and_trade():
    settings = load_confirmed_baseline()[0].to_settings()
    spec = settings['symbols'][0] | {
        'code': CONTRACT,
        'open_offset': 40,
        'stop_offset': 8,
        'profit_offset': 20,
        'order_volume': 5,
        'half_close_ratio': '0.5',
    }
    trade = settings['trade'] | {
        'max_volume': 10,
        'max_daily_orders': 4,
        'max_net_loss_stops': 2,
        'participate_auction': False,
        'no_open_after_open': False,
        'half_close_enabled': True,
        'protect_80_enabled': False,
        'trailing_activate_ratio': 0,
        'stop_day_on_profit': True,
    }
    return spec, trade


def _market(*, long_today=0, long_his=0, short_today=0, short_his=0, last='1062'):
    return {
        'contract_id': CONTRACT,
        'long_qty': long_today + long_his,
        'short_qty': short_today + short_his,
        'long_today': long_today,
        'long_historical': long_his,
        'short_today': short_today,
        'short_historical': short_his,
        'opening_session': True,
        'session_open': f'{DAY}T01:00:00Z',
        'session_close': f'{DAY}T02:15:00Z',
        'tick': {'native_time': f'{DAY}T01:15:00Z', 'last': last, 'day_high': '1065', 'day_low': '1020'},
    }


def _bars(rows):
    return [
        {
            'bar_id': f'bar-{idx}',
            'time_utc': f'{DAY}T01:{10 + idx:02d}:00Z',
            'open': o, 'high': h, 'low': l, 'close': c,
        }
        for idx, (o, h, l, c) in enumerate(rows)
    ]


class StartupInferencePlanBTests(unittest.TestCase):
    def test_proved_long_entry_and_partial_excess_flattening(self):
        spec, trade = _spec_and_trade()
        # Bar 0: range 1020..1030 -> long trigger = 1020 + 40 = 1060
        # Bar 1: breaks up to 1062 -> BUY OPEN 5 @ 1060 matches strategy rule
        bars = _bars([
            (1025, 1030, 1020, 1028),
            (1058, 1062, 1055, 1061),
            (1061, 1065, 1059, 1063),
        ])
        trades = [{
            'trade_id': 't1', 'order_id': 'o1', 'direction': 'BUY', 'offset': 'OPEN',
            'quantity': 8, 'price': '1060', 'timestamp_utc': f'{DAY}T01:11:10Z',
        }]
        # Actual account has 8 lots (e.g. 5 strategy + 3 manual) -> Plan B proves 5 lots (order_volume=5)
        res = infer_startup_symbol_state(
            contract_id=CONTRACT, spec=spec, trade_settings=trade, trading_day=DAY,
            market=_market(long_today=8, last='1063'), today_trades=trades, minute_bars=bars,
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_PROVED)
        self.assertEqual(res['target_long'], 5)
        self.assertEqual(res['target_short'], 0)
        self.assertEqual(res['reason'], 'PROVED_PARTIAL_RETAIN')
        self.assertIsNotNone(res['proved_position'])
        self.assertEqual(res['proved_position']['theory'], '1060')
        self.assertEqual(res['proved_position']['quantity'], 5)

    def test_unproved_no_today_fill_returns_zero(self):
        spec, trade = _spec_and_trade()
        res = infer_startup_symbol_state(
            contract_id=CONTRACT, spec=spec, trade_settings=trade, trading_day=DAY,
            market=_market(long_today=30, last='1063'),
            today_trades=[], minute_bars=_bars([(1020, 1063, 1020, 1062)]),
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_UNPROVED)
        self.assertEqual(res['target_long'], 0)
        self.assertEqual(res['reason'], 'UNPROVED_NO_TODAY_FILL')
        self.assertIsNone(res['proved_position'])

    def test_unproved_signal_mismatch_returns_zero(self):
        spec, trade = _spec_and_trade()
        # High never reached 1020 + 40 = 1060 -> manual buy at 1035 is NOT strategy-proved
        bars = _bars([(1025, 1040, 1020, 1035)])
        trades = [{
            'trade_id': 't1', 'order_id': 'o1', 'direction': 'BUY', 'offset': 'OPEN',
            'quantity': 5, 'price': '1035', 'timestamp_utc': f'{DAY}T01:10:30Z',
        }]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT, spec=spec, trade_settings=trade, trading_day=DAY,
            market=_market(long_today=5, last='1036'), today_trades=trades, minute_bars=bars,
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_UNPROVED)
        self.assertEqual(res['target_long'], 0)
        self.assertEqual(res['reason'], 'UNPROVED_SIGNAL_MISMATCH')

    def test_proved_entry_that_already_hit_stop_loss_returns_zero(self):
        spec, trade = _spec_and_trade()
        bars = _bars([
            (1025, 1030, 1020, 1028),
            (1058, 1062, 1055, 1061),
            # Subsequent bar drops to 1051 <= 1060 - 8 (1052) -> STOP_LOSS triggered!
            (1061, 1062, 1051, 1054),
        ])
        trades = [{
            'trade_id': 't1', 'order_id': 'o1', 'direction': 'BUY', 'offset': 'OPEN',
            'quantity': 5, 'price': '1060', 'timestamp_utc': f'{DAY}T01:11:10Z',
        }]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT, spec=spec, trade_settings=trade, trading_day=DAY,
            market=_market(long_today=5, last='1054'), today_trades=trades, minute_bars=bars,
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_UNPROVED)
        self.assertEqual(res['target_long'], 0)
        self.assertEqual(res['reason'], 'PROVED_SHOULD_HAVE_EXITED')

    def test_proved_half_close_stage_narrows_target(self):
        spec, trade = _spec_and_trade()
        # profit=20, half_close_ratio=0.5 -> half close triggers at 1060 + 10 = 1070
        bars = _bars([
            (1025, 1030, 1020, 1028),
            (1058, 1062, 1055, 1061),
            (1061, 1071, 1060, 1070),
        ])
        trades = [{
            'trade_id': 't1', 'order_id': 'o1', 'direction': 'BUY', 'offset': 'OPEN',
            'quantity': 5, 'price': '1060', 'timestamp_utc': f'{DAY}T01:11:10Z',
        }]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT, spec=spec, trade_settings=trade, trading_day=DAY,
            market=_market(long_today=5, last='1070'), today_trades=trades, minute_bars=bars,
            session_windows=_day_windows(),
        )
        # half_close_target(5) closes ROUND_HALF_EVEN(2.5)=2 lots -> keeps 3
        self.assertEqual(res['verdict'], STARTUP_VERDICT_PROVED)
        self.assertEqual(res['target_long'], 3)
        self.assertEqual(res['proved_position']['half_stage'], 1)
        self.assertEqual(res['reason'], 'PROVED_PARTIAL_RETAIN')

    def test_overnight_historical_position_on_force_close_contract_returns_zero(self):
        spec, trade = _spec_and_trade()
        res = infer_startup_symbol_state(
            contract_id=CONTRACT, spec=spec, trade_settings=trade, trading_day=DAY,
            market=_market(long_today=0, long_his=5, last='1062'),
            today_trades=[], minute_bars=[], has_prior_day_force_close=True,
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_UNPROVED)
        self.assertEqual(res['target_long'], 0)
        self.assertEqual(res['reason'], 'UNPROVED_OVERNIGHT_POSITION')

    def test_flat_account_reconstructs_day_stop_from_today_trades(self):
        spec, trade = _spec_and_trade()
        trades = [
            {'trade_id': 't1', 'order_id': 'o1', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 5, 'price': '1060', 'timestamp_utc': f'{DAY}T01:10:10Z'},
            {'trade_id': 't2', 'order_id': 'o2', 'direction': 'SELL', 'offset': 'CLOSE',
             'quantity': 5, 'price': '1080', 'timestamp_utc': f'{DAY}T01:20:10Z'},
        ]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT, spec=spec, trade_settings=trade, trading_day=DAY,
            market=_market(long_today=0, last='1080'), today_trades=trades, minute_bars=[],
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_PROVED)
        self.assertTrue(res['day_stop'])
        self.assertEqual(res['target_count'], 1)
        self.assertEqual(res['reason'], 'FLAT_DAY_STOP_RECONSTRUCTED')

    def test_filters_prior_day_bars_and_preserves_cross_midnight_night_session(self):
        spec, trade = _spec_and_trade()
        # Mix prior trading day's day-session bar (extreme high/low 900..1500 that would break geometry_limit)
        # with valid cross-midnight night session bars (2026-11-12 21:05 BJT = 13:05Z and 2026-11-13 00:10 BJT = 2026-11-12 16:10Z).
        bars = [
            {'bar_id': 'prior-day', 'time_utc': '2026-11-12T06:55:00Z', 'open': 900, 'high': 1500, 'low': 900, 'close': 1025},
            {'bar_id': 'night-1', 'time_utc': '2026-11-12T13:05:00Z', 'open': 1025, 'high': 1030, 'low': 1020, 'close': 1028},
            {'bar_id': 'night-2', 'time_utc': '2026-11-12T16:10:00Z', 'open': 1058, 'high': 1062, 'low': 1055, 'close': 1061},
        ]
        trades = [{
            'trade_id': 't-night', 'order_id': 'o-night', 'direction': 'BUY', 'offset': 'OPEN',
            'quantity': 5, 'price': '1060', 'timestamp_utc': '2026-11-12T16:10:15Z',
        }]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT, spec=spec, trade_settings=trade, trading_day=DAY,
            market=_market(long_today=5, last='1062'), today_trades=trades, minute_bars=bars,
            calendar=_calendar_for_tests(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_PROVED)
        self.assertEqual(res['target_long'], 5)
        self.assertEqual(res['reason'], 'PROVED_OPEN_MATCH')

    def test_repriced_child_orders_count_as_one_target_and_daily_limit_does_not_flatten_proved_position(self):
        spec, trade = _spec_and_trade()
        trade = trade | {'max_daily_orders': 1}
        bars = _bars([
            (1025, 1030, 1020, 1028),
            (1058, 1062, 1055, 1061),
            (1061, 1065, 1059, 1063),
        ])
        # Single 5-lot strategy open target filled across 2 repriced native order_ids (2 + 3 = 5).
        trades = [
            {'trade_id': 't1', 'order_id': 'child-1', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 2, 'price': '1060', 'timestamp_utc': f'{DAY}T01:11:05Z'},
            {'trade_id': 't2', 'order_id': 'child-2', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 3, 'price': '1060', 'timestamp_utc': f'{DAY}T01:11:20Z'},
        ]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT, spec=spec, trade_settings=trade, trading_day=DAY,
            market=_market(long_today=5, last='1063'), today_trades=trades, minute_bars=bars,
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_PROVED)
        self.assertEqual(res['target_count'], 1)
        self.assertTrue(res['day_stop'])
        self.assertEqual(res['day_stop_reason'], 'DAILY_TARGET_LIMIT')
        # Reaching max_daily_orders=1 blocks NEW entries, but MUST NOT flatten the proved 5-lot position.
        self.assertEqual(res['target_long'], 5)
        self.assertEqual(res['reason'], 'PROVED_OPEN_MATCH')

    def test_unconfirmed_timeless_trade_yields_evidence_pending_without_polluting_day_stop(self):
        spec, trade = _spec_and_trade()
        bars = _bars([
            (1025, 1030, 1020, 1028),
            (1058, 1062, 1055, 1061),
            (1061, 1065, 1059, 1063),
        ])
        trades = [
            {
                'trade_id': 't-proved',
                'order_id': 'o-proved',
                'direction': 'BUY',
                'offset': 'OPEN',
                'quantity': 5,
                'price': '1060',
                'timestamp_utc': f'{DAY}T01:11:10Z',
            },
            {
                'trade_id': 't-timeless',
                'order_id': 'o-timeless',
                'direction': 'SELL',
                'offset': 'OPEN',
                'quantity': 2,
                'price': '1061',
                'source_time_ns': None,
            },
        ]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            market=_market(long_today=5, last='1063'),
            today_trades=trades,
            minute_bars=bars,
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_EVIDENCE_PENDING)
        self.assertFalse(res['evidence_complete'])
        self.assertIn('UNCONFIRMED_TRADE_ATTRIBUTION', res['pending_reasons'])
        self.assertEqual(res['unconfirmed_trade_count'], 1)
        self.assertEqual(len(res['unconfirmed_trades']), 1)
        self.assertEqual(res['unconfirmed_trades'][0]['trade_id'], 't-timeless')
        self.assertEqual(res['unconfirmed_trades'][0]['attribution'], TRADE_ATTRIBUTION_UNCONFIRMED)
        self.assertEqual(res['target_count'], 1)
        # Unconfirmed trade attribution stays in EVIDENCE_PENDING instead of polluting business day_stop.
        self.assertFalse(res['day_stop'])
        self.assertIsNone(res['day_stop_reason'])
        self.assertEqual(res['target_long'], 0)
        self.assertIsNone(res['proved_position'])

    def test_unconfirmed_timeless_trade_alone_yields_evidence_pending_instead_of_unproved_flatten(self):
        spec, trade = _spec_and_trade()
        bars = _bars([
            (1025, 1030, 1020, 1028),
            (1058, 1062, 1055, 1061),
            (1061, 1065, 1059, 1063),
        ])
        trades = [
            {
                'trade_id': 't-timeless-long',
                'order_id': 'o-timeless-long',
                'direction': 'BUY',
                'offset': 'OPEN',
                'quantity': 5,
                'price': '1060',
                'source_time_ns': None,
            },
        ]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            market=_market(long_today=5, last='1063'),
            today_trades=trades,
            minute_bars=bars,
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_EVIDENCE_PENDING)
        self.assertEqual(res['reason'], 'UNCONFIRMED_TRADE_ATTRIBUTION')
        self.assertEqual(res['target_long'], 0)
        self.assertEqual(res['target_count'], 0)
        self.assertEqual(res['unconfirmed_trade_count'], 1)
        self.assertFalse(res['day_stop'])

    def test_confirmed_other_day_trade_excluded_without_unconfirmed_flag_or_day_stop(self):
        spec, trade = _spec_and_trade()
        trades = [
            {
                'trade_id': 't-yesterday',
                'order_id': 'o-yesterday',
                'direction': 'BUY',
                'offset': 'OPEN',
                'quantity': 5,
                'price': '1060',
                'trading_day': '2026-11-12',
            },
        ]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            market=_market(long_today=0, last='1063'),
            today_trades=trades,
            minute_bars=[],
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_PROVED)
        self.assertEqual(res['target_count'], 0)
        self.assertEqual(res['unconfirmed_trade_count'], 0)
        self.assertFalse(res['day_stop'])
        self.assertEqual(res['reason'], 'FLAT_BASELINE')

    def test_malformed_trading_day_fails_closed_to_unconfirmed(self):
        dt = datetime(2026, 11, 13, 1, 10, tzinfo=timezone.utc)
        self.assertEqual(
            _classify_trading_day_attribution(
                dt,
                item_trading_day=None,
                trading_day='2026/11/13',
                parsed_windows=[],
            ),
            TRADE_ATTRIBUTION_UNCONFIRMED,
        )
        self.assertEqual(
            _classify_trading_day_attribution(
                dt,
                item_trading_day='bad-day',
                trading_day=DAY,
                parsed_windows=[],
            ),
            TRADE_ATTRIBUTION_UNCONFIRMED,
        )

    def test_empty_windows_without_calendar_fails_closed_and_calendar_resolves_monday_night(self):
        monday = '2026-11-16'
        fri_day = datetime(2026, 11, 13, 1, 30, tzinfo=timezone.utc)     # Fri 09:30 BJT (trading_day=2026-11-13)
        fri_night = datetime(2026, 11, 13, 13, 30, tzinfo=timezone.utc)   # Fri 21:30 BJT (trading_day=2026-11-16)
        sat_tail = datetime(2026, 11, 13, 17, 30, tzinfo=timezone.utc)    # Sat 01:30 BJT (trading_day=2026-11-16)
        sat_even = datetime(2026, 11, 14, 13, 0, tzinfo=timezone.utc)     # Sat 21:00 BJT (closed weekend gap)
        sun_even = datetime(2026, 11, 15, 13, 0, tzinfo=timezone.utc)     # Sun 21:00 BJT (closed weekend gap)

        # Production path no longer guesses from Beijing civil dates/weekdays when calendar/windows are absent.
        self.assertEqual(
            _classify_trading_day_attribution(
                fri_night, item_trading_day=None, trading_day=monday, parsed_windows=[],
            ),
            TRADE_ATTRIBUTION_UNCONFIRMED,
        )

        cal = _calendar_for_tests()
        self.assertEqual(
            _classify_trading_day_attribution(
                fri_night, item_trading_day=None, trading_day=monday, parsed_windows=[], calendar=cal, contract_id=CONTRACT,
            ),
            TRADE_ATTRIBUTION_CONFIRMED_TODAY,
        )
        self.assertEqual(
            _classify_trading_day_attribution(
                sat_tail, item_trading_day=None, trading_day=monday, parsed_windows=[], calendar=cal, contract_id=CONTRACT,
            ),
            TRADE_ATTRIBUTION_CONFIRMED_TODAY,
        )
        self.assertEqual(
            _classify_trading_day_attribution(
                fri_day, item_trading_day=None, trading_day=monday, parsed_windows=[], calendar=cal, contract_id=CONTRACT,
            ),
            TRADE_ATTRIBUTION_CONFIRMED_OTHER_DAY,
        )
        self.assertEqual(
            _classify_trading_day_attribution(
                sat_even, item_trading_day=None, trading_day=monday, parsed_windows=[], calendar=cal, contract_id=CONTRACT,
            ),
            TRADE_ATTRIBUTION_UNCONFIRMED,
        )
        self.assertEqual(
            _classify_trading_day_attribution(
                sun_even, item_trading_day=None, trading_day=monday, parsed_windows=[], calendar=cal, contract_id=CONTRACT,
            ),
            TRADE_ATTRIBUTION_UNCONFIRMED,
        )

    def test_today_open_volume_uses_unified_attribution_and_skips_prior_day(self):
        from online_trader.dsv_runtime.sdk_market_snapshot import today_open_volume

        cal = _calendar_for_tests()
        adapter = SimpleNamespace(calendar=cal, _contract=lambda tr: tr.instrument_id)
        today_ns = int(datetime(2026, 11, 13, 1, 11, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
        prior_ns = int(datetime(2026, 11, 12, 1, 11, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
        auction_ns = int(datetime(2026, 11, 12, 12, 59, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
        trades = {
            't-today': SimpleNamespace(instrument_id=CONTRACT, offset='OPEN', volume=3, trade_date_time=today_ns),
            't-auction': SimpleNamespace(instrument_id=CONTRACT, offset='OPEN', volume=2, trade_date_time=auction_ns),
            't-prior': SimpleNamespace(instrument_id=CONTRACT, offset='OPEN', volume=7, trade_date_time=prior_ns),
            't-zero': SimpleNamespace(instrument_id=CONTRACT, offset='OPEN', volume=1, trade_date_time=0),
        }
        # Counts CONFIRMED_TODAY (3+2) + UNCONFIRMED (1) = 6, while excluding CONFIRMED_OTHER_DAY (7).
        self.assertEqual(today_open_volume(adapter, CONTRACT, DAY, {}, trades), 6)

    def test_startup_metadata_coverage_from_utc_includes_pre_open_auction_window(self):
        from online_trader.runtime.startup_metadata import build_metadata

        dates = {
            datetime(2026, 11, 12, tzinfo=timezone.utc).date(): True,
            datetime(2026, 11, 13, tzinfo=timezone.utc).date(): True,
        }
        quotes = {
            CONTRACT: SimpleNamespace(
                expired=False,
                ins_class='FUTURE',
                instrument_id=CONTRACT,
                volume_multiple=10,
                trading_time={'day': [['09:00:00', '15:00:00']], 'night': [['21:00:00', '23:00:00']]},
            ),
        }
        # Simulate starting during morning day session (2026-11-13 09:30 BJT = 01:30Z).
        meta = build_metadata(
            dates, quotes, [CONTRACT], now=datetime(2026, 11, 13, 1, 30, tzinfo=timezone.utc), provider='TQ_KQ',
        )
        cal = TradingCalendar.from_record(meta['calendar'])
        # Night pre-open auction at 20:59:00 BJT (12:59:00Z on 2026-11-12) must be inside coverage!
        phase = cal.phase_query(CONTRACT, '2026-11-12T12:59:00Z')
        self.assertTrue(phase['complete'])
        self.assertEqual(phase['market_phase'], 'AUCTION_MATCH')

    def test_unified_attribution_boundaries_auction_exact_close_and_out_of_coverage_prior_day(self):
        cal = _calendar_for_tests()
        # native_day remains strict: rejects pre-open auction and exact session close.
        auction_ns = str(int(datetime(2026, 11, 12, 12, 59, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000))
        exact_close_ns = str(int(datetime(2026, 11, 13, 2, 15, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000))
        with self.assertRaises(TraderError):
            native_day(cal, CONTRACT, auction_ns)
        with self.assertRaises(TraderError):
            native_day(cal, CONTRACT, exact_close_ns)

        # Unified historical attribution confirms both pre-open auction (300s) and exact session close.
        self.assertEqual(
            classify_trading_day_attribution(cal, CONTRACT, target_trading_day=DAY, source_time_ns=auction_ns),
            (TRADE_ATTRIBUTION_CONFIRMED_TODAY, 'PRE_OPEN_AUCTION'),
        )
        self.assertEqual(
            classify_trading_day_attribution(cal, CONTRACT, target_trading_day=DAY, source_time_ns=exact_close_ns),
            (TRADE_ATTRIBUTION_CONFIRMED_TODAY, 'EXACT_SESSION_CLOSE'),
        )
        # Intraday break gap between night close and day open stays UNCONFIRMED.
        break_ns = str(int(datetime(2026, 11, 13, 0, 30, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000))
        self.assertEqual(
            classify_trading_day_attribution(cal, CONTRACT, target_trading_day=DAY, source_time_ns=break_ns),
            (TRADE_ATTRIBUTION_UNCONFIRMED, 'OUTSIDE_TRADING_SESSION_GAP'),
        )
        # Fill earlier than target day's earliest boundary (even outside calendar coverage) is CONFIRMED_OTHER_DAY.
        ancient_ns = str(int(datetime(2026, 11, 1, 1, 10, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000))
        self.assertEqual(
            classify_trading_day_attribution(cal, CONTRACT, target_trading_day=DAY, source_time_ns=ancient_ns),
            (TRADE_ATTRIBUTION_CONFIRMED_OTHER_DAY, 'OUTSIDE_TARGET_DAY_SPAN'),
        )

    def test_sdk_adapter_collect_startup_facts_classifies_zero_today_and_prior_day_timestamps(self):
        cal = _calendar_for_tests()
        adapter = SimpleNamespace(
            contracts=[CONTRACT],
            periods={row['contract_id']: row['sessions'] for row in cal.to_record()['contracts']},
            minutes={},
            calendar=cal,
            _contract=lambda tr: tr.instrument_id,
        )
        today_ns = int(datetime(2026, 11, 13, 1, 11, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
        prior_ns = int(datetime(2026, 11, 12, 1, 11, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
        trades = {
            't-zero': SimpleNamespace(
                instrument_id=CONTRACT,
                trade_id='t-zero',
                order_id='o-zero',
                direction='BUY',
                offset='OPEN',
                volume=1,
                price=1060,
                trade_date_time=0,
            ),
            't-today': SimpleNamespace(
                instrument_id=CONTRACT,
                trade_id='t-today',
                order_id='o-today',
                direction='BUY',
                offset='OPEN',
                volume=5,
                price=1060,
                trade_date_time=today_ns,
            ),
            't-prior': SimpleNamespace(
                instrument_id=CONTRACT,
                trade_id='t-prior',
                order_id='o-prior',
                direction='BUY',
                offset='OPEN',
                volume=3,
                price=1050,
                trade_date_time=prior_ns,
            ),
        }

        facts = DsvSdkAdapter._collect_startup_facts(adapter, DAY, trades)

        rows = {row['trade_id']: row for row in facts[CONTRACT]['today_trades']}
        self.assertEqual(set(rows), {'t-zero', 't-today'})
        self.assertEqual(rows['t-today']['trading_day'], DAY)
        self.assertEqual(rows['t-today']['source_time_ns'], str(today_ns))
        self.assertEqual(rows['t-today']['attribution'], TRADE_ATTRIBUTION_CONFIRMED_TODAY)
        self.assertIsNone(rows['t-zero']['trading_day'])
        self.assertIsNone(rows['t-zero']['source_time_ns'])
        self.assertEqual(rows['t-zero']['attribution'], TRADE_ATTRIBUTION_UNCONFIRMED)

        spec, trade = _spec_and_trade()
        bars = _bars([
            (1025, 1030, 1020, 1028),
            (1058, 1062, 1055, 1061),
            (1061, 1065, 1059, 1063),
        ])
        res = infer_startup_symbol_state(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            market=_market(long_today=5, last='1063'),
            today_trades=facts[CONTRACT]['today_trades'],
            minute_bars=bars,
            calendar=cal,
            evidence=facts[CONTRACT]['evidence'],
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_EVIDENCE_PENDING)
        self.assertEqual(res['unconfirmed_trade_count'], 1)
        self.assertEqual(res['unconfirmed_trades'][0]['trade_id'], 't-zero')
        self.assertFalse(res['day_stop'])
        self.assertEqual(res['target_long'], 0)

    def test_prior_day_residual_not_blocked_by_missing_or_truncated_kline_or_force_close(self):
        spec, trade = _spec_and_trade()
        res = infer_startup_symbol_state(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            market=_market(long_today=0, long_his=5, last='1062'),
            today_trades=[],
            minute_bars=[],
            has_prior_day_force_close=False,
            session_windows=_day_windows(),
            evidence={
                'snapshot_complete': True,
                'calendar_complete': True,
                'kline_serial_ready': False,
                'kline_buffer_truncated': True,
                'kline_read_error': 'RuntimeError',
            },
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_UNPROVED)
        self.assertEqual(res['target_long'], 0)
        self.assertEqual(res['reason'], 'UNPROVED_OVERNIGHT_POSITION')
        self.assertEqual(res['pending_reasons'], [])

    def test_inconsistent_position_buckets_stay_evidence_pending(self):
        spec, trade = _spec_and_trade()
        mkt = _market(long_today=0, long_his=0, last='1062') | {'long_qty': 5, 'position_known': True}
        res = infer_startup_symbol_state(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            market=mkt,
            today_trades=[],
            minute_bars=[],
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_EVIDENCE_PENDING)
        self.assertIn('POSITION_BUCKETS_INCOMPLETE', res['pending_reasons'])
        self.assertEqual(res['target_long'], 0)

    def test_mixed_overnight_and_proved_today_position_retains_today_only(self):
        spec, trade = _spec_and_trade()
        bars = _bars([
            (1025, 1030, 1020, 1028),
            (1058, 1062, 1055, 1061),
            (1061, 1065, 1059, 1063),
        ])
        trades = [{
            'trade_id': 't1', 'order_id': 'o1', 'direction': 'BUY', 'offset': 'OPEN',
            'quantity': 3, 'price': '1060', 'timestamp_utc': f'{DAY}T01:11:10Z',
        }]
        res = infer_startup_symbol_state(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            market=_market(long_today=3, long_his=5, last='1063'),
            today_trades=trades,
            minute_bars=bars,
            session_windows=_day_windows(),
        )
        self.assertEqual(res['verdict'], STARTUP_VERDICT_PROVED)
        self.assertEqual(res['target_long'], 3)
        self.assertEqual(res['reason'], 'PROVED_PARTIAL_RETAIN')


if __name__ == '__main__':
    unittest.main()
