"""Unit tests for simplified today-trade statistics, native attribution, and startup coverage."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_runtime.startup_inference import summarize_today_trades
from online_trader.errors import TraderError
from online_trader.gateway.native_days import (
    ATTRIBUTION_CONFIRMED_OTHER_DAY,
    ATTRIBUTION_CONFIRMED_TODAY,
    ATTRIBUTION_UNCONFIRMED,
    classify_trading_day_attribution,
    native_day,
)
from online_trader.scheduling.calendar import TradingCalendar


DAY = '2026-11-13'
CONTRACT = 'DCE.p2701'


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
    prof, _ = load_confirmed_baseline()
    settings = prof.to_settings()
    spec = dict(settings['symbols'][0], code=CONTRACT, stop_offset=Decimal('20'))
    trade = dict(settings['trade'], max_net_loss_stops=2, daily_profit_stop_enabled=True)
    return spec, trade


class StartupTradeStatisticsTests(unittest.TestCase):
    def test_summarize_today_trades_dedups_repriced_targets_and_detects_net_loss_stop(self):
        spec, trade = _spec_and_trade()
        trade['consecutive_loss_stop_enabled'] = False
        trades = [
            # Repriced open orders sharing one order_ms-free continuous long lot window (only closed losses)
            {'trade_id': 't1', 'order_id': 'o1', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 5, 'price': '1060', 'timestamp_utc': f'{DAY}T01:10:00Z'},
            {'trade_id': 't2', 'order_id': 'o2', 'direction': 'SELL', 'offset': 'CLOSE',
             'quantity': 5, 'price': '1030', 'timestamp_utc': f'{DAY}T01:12:00Z'},
            {'trade_id': 't3', 'order_id': 'o3', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 5, 'price': '1050', 'timestamp_utc': f'{DAY}T01:15:00Z'},
            {'trade_id': 't4', 'order_id': 'o4', 'direction': 'SELL', 'offset': 'CLOSE',
             'quantity': 5, 'price': '1035', 'timestamp_utc': f'{DAY}T01:18:00Z'},
        ]
        summary = summarize_today_trades(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            today_trades=trades,
        )
        self.assertEqual(summary['external_open_count'], 2)
        self.assertEqual(summary['net_loss'], '45')
        self.assertEqual(summary['stop_streak'], 2)
        self.assertTrue(summary['day_stop'])
        self.assertEqual(summary['day_stop_reason'], 'NET_LOSS_STOP')

    def test_summarize_today_trades_groups_repriced_children_and_ignores_unconfirmed_timestamps(self):
        spec, trade = _spec_and_trade()
        trades = [
            {'trade_id': 't-unc', 'order_id': 'o-unc', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 1, 'price': '1060', 'attribution': ATTRIBUTION_UNCONFIRMED, 'source_time_ns': None},
            {'trade_id': 't-c1', 'order_id': 'c1', 'target_id': 'tgt-1', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 2, 'price': '1060', 'source_time_ns': '1763000000000000000'},
            {'trade_id': 't-c2', 'order_id': 'c2', 'target_id': 'tgt-1', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 3, 'price': '1061', 'source_time_ns': '1763000001000000000'},
        ]
        summary = summarize_today_trades(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            today_trades=trades,
        )
        self.assertEqual(summary['unconfirmed_trade_count'], 1)
        self.assertEqual(summary['external_open_count'], 1)
        self.assertFalse(summary['day_stop'])

    def test_summarize_today_trades_tracks_night_open_fill(self):
        spec, trade = _spec_and_trade()
        cal = _calendar_for_tests()
        night_ns = str(int(datetime(2026, 11, 12, 13, 15, tzinfo=timezone.utc).timestamp() * 1_000_000_000))
        summary = summarize_today_trades(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=trade,
            trading_day=DAY,
            today_trades=[
                {'trade_id': 't-n', 'order_id': 'o-n', 'direction': 'BUY', 'offset': 'OPEN',
                 'quantity': 1, 'price': '1060', 'source_time_ns': night_ns, 'trading_day': DAY, 'is_night': True},
            ],
        )
        del cal
        self.assertTrue(summary['night_had_open_fill'])

    def test_malformed_trading_day_and_weekend_gaps_fail_closed_in_native_attribution(self):
        self.assertEqual(
            classify_trading_day_attribution(
                None, CONTRACT, target_trading_day='2026/11/13', timestamp_utc='2026-11-13T01:10:00Z', session_windows=[],
            )[0],
            ATTRIBUTION_UNCONFIRMED,
        )
        self.assertEqual(
            classify_trading_day_attribution(
                None, CONTRACT, target_trading_day=DAY, item_trading_day='bad-day', timestamp_utc='2026-11-13T01:10:00Z',
            )[0],
            ATTRIBUTION_UNCONFIRMED,
        )
        cal = _calendar_for_tests()
        monday = '2026-11-16'
        self.assertEqual(
            classify_trading_day_attribution(
                cal, CONTRACT, target_trading_day=monday, timestamp_utc='2026-11-13T13:30:00Z',
            )[0],
            ATTRIBUTION_CONFIRMED_TODAY,
        )
        self.assertEqual(
            classify_trading_day_attribution(
                cal, CONTRACT, target_trading_day=monday, timestamp_utc='2026-11-13T17:30:00Z',
            )[0],
            ATTRIBUTION_CONFIRMED_TODAY,
        )
        self.assertEqual(
            classify_trading_day_attribution(
                cal, CONTRACT, target_trading_day=monday, timestamp_utc='2026-11-13T01:30:00Z',
            )[0],
            ATTRIBUTION_CONFIRMED_OTHER_DAY,
        )
        self.assertEqual(
            classify_trading_day_attribution(
                cal, CONTRACT, target_trading_day=monday, timestamp_utc='2026-11-14T13:00:00Z',
            )[0],
            ATTRIBUTION_UNCONFIRMED,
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
        meta = build_metadata(
            dates, quotes, [CONTRACT], now=datetime(2026, 11, 13, 1, 30, tzinfo=timezone.utc), provider='TQ_KQ',
        )
        cal = TradingCalendar.from_record(meta['calendar'])
        phase = cal.phase_query(CONTRACT, '2026-11-12T12:59:00Z')
        self.assertTrue(phase['complete'])
        self.assertEqual(phase['market_phase'], 'AUCTION_MATCH')

    def test_unified_attribution_boundaries_auction_exact_close_and_out_of_coverage_prior_day(self):
        cal = _calendar_for_tests()
        auction_ns = str(int(datetime(2026, 11, 12, 12, 59, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000))
        exact_close_ns = str(int(datetime(2026, 11, 13, 2, 15, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000))
        with self.assertRaises(TraderError):
            native_day(cal, CONTRACT, auction_ns)
        with self.assertRaises(TraderError):
            native_day(cal, CONTRACT, exact_close_ns)

        self.assertEqual(
            classify_trading_day_attribution(cal, CONTRACT, target_trading_day=DAY, source_time_ns=auction_ns),
            (ATTRIBUTION_CONFIRMED_TODAY, 'PRE_OPEN_AUCTION'),
        )
        self.assertEqual(
            classify_trading_day_attribution(cal, CONTRACT, target_trading_day=DAY, source_time_ns=exact_close_ns),
            (ATTRIBUTION_CONFIRMED_TODAY, 'EXACT_SESSION_CLOSE'),
        )
        break_ns = str(int(datetime(2026, 11, 13, 0, 30, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000))
        self.assertEqual(
            classify_trading_day_attribution(cal, CONTRACT, target_trading_day=DAY, source_time_ns=break_ns),
            (ATTRIBUTION_UNCONFIRMED, 'OUTSIDE_TRADING_SESSION_GAP'),
        )
        ancient_ns = str(int(datetime(2026, 11, 1, 1, 10, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000))
        self.assertEqual(
            classify_trading_day_attribution(cal, CONTRACT, target_trading_day=DAY, source_time_ns=ancient_ns),
            (ATTRIBUTION_CONFIRMED_OTHER_DAY, 'OUTSIDE_TARGET_DAY_SPAN'),
        )

    def test_sdk_adapter_collect_account_trade_statistics_filters_prior_day(self):
        cal = _calendar_for_tests()
        adapter = DsvSdkAdapter.__new__(DsvSdkAdapter)
        adapter.contracts = [CONTRACT]
        adapter.calendar = cal
        adapter._contract = lambda tr: tr.instrument_id
        today_ns = int(datetime(2026, 11, 13, 1, 11, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
        prior_ns = int(datetime(2026, 11, 12, 1, 11, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
        trades = {
            't-zero': SimpleNamespace(
                instrument_id=CONTRACT, trade_id='t-zero', order_id='o-zero',
                direction='BUY', offset='OPEN', volume=1, price=1060, trade_date_time=0,
            ),
            't-today': SimpleNamespace(
                instrument_id=CONTRACT, trade_id='t-today', order_id='o-today',
                direction='BUY', offset='OPEN', volume=5, price=1060, trade_date_time=today_ns,
            ),
            't-prior': SimpleNamespace(
                instrument_id=CONTRACT, trade_id='t-prior', order_id='o-prior',
                direction='BUY', offset='OPEN', volume=3, price=1050, trade_date_time=prior_ns,
            ),
        }
        facts = {CONTRACT: {'session_windows': cal.contract_sessions(CONTRACT), 'evidence': {'invalid_trade_count': 0}, 'today_trades': []}}
        adapter._append_startup_trades(facts, DAY, trades, cal)
        rows = {row['trade_id']: row for row in facts[CONTRACT]['today_trades']}
        self.assertEqual(set(rows), {'t-zero', 't-today'})
        self.assertEqual(rows['t-today']['trading_day'], DAY)
        self.assertEqual(rows['t-today']['attribution'], ATTRIBUTION_CONFIRMED_TODAY)
        self.assertIsNone(rows['t-zero']['trading_day'])
        self.assertEqual(rows['t-zero']['attribution'], ATTRIBUTION_UNCONFIRMED)

    def test_summarize_today_trades_detects_consecutive_loss_stop_below_net_threshold(self):
        spec, trade = _spec_and_trade()
        # stop_offset=20, max_net_loss_stops=2 -> 40pt net threshold; two 10pt losing rounds = 20pt < 40pt.
        trades = [
            {'trade_id': 't1', 'order_id': 'o1', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 2, 'price': '1060', 'timestamp_utc': f'{DAY}T01:10:00Z'},
            {'trade_id': 't2', 'order_id': 'o2', 'direction': 'SELL', 'offset': 'CLOSE',
             'quantity': 2, 'price': '1050', 'timestamp_utc': f'{DAY}T01:12:00Z'},
            {'trade_id': 't3', 'order_id': 'o3', 'direction': 'BUY', 'offset': 'OPEN',
             'quantity': 2, 'price': '1055', 'timestamp_utc': f'{DAY}T01:15:00Z'},
            {'trade_id': 't4', 'order_id': 'o4', 'direction': 'SELL', 'offset': 'CLOSE',
             'quantity': 2, 'price': '1045', 'timestamp_utc': f'{DAY}T01:18:00Z'},
        ]
        summary_on = summarize_today_trades(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=dict(trade, consecutive_loss_stop_enabled=True, max_consecutive_loss_stops=2),
            trading_day=DAY,
            today_trades=trades,
        )
        self.assertEqual(summary_on['net_loss'], '20')
        self.assertEqual(summary_on['stop_streak'], 2)
        self.assertTrue(summary_on['day_stop'])
        self.assertEqual(summary_on['day_stop_reason'], 'CONSECUTIVE_LOSS_STOP')

        summary_off = summarize_today_trades(
            contract_id=CONTRACT,
            spec=spec,
            trade_settings=dict(trade, consecutive_loss_stop_enabled=False, max_consecutive_loss_stops=2),
            trading_day=DAY,
            today_trades=trades,
        )
        self.assertFalse(summary_off['day_stop'])


if __name__ == '__main__':
    unittest.main()
