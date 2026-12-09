"""Offline snapshot acceptance with native SDK records and a fixed session calendar."""

from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from online_trader.gateway.native_days import classify_trading_day_attribution
from online_trader.gateway import tqkq_dsv as tqkq_dsv_module
from online_trader.gateway.tqkq_dsv import TqKqDsvPort
from online_trader.contracts.codec import canonical_bytes, strict_loads
from online_trader.runtime.account_publication import AccountPublication
from online_trader.runtime.export import build_standalone_report
from online_trader.transport.runtime_account import PROTOCOL, AccountObservation, validate_wire
from online_trader.scheduling.calendar import TradingCalendar


class TqKqSnapshotTradingDayTests(unittest.TestCase):
    def test_timestamp_fallback_covers_five_minute_opening_auctions(self):
        day = '2026-12-08'
        for contract, start, close, auction in [
            ('SHFE.rb2701', '2026-12-07T13:00:00Z', '2026-12-07T15:00:00Z', '2026-12-07T12:55:00Z'),
            ('SHFE.rb2701', '2026-12-08T01:00:00Z', '2026-12-08T03:30:00Z', '2026-12-08T00:55:00Z'),
            ('CFFEX.IF2612', '2026-12-08T01:30:00Z', '2026-12-08T03:30:00Z', '2026-12-08T01:25:00Z'),
        ]:
            with self.subTest(contract=contract, auction=auction):
                attribution, _ = classify_trading_day_attribution(
                    None, contract, target_trading_day=day, timestamp_utc=auction, session_windows=[{
                        'open_utc': start, 'close_utc': close, 'trading_day': day, 'is_opening_session': True,
                    }],
                )
                self.assertEqual(attribution, 'CONFIRMED_TODAY')

    def test_snapshot_keeps_current_and_uncertain_records_and_reads_once(self):
        contract = 'SHFE.rb2701'
        target = '2026-12-08'
        prior = '2026-12-04'
        sessions = [
            {'session_id': name, 'trading_day': day, 'open_utc': start, 'close_utc': close,
             'is_opening_session': True, 'force_close_at_end': False}
            for name, day, start, close in [
                ('prior', prior, '2026-12-04T01:00:00Z', '2026-12-04T07:00:00Z'),
                ('night', target, '2026-12-07T13:00:00Z', '2026-12-07T15:00:00Z'),
                ('day', target, '2026-12-08T01:00:00Z', '2026-12-08T07:00:00Z'),
            ]
        ]
        calendar = TradingCalendar.from_record({
            'schema_version': 'TRADING_CALENDAR/1', 'calendar_id': 'snapshot-test',
            'calendar_version': '1', 'complete': True, 'coverage_from_utc': '2026-12-04T00:55:00Z',
            'coverage_to_utc': '2026-12-08T07:00:01Z',
            'contracts': [{'contract_id': contract, 'sessions': sessions}],
        })

        def stamp(local):
            return int(datetime.fromisoformat(local + '+08:00').timestamp()) * 1_000_000_000

        def trade(day, local):
            return SimpleNamespace(
                order_id='broker-order', exchange_id='SHFE', instrument_id='rb2701',
                direction='BUY', offset='OPEN', volume=1, price=3500.0,
                trade_date_time=stamp(local) if local else 0, trading_day=day,
            )

        def order(status, day=None):
            return SimpleNamespace(
                exchange_id='SHFE', instrument_id='rb2701', direction='BUY', offset='OPEN',
                volume_orign=1, volume_left=1, limit_price=3500.0, status=status,
                trading_day=day, insert_date_time=0,
            )

        api = Mock()
        api.get_position.return_value = {}
        api.get_account.return_value = SimpleNamespace()
        api.get_trade.return_value = {
            'night': trade('20261208', '2026-12-07T21:01:00'),
            'auction': trade(target, '2026-12-07T20:56:00'),
            'auction-no-broker-day': trade(None, '2026-12-07T20:56:00'),
            'day': trade(target, '2026-12-08T10:00:00'),
            'explicit-prior': trade(prior, '2026-12-04T10:00:00'),
            'explicit-prior-compact': trade('20261204', '2026-12-04T10:00:00'),
            'inferred-prior': trade(None, '2026-12-04T10:00:00'),
            'uncertain-trade': trade(None, None),
        }
        api.get_order.return_value = {
            'uncertain-active': order('ALIVE'), 'prior-active': order('ALIVE', prior),
            'uncertain-terminal': order('FINISHED'), 'prior-terminal': order('FINISHED', prior),
        }
        port = object.__new__(TqKqDsvPort)
        port.api, port.account, port.calendar = api, object(), calendar
        port.gateway_identity, port.source_epoch = 'offline', 1
        port.grant = SimpleNamespace(account_key='offline', value={
            'trading_day': target, 'contracts': [contract],
        }, permits_day=lambda day: day == target)
        port.complete = lambda: True

        with self.assertLogs(tqkq_dsv_module.logger, 'WARNING') as captured:
            snapshot = port.snapshot(now=datetime.fromisoformat('2026-12-08T02:00:00+00:00'))
        self.assertEqual(snapshot['trading_day'], target)
        self.assertEqual({item['trade_id'] for item in snapshot['trades']}, {
            'night', 'auction', 'auction-no-broker-day', 'day', 'uncertain-trade',
        })
        self.assertEqual({item['order_id'] for item in snapshot['orders']}, {
            'uncertain-active', 'prior-active', 'uncertain-terminal',
        })
        messages = '\n'.join(captured.output)
        for record_id in ('uncertain-trade', 'uncertain-terminal'):
            self.assertTrue(any(record_id in line and contract in line for line in captured.output), messages)
        self.assertNotIn('uncertain-active', messages)
        self.assertNotIn('INVALID_ITEM_DAY', messages)
        self.assertNotIn('record_id=night', messages)
        api.get_trade.assert_called_once_with(account=port.account)
        api.get_order.assert_called_once_with(account=port.account)

    def test_restart_calendar_with_only_current_day_does_not_leak_old_active_order_into_report(self):
        contract = 'SHFE.rb2701'
        target = '2026-12-08'
        sessions = [
            {'session_id': name, 'trading_day': target, 'open_utc': start, 'close_utc': close,
             'is_opening_session': True, 'force_close_at_end': False}
            for name, start, close in [
                ('night', '2026-12-07T13:00:00Z', '2026-12-07T15:00:00Z'),
                ('day', '2026-12-08T01:00:00Z', '2026-12-08T07:00:00Z'),
            ]
        ]
        calendar = TradingCalendar.from_record({
            'schema_version': 'TRADING_CALENDAR/1', 'calendar_id': 'restart-current-day-only',
            'calendar_version': '1', 'complete': True, 'coverage_from_utc': '2026-12-07T12:55:00Z',
            'coverage_to_utc': '2026-12-08T07:00:01Z',
            'contracts': [{'contract_id': contract, 'sessions': sessions}],
        })

        def stamp(local):
            return int(datetime.fromisoformat(local + '+08:00').timestamp()) * 1_000_000_000

        def order(local):
            return SimpleNamespace(
                exchange_id='SHFE', instrument_id='rb2701', direction='BUY', offset='OPEN',
                volume_orign=1, volume_left=1, limit_price=3500.0, status='ALIVE',
                trading_day=None, insert_date_time=stamp(local),
            )

        api = Mock()
        api.get_position.return_value = {}
        api.get_account.return_value = SimpleNamespace(balance=100000.0)
        api.get_trade.return_value = {}
        api.get_order.return_value = {
            'old-day': order('2026-12-04T10:00:00'), 'night': order('2026-12-07T21:01:00'),
        }
        port = object.__new__(TqKqDsvPort)
        port.api, port.account, port.calendar = api, object(), calendar
        port.gateway_identity, port.source_epoch = 'offline', 1
        port.grant = SimpleNamespace(account_key='offline', value={
            'trading_day': target, 'contracts': [contract],
        }, permits_day=lambda day: day == target)
        port.complete = lambda: True

        native = port.snapshot(now=datetime.fromisoformat('2026-12-08T02:00:00+00:00'))
        # Production path: AccountPublication projection -> wire frames -> observation restored by the Workbench.
        publication = object.__new__(AccountPublication)
        publication._value = AccountObservation.waiting('offline', 'E_ACCOUNT_SYNC')
        publication._material = None
        publication._apply((None, (native, {
            'observed_ns': '1', 'observed_at_utc': '2026-12-08T02:00:00Z',
            'kernel_boot_id': 'boot', 'checkpoint_event_seq': '1',
        })))
        published = publication._value
        self.assertEqual(published.state['status'], 'READY')
        frames = [{'protocol': PROTOCOL, 'kind': 'observation', 'state': published.state, 'reused': False},
                  *published.pages]
        restored = []
        for frame in frames:
            validate_wire(frame)
            restored.append(strict_loads(canonical_bytes(frame)))
        live_snapshot = AccountObservation(restored[0]['state'], tuple(restored[1:])).record()

        self.assertIn('old-day', {item['order_id'] for item in live_snapshot['orders']})
        report = build_standalone_report(
            account_key='offline', live_snapshot=live_snapshot, from_day=target, to_day=target,
        )
        report_order_ids = {item['order_id'] for item in report['orders']}
        self.assertNotIn('old-day', report_order_ids)
        self.assertIn('night', report_order_ids)

    def test_cross_day_alive_orders_preserve_origin_day_and_do_not_leak_into_new_day_report(self):
        contract = 'SHFE.rb2701'
        target = '2026-12-08'
        prior = '2026-12-04'
        sessions = [
            {'session_id': name, 'trading_day': day, 'open_utc': start, 'close_utc': close,
             'is_opening_session': True, 'force_close_at_end': False}
            for name, day, start, close in [
                ('prior', prior, '2026-12-04T01:00:00Z', '2026-12-04T07:00:00Z'),
                ('night', target, '2026-12-07T13:00:00Z', '2026-12-07T15:00:00Z'),
                ('day', target, '2026-12-08T01:00:00Z', '2026-12-08T07:00:00Z'),
            ]
        ]
        calendar = TradingCalendar.from_record({
            'schema_version': 'TRADING_CALENDAR/1', 'calendar_id': 'snapshot-alive-order-test',
            'calendar_version': '1', 'complete': True, 'coverage_from_utc': '2026-12-04T00:55:00Z',
            'coverage_to_utc': '2026-12-08T07:00:01Z',
            'contracts': [{'contract_id': contract, 'sessions': sessions}],
        })

        def stamp(local):
            return int(datetime.fromisoformat(local + '+08:00').timestamp()) * 1_000_000_000

        def order(status, day=None, local=None):
            return SimpleNamespace(
                exchange_id='SHFE', instrument_id='rb2701', direction='BUY', offset='OPEN',
                volume_orign=1, volume_left=1, limit_price=3500.0, status=status,
                trading_day=day, insert_date_time=stamp(local) if local else 0,
            )

        api = Mock()
        api.get_position.return_value = {}
        api.get_account.return_value = SimpleNamespace(balance=100000.0)
        api.get_trade.return_value = {}
        api.get_order.return_value = {
            'prior-active-explicit': order('ALIVE', '20261204'),
            'prior-active-inferred': order('ALIVE', None, '2026-12-04T10:00:00'),
            'today-active': order('ALIVE', target),
            'uncertain-active': order('ALIVE', None, None),
        }
        port = object.__new__(TqKqDsvPort)
        port.api, port.account, port.calendar = api, object(), calendar
        port.gateway_identity, port.source_epoch = 'offline', 1
        port.grant = SimpleNamespace(account_key='offline', value={
            'trading_day': target, 'contracts': [contract],
        }, permits_day=lambda day: day == target)
        port.complete = lambda: True

        snapshot = port.snapshot(now=datetime.fromisoformat('2026-12-08T02:00:00+00:00'))
        orders_by_id = {item['order_id']: item for item in snapshot['orders']}
        self.assertEqual(set(orders_by_id), {
            'prior-active-explicit', 'prior-active-inferred', 'today-active', 'uncertain-active',
        })
        self.assertEqual(orders_by_id['prior-active-explicit'].get('trading_day'), prior)
        self.assertEqual(orders_by_id['prior-active-inferred'].get('trading_day'), prior)
        self.assertEqual(orders_by_id['today-active'].get('trading_day'), target)
        self.assertIsNone(orders_by_id['uncertain-active'].get('trading_day'))

        report = build_standalone_report(
            account_key='offline',
            live_snapshot=snapshot,
            from_day=target,
            to_day=target,
        )
        report_order_ids = {item['order_id'] for item in report['orders']}
        self.assertNotIn('prior-active-explicit', report_order_ids)
        self.assertNotIn('prior-active-inferred', report_order_ids)
        self.assertIn('today-active', report_order_ids)
        self.assertIn('uncertain-active', report_order_ids)
