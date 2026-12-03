"""Deterministic differential testing harness protecting M01/M02/M03 refactors (M05).

Records or compares canonical outputs of SDK fact conversion, order risk
derivation, close-budget accounting, and excess-cancellation planning under
fixed deterministic inputs. Any unintended behavior drift fails fast.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR
import hashlib
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / 'src'
for _entry in (str(ROOT), str(SRC_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from online_trader.dsv_runtime.controller import (
    CancelNotAttempted,
    ExplicitOrderController,
    SendNotAttempted,
)
from online_trader.dsv_runtime.execution_planner import plan_excess_cancellations
from online_trader.dsv_runtime.order_risk import order_risk
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter, _amount, _close_freezes
from online_trader.dsv_runtime.target_execution import close_budget, contract_pending_summary
from online_trader.dsv_storage.journal import Journal
from online_trader.scheduling.calendar import TradingCalendar

SCHEMA_VERSION = 'ONLINE_TRADER_DIFF_BASELINE/2'
_BEIJING = timezone(timedelta(hours=8))
_CHILD_UUID_RE = re.compile(r'child-[0-9a-f]{32}')


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n'


def _stub_calendar() -> TradingCalendar:
    return TradingCalendar.from_record({
        'schema_version': 'TRADING_CALENDAR/1',
        'calendar_id': 'diff-harness',
        'calendar_version': '2026-12-03',
        'complete': True,
        'coverage_from_utc': '2026-12-02T00:00:00Z',
        'coverage_to_utc': '2026-12-05T00:00:00Z',
        'contracts': [
            {
                'contract_id': 'SHFE.ag2702',
                'sessions': [
                    {
                        'session_id': 'ag-day-1',
                        'trading_day': '2026-12-03',
                        'open_utc': '2026-12-03T01:00:00Z',
                        'close_utc': '2026-12-03T02:15:00Z',
                        'is_opening_session': True,
                        'force_close_at_end': False,
                    },
                ],
            },
            {
                'contract_id': 'DCE.p2701',
                'sessions': [
                    {
                        'session_id': 'p-day-1',
                        'trading_day': '2026-12-03',
                        'open_utc': '2026-12-03T01:00:00Z',
                        'close_utc': '2026-12-03T02:15:00Z',
                        'is_opening_session': True,
                        'force_close_at_end': False,
                    },
                ],
            },
        ],
    })


def _make_stub_adapter() -> DsvSdkAdapter:
    adapter = object.__new__(DsvSdkAdapter)
    adapter.api = SimpleNamespace()
    adapter.quotes = {}
    adapter.account_key = 'DEV:diff-harness'
    adapter.provider = 'TQKQ'
    adapter.calendar = _stub_calendar()
    adapter.contracts = ('SHFE.ag2702', 'DCE.p2701')
    adapter.owner_mode = 'STANDALONE'
    adapter.grant = None
    adapter._local_returns = {'child-local'}
    adapter._legacy_native_orders = {}
    adapter._foreign_trades = None
    adapter._verified_order_facts = {}
    adapter._verified_trade_facts = {}
    adapter._broker_phase_overrides = {}
    adapter._unconfigured_calendars = {}
    adapter.minutes = {
        'SHFE.ag2702': SimpleNamespace(
            iloc=[{'datetime': 1796261400000000000, 'open': 7810.0}],
        ),
    }
    return adapter


def _collect_sdk_native_facts_snapshot() -> dict[str, Any]:
    adapter = _make_stub_adapter()
    pos = SimpleNamespace(
        volume_long_frozen=2,
        volume_long_frozen_today=1,
        volume_long_frozen_his=1,
        volume_short_frozen=0,
    )
    session_open = '2026-12-03T01:00:00+00:00'
    session_close = '2026-12-03T02:15:00+00:00'
    t_open_ns = int(datetime.fromisoformat('2026-12-03T01:05:00+00:00').timestamp() * 1_000_000_000)
    t_trade_ns = int(datetime.fromisoformat('2026-12-03T01:06:00+00:00').timestamp() * 1_000_000_000)
    bindings = {
        'ord-alive': {
            'child_order_id': 'child-alive',
            'contract_id': 'SHFE.ag2702',
            'direction': 'BUY',
            'native_offset': 'OPEN',
            'original_qty': 2,
            'limit_price': '7800',
            'send_state': 'NATIVE_SEEN',
            'native_trading_day': '2026-12-03',
        },
        'ord-filled': {
            'child_order_id': 'child-filled',
            'contract_id': 'SHFE.ag2702',
            'direction': 'SELL',
            'native_offset': 'CLOSETODAY',
            'original_qty': 2,
            'limit_price': '7850',
            'send_state': 'NATIVE_SEEN',
            'native_trading_day': '2026-12-03',
        },
        'ord-rej': {
            'child_order_id': 'child-rej',
            'contract_id': 'DCE.p2701',
            'direction': 'BUY',
            'native_offset': 'OPEN',
            'original_qty': 1,
            'limit_price': '9600',
            'send_state': 'NATIVE_SEEN',
            'native_trading_day': '2026-12-03',
        },
        'ord-local': {
            'child_order_id': 'child-local',
            'contract_id': 'DCE.p2701',
            'direction': 'BUY',
            'native_offset': 'OPEN',
            'original_qty': 1,
            'limit_price': '9610',
            'send_state': 'CALL_RETURNED',
            'native_trading_day': '2026-12-03',
        },
    }
    orders = {
        'ord-alive': SimpleNamespace(
            order_id='ord-alive', exchange_id='SHFE', instrument_id='ag2702',
            direction='BUY', offset='OPEN', volume_orign=2, volume_left=1,
            limit_price=7800.0, status='ALIVE', is_error=False,
            insert_date_time=t_open_ns, last_msg='报单已提交',
        ),
        'ord-filled': SimpleNamespace(
            order_id='ord-filled', exchange_id='SHFE', instrument_id='ag2702',
            direction='SELL', offset='CLOSETODAY', volume_orign=2, volume_left=0,
            limit_price=7850.0, status='FINISHED', is_error=False,
            insert_date_time=t_open_ns, last_msg='全部成交',
        ),
        'ord-rej': SimpleNamespace(
            order_id='ord-rej', exchange_id='DCE', instrument_id='p2701',
            direction='BUY', offset='OPEN', volume_orign=1, volume_left=1,
            limit_price=9600.0, status='FINISHED', is_error=True,
            insert_date_time=t_open_ns, last_msg='集合竞价期间禁止报单',
        ),
        'ord-local': SimpleNamespace(
            order_id='ord-local', exchange_id='DCE', instrument_id='p2701',
            direction='BUY', offset='OPEN', volume_orign=1, volume_left=1,
            limit_price=9610.0, status='ALIVE', is_error=False,
            insert_date_time=0, last_msg='', _this_session=True, exchange_order_id='',
        ),
        'ord-foreign': SimpleNamespace(
            order_id='ord-foreign', exchange_id='DCE', instrument_id='p2701',
            direction='SELL', offset='CLOSE', volume_orign=3, volume_left=3,
            limit_price=9650.0, status='ALIVE', is_error=False,
            insert_date_time=t_open_ns, last_msg='',
        ),
    }
    trades = {
        'trd-1': SimpleNamespace(
            trade_id='trd-1', order_id='ord-filled', exchange_id='SHFE', instrument_id='ag2702',
            direction='SELL', offset='CLOSETODAY', price=7852.0, volume=2,
            trade_date_time=t_trade_ns,
        ),
        'trd-foreign': SimpleNamespace(
            trade_id='trd-foreign', order_id='ord-foreign', exchange_id='DCE', instrument_id='p2701',
            direction='SELL', offset='CLOSE', price=9648.0, volume=1,
            trade_date_time=t_trade_ns,
        ),
    }
    order_facts = adapter._order_facts(orders, bindings)
    trade_facts, foreign_contracts, deferred_contracts = adapter._trade_facts(
        trades, bindings, '2026-12-03', {'ord-filled': str(t_open_ns)}, needs_recovery=True,
    )
    quote = SimpleNamespace(
        datetime='2026-12-03 09:05:00.500000', expired=False,
        last_price=7812.0, open=7800.0, highest=7830.0, lowest=7790.0,
        bid_price1=7811.0, ask_price1=7812.0, price_tick=1.0,
        lower_limit=7332.0, upper_limit=8268.0,
    )
    moment = DsvSdkAdapter._quote_time(quote)
    tick = adapter._tick('SHFE.ag2702', quote, {'open_utc': session_open, 'close_utc': session_close}, moment)
    first_bar = DsvSdkAdapter._first_session_bar_open(
        [
            {'datetime': t_open_ns - 600_000_000_000, 'open': 7799.0},
            {'datetime': t_open_ns + 60_000_000_000, 'open': 7815.0},
            {'datetime': t_open_ns, 'open': 7810.0},
        ],
        session_open,
        session_close,
    )
    raw_bars = DsvSdkAdapter._extract_raw_bar_rows(
        SimpleNamespace(
            to_dict=lambda _orient: [
                {'datetime': t_open_ns, 'open': 7810.0, 'high': 7820.0, 'low': 7805.0, 'close': 7815.0},
            ]
        )
    )
    return {
        'close_freezes': _close_freezes(pos),
        'amounts': [
            _amount(7812.5),
            _amount(float('nan')),
            _amount('123.123456789012345', rounding=ROUND_FLOOR),
            _amount('123.123456789012345', rounding=ROUND_CEILING),
        ],
        'quote_time_iso': moment.isoformat() if moment else None,
        'quote_time_expired': DsvSdkAdapter._quote_time(SimpleNamespace(datetime='2026-12-03 09:05:00', expired=True)),
        'morning_session': DsvSdkAdapter._is_morning_opening_session(
            {'is_opening_session': True, 'open_utc': session_open},
        ),
        'tick': tick,
        'first_session_bar_open': first_bar,
        'raw_bars': [list(row) for row in raw_bars],
        'foreign_orders': sorted(adapter._foreign_orders(orders, bindings)),
        'order_facts': order_facts,
        'trade_facts': trade_facts,
        'foreign_trade_contracts': sorted(foreign_contracts),
        'deferred_trade_contracts': sorted(deferred_contracts),
    }


def _collect_execution_core_snapshot() -> dict[str, Any]:
    orders = [
        {
            'child_order_id': 'c1', 'contract_id': 'SHFE.ag2702', 'effect': 'REDUCE',
            'direction': 'SELL', 'native_offset': 'CLOSETODAY', 'original_qty': 3,
            'filled_qty': 1, 'reported_fill_qty': 1, 'send_state': 'NATIVE_SEEN',
            'broker_state': 'ALIVE', 'terminal_confirmed': False, 'native_id': 'n1',
            'native_trading_day': '2026-12-03',
        },
        {
            'child_order_id': 'c2', 'contract_id': 'SHFE.ag2702', 'effect': 'REDUCE',
            'direction': 'SELL', 'native_offset': 'CLOSE', 'original_qty': 2,
            'filled_qty': 0, 'reported_fill_qty': 0, 'send_state': 'UNKNOWN',
            'broker_state': 'NOT_SEEN', 'terminal_confirmed': False, 'native_id': None,
            'native_trading_day': '2026-12-03',
        },
        {
            'child_order_id': 'c3', 'contract_id': 'SHFE.ag2702', 'effect': 'REDUCE',
            'direction': 'SELL', 'native_offset': 'CLOSETODAY', 'original_qty': 2,
            'filled_qty': 0, 'reported_fill_qty': 0, 'send_state': 'NATIVE_SEEN',
            'broker_state': 'ALIVE', 'terminal_confirmed': False, 'native_id': 'n3',
            'cancel_status': 'CALL_RETURNED', 'cancel_attempt': 1,
            'native_trading_day': '2026-12-03',
        },
    ]
    risks = [
        {
            'id': r.child_order_id,
            'remaining': r.remaining_exposure_qty,
            'resolved': r.execution_resolved,
            'capability': r.cancel_capability,
            'retry_eligible': r.cancel_retry_eligible,
            'coverage': r.cancel_coverage_qty,
        }
        for r in (
            order_risk(orders[0]),
            order_risk(orders[1]),
            order_risk(orders[2], sync_missing=False),
            order_risk(orders[2], sync_missing=True),
        )
    ]
    market = {
        'contract_id': 'SHFE.ag2702', 'position_known': True,
        'long_qty': 6, 'short_qty': 0, 'long_today': 4, 'long_historical': 2,
        'short_today': 0, 'short_historical': 0,
        'long_frozen_qty': 4, 'long_frozen_today': 4, 'long_frozen_historical': 0,
        'active_close_order_qty': {'n1': 2, 'n3': 2},
    }
    budget = close_budget(market=market, orders=orders, direction='LONG', trading_day='2026-12-03')
    cancels = plan_excess_cancellations(
        orders,
        excess_qty=3,
        allow_cancel=True,
        request=lambda item: {'kind': 'CANCEL', 'child_order_id': item['child_order_id']},
        sync_missing_ids=('c3',),
    )
    return {
        'order_risks': risks,
        'pending_summary': contract_pending_summary(orders, 'SHFE.ag2702'),
        'close_budget': {
            'summary': budget.bucket_summary(),
            'avail_today': budget.available('CLOSETODAY'),
            'avail_hist': budget.available('CLOSE'),
        },
        'excess_cancels': cancels,
    }


def _normalize_dynamic(value: Any, *, id_map: dict[str, str] | None = None) -> Any:
    mapping = {} if id_map is None else id_map

    def _replace_uuid(match: re.Match[str]) -> str:
        raw = match.group(0)
        if raw not in mapping:
            mapping[raw] = f'child-{len(mapping) + 1:03d}'
        return mapping[raw]

    if isinstance(value, str):
        return _CHILD_UUID_RE.sub(_replace_uuid, value)
    if isinstance(value, list):
        return [_normalize_dynamic(item, id_map=mapping) for item in value]
    if isinstance(value, tuple):
        return [_normalize_dynamic(item, id_map=mapping) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            norm_key = _normalize_dynamic(key, id_map=mapping) if isinstance(key, str) else key
            if norm_key in {'dispatch_monotonic_ns', 'returned_monotonic_ns', 'at'}:
                result[norm_key] = '<normalized>'
            else:
                result[norm_key] = _normalize_dynamic(item, id_map=mapping)
        return result
    return value


def _make_lifecycle_env(trading_day: str = '2026-12-03') -> tuple[ExplicitOrderController, Journal, dict[str, Any]]:
    scope = {
        'account_key': 'DEV:diff-harness',
        'provider': 'SIM_TEST',
        'trading_day': trading_day,
        'profile_hash': 'diff-profile-hash',
    }
    state: dict[str, Any] = {
        'trading_day': trading_day,
        'running': True,
        'sequence': 1,
        'orders': {},
        'retired_positions': {},
        'symbols': {
            'SHFE.ag2702': {
                'contract_id': 'SHFE.ag2702',
                'detached_positions': [],
                'pending_reduces': [],
                'position': {
                    'id': 'pos-ag-1',
                    'contract_id': 'SHFE.ag2702',
                    'direction': 'LONG',
                    'quantity': 2,
                    'owned': 0,
                    'entry_filled': 0,
                    'entry_notional': '0',
                    'today': 0,
                    'historical': 0,
                    'exit_target': None,
                    'entry_stopped': False,
                    'preserve_open_on_stop': False,
                    'children': [],
                    'fills': [],
                },
            },
        },
    }
    journal = Journal(':memory:', scope, state)
    port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
    controller = ExplicitOrderController(scope, journal, port)
    return controller, journal, state


def _journal_event_kinds(journal: Journal) -> list[str]:
    rows = journal._db.execute('SELECT kind FROM events ORDER BY seq').fetchall()
    return [str(row[0]) for row in rows]


def _risk_dict(order: dict[str, Any], *, sync_missing: bool = False) -> dict[str, Any]:
    r = order_risk(order, sync_missing=sync_missing)
    return {
        'child_order_id': r.child_order_id,
        'confirmed_filled_qty': r.confirmed_filled_qty,
        'remaining_exposure_qty': r.remaining_exposure_qty,
        'execution_resolved': r.execution_resolved,
        'send_uncertain': r.send_uncertain,
        'cancel_pending': r.cancel_pending,
        'cancel_capability': r.cancel_capability,
        'cancel_retry_eligible': r.cancel_retry_eligible,
        'cancel_coverage_qty': r.cancel_coverage_qty,
    }


def _collect_controller_lifecycle_snapshot() -> dict[str, Any]:
    t_ord_ns = str(int(datetime.fromisoformat('2026-12-03T01:05:00+00:00').timestamp() * 1_000_000_000))
    t_trd_ns = str(int(datetime.fromisoformat('2026-12-03T01:06:00+00:00').timestamp() * 1_000_000_000))
    t_prev_ns = str(int(datetime.fromisoformat('2026-12-02T01:05:00+00:00').timestamp() * 1_000_000_000))
    market_ag = {
        'contract_id': 'SHFE.ag2702',
        'tick': {
            'native_time': '2026-12-03T01:05:00Z',
            'last': '7810',
            'bid1': '7809',
            'ask1': '7810',
            'tick_size': '1',
            'lower_limit': '7332',
            'upper_limit': '8268',
        },
    }

    # 1. Unknown send followed by late native order + trade fill
    ctrl1, j1, s1 = _make_lifecycle_env('2026-12-03')
    try:
        pos1 = s1['symbols']['SHFE.ag2702']['position']
        with j1.transaction():
            eff1 = ctrl1.new_order(s1, pos1, market_ag, 'OPEN', 2, '7810', 'OPEN')
            j1.save(s1)
        ctrl1.port.send = lambda _e: (_ for _ in ()).throw(RuntimeError('network timeout'))
        ctrl1.dispatch(s1, [eff1])
        child1 = eff1['child_order_id']
        risk_while_unknown = _risk_dict(s1['orders'][child1])
        with j1.transaction():
            ctrl1.accept_native(
                s1,
                [
                    {
                        'kind': 'ORDER', 'contract_id': 'SHFE.ag2702', 'direction': 'BUY',
                        'native_offset': 'OPEN', 'child_order_id': child1, 'native_order_id': 'nat-u1',
                        'trading_day': '2026-12-03', 'status': 'ALIVE', 'filled_qty': 0,
                        'source_time_ns': t_ord_ns,
                    },
                    {
                        'kind': 'TRADE', 'contract_id': 'SHFE.ag2702', 'direction': 'BUY',
                        'native_offset': 'OPEN', 'child_order_id': child1, 'native_order_id': 'nat-u1',
                        'trading_day': '2026-12-03', 'native_trade_id': 'trd-u1', 'quantity': 2,
                        'price': '7810', 'fill_day': '2026-12-03', 'source_time_ns': t_trd_ns,
                    },
                    {
                        'kind': 'ORDER', 'contract_id': 'SHFE.ag2702', 'direction': 'BUY',
                        'native_offset': 'OPEN', 'child_order_id': child1, 'native_order_id': 'nat-u1',
                        'trading_day': '2026-12-03', 'status': 'FILLED', 'filled_qty': 2,
                        'source_time_ns': t_ord_ns,
                    },
                ],
            )
            j1.save(s1)
        scenario_unknown_fill = _normalize_dynamic({
            'risk_while_unknown': risk_while_unknown,
            'risk_after_fill': _risk_dict(s1['orders'][child1]),
            'send_state': s1['orders'][child1]['send_state'],
            'broker_state': s1['orders'][child1]['broker_state'],
            'owned': pos1['owned'],
            'entry_filled': pos1['entry_filled'],
            'events': _journal_event_kinds(j1),
        })
    finally:
        j1.close()

    # 2. Cross-day manual resolution superseded by late native order
    ctrl2, j2, s2 = _make_lifecycle_env('2026-12-02')
    try:
        pos2 = s2['symbols']['SHFE.ag2702']['position']
        with j2.transaction():
            eff2 = ctrl2.new_order(s2, pos2, market_ag, 'OPEN', 2, '7810', 'OPEN')
            j2.save(s2)
        ctrl2.port.send = lambda _e: (_ for _ in ()).throw(RuntimeError('disconnect'))
        ctrl2.dispatch(s2, [eff2])
        child2 = eff2['child_order_id']
        s2['orders'][child2].update(cancel_status='UNKNOWN', cancel_attempt=1, cancel_seq=1)
        s2['trading_day'] = '2026-12-03'
        s2['running'] = True
        with j2.transaction():
            resolved = ctrl2.resolve_cross_day_manual(
                s2,
                child_order_ids=[child2],
                expected_order_days={child2: '2026-12-02'},
                operator_confirmed=True,
                command_id='cmd-xday-1',
                resolution_note='verified flat at broker',
                broker_positions_by_contract={'SHFE.ag2702': {'position_known': True, 'long_qty': 0, 'short_qty': 0}},
            )
            j2.save(s2)
        after_manual = {
            'running': s2['running'],
            'cancel_status': s2['orders'][child2]['cancel_status'],
            'risk': _risk_dict(s2['orders'][child2]),
            'resolved_count': len(resolved),
        }
        with j2.transaction():
            ctrl2.accept_native(
                s2,
                [
                    {
                        'kind': 'ORDER', 'contract_id': 'SHFE.ag2702', 'direction': 'BUY',
                        'native_offset': 'OPEN', 'child_order_id': child2, 'native_order_id': 'nat-xday-1',
                        'trading_day': '2026-12-02', 'status': 'ALIVE', 'filled_qty': 0,
                        'source_time_ns': t_prev_ns,
                    },
                ],
            )
            j2.save(s2)
        scenario_cross_day = _normalize_dynamic({
            'after_manual': after_manual,
            'after_late_native': {
                'running': s2['running'],
                'send_state': s2['orders'][child2]['send_state'],
                'broker_state': s2['orders'][child2]['broker_state'],
                'cancel_status': s2['orders'][child2]['cancel_status'],
                'superseded_by_native': s2['orders'][child2]['cross_day_manual_resolution'].get('superseded_by_native'),
                'cancel_status_restored': s2['orders'][child2]['cross_day_manual_resolution'].get('cancel_status_restored'),
                'risk': _risk_dict(s2['orders'][child2]),
            },
            'events': _journal_event_kinds(j2),
        })
    finally:
        j2.close()

    # 3. Commit-before-send crash window vs SendNotAttempted proof
    ctrl3, j3, s3 = _make_lifecycle_env('2026-12-03')
    try:
        pos3 = s3['symbols']['SHFE.ag2702']['position']
        with j3.transaction():
            eff_crash = ctrl3.new_order(s3, pos3, market_ag, 'OPEN', 2, '7810', 'OPEN')
            j3.save(s3)
        prepared_before_crash = j3.effect_is_prepared(eff_crash)
        risk_before_crash = _risk_dict(s3['orders'][eff_crash['child_order_id']])
        with j3.transaction():
            eff_unsent = ctrl3.new_order(s3, pos3, market_ag, 'OPEN', 1, '7810', 'OPEN')
            j3.save(s3)
        ctrl3.port.send = lambda e: SendNotAttempted(
            e['id'], 'E_DSV_MARKET_PHASE', {'type': 'TraderError', 'message': 'halted'},
            rejection_reason='MARKET_HALTED',
        )
        ctrl3.dispatch(s3, [eff_unsent])
        child_unsent = eff_unsent['child_order_id']
        scenario_commit_window = _normalize_dynamic({
            'prepared_before_crash': prepared_before_crash,
            'risk_before_crash': risk_before_crash,
            'unsent_send_state': s3['orders'][child_unsent]['send_state'],
            'unsent_risk': _risk_dict(s3['orders'][child_unsent]),
            'entry_stopped': pos3['entry_stopped'],
            'events': _journal_event_kinds(j3),
        })
    finally:
        j3.close()

    # 4. Cancel risk refusal followed by retry_risk_refusal
    ctrl4, j4, s4 = _make_lifecycle_env('2026-12-03')
    try:
        pos4 = s4['symbols']['SHFE.ag2702']['position']
        pos4.update(owned=2, entry_filled=2, today=2)
        with j4.transaction():
            eff_red = ctrl4.new_order(s4, pos4, market_ag, 'REDUCE', 2, '7809', 'CLOSETODAY')
            j4.save(s4)
        ctrl4.dispatch(s4, [eff_red])
        child4 = eff_red['child_order_id']
        with j4.transaction():
            ctrl4.accept_native(
                s4,
                [
                    {
                        'kind': 'ORDER', 'contract_id': 'SHFE.ag2702', 'direction': 'SELL',
                        'native_offset': 'CLOSETODAY', 'child_order_id': child4, 'native_order_id': 'nat-c4',
                        'trading_day': '2026-12-03', 'status': 'ALIVE', 'filled_qty': 0,
                        'source_time_ns': t_ord_ns,
                    },
                ],
            )
            eff_c1 = ctrl4.cancel(s4['orders'][child4], 'REPRICE', wall_time=1000.0, mono_time=100.0)
            j4.save(s4)
        ctrl4.port.cancel = lambda e: CancelNotAttempted(
            e['id'], e['native_order_id'], 'E_DSV_SDK_CANCEL_RISK',
            {'type': 'TraderError', 'message': 'cancel risk limit'},
        )
        ctrl4.dispatch(s4, [eff_c1])
        after_refusal = {
            'cancel_status': s4['orders'][child4].get('cancel_status'),
            'cancel_risk_blocked': s4['orders'][child4].get('cancel_risk_blocked'),
            'risk': _risk_dict(s4['orders'][child4]),
        }
        with j4.transaction():
            eff_c2 = ctrl4.cancel(
                s4['orders'][child4], 'REPRICE', retry_risk_refusal=True, wall_time=1010.0, mono_time=110.0,
            )
            j4.save(s4)
        ctrl4.port.cancel = lambda _e: None
        ctrl4.dispatch(s4, [eff_c2])
        scenario_cancel_retry = _normalize_dynamic({
            'after_refusal': after_refusal,
            'after_retry': {
                'cancel_status': s4['orders'][child4].get('cancel_status'),
                'cancel_attempt': s4['orders'][child4].get('cancel_attempt'),
                'cancel_seq': s4['orders'][child4].get('cancel_seq'),
                'cancel_risk_blocked': s4['orders'][child4].get('cancel_risk_blocked'),
                'risk': _risk_dict(s4['orders'][child4]),
            },
            'events': _journal_event_kinds(j4),
        })
    finally:
        j4.close()

    # 5. Convergence with external order cancel + close-budget competition
    ctrl5, j5, s5 = _make_lifecycle_env('2026-12-03')
    try:
        pos5 = s5['symbols']['SHFE.ag2702']['position']
        pos5.update(quantity=2, owned=2, entry_filled=2, today=2, historical=0)
        conv_market = {
            'contract_id': 'SHFE.ag2702',
            'position_known': True,
            'long_qty': 5,
            'short_qty': 0,
            'long_today': 3,
            'long_historical': 2,
            'short_today': 0,
            'short_historical': 0,
            'long_frozen_qty': 1,
            'long_frozen_today': 1,
            'long_frozen_historical': 0,
            'short_frozen_qty': 0,
            'short_frozen_today': 0,
            'short_frozen_historical': 0,
            'active_close_order_qty': {'ext-ord-1': 1},
            'external_order_reservations': [
                {
                    'native_order_id': 'ext-ord-1',
                    'contract_id': 'SHFE.ag2702',
                    'direction': 'SELL',
                    'native_offset': 'CLOSETODAY',
                    'volume_left': 1,
                    'trading_day': '2026-12-03',
                },
            ],
            'market_session_active': True,
            'market_permission': {
                'contract_id': 'SHFE.ag2702',
                'market_phase': 'CONTINUOUS',
                'evidence_state': 'LIVE',
                'status_source': 'LIVE',
                'continuous_matching': True,
                'can_open': True,
                'can_close': True,
                'can_cancel': True,
                'wait_reason': None,
            },
            'ticks': [market_ag['tick']],
            'tick': market_ag['tick'],
        }
        non_strategy = [
            {
                'native_order_id': 'ext-ord-1',
                'contract_id': 'SHFE.ag2702',
                'direction': 'SELL',
                'native_offset': 'CLOSETODAY',
                'volume_left': 1,
            },
        ]
        with j5.transaction():
            conv_effects, conv_statuses, conv_events = ctrl5.plan_convergence(
                s5,
                {'SHFE.ag2702': conv_market},
                [],
                non_strategy,
                wall_time=1796261400.0,
                wall_iso='2026-12-03T01:30:00Z',
                mono_time=200.0,
            )
            j5.save(s5)
        scenario_convergence = _normalize_dynamic({
            'effects': conv_effects,
            'statuses': conv_statuses,
            'events': conv_events,
            'pending_summary': contract_pending_summary(list(s5['orders'].values()), 'SHFE.ag2702'),
        })
    finally:
        j5.close()

    return {
        'unknown_send_then_fill': scenario_unknown_fill,
        'cross_day_manual_then_late_revival': scenario_cross_day,
        'commit_before_send_crash_and_unsent_proof': scenario_commit_window,
        'cancel_risk_refusal_and_retry': scenario_cancel_retry,
        'convergence_external_cancel_and_close_budget': scenario_convergence,
    }


def collect_snapshot() -> dict[str, Any]:
    payload = {
        'sdk_native_facts': _collect_sdk_native_facts_snapshot(),
        'execution_core': _collect_execution_core_snapshot(),
        'controller_lifecycle': _collect_controller_lifecycle_snapshot(),
    }
    digest = hashlib.sha256(_canonical_json(payload).encode('utf-8')).hexdigest()
    return {
        'schema_version': SCHEMA_VERSION,
        'digest_sha256': digest,
        'payload': payload,
    }


def _diff_values(expected: Any, actual: Any, path: str = '') -> list[str]:
    if type(expected) is not type(actual):
        return [f'{path or "<root>"}: type {type(expected).__name__} != {type(actual).__name__}']
    if isinstance(expected, dict):
        diffs: list[str] = []
        for key in sorted(set(expected) | set(actual)):
            sub = f'{path}.{key}' if path else str(key)
            if key not in expected:
                diffs.append(f'{sub}: unexpected key in actual ({actual[key]!r})')
            elif key not in actual:
                diffs.append(f'{sub}: missing key in actual (expected {expected[key]!r})')
            else:
                diffs.extend(_diff_values(expected[key], actual[key], sub))
        return diffs
    if isinstance(expected, list):
        if len(expected) != len(actual):
            return [f'{path}: len {len(expected)} != {len(actual)}']
        diffs = []
        for idx, (exp_item, act_item) in enumerate(zip(expected, actual)):
            diffs.extend(_diff_values(exp_item, act_item, f'{path}[{idx}]'))
        return diffs
    if expected != actual:
        return [f'{path}: expected {expected!r} != actual {actual!r}']
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='M05 differential baseline recorder and comparator.')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--record', type=Path, help='Record golden differential snapshot to JSON file.')
    group.add_argument('--compare', type=Path, help='Compare current behavior against golden snapshot JSON.')
    args = parser.parse_args(argv)
    current = collect_snapshot()
    if args.record is not None:
        args.record.parent.mkdir(parents=True, exist_ok=True)
        args.record.write_text(_canonical_json(current), encoding='utf-8')
        print(f"RECORDED {args.record} sha256={current['digest_sha256']}")
        return 0
    expected = json.loads(args.compare.read_text(encoding='utf-8'))
    if not isinstance(expected, dict):
        print('DIFF_FAIL (invalid baseline format: expected JSON object)')
        return 1
    if expected.get('schema_version') != SCHEMA_VERSION:
        print(
            f'DIFF_FAIL (schema_version mismatch: expected {SCHEMA_VERSION!r}, '
            f"got {expected.get('schema_version')!r})"
        )
        return 1
    expected_payload = expected.get('payload')
    if not isinstance(expected_payload, dict):
        print('DIFF_FAIL (invalid baseline format: missing payload object)')
        return 1
    computed_digest = hashlib.sha256(_canonical_json(expected_payload).encode('utf-8')).hexdigest()
    recorded_digest = expected.get('digest_sha256')
    if recorded_digest != computed_digest:
        print(
            f'DIFF_FAIL (baseline digest_sha256 mismatch: recorded {recorded_digest!r} != '
            f'computed {computed_digest!r})'
        )
        return 1
    diffs = _diff_values(expected_payload, current['payload'])
    if diffs:
        print(f'DIFF_FAIL ({len(diffs)} differences):')
        for line in diffs[:30]:
            print('  ' + line)
        return 1
    print(f"DIFF_PASS sha256={current['digest_sha256']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
