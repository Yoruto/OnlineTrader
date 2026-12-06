"""Account-level convergence, Plan B startup inference, and UI tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.contracts.codec import canonical_bytes
from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.transport.status_client import StatusClient
from online_trader.online_scope import DsvSimulationGrant
from online_trader.runtime.instance import AccountLock, RuntimeLock
from online_trader.runtime.startup_metadata import SDK_VERSION
from online_trader.scheduling.calendar import TradingCalendar
from qa.target_owner.offline_runtime import OfflineTargetRuntime, profile as base_qa_profile

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication

from online_trader.desktop.workbench import WorkbenchWindow


CONTRACT = 'DCE.p2701'
DAY = '2026-11-13'


def _make_serial(bars):
    class _FakeSerial:
        @property
        def iloc(self):
            return bars

        def tail(self, count):
            return SimpleNamespace(to_dict=lambda _mode: bars[-count:])

    return _FakeSerial()


def _order_fact(child_id, native_id, contract, direction, offset, qty, status='FILLED', filled=None, day=DAY):
    return {
        'kind': 'ORDER',
        'child_order_id': child_id,
        'native_order_id': native_id,
        'contract_id': contract,
        'direction': direction,
        'native_offset': offset,
        'trading_day': day,
        'status': status,
        'filled_qty': qty if filled is None else filled,
    }


def _trade_fact(child_id, native_id, trade_id, contract, direction, offset, qty, price, day=DAY):
    return {
        'kind': 'TRADE',
        'child_order_id': child_id,
        'native_order_id': native_id,
        'native_trade_id': trade_id,
        'contract_id': contract,
        'direction': direction,
        'native_offset': offset,
        'trading_day': day,
        'fill_day': day,
        'quantity': qty,
        'price': str(price),
    }


def _offline_frame(
    sequence,
    *,
    long_qty=0,
    short_qty=0,
    last='1050',
    day_low='1020',
    day_high='1088',
    facts=(),
    non_strategy_orders=None,
    unconfigured_markets=None,
    candle_id='bar-1',
):
    wall = f'{DAY}T01:10:{sequence:02d}Z'
    result = {
        'id': f'conv-round-{sequence}',
        'sequence': sequence,
        'session_id': 'qa-session',
        'wall_time': wall,
        'monotonic_ms': sequence * 1000,
        'complete': True,
        'synchronized': True,
        'sync_orders': [],
        'market': [{
            'contract_id': CONTRACT,
            'ticks': [{
                'native_time': wall,
                'candle_id': candle_id,
                'last': str(last),
                'day_low': str(day_low),
                'day_high': str(day_high),
                'bid1': str(last),
                'ask1': str(last),
                'tick_size': '1',
                'lower_limit': '900',
                'upper_limit': '1200',
            }],
            'opening_session': True,
            'market_session_active': True,
            'standalone_external_model': True,
            'external_active_orders': bool(
                any(o['contract_id'] == CONTRACT for o in (non_strategy_orders or ()))
            ),
            'session_open': f'{DAY}T01:00:00Z',
            'session_close': f'{DAY}T02:15:00Z',
            'long_qty': long_qty,
            'short_qty': short_qty,
            'long_today': long_qty,
            'long_historical': 0,
            'short_today': short_qty,
            'short_historical': 0,
            'available': '200000',
            'margin_per_lot': '1000',
        }],
        'native': list(facts),
    }
    if non_strategy_orders is not None:
        result['non_strategy_orders'] = list(non_strategy_orders)
    if unconfigured_markets is not None:
        result['unconfigured_markets'] = list(unconfigured_markets)
    return result


class AccountConvergenceTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._tmp = tmp
        self.root = Path(tmp.name)

    def tearDown(self):
        pass

    def _start_runtime(self):
        runtime = OfflineTargetRuntime(self.root / 'rt').start()
        self.addCleanup(runtime.close)
        client = StatusClient(runtime.pipe, timeout=5)
        runtime.submit(_offline_frame(1, long_qty=0, last='1050'))
        deadline = datetime.now() + timedelta(seconds=5)
        while not client.workbench()['connection']['synchronized']:
            if datetime.now() >= deadline:
                self.fail('Runtime failed initial sync')
        return runtime, client

    def _wait_view(self, client, predicate, timeout=5.0):
        deadline = datetime.now() + timedelta(seconds=timeout)
        last = None
        while datetime.now() < deadline:
            last = client.workbench()
            if predicate(last):
                return last
        self.fail(f'View condition not reached: {last}')

    def test_plastic_30_lot_external_holding_previews_disarmed_then_flattens_on_arm(self):
        runtime, client = self._start_runtime()
        # 30-lot external LONG holding while price 1050 gives target 0.
        runtime.submit(_offline_frame(2, long_qty=30, last='1050'))
        disarmed = self._wait_view(
            client,
            lambda v: (v.get('connection') or {}).get('account_positions', [{}])[0].get('actual_long') == 30,
        )
        acc = disarmed['connection']['account_positions'][0]
        self.assertEqual(acc['actual_long'], 30)
        self.assertEqual(acc['target_long'], 0)
        self.assertEqual(acc['excess_long'], 30)
        self.assertEqual(disarmed['external_positions'], [])
        self.assertEqual(disarmed['orders'], [])
        self.assertEqual(runtime.adapter.orders, [])

        # ARM sends aggressive convergence close for 30 lots.
        client.command(
            'ARM_ENTRIES', {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'authority_policy_id': 'target-authority-current-boot',
             'rule_set_id': 'DSV_TARGET_EXECUTION', 'config_revision': '1'},
            expected_config_revision='1',
        )
        runtime.submit(_offline_frame(3, long_qty=30, last='1050'))
        closing_view = self._wait_view(client, lambda v: len(v['orders']) == 1)
        close_order = closing_view['orders'][0]
        self.assertEqual(close_order['order_source'], 'CONVERGENCE')
        self.assertEqual(close_order['effect'], 'REDUCE')
        self.assertEqual(close_order['direction'], 'LONG')
        self.assertEqual(close_order['original_qty'], 30)
        self.assertEqual(close_order['limit_price'], '900')  # aggressive lower_limit
        self.assertEqual(len(runtime.adapter.orders), 1)

        # Fill all 30 -> broker becomes flat -> aligned!
        cid = close_order['child_order_id']
        runtime.submit(_offline_frame(
            4, long_qty=0, last='1050',
            facts=[
                _order_fact(cid, 'nat-1', CONTRACT, 'SELL', 'CLOSE', 30),
                _trade_fact(cid, 'nat-1', 'trd-1', CONTRACT, 'SELL', 'CLOSE', 30, '1050'),
            ],
        ))
        aligned = self._wait_view(
            client,
            lambda v: (v.get('connection') or {}).get('account_positions', [{}])[0].get('status') == 'ALIGNED',
        )
        self.assertEqual(aligned['connection']['account_positions'][0]['actual_long'], 0)
        self.assertEqual(len(aligned['trades']), 1)
        self.assertEqual(aligned['trades'][0]['order_source'], 'CONVERGENCE')

    def test_opposite_short_flattens_before_opening_long_on_arm(self):
        runtime, client = self._start_runtime()
        # Trigger price 1060 wants LONG, while broker holds opposite SHORT 5.
        runtime.submit(_offline_frame(2, short_qty=5, last='1060'))
        self._wait_view(
            client,
            lambda v: (v.get('connection') or {}).get('account_positions', [{}])[0].get('actual_short') == 5,
        )
        self.assertEqual(runtime.adapter.orders, [])

        client.command(
            'ARM_ENTRIES', {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'authority_policy_id': 'target-authority-current-boot',
             'rule_set_id': 'DSV_TARGET_EXECUTION', 'config_revision': '1'},
            expected_config_revision='1',
        )
        runtime.submit(_offline_frame(3, short_qty=5, last='1060'))
        flatten_view = self._wait_view(client, lambda v: len(v['orders']) == 1)
        self.assertEqual(flatten_view['orders'][0]['order_source'], 'CONVERGENCE')
        self.assertEqual(flatten_view['orders'][0]['effect'], 'REDUCE')
        self.assertEqual(runtime.adapter.orders[0]['direction'], 'BUY')
        self.assertEqual(runtime.adapter.orders[0]['native_offset'], 'CLOSE')
        # Strategy did NOT open LONG simultaneously while SHORT is still held.
        self.assertEqual(flatten_view['markets'][0]['entry_reasons'], ['CONVERGENCE_FLATTEN_PENDING'])
        self.assertEqual(flatten_view['cycles'], [])

        # Confirm SHORT flatten -> next round opens LONG cleanly.
        cid = flatten_view['orders'][0]['child_order_id']
        runtime.submit(_offline_frame(
            4, short_qty=0, last='1060', candle_id='bar-2',
            facts=[
                _order_fact(cid, 'nat-short-1', CONTRACT, 'BUY', 'CLOSE', 5),
                _trade_fact(cid, 'nat-short-1', 'trd-short-1', CONTRACT, 'BUY', 'CLOSE', 5, '1060'),
            ],
        ))
        opened_view = self._wait_view(client, lambda v: len(v['orders']) == 2)
        open_order = next(o for o in opened_view['orders'] if o['order_source'] == 'STRATEGY')
        self.assertEqual(open_order['effect'], 'OPEN')
        self.assertEqual(open_order['direction'], 'LONG')
        self.assertEqual(open_order['original_qty'], 5)

    def test_convergence_unknown_send_reserves_capacity_without_duplicate_close(self):
        runtime, client = self._start_runtime()
        runtime.adapter.fail_send = True
        client.command(
            'ARM_ENTRIES', {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'authority_policy_id': 'target-authority-current-boot',
             'rule_set_id': 'DSV_TARGET_EXECUTION', 'config_revision': '1'},
            expected_config_revision='1',
        )
        runtime.submit(_offline_frame(2, long_qty=4, last='1050'))
        view_unknown = self._wait_view(
            client,
            lambda v: len(v['orders']) == 1 and v['orders'][0]['send_state'] == 'UNKNOWN',
        )
        self.assertEqual(view_unknown['orders'][0]['potential_remaining'], 4)
        self.assertEqual(len(runtime.adapter.orders), 1)

        # Next round still holding 4 lots with UNKNOWN pending MUST NOT send a second close order.
        runtime.adapter.fail_send = False
        runtime.submit(_offline_frame(3, long_qty=4, last='1051'))
        settled = self._wait_view(client, lambda v: v['checkpoint_event_seq'] >= view_unknown['checkpoint_event_seq'])
        self.assertEqual(len(settled['orders']), 1)
        self.assertEqual(len(runtime.adapter.orders), 1)

    def _build_real_sdk_harness(self, *, quotes, positions, orders, trades, serials, configured_code='DCE.p2701', extra_calendar=()):
        settings = load_confirmed_baseline()[0].to_settings()
        settings['symbols'] = [settings['symbols'][0] | {
            'code': configured_code, 'name': configured_code,
            'open_offset': 40, 'stop_offset': 30, 'profit_offset': 20, 'order_volume': 5,
        }]
        settings['trade'].update(
            continuation_entry=False, no_chase_after_act=False,
            passive_entry_first=False, protect_80_enabled=False,
            trailing_activate_ratio=0, max_quote_age_seconds=10,
            no_open_after_open=False, no_open_before_close_minutes=0,
        )
        prof = DsvProfile.from_settings(settings)
        contracts_cal = [{
            'contract_id': configured_code,
            'sessions': [{
                'session_id': f'{DAY}-day-0',
                'trading_day': DAY,
                'open_utc': f'{DAY}T01:00:00Z',
                'close_utc': f'{DAY}T02:15:00Z',
                'is_opening_session': True,
                'force_close_at_end': True,
            }],
        }]
        contracts_cal.extend(extra_calendar)
        calendar = TradingCalendar.from_record({
            'schema_version': 'TRADING_CALENDAR/1',
            'calendar_id': 'cal-conv',
            'calendar_version': f'tqsdk-{SDK_VERSION}',
            'complete': True,
            'coverage_from_utc': '2026-11-12T12:00:00Z',
            'coverage_to_utc': '2026-11-13T08:00:00Z',
            'contracts': contracts_cal,
        })
        account = object()
        account_key = 'SIM:KQ:' + '1' * 16
        grant = DsvSimulationGrant.parse(canonical_bytes({
            'schema_version': 'KQ_DSV_DESKTOP/1',
            'grant_id': 'grant-conv-1',
            'account_fingerprint': '1' * 16,
            'ledger_path': str((self.root / 'ledger.db').resolve()),
            'contracts': [configured_code],
            'trading_day': DAY,
            'trading_days': [DAY],
            'resume_entries_on_day_change': False,
            'not_before_utc': f'{DAY}T00:00:00Z',
            'not_after_utc': f'{DAY}T08:00:00Z',
            'max_order_quantity': 20,
            'daily_targets_per_contract': 10,
            'risk_budget': '1000000',
            'profile_hash': prof.content_hash,
            'calendar_hash': calendar.content_hash,
            'authorization_reference': 'DESKTOP_CONFIRM:' + 'b' * 64,
        }))
        inserted = []
        cancelled = []

        def insert_order(**kwargs):
            inserted.append(kwargs)
            oid = kwargs['order_id']
            exch, inst = kwargs['symbol'].split('.')
            orders[oid] = SimpleNamespace(
                order_id=oid, exchange_id=exch, instrument_id=inst,
                direction=kwargs['direction'], offset=kwargs['offset'],
                volume_orign=kwargs['volume'], limit_price=kwargs['limit_price'],
                volume_left=kwargs['volume'], status='ALIVE',
                insert_date_time=int(datetime(2026, 11, 13, 1, 10, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000,
                is_error=False,
            )
            return orders[oid]

        def cancel_order(order_id, account=None):
            cancelled.append(order_id)
            if order_id in orders:
                orders[order_id].status = 'FINISHED'
                orders[order_id].volume_left = 0

        def get_position(code=None, account=None):
            if code is None:
                return positions
            return positions[code]

        api = SimpleNamespace(
            get_quote=lambda code: quotes[code],
            get_kline_serial=lambda code, _iv, data_length=500: serials[code],
            get_trading_calendar=lambda *_args: [{'date': datetime(2026, 11, 13), 'trading': True}],
            wait_update=lambda deadline=None: True,
            get_order=lambda account=None: orders,
            get_trade=lambda account=None: trades,
            get_account=lambda account=None: SimpleNamespace(
                balance=300000.0, available=200000.0, margin=5000.0, frozen_margin=0.0, risk_ratio=0.1,
            ),
            get_position=get_position,
            insert_order=insert_order,
            cancel_order=cancel_order,
            is_serial_ready=lambda _s: True,
        )
        ticks = [0]

        def clock_fn():
            sec = ticks[0]
            ticks[0] += 1
            return (datetime(2026, 11, 13, 1, 10, 0, tzinfo=timezone.utc) + timedelta(seconds=sec),
                    1000 + sec * 1000)

        connection = SimpleNamespace(
            grant=grant, api=api, account=account, broker_connected=True, read_only=False,
            source_epoch=1, complete=lambda: True, poll_updates=lambda _wait: True,
            close=lambda: None,
        )
        adapter = DsvSdkAdapter(
            api, account, account_key=account_key, profile=prof, calendar=calendar,
            sdk_version=SDK_VERSION, _connection=connection, clock=clock_fn, owner_mode='STANDALONE',
        )

        class _TestAccountLock(AccountLock):
            def __init__(self, key):
                self.account_key = key
                self._handle = object()
                self.owner_thread = get_ident()

            def matches(self, key):
                return self.account_key == key and self.owner_thread == get_ident()

        class _TestRuntimeLock(RuntimeLock):
            def __init__(self):
                self._handle = object()
                self.owner_thread = get_ident()

            def matches(self):
                return self.owner_thread == get_ident()

        lock = _TestAccountLock(account_key)
        rt_lock = _TestRuntimeLock()
        binding = StandaloneOwnerBinding('boot-conv-1', account_key, 'TQKQ', rt_lock, lock)
        session = DsvSession(
            self.root / 'journal.sqlite', account_key=account_key, provider='TQKQ',
            trading_day=DAY, profile=prof, port=adapter,
            _execution_lock=lock, _owner_binding=binding,
        )
        self.addCleanup(session.close)
        return adapter, session, prof, inserted, cancelled

    def test_unconfigured_contract_and_external_order_cancel_with_closed_session_isolation(self):
        bar_ns = int(datetime(2026, 11, 13, 1, 9, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'DCE.p2701': SimpleNamespace(
                instrument_id='DCE.p2701', expired=False, ins_class='FUTURE', volume_multiple=10,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=1050.0, highest=1065.0, lowest=1020.0,
                bid_price1=1050.0, ask_price1=1050.0, price_tick=1.0, lower_limit=950.0, upper_limit=1150.0, margin=4000.0,
            ),
            'SHFE.rb2701': SimpleNamespace(
                instrument_id='SHFE.rb2701', expired=False, ins_class='FUTURE', volume_multiple=10,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=3500.0, highest=3550.0, lowest=3480.0,
                bid_price1=3499.0, ask_price1=3501.0, price_tick=1.0, lower_limit=3300.0, upper_limit=3700.0, margin=4000.0,
            ),
            'CZCE.TA701': SimpleNamespace(
                instrument_id='CZCE.TA701', expired=True, ins_class='FUTURE', volume_multiple=5,
                trading_time={'day': [], 'night': []},
                datetime='2026-11-12 15:00:00.000000', last_price=5000.0, highest=5050.0, lowest=4950.0,
                bid_price1=4998.0, ask_price1=5002.0, price_tick=2.0, lower_limit=4600.0, upper_limit=5400.0, margin=3000.0,
            ),
        }
        positions = {
            'DCE.p2701': SimpleNamespace(pos_long=0, pos_short=0, pos_long_today=0, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=0.0),
            'SHFE.rb2701': SimpleNamespace(pos_long=3, pos_short=0, pos_long_today=0, pos_long_his=3, pos_short_today=0, pos_short_his=0, margin=12000.0),
            'CZCE.TA701': SimpleNamespace(pos_long=0, pos_short=2, pos_long_today=0, pos_long_his=0, pos_short_today=2, pos_short_his=0, margin=6000.0),
        }
        orders = {
            'ext-ord-1': SimpleNamespace(
                order_id='ext-ord-1', exchange_id='SHFE', instrument_id='rb2701',
                direction='BUY', offset='OPEN', volume_orign=1, limit_price=3490.0,
                volume_left=1, status='ALIVE', insert_date_time=bar_ns, is_error=False,
            ),
        }
        trades = {}
        serials = {
            'DCE.p2701': _make_serial([
                {'datetime': bar_ns - 60_000_000_000, 'open': 1040.0, 'high': 1052.0, 'low': 1038.0, 'close': 1048.0},
                {'datetime': bar_ns, 'open': 1048.0, 'high': 1054.0, 'low': 1046.0, 'close': 1050.0},
            ]),
        }
        adapter, session, _prof, inserted, cancelled = self._build_real_sdk_harness(
            quotes=quotes, positions=positions, orders=orders, trades=trades, serials=serials,
            extra_calendar=[{
                'contract_id': 'CZCE.TA701',
                'sessions': [{
                    'session_id': f'{DAY}-closed',
                    'trading_day': DAY,
                    'open_utc': f'{DAY}T05:00:00Z',
                    'close_utc': f'{DAY}T07:00:00Z',
                    'is_opening_session': False,
                    'force_close_at_end': True,
                }],
            }],
        )
        # Round 1 (DISARMED): syncs cleanly without touching external order or unconfigured holdings.
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(inserted, [])
        self.assertEqual(cancelled, [])

        # ARM -> Round 2 cancels ext-ord-1 on SHFE.rb2701 cleanly; CZCE.TA701 defers without error.
        session.command({'id': 'cmd-arm', 'action': 'START'})
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(cancelled, ['ext-ord-1'])
        self.assertEqual(inserted, [])
        snap = session.snapshot()
        self.assertEqual(snap['convergence_status']['CZCE.TA701']['status'], 'DEFERRED_SESSION_OR_QUOTE')

        # Round 3 (ext-ord-1 now FINISHED): SHFE.rb2701 flattens historical 3 lots via 'CLOSE' while DCE.p2701 is unblocked.
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(inserted), 1)
        self.assertEqual(inserted[0]['symbol'], 'SHFE.rb2701')
        self.assertEqual(inserted[0]['direction'], 'SELL')
        self.assertEqual(inserted[0]['offset'], 'CLOSE')
        self.assertEqual(inserted[0]['volume'], 3)
        # Closed unconfigured CZCE.TA701 still must NOT block configured DCE.p2701 from entering if signal fires!
        quotes['DCE.p2701'].last_price = 1060.0
        quotes['DCE.p2701'].bid_price1 = 1060.0
        quotes['DCE.p2701'].ask_price1 = 1060.0
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:01.000000'
        step_receipt = adapter.step(session, trading_day=DAY, complete=True)
        dce_opens = [item for item in inserted if item['symbol'] == 'DCE.p2701' and item['offset'] == 'OPEN']
        self.assertEqual(len(dce_opens), 1, msg=f'step_receipt={step_receipt}')

    def test_sdk_adapter_plan_b_startup_retains_proved_and_flattens_excess_only_on_arm(self):
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        t_fill = int(datetime(2026, 11, 13, 1, 8, 10, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=7550.0, highest=7560.0, lowest=7500.0,
                bid_price1=7549.0, ask_price1=7551.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(pos_long=8, pos_short=2, pos_long_today=8, pos_long_his=0, pos_short_today=2, pos_short_his=0, margin=60000.0),
        }
        orders = {}
        trades = {
            'hist-t1': SimpleNamespace(
                trade_id='hist-t1', order_id='hist-o1', exchange_id='SHFE', instrument_id='ag2702',
                direction='BUY', offset='OPEN', volume=5, price=7540.0, trade_date_time=t_fill,
            ),
        }
        serials = {
            'SHFE.ag2702': _make_serial([
                {'datetime': t0, 'open': 7505.0, 'high': 7520.0, 'low': 7500.0, 'close': 7515.0},
                {'datetime': t0 + 180_000_000_000, 'open': 7515.0, 'high': 7544.0, 'low': 7512.0, 'close': 7542.0},
            ]),
        }
        adapter, session, _prof, inserted, cancelled = self._build_real_sdk_harness(
            quotes=quotes, positions=positions, orders=orders, trades=trades, serials=serials,
            configured_code='SHFE.ag2702',
        )
        # DISARMED startup sync runs Plan B cleanly without raising canonical_bytes range errors or placing orders!
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(inserted, [])
        snap = session.snapshot()
        self.assertTrue(snap['startup_inferred'])
        inf = snap['startup_inference']['SHFE.ag2702']
        self.assertEqual(inf['target_long'], 5, msg=f'Unexpected Plan B inference: {inf}')
        self.assertEqual(inf['target_short'], 0)
        self.assertEqual(snap['symbols']['SHFE.ag2702']['position']['owned'], 5)
        self.assertEqual(snap['convergence_status']['SHFE.ag2702']['excess_long'], 3)
        self.assertEqual(snap['convergence_status']['SHFE.ag2702']['excess_short'], 2)

        # Even if quote drops through stop loss while still DISARMED, ZERO exits or closes fire before START,
        # but read-only protection review updates the inferred target to 0 before ARM.
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:01.000000'
        quotes['SHFE.ag2702'].last_price = 7505.0
        quotes['SHFE.ag2702'].bid_price1 = 7504.0
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(inserted, [])
        snap_after_drop = session.snapshot()
        self.assertIsNone(snap_after_drop['symbols']['SHFE.ag2702']['position'])
        self.assertEqual(snap_after_drop['startup_inference']['SHFE.ag2702']['target_long'], 0)
        self.assertEqual(snap_after_drop['startup_inference']['SHFE.ag2702']['reason'], 'PROVED_SHOULD_HAVE_EXITED')

        # User clicks START -> flattens all 8 LONG (CLOSETODAY) and 2 opposite SHORT (CLOSETODAY).
        session.command({'id': 'cmd-start', 'action': 'START'})
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:02.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertTrue(any(o['offset'] == 'CLOSETODAY' and o['direction'] == 'SELL' and o['volume'] == 8 for o in inserted))
        self.assertTrue(any(o['offset'] == 'CLOSETODAY' and o['direction'] == 'BUY' and o['volume'] == 2 for o in inserted))

    def test_excess_convergence_close_order_cancelled_when_excess_drops_to_zero(self):
        # Issue 28 Task B: actual LONG 10, target LONG 5, working convergence close 5;
        # when external fill reduces actual LONG to 5 (excess == 0), working close MUST be cancelled.
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        t_fill = int(datetime(2026, 11, 13, 1, 8, 10, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'DCE.p2701': SimpleNamespace(
                instrument_id='DCE.p2701', expired=False, ins_class='FUTURE', volume_multiple=10,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=1062.0, highest=1065.0, lowest=1020.0,
                bid_price1=1061.0, ask_price1=1063.0, price_tick=1.0, lower_limit=950.0, upper_limit=1150.0, margin=4000.0,
            ),
        }
        positions = {
            'DCE.p2701': SimpleNamespace(pos_long=10, pos_short=0, pos_long_today=10, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=40000.0),
        }
        orders = {}
        trades = {
            'hist-t1': SimpleNamespace(
                trade_id='hist-t1', order_id='hist-o1', exchange_id='DCE', instrument_id='p2701',
                direction='BUY', offset='OPEN', volume=5, price=1060.0, trade_date_time=t_fill,
            ),
        }
        serials = {
            'DCE.p2701': _make_serial([
                {'datetime': t0, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0},
                {'datetime': t0 + 180_000_000_000, 'open': 1028.0, 'high': 1062.0, 'low': 1027.0, 'close': 1061.0},
            ]),
        }
        adapter, session, _prof, inserted, cancelled = self._build_real_sdk_harness(
            quotes=quotes, positions=positions, orders=orders, trades=trades, serials=serials,
            configured_code='DCE.p2701',
        )
        adapter.step(session, trading_day=DAY, complete=True)
        session.command({'id': 'cmd-start', 'action': 'START'})
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:01.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(inserted), 1)
        self.assertEqual(inserted[0]['volume'], 5)
        conv_order_id = inserted[0]['order_id']

        # Next round: broker reports the convergence order ALIVE, AND external activity reduced actual LONG from 10 to 5.
        positions['DCE.p2701'].pos_long = 5
        positions['DCE.p2701'].pos_long_today = 5
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:02.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertIn(conv_order_id, cancelled)
        self.assertEqual(len(inserted), 1)

    def test_partial_open_fill_reports_desired_and_pending_not_aligned(self):
        # Issue 28 Task A: target open 5, filled 3, pending 2 -> Desired=5, Actual=3, NOT ALIGNED.
        runtime, client = self._start_runtime()
        client.command(
            'ARM_ENTRIES', {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'authority_policy_id': 'target-authority-current-boot',
             'rule_set_id': 'DSV_TARGET_EXECUTION', 'config_revision': '1'},
            expected_config_revision='1',
        )
        runtime.submit(_offline_frame(2, long_qty=0, last='1060'))
        opening_view = self._wait_view(client, lambda v: len(v['orders']) == 1)
        cid = opening_view['orders'][0]['child_order_id']
        # Partial fill 3 of 5, order still ALIVE with 2 remaining.
        runtime.submit(_offline_frame(
            3, long_qty=3, last='1060',
            facts=[
                _order_fact(cid, 'nat-open-1', CONTRACT, 'BUY', 'OPEN', 5, status='ALIVE', filled=3),
                _trade_fact(cid, 'nat-open-1', 'trd-open-1', CONTRACT, 'BUY', 'OPEN', 3, '1060'),
            ],
        ))
        partial_view = self._wait_view(
            client,
            lambda v: (v.get('connection') or {}).get('account_positions', [{}])[0].get('actual_long') == 3,
        )
        acc = partial_view['connection']['account_positions'][0]
        self.assertEqual(acc['actual_long'], 3)
        self.assertEqual(acc['target_long'], 5)
        self.assertEqual(acc['deficit_long'], 2)
        self.assertEqual(acc['pending_open_long'], 2)
        self.assertNotEqual(acc['status'], 'ALIGNED')
        self.assertEqual(len(runtime.adapter.orders), 1)

    def test_same_round_strategy_stop_loss_and_convergence_share_shfe_buckets(self):
        # Issue 28 Task B: SHFE strategy holds 5 today + external 3 historical;
        # on same round stop loss closes 5 CLOSETODAY and convergence closes 3 CLOSE (historical) without double-counting.
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        t_fill = int(datetime(2026, 11, 13, 1, 8, 10, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=7550.0, highest=7560.0, lowest=7500.0,
                bid_price1=7549.0, ask_price1=7551.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(pos_long=8, pos_short=0, pos_long_today=5, pos_long_his=3, pos_short_today=0, pos_short_his=0, margin=60000.0),
        }
        orders = {}
        trades = {
            'hist-t1': SimpleNamespace(
                trade_id='hist-t1', order_id='hist-o1', exchange_id='SHFE', instrument_id='ag2702',
                direction='BUY', offset='OPEN', volume=5, price=7540.0, trade_date_time=t_fill,
            ),
        }
        serials = {
            'SHFE.ag2702': _make_serial([
                {'datetime': t0, 'open': 7505.0, 'high': 7520.0, 'low': 7500.0, 'close': 7515.0},
                {'datetime': t0 + 180_000_000_000, 'open': 7515.0, 'high': 7544.0, 'low': 7512.0, 'close': 7542.0},
            ]),
        }
        adapter, session, _prof, inserted, _cancelled = self._build_real_sdk_harness(
            quotes=quotes, positions=positions, orders=orders, trades=trades, serials=serials,
            configured_code='SHFE.ag2702',
        )
        adapter.step(session, trading_day=DAY, complete=True)
        # ARM while price is still safe (7550), then drop through stop loss (7505) on the same ARMED round!
        session.command({'id': 'cmd-start', 'action': 'START'})
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:01.000000'
        quotes['SHFE.ag2702'].last_price = 7505.0
        quotes['SHFE.ag2702'].bid_price1 = 7504.0
        adapter.step(session, trading_day=DAY, complete=True)
        today_closes = [o for o in inserted if o['direction'] == 'SELL' and o['offset'] == 'CLOSETODAY']
        hist_closes = [o for o in inserted if o['direction'] == 'SELL' and o['offset'] == 'CLOSE']
        self.assertEqual(sum(o['volume'] for o in today_closes), 5)
        self.assertEqual(sum(o['volume'] for o in hist_closes), 3)

    def test_unknown_position_facts_isolate_contract_instead_of_faking_zero(self):
        # Issue 28 Task C: position_known=False must defer contract instead of acting on fabricated zero.
        runtime, client = self._start_runtime()
        client.command(
            'ARM_ENTRIES', {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'authority_policy_id': 'target-authority-current-boot',
             'rule_set_id': 'DSV_TARGET_EXECUTION', 'config_revision': '1'},
            expected_config_revision='1',
        )
        frame = _offline_frame(
            2, long_qty=0, last='1050',
            unconfigured_markets=[{
                'contract_id': 'SHFE.cu2701',
                'long_qty': 0, 'short_qty': 0,
                'long_today': 0, 'long_historical': 0,
                'short_today': 0, 'short_historical': 0,
                'position_known': False,
                'ticks': [],
                'market_session_active': True,
            }],
        )
        runtime.submit(frame)
        view = self._wait_view(
            client,
            lambda v: any(a['contract_id'] == 'SHFE.cu2701' for a in (v.get('connection') or {}).get('account_positions', [])),
        )
        cu = next(a for a in view['connection']['account_positions'] if a['contract_id'] == 'SHFE.cu2701')
        self.assertEqual(cu['status'], 'DEFERRED_FACTS_INCOMPLETE')
        self.assertEqual(runtime.adapter.orders, [])

    def test_standalone_ui_hides_external_banner_and_displays_account_target_delta(self):
        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        window = WorkbenchWindow('test-pipe-conv')
        self.addCleanup(window.close)
        prof_rec = base_qa_profile().to_record()
        window._boot = 'boot-ui-conv'
        window._stale = False
        window.view = {
            'view_schema': 'workbench/1',
            'account_key': 'DEV:ui-conv',
            'kernel_boot_id': 'boot-ui-conv',
            'checkpoint_event_seq': '5',
            'entry_authority': 'DISARMED',
            'execution_scope': 'ONLINE_SIMULATION',
            'truncated': False,
            'connection': {
                'broker_connected': True,
                'synchronized': True,
                'fault': False,
                'recovery_required': False,
                'storage_failed': False,
                'clock_fault': False,
                'execution_mode': 'STANDALONE',
                'account_positions': [
                    {
                        'contract_id': CONTRACT, 'name': '棕榈油', 'configured': True,
                        'actual_long': 30, 'actual_short': 0, 'target_long': 0, 'target_short': 0,
                        'excess_long': 30, 'excess_short': 0, 'status': 'PREVIEW_NEEDS_CONVERGENCE',
                    },
                    {
                        'contract_id': 'SHFE.cu2505', 'name': 'SHFE.cu2505', 'configured': False,
                        'actual_long': 2, 'actual_short': 0, 'target_long': 0, 'target_short': 0,
                        'excess_long': 2, 'excess_short': 0, 'last': '71000',
                        'status': 'PREVIEW_NEEDS_CONVERGENCE',
                    },
                ],
            },
            'configuration': {
                'rule_set_id': 'DSV_TARGET_EXECUTION',
                'config_revision': '1',
                'scoped_contracts': [CONTRACT],
                'strategy_symbols': prof_rec['settings']['symbols'],
                'market_health': {'status': 'HEALTHY', 'feed_entry_blocked': False, 'symbols': {CONTRACT: 'FRESH'}},
            },
            'markets': [{
                'contract_id': CONTRACT, 'name': '棕榈油', 'last': '1050',
                'entry_reasons': [], 'trigger_prices': {'LONG': '1060', 'SHORT': '1048'},
                'fresh': True, 'enabled': True, 'market_session_active': True,
            }],
            'cycles': [],
            'orders': [],
            'trades': [],
            'blocks': [],
            'commands': [],
            'policies': [],
            'external_positions': [],
        }
        window.dashboard.render_home()
        self.assertIsNone(window.dashboard.home_attention_summary(window.view, (), stale=False, truncated=False))
        self.assertTrue(window.dashboard.home_attention.isHidden())
        grid = window.dashboard.dashboard_markets
        self.assertEqual(grid.rowCount(), 2)
        self.assertIn('实多 30', grid.item(0, 3).text())
        self.assertEqual(grid.item(0, 4).text(), '待收敛 (未启动)')
        self.assertIn('[非配置]', grid.item(1, 0).text())
        self.assertEqual(grid.item(1, 4).text(), '待清仓 (未启动)')

    def test_stopped_convergence_reconciles_cancels_and_cancels_working_conv_order(self):
        from online_trader.runtime.maintenance_policy import evaluate_responsibility

        runtime, client = self._start_runtime()
        client.command(
            'ARM_ENTRIES', {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'authority_policy_id': 'target-authority-current-boot',
             'rule_set_id': 'DSV_TARGET_EXECUTION', 'config_revision': '1'},
            expected_config_revision='1',
        )
        # Round 2: external non-strategy order triggers convergence cancel.
        runtime.submit(_offline_frame(
            2,
            long_qty=0,
            non_strategy_orders=[{
                'native_order_id': 'ext-stop-1',
                'contract_id': CONTRACT,
                'direction': 'BUY',
                'native_offset': 'OPEN',
                'volume_left': 1,
            }],
        ))
        self._wait_view(
            client,
            lambda v: (v.get('responsibility') or {}).get('unresolved_convergence_cancels') == 1,
        )

        # User STOP while convergence_cancels still has ext-stop-1.
        client.command(
            'STOP_DSV_STRATEGY', {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {},
            expected_config_revision='1',
        )
        # Unsynchronized round must NOT clear convergence_cancels.
        unsync_frame = _offline_frame(3, long_qty=0, non_strategy_orders=[])
        unsync_frame['synchronized'] = False
        runtime.submit(unsync_frame)
        self._wait_view(client, lambda v: not v['connection']['synchronized'])
        self.assertEqual(
            client.workbench()['responsibility']['unresolved_convergence_cancels'], 1,
        )

        # Synchronized round without ext-stop-1 clears convergence_cancels even while DISARMED.
        runtime.submit(_offline_frame(4, long_qty=0, non_strategy_orders=[]))
        cleared = self._wait_view(
            client,
            lambda v: v['connection']['synchronized']
            and (v.get('responsibility') or {}).get('unresolved_convergence_cancels') == 0,
        )
        self.assertTrue(cleared['responsibility']['maintenance_allowed'])

        # Now test working convergence close order cancelled on STOP via real SDK harness.
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'DCE.p2701': SimpleNamespace(
                instrument_id='DCE.p2701', expired=False, ins_class='FUTURE', volume_multiple=10,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=1062.0, highest=1065.0, lowest=1020.0,
                bid_price1=1061.0, ask_price1=1063.0, price_tick=1.0, lower_limit=950.0, upper_limit=1150.0, margin=4000.0,
            ),
        }
        positions = {
            'DCE.p2701': SimpleNamespace(pos_long=3, pos_short=0, pos_long_today=3, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=12000.0),
        }
        orders = {}
        serials = {
            'DCE.p2701': _make_serial([
                {'datetime': t0, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0},
            ]),
        }
        adapter, session, _prof, inserted, cancelled = self._build_real_sdk_harness(
            quotes=quotes, positions=positions, orders=orders, trades={}, serials=serials,
            configured_code='DCE.p2701',
        )
        adapter.step(session, trading_day=DAY, complete=True)
        session.command({'id': 'cmd-start-2', 'action': 'START'})
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:01.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(inserted), 1)
        conv_order_id = inserted[0]['order_id']

        session.command({'id': 'cmd-stop-2', 'action': 'STOP'})
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:02.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertIn(conv_order_id, cancelled)
        self.assertEqual(len(inserted), 1)
        orders[conv_order_id].status = 'FINISHED'
        orders[conv_order_id].volume_left = 3
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:03.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        summary = evaluate_responsibility(session.snapshot(), strategy_intent='STOPPED')
        self.assertNotIn('UNRESOLVED_CHILDREN', summary['blockers'])
        self.assertTrue(summary['maintenance_allowed'])

    def test_shfe_ine_convergence_defers_instead_of_guessing_closetoday_when_buckets_unproved(self):
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=7500.0, highest=7520.0, lowest=7480.0,
                bid_price1=7499.0, ask_price1=7501.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(pos_long=2, pos_short=0, pos_long_today=1, pos_long_his=1, pos_short_today=0, pos_short_his=0, margin=12000.0),
        }
        serials = {
            'SHFE.ag2702': _make_serial([
                {'datetime': t0, 'open': 7490.0, 'high': 7510.0, 'low': 7480.0, 'close': 7500.0},
            ]),
        }
        adapter, session, _prof, _inserted, _cancelled = self._build_real_sdk_harness(
            quotes=quotes, positions=positions, orders={}, trades={}, serials=serials,
            configured_code='SHFE.ag2702',
        )
        adapter.step(session, trading_day=DAY, complete=True)
        state = session.snapshot()
        state['symbols']['SHFE.ag2702']['position'] = {
            'id': 'pos-shfe-1', 'target_id': 't-shfe-1', 'target_revision': 1,
            'target_reason': 'TEST', 'target_fact_sequence': 1,
            'contract_id': 'SHFE.ag2702', 'direction': 'LONG',
            'quantity': 1, 'owned': 1, 'entry_filled': 1, 'legacy_owned': 0,
            'today_owned': 1, 'historical_owned': 0,
            'fills': [{
                'trade_key': ['t-1'], 'contract_id': 'SHFE.ag2702', 'direction': 'LONG',
                'effect': 'OPEN', 'trading_day': DAY, 'event_seq': '1', 'quantity': 1, 'remaining': 1,
            }],
            'children': ['strat-close-1'], 'timers': {},
        }
        state['orders']['strat-close-1'] = {
            'child_order_id': 'strat-close-1', 'position_id': 'pos-shfe-1',
            'contract_id': 'SHFE.ag2702', 'effect': 'REDUCE', 'direction': 'SELL',
            'native_offset': 'CLOSE', 'original_qty': 1, 'filled_qty': 0,
            'reported_fill_qty': 0, 'send_state': 'NATIVE_SEEN', 'broker_state': 'ALIVE',
            'native_id': 'nat-strat-1',
            'terminal_confirmed': False, 'cancel_status': None, 'native_trading_day': DAY,
        }
        market = {
            'contract_id': 'SHFE.ag2702', 'long_qty': 2, 'short_qty': 0,
            'long_today': 1, 'long_historical': 1, 'short_today': 0, 'short_historical': 0,
            'position_known': True,
            'ticks': [{'last': '7500', 'bid1': '7499', 'ask1': '7501', 'tick_size': '1',
                       'lower_limit': '7000', 'upper_limit': '8000'}],
            'market_permission': {
                'market_phase': 'CONTINUOUS', 'evidence_state': 'PROVED',
                'status_source': 'TEST', 'continuous_matching': True,
                'can_open': True, 'can_close': True, 'can_cancel': True,
            },
        }
        effects, statuses, _events = session._controller.plan_convergence(
            state, {'SHFE.ag2702': market}, [], [], 1700000000.0, wall_iso=f'{DAY}T01:10:00Z',
        )
        self.assertEqual(effects, [])
        st = statuses['SHFE.ag2702']
        self.assertEqual(st['status'], 'DEFERRED_FACTS_INCOMPLETE')
        self.assertEqual(st['wait_reason'], 'CLOSE_BUDGET_EXHAUSTED')

    def test_convergence_does_not_flatten_when_actual_matches_target_during_open_fill_lag(self):
        runtime, client = self._start_runtime()
        client.command(
            'ARM_ENTRIES', {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'authority_policy_id': 'target-authority-current-boot',
             'rule_set_id': 'DSV_TARGET_EXECUTION', 'config_revision': '1'},
            expected_config_revision='1',
        )
        # Round 2: strategy opens 5 lots at 1060.
        runtime.submit(_offline_frame(2, long_qty=0, last='1060'))
        opening_view = self._wait_view(client, lambda v: len(v['orders']) == 1)
        cid = opening_view['orders'][0]['child_order_id']
        # Round 3: partial fill 2 of 5 proved locally, while broker position snapshot already shows actual_long=5.
        runtime.submit(_offline_frame(
            3, long_qty=5, last='1060',
            facts=[
                _order_fact(cid, 'nat-open-lag', CONTRACT, 'BUY', 'OPEN', 5, status='ALIVE', filled=2),
                _trade_fact(cid, 'nat-open-lag', 'trd-open-lag', CONTRACT, 'BUY', 'OPEN', 2, '1060'),
            ],
        ))
        view = self._wait_view(
            client,
            lambda v: (v.get('connection') or {}).get('account_positions', [{}])[0].get('actual_long') == 5,
        )
        acc = view['connection']['account_positions'][0]
        self.assertEqual(acc['target_long'], 5)
        self.assertEqual(acc['excess_long'], 0)
        # Must NOT send a convergence close order for the 3-lot fill-fact lag.
        self.assertEqual(len(view['orders']), 1)

    def _build_multi_sdk_harness(self, *, contracts, quotes, positions, orders, trades, serials, is_serial_ready=None, extra_sessions=None, max_symbols_enabled=False, max_symbols_on=2):
        settings = load_confirmed_baseline()[0].to_settings()
        base_sym = settings['symbols'][0]
        settings['symbols'] = [
            base_sym | {
                'code': code,
                'name': code,
                'open_offset': 40,
                'stop_offset': 30,
                'profit_offset': 20,
                'order_volume': 5,
            }
            for code in contracts
        ]
        settings['trade'].update(
            continuation_entry=False,
            no_chase_after_act=False,
            passive_entry_first=False,
            protect_80_enabled=False,
            trailing_activate_ratio=0,
            max_quote_age_seconds=10,
            no_open_after_open=False,
            no_open_before_close_minutes=0,
            max_symbols_enabled=max_symbols_enabled,
            max_symbols_on=max_symbols_on,
        )
        prof = DsvProfile.from_settings(settings)
        contracts_cal = []
        for code in contracts:
            if extra_sessions and code in extra_sessions:
                sess = extra_sessions[code]
            else:
                sess = [{
                    'session_id': f'{DAY}-day-0',
                    'trading_day': DAY,
                    'open_utc': f'{DAY}T01:00:00Z',
                    'close_utc': f'{DAY}T02:15:00Z',
                    'is_opening_session': True,
                    'force_close_at_end': True,
                }]
            contracts_cal.append({'contract_id': code, 'sessions': sess})
        calendar = TradingCalendar.from_record({
            'schema_version': 'TRADING_CALENDAR/1',
            'calendar_id': 'multi-sdk-conv-test',
            'calendar_version': '1',
            'complete': True,
            'coverage_from_utc': '2026-11-12T12:55:00Z',
            'coverage_to_utc': '2026-11-14T08:00:01Z',
            'contracts': contracts_cal,
        })
        account_key = 'SIM:KQ:' + '1' * 16
        account = object()
        grant = DsvSimulationGrant.parse(canonical_bytes({
            'schema_version': 'KQ_DSV_DESKTOP/1',
            'grant_id': 'grant-multi-conv-1',
            'account_fingerprint': '1' * 16,
            'ledger_path': str((self.root / 'ledger.db').resolve()),
            'contracts': list(contracts),
            'trading_day': DAY,
            'trading_days': [DAY],
            'resume_entries_on_day_change': False,
            'not_before_utc': f'{DAY}T00:00:00Z',
            'not_after_utc': f'{DAY}T08:00:00Z',
            'max_order_quantity': 10,
            'daily_targets_per_contract': 4,
            'risk_budget': '100000',
            'profile_hash': prof.content_hash,
            'calendar_hash': calendar.content_hash,
            'authorization_reference': 'DESKTOP_CONFIRM:' + 'c' * 64,
        }))
        inserted = []
        cancelled = []
        kline_calls = []

        def insert_order(**kwargs):
            inserted.append(kwargs)
            oid = kwargs['order_id']
            exch, inst = kwargs['symbol'].split('.')
            orders[oid] = SimpleNamespace(
                order_id=oid, exchange_id=exch, instrument_id=inst,
                direction=kwargs['direction'], offset=kwargs['offset'],
                volume_orign=kwargs['volume'], limit_price=kwargs['limit_price'],
                volume_left=kwargs['volume'], status='ALIVE',
                insert_date_time=int(datetime(2026, 11, 13, 1, 10, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000,
                is_error=False,
            )
            return orders[oid]

        def cancel_order(order_id, account=None):
            cancelled.append(order_id)
            if order_id in orders:
                orders[order_id].status = 'FINISHED'
                orders[order_id].volume_left = 0

        def get_kline_serial(code, interval, data_length=500):
            kline_calls.append((code, interval, data_length))
            return serials[code]

        api = SimpleNamespace(
            get_quote=lambda code: quotes[code],
            get_kline_serial=get_kline_serial,
            get_trading_calendar=lambda *_args: [{'date': datetime(2026, 11, 13), 'trading': True}],
            wait_update=lambda deadline=None: True,
            get_order=lambda account=None: orders,
            get_trade=lambda account=None: trades,
            get_account=lambda account=None: SimpleNamespace(
                balance=300000.0, available=200000.0, margin=5000.0, frozen_margin=0.0, risk_ratio=0.1,
            ),
            get_position=lambda code=None, account=None: positions if code is None else positions[code],
            insert_order=insert_order,
            cancel_order=cancel_order,
            is_serial_ready=is_serial_ready or (lambda _s: True),
        )
        ticks = [0]

        def clock_fn():
            sec = ticks[0]
            ticks[0] += 1
            return (datetime(2026, 11, 13, 1, 10, 0, tzinfo=timezone.utc) + timedelta(seconds=sec),
                    1000 + sec * 1000)

        connection = SimpleNamespace(
            grant=grant, api=api, account=account, broker_connected=True, read_only=False,
            source_epoch=1, complete=lambda: True, poll_updates=lambda _wait: True, close=lambda: None,
        )
        adapter = DsvSdkAdapter(
            api, account, account_key=account_key, profile=prof, calendar=calendar,
            sdk_version=SDK_VERSION, clock=clock_fn, _connection=connection, owner_mode='STANDALONE',
        )

        class _TestAccountLock(AccountLock):
            def __init__(self, key):
                self.account_key = key
                self._handle = object()
                self.owner_thread = get_ident()

            def matches(self, key):
                return self.account_key == key and self.owner_thread == get_ident()

        class _TestRuntimeLock(RuntimeLock):
            def __init__(self):
                self._handle = object()
                self.owner_thread = get_ident()

            def matches(self):
                return self.owner_thread == get_ident()

        lock = _TestAccountLock(account_key)
        rt_lock = _TestRuntimeLock()
        binding = StandaloneOwnerBinding('boot-multi-1', account_key, 'TQKQ', rt_lock, lock)
        session = DsvSession(
            self.root / 'multi-journal.sqlite', account_key=account_key, provider='TQKQ',
            trading_day=DAY, profile=prof, port=adapter, _execution_lock=lock, _owner_binding=binding,
        )
        self.addCleanup(session.close)
        return adapter, session, prof, inserted, cancelled, kline_calls

    def test_long_night_session_uses_calendar_kline_length_without_tail_400_truncation(self):
        # 555-minute trading day: night 330 min (13:00..18:30Z) + day 225 min (01:00..04:45Z).
        # Entry occurs at the very first night bar (450+ bars ago) -> tail(400) would truncate it!
        night_open = datetime(2026, 11, 12, 13, 0, 0, tzinfo=timezone.utc)
        bars = []
        for idx in range(555):
            dt = night_open + timedelta(minutes=idx) if idx < 330 else (
                datetime(2026, 11, 13, 1, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=idx - 330)
            )
            ns = int(dt.timestamp()) * 1_000_000_000
            if idx == 0:
                bars.append({'datetime': ns, 'open': 7505.0, 'high': 7510.0, 'low': 7500.0, 'close': 7508.0})
            elif idx == 1:
                bars.append({'datetime': ns, 'open': 7508.0, 'high': 7544.0, 'low': 7507.0, 'close': 7541.0})
            else:
                bars.append({'datetime': ns, 'open': 7540.0, 'high': 7545.0, 'low': 7535.0, 'close': 7540.0})
        t_fill = int((night_open + timedelta(minutes=1, seconds=10)).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '11:30:00'], ['13:30:00', '14:45:00']], 'night': [['21:00:00', '02:30:00']]},
                datetime='2026-11-13 09:10:00.000000', last_price=7540.0, highest=7545.0, lowest=7500.0,
                bid_price1=7539.0, ask_price1=7541.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(
                pos_long=5, pos_short=0, pos_long_today=5, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=30000.0,
            ),
        }
        trades = {
            't-night': SimpleNamespace(
                trade_id='t-night', order_id='o-night', exchange_id='SHFE', instrument_id='ag2702',
                direction='BUY', offset='OPEN', volume=5, price=7540.0, trade_date_time=t_fill,
            ),
        }
        extra_sessions = {
            'SHFE.ag2702': [
                {'session_id': f'{DAY}-night-0', 'trading_day': DAY, 'open_utc': '2026-11-12T13:00:00Z',
                 'close_utc': '2026-11-12T18:30:00Z', 'is_opening_session': True, 'force_close_at_end': False},
                {'session_id': f'{DAY}-day-0', 'trading_day': DAY, 'open_utc': f'{DAY}T01:00:00Z',
                 'close_utc': f'{DAY}T04:45:00Z', 'is_opening_session': False, 'force_close_at_end': True},
            ],
        }
        adapter, session, _prof, _inserted, _cancelled, kline_calls = self._build_multi_sdk_harness(
            contracts=['SHFE.ag2702'], quotes=quotes, positions=positions, orders={}, trades=trades,
            serials={'SHFE.ag2702': _make_serial(bars)}, extra_sessions=extra_sessions,
        )
        self.assertGreaterEqual(kline_calls[0][2], 555 + 180)
        adapter.step(session, trading_day=DAY, complete=True)
        snap = session.snapshot()
        self.assertEqual(snap['startup_recovery']['SHFE.ag2702']['status'], 'PROVED')
        self.assertEqual(snap['startup_inference']['SHFE.ag2702']['target_long'], 5)

    def test_late_kline_serial_ready_isolated_pending_does_not_flatten_or_cancel_ext_and_recovers(self):
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        t_fill = int(datetime(2026, 11, 13, 1, 8, 10, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=7550.0, highest=7560.0, lowest=7500.0,
                bid_price1=7549.0, ask_price1=7551.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
            'DCE.p2701': SimpleNamespace(
                instrument_id='DCE.p2701', expired=False, ins_class='FUTURE', volume_multiple=10,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=1060.0, highest=1060.0, lowest=1020.0,
                bid_price1=1059.0, ask_price1=1060.0, price_tick=1.0, lower_limit=900.0, upper_limit=1200.0, margin=1000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(pos_long=5, pos_short=0, pos_long_today=5, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=30000.0),
            'DCE.p2701': SimpleNamespace(pos_long=0, pos_short=0, pos_long_today=0, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=0.0),
        }
        orders = {
            'ext-ag-1': SimpleNamespace(
                order_id='ext-ag-1', exchange_id='SHFE', instrument_id='ag2702',
                direction='SELL', offset='CLOSETODAY', volume_orign=1, volume_left=1,
                limit_price=7590.0, status='ALIVE', insert_date_time=t_fill, is_error=False,
            ),
        }
        trades = {
            't-ag': SimpleNamespace(
                trade_id='t-ag', order_id='o-ag', exchange_id='SHFE', instrument_id='ag2702',
                direction='BUY', offset='OPEN', volume=5, price=7540.0, trade_date_time=t_fill,
            ),
        }
        ag_serial = _make_serial([
            {'datetime': t0, 'open': 7505.0, 'high': 7520.0, 'low': 7500.0, 'close': 7515.0},
            {'datetime': t0 + 180_000_000_000, 'open': 7515.0, 'high': 7544.0, 'low': 7512.0, 'close': 7542.0},
        ])
        p_serial = _make_serial([
            {'datetime': t0, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0},
        ])
        ready_state = {'ag': False}
        adapter, session, _prof, inserted, cancelled, _kline_calls = self._build_multi_sdk_harness(
            contracts=['SHFE.ag2702', 'DCE.p2701'], quotes=quotes, positions=positions,
            orders=orders, trades=trades, serials={'SHFE.ag2702': ag_serial, 'DCE.p2701': p_serial},
            is_serial_ready=lambda s: ready_state['ag'] if s is ag_serial else True,
        )
        adapter.step(session, trading_day=DAY, complete=True)
        snap1 = session.snapshot()
        self.assertEqual(snap1['startup_recovery']['SHFE.ag2702']['status'], 'EVIDENCE_PENDING')
        self.assertEqual(snap1['startup_recovery']['SHFE.ag2702']['pending_reasons'], ['KLINE_NOT_READY'])
        self.assertEqual(snap1['startup_recovery']['DCE.p2701']['status'], 'PROVED')
        self.assertFalse(snap1['startup_inferred'])

        # ARM while ag2702 is EVIDENCE_PENDING:
        # - ag2702 MUST NOT flatten or cancel customer external order ext-ag-1!
        # - Healthy DCE.p2701 CAN still open normally!
        session.command({'id': 'cmd-arm-1', 'action': 'START'})
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:01.000000'
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:01.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(cancelled, [])
        self.assertFalse(any(o['symbol'] == 'SHFE.ag2702' for o in inserted))
        self.assertTrue(any(o['symbol'] == 'DCE.p2701' and o['offset'] == 'OPEN' for o in inserted))
        snap2 = session.snapshot()
        self.assertEqual(snap2['convergence_status']['SHFE.ag2702']['status'], 'DEFERRED_STARTUP_EVIDENCE_PENDING')

        # Now ag2702 K-line serial becomes ready -> recovers to PROVED (5 lots) even though ARM is active,
        # without ever touching healthy DCE.p2701's live position!
        ready_state['ag'] = True
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:02.000000'
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:02.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        snap3 = session.snapshot()
        self.assertEqual(snap3['startup_recovery']['SHFE.ag2702']['status'], 'PROVED')
        self.assertEqual(snap3['symbols']['SHFE.ag2702']['position']['owned'], 5)
        self.assertTrue(snap3['startup_inferred'])

    def test_pending_shared_risk_accounting_in_opening_limit_and_open_symbols(self):
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=7550.0, highest=7560.0, lowest=7500.0,
                bid_price1=7549.0, ask_price1=7551.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
            'DCE.p2701': SimpleNamespace(
                instrument_id='DCE.p2701', expired=False, ins_class='FUTURE', volume_multiple=10,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=1060.0, highest=1060.0, lowest=1020.0,
                bid_price1=1059.0, ask_price1=1060.0, price_tick=1.0, lower_limit=900.0, upper_limit=1200.0, margin=1000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(pos_long=5, pos_short=0, pos_long_today=5, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=30000.0),
            'DCE.p2701': SimpleNamespace(pos_long=0, pos_short=0, pos_long_today=0, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=0.0),
        }
        serials = {
            'SHFE.ag2702': _make_serial([]),
            'DCE.p2701': _make_serial([{'datetime': t0, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0}]),
        }
        adapter, session, _prof, inserted, _cancelled, _kline_calls = self._build_multi_sdk_harness(
            contracts=['SHFE.ag2702', 'DCE.p2701'], quotes=quotes, positions=positions,
            orders={}, trades={}, serials=serials,
            is_serial_ready=lambda s: s is not serials['SHFE.ag2702'],
            max_symbols_enabled=True, max_symbols_on=1,
        )
        adapter.step(session, trading_day=DAY, complete=True)
        snap = session.snapshot()
        # Verify opening_limit() deducts ag2702's pending broker holding risk (30 * 15 * 5 = 2250).
        mkt_p = adapter.dispatch_market['DCE.p2701'] | {
            'tick': {'last': '1062', 'native_time': f'{DAY}T01:10:00Z'},
        }
        adapter.grant.value['risk_budget']  # 100000
        res_limit = adapter.opening_limit(
            snap, dict(mkt_p), _prof.to_record()['settings']['symbols'][1], datetime(2026, 11, 13, 1, 10, tzinfo=timezone.utc),
        )
        self.assertIsNone(res_limit)
        # If risk_budget were 2250, ag2702 consumes all 2250 -> DCE.p2701 gets SCOPE_QUANTITY_LIMIT.
        old_grant = adapter.grant
        adapter.grant = DsvSimulationGrant.parse(canonical_bytes(dict(old_grant.value, risk_budget='2250')))
        try:
            self.assertEqual(
                adapter.opening_limit(
                    snap, dict(mkt_p), _prof.to_record()['settings']['symbols'][1], datetime(2026, 11, 13, 1, 10, tzinfo=timezone.utc),
                ),
                'SCOPE_QUANTITY_LIMIT',
            )
            # position_known=False on pending contract fails closed with SCOPE_RISK_UNPROVED.
            bad_all = dict(adapter.dispatch_market)
            bad_all['SHFE.ag2702'] = dict(bad_all['SHFE.ag2702'], position_known=False)
            self.assertEqual(
                adapter.opening_limit(
                    snap, dict(mkt_p), _prof.to_record()['settings']['symbols'][1],
                    datetime(2026, 11, 13, 1, 10, tzinfo=timezone.utc), all_markets=bad_all,
                ),
                'SCOPE_RISK_UNPROVED',
            )
        finally:
            adapter.grant = old_grant

        # With max_symbols_on=1, ag2702 holding real 5-lot pending position blocks DCE.p2701 from opening a 2nd symbol.
        session.command({'id': 'cmd-arm-risk', 'action': 'START'})
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:01.000000'
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:01.000000'
        receipt = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(inserted, [])
        p_reasons = [d['reason'] for d in receipt['decisions'] if d.get('contract_id') == 'DCE.p2701']
        self.assertIn('ACTIVE_SYMBOL_LIMIT', p_reasons)

    def test_dispose_startup_pending_manual_close_and_authorize_convergence_keep_unconfirmed_evidence(self):
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=7550.0, highest=7560.0, lowest=7500.0,
                bid_price1=7549.0, ask_price1=7551.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(pos_long=4, pos_short=2, pos_long_today=4, pos_long_his=0, pos_short_today=2, pos_short_his=0, margin=36000.0),
        }
        trades = {
            't-zero': SimpleNamespace(
                trade_id='t-zero', order_id='o-zero', exchange_id='SHFE', instrument_id='ag2702',
                direction='BUY', offset='OPEN', volume=4, price=7540.0, trade_date_time=0,
            ),
        }
        ag_serial = _make_serial([{'datetime': t0, 'open': 7505.0, 'high': 7520.0, 'low': 7500.0, 'close': 7515.0}])
        adapter, session, _prof, inserted, _cancelled, _kline_calls = self._build_multi_sdk_harness(
            contracts=['SHFE.ag2702'], quotes=quotes, positions=positions,
            orders={}, trades=trades, serials={'SHFE.ag2702': ag_serial},
        )
        adapter.step(session, trading_day=DAY, complete=True)
        snap = session.snapshot()
        self.assertEqual(snap['startup_recovery']['SHFE.ag2702']['status'], 'EVIDENCE_PENDING')

        # 1. Idle skip works when permanent pending facts haven't changed, and wakes when timestamp backfills.
        sample = SimpleNamespace(monotonic=adapter._last_committed_round_mono_ns + 100_000_000)
        self.assertTrue(adapter._can_skip_idle_round(snap, sample, DAY, updated=False, timers=(), day_held=False))
        trades['t-zero'].trade_date_time = t0
        self.assertFalse(adapter._can_skip_idle_round(snap, sample, DAY, updated=False, timers=(), day_held=False))
        trades['t-zero'].trade_date_time = 0

        # 2. REFRESH_STARTUP_EVIDENCE bumps refresh seq and re-collects without arming.
        ref_receipt = adapter.command(session, {
            'id': 'cmd-refresh-1', 'action': 'REFRESH_STARTUP_EVIDENCE', 'contract_ids': ['SHFE.ag2702'],
        })
        self.assertEqual(ref_receipt['decisions'][0]['reason'], 'STARTUP_EVIDENCE_REFRESHED')
        self.assertFalse(session.snapshot()['running'])

        # 3. MANUAL_CLOSE on LONG while DISARMED places bounded reduce-only CLOSETODAY without clearing unconfirmed evidence.
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:01.000000'
        disp_receipt = adapter.command(session, {
            'id': 'cmd-dispose-manual',
            'action': 'DISPOSE_STARTUP_PENDING_POSITION',
            'contract_id': 'SHFE.ag2702',
            'mode': 'MANUAL_CLOSE',
            'side': 'LONG',
            'expected_long_qty': 4,
            'expected_short_qty': 2,
            'quantity': 4,
            'price_mode': '对手价',
            'operator_confirmed': True,
        })
        self.assertEqual(disp_receipt['decisions'][0]['reason'], 'STARTUP_PENDING_POSITION_DISPOSED')
        self.assertTrue(any(
            o['direction'] == 'SELL' and o['offset'] == 'CLOSETODAY' and o['volume'] == 4 and o['limit_price'] == 7549.0
            for o in inserted
        ))
        # Must NOT touch SHORT side or restore auto-open authority!
        self.assertFalse(any(o['direction'] == 'BUY' for o in inserted))
        snap_after_manual = session.snapshot()
        self.assertEqual(snap_after_manual['startup_recovery']['SHFE.ag2702']['status'], 'EVIDENCE_PENDING')
        self.assertEqual(snap_after_manual['startup_recovery']['SHFE.ag2702']['unconfirmed_trade_count'], 1)
        self.assertFalse(snap_after_manual['running'])

        # 4. AUTHORIZE_CONVERGENCE on SHORT -> only flattens SHORT after ARMED, still keeps EVIDENCE_PENDING & blocks new opens.
        positions['SHFE.ag2702'].pos_long = 0
        positions['SHFE.ag2702'].pos_long_today = 0
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:02.000000'
        adapter.command(session, {
            'id': 'cmd-dispose-auth',
            'action': 'DISPOSE_STARTUP_PENDING_POSITION',
            'contract_id': 'SHFE.ag2702',
            'mode': 'AUTHORIZE_CONVERGENCE',
            'side': 'SHORT',
            'expected_long_qty': 0,
            'expected_short_qty': 2,
            'operator_confirmed': True,
        })
        session.command({'id': 'cmd-arm-after', 'action': 'START'})
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:03.000000'
        step_res = adapter.step(session, trading_day=DAY, complete=True)
        self.assertTrue(any(
            o['direction'] == 'BUY' and o['offset'] == 'CLOSETODAY' and o['volume'] == 2
            for o in inserted
        ))
        self.assertIn('STARTUP_EVIDENCE_PENDING', [d.get('reason') for d in step_res['decisions']])
        self.assertEqual(session.snapshot()['startup_recovery']['SHFE.ag2702']['unconfirmed_trade_count'], 1)

    def test_hot_add_rejects_in_flight_convergence_and_roll_day_clears_stale_startup_metadata(self):
        from online_trader.errors import TraderError

        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'DCE.p2701': SimpleNamespace(
                instrument_id='DCE.p2701', expired=False, ins_class='FUTURE', volume_multiple=10,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=1050.0, highest=1060.0, lowest=1020.0,
                bid_price1=1049.0, ask_price1=1051.0, price_tick=1.0, lower_limit=900.0, upper_limit=1200.0, margin=1000.0,
            ),
        }
        positions = {
            'DCE.p2701': SimpleNamespace(pos_long=0, pos_short=0, pos_long_today=0, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=0.0),
        }
        adapter, session, prof, _inserted, _cancelled, _kline_calls = self._build_multi_sdk_harness(
            contracts=['DCE.p2701'], quotes=quotes, positions=positions, orders={}, trades={},
            serials={'DCE.p2701': _make_serial([{'datetime': t0, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0}])},
        )
        adapter.step(session, trading_day=DAY, complete=True)
        # Simulate an active unconfigured convergence order on DCE.m2701 -> hot-add SAVE_PARAMETERS must reject!
        session._state['orders']['conv-m-1'] = {
            'child_order_id': 'conv-m-1', 'contract_id': 'DCE.m2701', 'effect': 'REDUCE',
            'convergence_order': True, 'terminal_confirmed': False, 'send_state': 'NATIVE_SEEN',
            'broker_state': 'ALIVE', 'cancel_status': None, 'original_qty': 2, 'filled_qty': 0,
            'reported_fill_qty': 0,
        }
        new_rec = prof.to_record()
        new_rec['settings']['symbols'].append(new_rec['settings']['symbols'][0] | {'code': 'DCE.m2701', 'name': 'DCE.m2701'})
        with self.assertRaises(TraderError) as ctx:
            session.check_parameter_save({'id': 'save-1', 'action': 'SAVE_PARAMETERS', 'profile': new_rec})
        self.assertEqual(ctx.exception.code, 'E_SCOPE')

        # Clear stale startup metadata on _roll_day for flat contracts.
        session._state['orders'].pop('conv-m-1', None)
        self.assertIn('DCE.p2701', session._state['startup_recovery'])
        session._roll_day(session._state, '2026-11-16')
        self.assertNotIn('DCE.p2701', session._state['startup_recovery'])
        self.assertFalse(session._state['startup_inferred'])

    def test_manual_close_pending_obeys_rejection_backoff_and_structural_cap(self):
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=7550.0, highest=7560.0, lowest=7500.0,
                bid_price1=7549.0, ask_price1=7551.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(
                pos_long=4, pos_short=0, pos_long_today=4, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=24000.0,
            ),
        }
        trades = {
            't-zero': SimpleNamespace(
                trade_id='t-zero', order_id='o-zero', exchange_id='SHFE', instrument_id='ag2702',
                direction='BUY', offset='OPEN', volume=4, price=7540.0, trade_date_time=0,
            ),
        }
        ag_serial = _make_serial([{'datetime': t0, 'open': 7505.0, 'high': 7520.0, 'low': 7500.0, 'close': 7515.0}])
        adapter, session, _prof, inserted, _cancelled, _kline_calls = self._build_multi_sdk_harness(
            contracts=['SHFE.ag2702'], quotes=quotes, positions=positions,
            orders={}, trades=trades, serials={'SHFE.ag2702': ag_serial},
        )
        orders_book = adapter.api.get_order()
        adapter.step(session, trading_day=DAY, complete=True)

        # Submit MANUAL_CLOSE on LONG while DISARMED -> dispatches 1st manual close order.
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:01.000000'
        adapter.command(session, {
            'id': 'cmd-manual-backoff',
            'action': 'DISPOSE_STARTUP_PENDING_POSITION',
            'contract_id': 'SHFE.ag2702',
            'mode': 'MANUAL_CLOSE',
            'side': 'LONG',
            'expected_long_qty': 4,
            'expected_short_qty': 0,
            'quantity': 4,
            'price_mode': '对手价',
            'operator_confirmed': True,
        })
        self.assertEqual(len(inserted), 1)
        oid1 = inserted[0]['order_id']
        orders_book[oid1].status = 'FINISHED'
        orders_book[oid1].is_error = True
        orders_book[oid1].last_msg = '平仓量超过持仓'
        orders_book[oid1].volume_left = 4

        # Step 1: marks oid1 failed (STRUCTURAL) and hits 1s retry backoff, or sends 2nd after clock advances >=1s.
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:03.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        # Ensure we fail 2nd structural attempt as well if sent.
        if len(inserted) == 1:
            quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:05.000000'
            adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(inserted), 2)
        oid2 = inserted[1]['order_id']
        orders_book[oid2].status = 'FINISHED'
        orders_book[oid2].is_error = True
        orders_book[oid2].last_msg = '平仓量超过持仓'
        orders_book[oid2].volume_left = 4

        # Step 2: 2nd structural failure reaches cap=2 -> must stop resending!
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:07.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:09.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(inserted), 2)

        # Also verify sub-second TRANSIENT backoff directly via controller helper.
        snap = session.snapshot()
        for oid, ord_row in list(snap['orders'].items()):
            if ord_row.get('convergence_order'):
                snap['orders'].pop(oid)
        snap['orders']['trans-1'] = {
            'child_order_id': 'trans-1',
            'contract_id': 'SHFE.ag2702',
            'convergence_order': True,
            'convergence_side': 'LONG',
            'order_source': 'MANUAL_PENDING_CLOSE',
            'native_trading_day': DAY,
            'send_state': 'NATIVE_SEEN',
            'broker_state': 'REJECTED',
            'terminal_confirmed': True,
            'filled_qty': 0,
            'reported_fill_qty': 0,
            'original_qty': 4,
            'broker_rejection_category': 'TRANSIENT',
            'broker_rejection_detail': 'BROKER_BUSY',
            'convergence_failure_at': '1000.0',
        }
        snap['orders']['trans-2'] = dict(snap['orders']['trans-1'], child_order_id='trans-2', convergence_failure_at='1001.0')
        mkt = dict(adapter.dispatch_market['SHFE.ag2702'], ticks=[{'last': '7550', 'bid1': '7549', 'ask1': '7551', 'tick_size': '1', 'lower_limit': '7000', 'upper_limit': '8000', 'native_time': f'{DAY}T01:10:10Z'}])
        perm = {'can_close': True, 'can_cancel': True, 'continuous_matching': True, 'market_phase': 'CONTINUOUS'}
        res_wait = session._controller._plan_pending_manual_close_for_contract(
            snap, 'SHFE.ag2702', mkt, perm, {}, 1001.5, 1001.5,
        )
        self.assertIsNotNone(res_wait)
        self.assertEqual(res_wait[0], [])
        self.assertEqual(res_wait[1]['status'], 'DEFERRED_TRANSIENT_RETRY_BACKOFF')
        self.assertEqual(res_wait[1]['wait_reason'], 'BROKER_BUSY')

    def test_dispose_startup_pending_opposite_sides_do_not_overwrite_each_other(self):
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=7550.0, highest=7560.0, lowest=7500.0,
                bid_price1=7549.0, ask_price1=7551.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
            'DCE.p2701': SimpleNamespace(
                instrument_id='DCE.p2701', expired=False, ins_class='FUTURE', volume_multiple=10,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=1060.0, highest=1060.0, lowest=1020.0,
                bid_price1=1059.0, ask_price1=1060.0, price_tick=1.0, lower_limit=900.0, upper_limit=1200.0, margin=1000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(
                pos_long=4, pos_short=2, pos_long_today=4, pos_long_his=0, pos_short_today=2, pos_short_his=0, margin=36000.0,
            ),
            'DCE.p2701': SimpleNamespace(
                pos_long=3, pos_short=2, pos_long_today=3, pos_long_his=0, pos_short_today=2, pos_short_his=0, margin=5000.0,
            ),
        }
        trades = {
            't-ag-zero': SimpleNamespace(
                trade_id='t-ag-zero', order_id='o-ag-zero', exchange_id='SHFE', instrument_id='ag2702',
                direction='BUY', offset='OPEN', volume=4, price=7540.0, trade_date_time=0,
            ),
            't-p-zero': SimpleNamespace(
                trade_id='t-p-zero', order_id='o-p-zero', exchange_id='DCE', instrument_id='p2701',
                direction='BUY', offset='OPEN', volume=3, price=1050.0, trade_date_time=0,
            ),
        }
        serials = {
            'SHFE.ag2702': _make_serial([{'datetime': t0, 'open': 7505.0, 'high': 7520.0, 'low': 7500.0, 'close': 7515.0}]),
            'DCE.p2701': _make_serial([{'datetime': t0, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0}]),
        }
        adapter, session, _prof, inserted, cancelled, _kline_calls = self._build_multi_sdk_harness(
            contracts=['SHFE.ag2702', 'DCE.p2701'], quotes=quotes, positions=positions,
            orders={}, trades=trades, serials=serials,
        )
        adapter.step(session, trading_day=DAY, complete=True)

        # 1. Sequential MANUAL_CLOSE on LONG then SHORT for SHFE.ag2702 keeps both sides & orders intact.
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:01.000000'
        adapter.command(session, {
            'id': 'cmd-manual-long',
            'action': 'DISPOSE_STARTUP_PENDING_POSITION',
            'contract_id': 'SHFE.ag2702',
            'mode': 'MANUAL_CLOSE',
            'side': 'LONG',
            'expected_long_qty': 4,
            'expected_short_qty': 2,
            'quantity': 4,
            'price_mode': '排队价',
            'operator_confirmed': True,
        })
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:02.000000'
        adapter.command(session, {
            'id': 'cmd-manual-short',
            'action': 'DISPOSE_STARTUP_PENDING_POSITION',
            'contract_id': 'SHFE.ag2702',
            'mode': 'MANUAL_CLOSE',
            'side': 'SHORT',
            'expected_long_qty': 4,
            'expected_short_qty': 2,
            'quantity': 2,
            'price_mode': '排队价',
            'operator_confirmed': True,
        })
        self.assertEqual(cancelled, [])
        ag_sends = [o for o in inserted if o['symbol'] == 'SHFE.ag2702']
        self.assertEqual({(o['direction'], o['volume']) for o in ag_sends}, {('SELL', 4), ('BUY', 2)})
        ag_rec = session.snapshot()['startup_recovery']['SHFE.ag2702']
        self.assertEqual(set(ag_rec['manual_close_requests']), {'LONG', 'SHORT'})

        # 2. Sequential AUTHORIZE_CONVERGENCE on LONG then SHORT for DCE.p2701 retains both sides when ARMED.
        adapter.command(session, {
            'id': 'cmd-auth-long',
            'action': 'DISPOSE_STARTUP_PENDING_POSITION',
            'contract_id': 'DCE.p2701',
            'mode': 'AUTHORIZE_CONVERGENCE',
            'side': 'LONG',
            'expected_long_qty': 3,
            'expected_short_qty': 2,
            'operator_confirmed': True,
        })
        adapter.command(session, {
            'id': 'cmd-auth-short',
            'action': 'DISPOSE_STARTUP_PENDING_POSITION',
            'contract_id': 'DCE.p2701',
            'mode': 'AUTHORIZE_CONVERGENCE',
            'side': 'SHORT',
            'expected_long_qty': 3,
            'expected_short_qty': 2,
            'operator_confirmed': True,
        })
        p_rec = session.snapshot()['startup_recovery']['DCE.p2701']
        self.assertEqual(set(p_rec['authorized_convergence_requests']), {'LONG', 'SHORT'})

        session.command({'id': 'cmd-arm-both', 'action': 'START'})
        quotes['SHFE.ag2702'].datetime = '2026-11-13 09:10:03.000000'
        quotes['DCE.p2701'].datetime = '2026-11-13 09:10:03.000000'
        adapter.step(session, trading_day=DAY, complete=True)
        p_sends = [o for o in inserted if o['symbol'] == 'DCE.p2701']
        self.assertEqual({(o['direction'], o['volume']) for o in p_sends}, {('SELL', 3), ('BUY', 2)})
        self.assertEqual(cancelled, [])

    def test_roll_day_resets_clean_prior_position_and_flat_active_boot_for_intraday_flattening(self):
        from online_trader.scheduling.clock import ClockSample
        t0 = int(datetime(2026, 11, 13, 1, 5, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        quotes = {
            'SHFE.ag2702': SimpleNamespace(
                instrument_id='SHFE.ag2702', expired=False, ins_class='FUTURE', volume_multiple=15,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=7550.0, highest=7560.0, lowest=7500.0,
                bid_price1=7549.0, ask_price1=7551.0, price_tick=1.0, lower_limit=7000.0, upper_limit=8000.0, margin=6000.0,
            ),
            'DCE.p2701': SimpleNamespace(
                instrument_id='DCE.p2701', expired=False, ins_class='FUTURE', volume_multiple=10,
                trading_time={'day': [['09:00:00', '10:15:00']], 'night': []},
                datetime='2026-11-13 09:10:00.000000', last_price=1050.0, highest=1060.0, lowest=1020.0,
                bid_price1=1049.0, ask_price1=1051.0, price_tick=1.0, lower_limit=900.0, upper_limit=1200.0, margin=1000.0,
            ),
        }
        positions = {
            'SHFE.ag2702': SimpleNamespace(
                pos_long=0, pos_short=0, pos_long_today=0, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=0.0,
            ),
            'DCE.p2701': SimpleNamespace(
                pos_long=0, pos_short=0, pos_long_today=0, pos_long_his=0, pos_short_today=0, pos_short_his=0, margin=0.0,
            ),
        }
        serials = {
            'SHFE.ag2702': _make_serial([{'datetime': t0, 'open': 7505.0, 'high': 7520.0, 'low': 7500.0, 'close': 7515.0}]),
            'DCE.p2701': _make_serial([{'datetime': t0, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0}]),
        }
        day2 = '2026-11-14'
        extra_sessions = {
            cid: [
                {'session_id': f'{DAY}-day-0', 'trading_day': DAY, 'open_utc': f'{DAY}T01:00:00Z',
                 'close_utc': f'{DAY}T02:15:00Z', 'is_opening_session': True, 'force_close_at_end': True},
                {'session_id': f'{day2}-day-0', 'trading_day': day2, 'open_utc': f'{day2}T01:00:00Z',
                 'close_utc': f'{day2}T02:15:00Z', 'is_opening_session': True, 'force_close_at_end': True},
            ]
            for cid in ('SHFE.ag2702', 'DCE.p2701')
        }
        ready_map = {'SHFE.ag2702': True, 'DCE.p2701': True}
        adapter, session, prof, inserted, _cancelled, _kline_calls = self._build_multi_sdk_harness(
            contracts=['SHFE.ag2702', 'DCE.p2701'], quotes=quotes, positions=positions,
            orders={}, trades={}, serials=serials, extra_sessions=extra_sessions,
            is_serial_ready=lambda s: ready_map['SHFE.ag2702'] if s is serials['SHFE.ag2702'] else ready_map['DCE.p2701'],
        )
        cal_rec = adapter.calendar.to_record()
        cal_rec['coverage_to_utc'] = f'{day2}T08:00:01Z'
        adapter.calendar = TradingCalendar.from_record(cal_rec)
        adapter.periods = {row['contract_id']: row['sessions'] for row in cal_rec['contracts']}
        adapter.trading_days = [DAY, day2]
        day2_grant = DsvSimulationGrant.parse(canonical_bytes(dict(
            adapter.grant.value,
            trading_day=day2,
            trading_days=[day2],
            not_after_utc=f'{day2}T08:00:00Z',
            calendar_hash=adapter.calendar.content_hash,
        )))
        day1_grant = DsvSimulationGrant.parse(canonical_bytes(dict(
            adapter.grant.value,
            calendar_hash=adapter.calendar.content_hash,
        )))
        adapter.grant = day1_grant
        adapter.connection.grant = day1_grant
        adapter.step(session, trading_day=DAY, complete=True)
        session.command({'id': 'cmd-arm-d1', 'action': 'START'})

        # Simulate Day 1 held strategy position on SHFE.ag2702 and flat ACTIVE_IN_BOOT on DCE.p2701 with resolved order.
        session._state['symbols']['SHFE.ag2702']['position'] = {
            'id': 'pos-ag-day1', 'target_id': 'tgt-ag-1', 'target_revision': 1,
            'contract_id': 'SHFE.ag2702', 'direction': 'LONG', 'quantity': 5, 'owned': 5,
            'entry_filled': 5, 'legacy_owned': 5, 'entry_notional': '37700',
            'theory': '7540', 'stop': '20', 'profit': '40', 'mode': 'ACTIVE',
            'exit_target': None, 'entry_stopped': False, 'preserve_open_on_stop': True,
            'children': ['ord-ag-open-d1'], 'fills': [], 'open_day': DAY, 'activated_in_boot': True,
        }
        session._state['orders']['ord-ag-open-d1'] = {
            'child_order_id': 'ord-ag-open-d1', 'contract_id': 'SHFE.ag2702',
            'effect': 'OPEN', 'direction': 'BUY', 'native_offset': 'OPEN', 'native_trading_day': DAY,
            'send_state': 'NATIVE_SEEN', 'broker_state': 'FINISHED', 'terminal_confirmed': True,
            'original_qty': 5, 'filled_qty': 5, 'reported_fill_qty': 5,
        }
        session._state['orders']['ord-p-open-d1'] = {
            'child_order_id': 'ord-p-open-d1', 'contract_id': 'DCE.p2701',
            'effect': 'OPEN', 'direction': 'BUY', 'native_offset': 'OPEN', 'native_trading_day': DAY,
            'send_state': 'NATIVE_SEEN', 'broker_state': 'CANCELLED', 'terminal_confirmed': True,
            'original_qty': 3, 'filled_qty': 0, 'reported_fill_qty': 0,
        }
        session._state['startup_recovery']['SHFE.ag2702']['locked_by_boot'] = True
        session._state['startup_recovery']['SHFE.ag2702']['lifecycle_state'] = 'ACTIVE_IN_BOOT'
        session._state['startup_recovery']['DCE.p2701']['locked_by_boot'] = True
        session._state['startup_recovery']['DCE.p2701']['lifecycle_state'] = 'ACTIVE_IN_BOOT'

        # Roll to Day 2 with 5 historical long lots on SHFE.ag2702 and missing Day 2 K-line on SHFE.ag2702.
        positions['SHFE.ag2702'].pos_long = 5
        positions['SHFE.ag2702'].pos_long_his = 5
        ready_map['SHFE.ag2702'] = False
        session._state['running'] = False
        session._roll_day(session._state, day2)
        snap_rolled = session.snapshot()
        self.assertIsNone(snap_rolled['symbols']['SHFE.ag2702']['position'])
        self.assertEqual(snap_rolled['startup_recovery'], {})
        self.assertFalse(snap_rolled['startup_inferred'])

        # Advance adapter clock to Day 2 09:10 BJT.
        adapter.grant = day2_grant
        adapter.connection.grant = day2_grant
        day2_ticks = [0]

        def day2_clock_fn():
            sec = day2_ticks[0]
            day2_ticks[0] += 1
            return (datetime(2026, 11, 14, 1, 10, 0, tzinfo=timezone.utc) + timedelta(seconds=sec),
                    86_410_000 + sec * 1000)

        adapter.clock = day2_clock_fn
        adapter._continuity.previous = ClockSample(
            f'{day2}T01:09:59Z', '86409000000000', adapter._continuity.previous.clock_epoch,
        )
        adapter._continuity.continuous_samples = 2
        quotes['SHFE.ag2702'].datetime = f'{day2} 09:10:01.000000'
        quotes['DCE.p2701'].datetime = f'{day2} 09:10:01.000000'
        adapter.synchronized = False
        adapter.step(session, trading_day=day2, complete=True)
        snap_d2_disarmed = session.snapshot()
        # Even with Day 2 K-line unready, prior-day residual is UNPROVED (target 0), not EVIDENCE_PENDING, and stays DISARMED.
        self.assertEqual(snap_d2_disarmed['startup_recovery']['SHFE.ag2702']['status'], 'UNPROVED')
        self.assertEqual(snap_d2_disarmed['startup_recovery']['SHFE.ag2702']['reason'], 'UNPROVED_OVERNIGHT_POSITION')
        self.assertEqual(snap_d2_disarmed['startup_inference']['SHFE.ag2702']['target_long'], 0)
        self.assertEqual(snap_d2_disarmed['startup_recovery']['DCE.p2701']['status'], 'PROVED')
        self.assertEqual(snap_d2_disarmed['startup_recovery']['DCE.p2701']['lifecycle_state'], 'RECOVERED')
        self.assertEqual(inserted, [])

        # ARM on Day 2 -> flattens the 5 residual historical lots via CLOSE.
        session.command({'id': 'cmd-arm-d2', 'action': 'START'})
        quotes['SHFE.ag2702'].datetime = f'{day2} 09:10:02.000000'
        quotes['DCE.p2701'].datetime = f'{day2} 09:10:02.000000'
        adapter.step(session, trading_day=day2, complete=True)
        ag_closes = [o for o in inserted if o['symbol'] == 'SHFE.ag2702']
        self.assertEqual(len(ag_closes), 1)
        self.assertEqual(ag_closes[0]['direction'], 'SELL')
        self.assertEqual(ag_closes[0]['offset'], 'CLOSE')
        self.assertEqual(ag_closes[0]['volume'], 5)


if __name__ == '__main__':
    unittest.main()
