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
import sys
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / 'src'
for _entry in (str(ROOT), str(SRC_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from online_trader.dsv_runtime.execution_planner import plan_excess_cancellations
from online_trader.dsv_runtime.order_risk import order_risk
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter, _amount, _close_freezes
from online_trader.dsv_runtime.target_execution import close_budget, contract_pending_summary
from online_trader.scheduling.calendar import TradingCalendar

SCHEMA_VERSION = 'ONLINE_TRADER_DIFF_BASELINE/1'
_BEIJING = timezone(timedelta(hours=8))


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


def collect_snapshot() -> dict[str, Any]:
    payload = {
        'sdk_native_facts': _collect_sdk_native_facts_snapshot(),
        'execution_core': _collect_execution_core_snapshot(),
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
