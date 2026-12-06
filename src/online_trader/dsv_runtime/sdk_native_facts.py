"""Pure native fact conversion helpers extracted from DsvSdkAdapter (M01).

No threads, no SDK lifecycle ownership, and no send/cancel authority live here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import time
from typing import Any

from online_trader.domain.values import decimal_text, decimal_value
from online_trader.dsv_core.transition import price_value
from online_trader.dsv_runtime.order_diagnostics import classify_broker_rejection
from online_trader.dsv_runtime.types import (
    BrokerOrderFactRecord,
    BrokerTradeFactRecord,
    ChildOrderRecord,
    LocalOrderFactRecord,
)
from online_trader.errors import TraderError
from online_trader.gateway.dsv_facts import native_integer, utc
from online_trader.gateway.native_days import native_day
from online_trader.gateway.tqkq import number
from online_trader.scheduling.clock import NS_PER_SECOND, quote_timestamp
from online_trader.strategy.entry import is_night_session

BEIJING = timezone(timedelta(hours=8))
PRICE_FIELDS: dict[str, str] = {
    'last': 'last_price',
    'open': 'open',
    'day_high': 'highest',
    'day_low': 'lowest',
    'bid1': 'bid_price1',
    'ask1': 'ask_price1',
    'tick_size': 'price_tick',
    'lower_limit': 'lower_limit',
    'upper_limit': 'upper_limit',
}
POSITION_FIELDS: dict[str, str] = {
    'long_qty': 'pos_long',
    'short_qty': 'pos_short',
    'long_today': 'pos_long_today',
    'long_historical': 'pos_long_his',
    'short_today': 'pos_short_today',
    'short_historical': 'pos_short_his',
}
ZERO_POSITION_FIELDS: dict[str, int] = {field: 0 for field in POSITION_FIELDS}
CLOSE_FROZEN_FIELDS: dict[str, str] = {
    f'{side}_frozen_{field}': f'volume_{side}_frozen{suffix}'
    for side in ('long', 'short')
    for field, suffix in (('qty', ''), ('today', '_today'), ('historical', '_his'))
}
_RAW_POSITION_ATTRS: tuple[str, ...] = (
    *POSITION_FIELDS.values(),
    *CLOSE_FROZEN_FIELDS.values(),
    'open_price_long',
    'open_price_short',
)


def close_freezes(position: Any) -> dict[str, int]:
    return {
        field: native_integer(value)
        for field, attr in CLOSE_FROZEN_FIELDS.items()
        if (value := getattr(position, attr, None)) is not None
    }


def position_raw_signature(position: Any) -> tuple[Any, ...]:
    """Return a cheap hashable fingerprint of raw broker position fields for reuse checks."""
    return tuple(getattr(position, attr, None) for attr in _RAW_POSITION_ATTRS)


def normalize_position_entry(code: str, position: Any) -> tuple[dict[str, Any] | None, bool]:
    """Normalize one broker position object and verify today + historical == total buckets."""
    if position is None:
        return None, False
    if any(getattr(position, field, None) is None for field in ('pos_long', 'pos_short')):
        return None, False
    try:
        values = {field: native_integer(getattr(position, attr, None)) for field, attr in POSITION_FIELDS.items()}
        freezes = close_freezes(position)
    except TraderError:
        return None, False
    buckets_consistent = (
        values['long_qty'] == values['long_today'] + values['long_historical']
        and values['short_qty'] == values['short_today'] + values['short_historical']
    )
    entry: dict[str, Any] = {
        'contract_id': code,
        **values,
        **freezes,
        'long_reference_price': number(getattr(position, 'open_price_long', None)),
        'short_reference_price': number(getattr(position, 'open_price_short', None)),
        'buckets_consistent': buckets_consistent,
    }
    return entry, buckets_consistent


def phase_query(cal: Any, code: str, at_utc: datetime) -> Any:
    fn = getattr(cal, 'phase_query', None)
    if callable(fn):
        return fn(code, at_utc)
    return cal.query(code, at_utc)


def session_phase_query(cal: Any, code: str, at_utc: datetime) -> Any:
    """Resolve present-moment market phase, honoring INFERRED intraday schedules when available."""
    fn = getattr(cal, 'session_phase_query', None)
    if callable(fn):
        return fn(code, at_utc)
    return phase_query(cal, code, at_utc)


def explicit_broker_trading_day(obj: Any) -> str | None:
    """Return a validated YYYY-MM-DD trading day if the broker record carries one explicitly."""
    raw = getattr(obj, 'trading_day', None)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) == 8 and text.isdigit():
        text = f'{text[:4]}-{text[4:6]}-{text[6:8]}'
    if len(text) != 10 or text[4] != '-' or text[7] != '-':
        return None
    try:
        datetime.strptime(text, '%Y-%m-%d')
    except ValueError:
        return None
    return text


def format_amount(value: Any, *, rounding: str | None = None) -> str | None:
    text = number(value)
    if text is None:
        return None
    try:
        return decimal_text(decimal_value(text))
    except TraderError:
        amount = Decimal(text)
        if rounding is None or abs(amount) >= 10**18:
            return None
        with localcontext() as ctx:
            ctx.prec = 64
            return decimal_text(amount.quantize(Decimal('0.000000000001'), rounding=rounding))


def contract_code(item: Any) -> str:
    return item.exchange_id + '.' + item.instrument_id


def build_fact_header(
    kind: str,
    order: Mapping[str, Any],
    native_id: str,
    *,
    account_key: str,
    provider: str,
) -> dict[str, Any]:
    return {
        'kind': kind,
        'account_key': account_key,
        'provider': provider,
        'contract_id': order['contract_id'],
        'direction': order['direction'],
        'native_offset': order['native_offset'],
        'child_order_id': order['child_order_id'],
        'native_order_id': native_id,
        'trading_day': order['native_trading_day'],
    }


def quote_time(quote: Any) -> datetime | None:
    stamp = getattr(quote, 'datetime', None)
    if not stamp or getattr(quote, 'expired', False):
        return None
    return quote_timestamp(stamp, BEIJING)


def build_tick(
    code: str,
    quote: Any,
    session: Mapping[str, Any],
    moment: datetime | None,
    *,
    serial: Any,
    grant: Any,
) -> dict[str, Any] | None:
    start, end = map(datetime.fromisoformat, (session['open_utc'], session['close_utc']))
    if moment is None or not start <= moment < end:
        return None
    native_time = utc(moment)
    stamp = quote.datetime
    try:
        if serial is None:
            raise KeyError(code)
        tail = serial.iloc[-1]['datetime']
        minute = int(tail)
        candle = str(minute) if minute > 0 and minute == tail else None
    except (IndexError, KeyError, TypeError, ValueError, OverflowError):
        candle = None
    if candle is not None and grant is not None:
        # The legacy owner derives its opaque ID from the UTC minute.
        kline_stamp = datetime.fromtimestamp((minute // 1_000_000_000), timezone.utc)
        candle = code + ':' + kline_stamp.strftime('%Y%m%dT%H%M')
    return {
        'native_time': native_time,
        'candle_id': candle,
        'native_candle_ns': str(minute) if candle is not None else None,
        'native_quote_stamp': stamp,
        **{name: format_amount(getattr(quote, field, None)) for name, field in PRICE_FIELDS.items()},
    }


def is_morning_opening_session(session: Mapping[str, Any] | None) -> bool:
    if not session or not session.get('is_opening_session'):
        return False
    local_open = datetime.fromisoformat(session['open_utc']).astimezone(BEIJING)
    return 3 <= local_open.hour < 12


def first_session_bar_open(serial: Any, session_open_utc: str, session_close_utc: str) -> str | None:
    if serial is None:
        return None
    start_ns = int(datetime.fromisoformat(session_open_utc).timestamp() * NS_PER_SECOND)
    end_ns = int(datetime.fromisoformat(session_close_utc).timestamp() * NS_PER_SECOND)
    rows = None
    if hasattr(serial, 'columns'):
        try:
            rows = list(zip(serial['datetime'].tolist(), serial['open'].tolist()))
        except (KeyError, AttributeError, TypeError):
            rows = None
    if rows is None and hasattr(serial, 'to_dict'):
        try:
            rows = [(row.get('datetime'), row.get('open')) for row in serial.to_dict('records')]
        except (AttributeError, TypeError):
            rows = None
    if rows is None:
        seq = getattr(serial, 'iloc', serial)
        if isinstance(seq, (list, tuple)):
            rows = [(row.get('datetime'), row.get('open')) for row in seq if isinstance(row, dict)]
    if not rows:
        return None
    earliest_ns = None
    earliest_open = None
    for raw_dt, raw_open in rows:
        try:
            bar_ns = int(raw_dt)
        except (TypeError, ValueError, OverflowError):
            continue
        if bar_ns <= 0 or bar_ns != raw_dt or not (start_ns <= bar_ns < end_ns):
            continue
        formatted = format_amount(raw_open)
        if price_value(formatted) is None:
            continue
        if earliest_ns is None or bar_ns < earliest_ns:
            earliest_ns = bar_ns
            earliest_open = formatted
    return earliest_open


def morning_open_price(
    quote: Any,
    periods: Sequence[Mapping[str, Any]],
    session: Mapping[str, Any],
    *,
    serial: Any,
) -> str | None:
    has_night_session = any(is_night_session(datetime.fromisoformat(period['open_utc'])) for period in periods)
    if has_night_session:
        return first_session_bar_open(serial, session['open_utc'], session['close_utc'])
    raw_open = format_amount(getattr(quote, 'open', None))
    return raw_open if price_value(raw_open) is not None else None


def extract_raw_bar_rows(tail: Any) -> list[tuple[Any, Any, Any, Any, Any]]:
    if hasattr(tail, 'columns'):
        try:
            return list(
                zip(
                    tail['datetime'].tolist(),
                    tail['open'].tolist(),
                    tail['high'].tolist(),
                    tail['low'].tolist(),
                    tail['close'].tolist(),
                )
            )
        except (KeyError, AttributeError, TypeError):
            pass
    if hasattr(tail, 'to_dict'):
        records = tail.to_dict('records')
    elif hasattr(tail, 'iloc') and isinstance(tail.iloc, (list, tuple)):
        records = [row for row in tail.iloc if isinstance(row, dict)]
    else:
        records = tail.to_dict('records')
    return [
        (row.get('datetime'), row.get('open'), row.get('high'), row.get('low'), row.get('close')) for row in records
    ]


def collect_foreign_orders(orders: Mapping[str, Any], bindings: Mapping[str, Any]) -> set[str]:
    result: set[str] = set()
    for native_id, order in orders.items():
        if native_id not in bindings and order.status == 'ALIVE' and order.volume_left:
            result.add(contract_code(order))
    return result


def check_legacy_orders(
    legacy_native_orders: Mapping[str, Mapping[str, Any]],
    orders: Mapping[str, Any],
    trades: Mapping[str, Any],
) -> None:
    if not legacy_native_orders:
        return
    by_order: dict[str, dict[str, Any]] = {}
    for trade_id, trade in trades.items():
        if trade.order_id in legacy_native_orders:
            by_order.setdefault(trade.order_id, {})[trade_id] = trade
    for native_id, expected in legacy_native_orders.items():
        native = orders.get(native_id)
        if native is not None:
            if (
                native.status != 'FINISHED'
                or contract_code(native) != expected['contract_id']
                or native.direction != expected['direction']
                or native.offset != expected['offset']
                or native.volume_orign != expected['quantity']
                or number(native.limit_price) != expected['limit_price']
                or native.volume_orign - native.volume_left != expected['filled']
            ):
                raise TraderError('E_DSV_SDK_FACT', 'Original archived SDK order changed after migration')
        current = 0
        for identity, trade in by_order.get(native_id, {}).items():
            current += native_integer(trade.volume, minimum=1)
            if (
                expected['fills'].get(identity) != {'quantity': trade.volume, 'price': number(trade.price)}
                or contract_code(trade) != expected['contract_id']
                or trade.direction != expected['direction']
                or trade.offset != expected['offset']
            ):
                raise TraderError('E_DSV_SDK_FACT', 'Original archived SDK trade changed after migration')
        if current > expected['filled']:
            raise TraderError('E_DSV_SDK_FACT', 'Original archived SDK fills increased after migration')


def collect_order_facts(
    orders: Mapping[str, Any],
    bindings: Mapping[str, ChildOrderRecord | Mapping[str, Any]],
    *,
    cache: MutableMapping[str, tuple[tuple[Any, ...], BrokerOrderFactRecord]],
    local_returns: set[str],
    contracts: Sequence[str],
    owner_mode: str | None,
    calendar_for: Callable[[str], Any],
    default_calendar: Any,
    account_key: str,
    provider: str,
    record_phase_rejection: Callable[[str, Any], None],
) -> list[BrokerOrderFactRecord | LocalOrderFactRecord]:
    result: list[dict[str, Any]] = []
    for native_id, binding in bindings.items():
        order = orders.get(native_id)
        if order is None or not order.volume_orign or not order.status:
            continue
        stamp = getattr(order, 'insert_date_time', None)
        last_msg = getattr(order, 'last_msg', None)
        sig = (
            order.order_id,
            getattr(order, 'exchange_id', None),
            getattr(order, 'instrument_id', None),
            order.direction,
            order.offset,
            order.volume_orign,
            order.limit_price,
            order.volume_left,
            order.status,
            getattr(order, 'is_error', None),
            stamp,
            last_msg,
            getattr(order, '_this_session', False),
            getattr(order, 'exchange_order_id', None),
            binding['send_state'],
            binding['native_trading_day'],
        )
        cached = cache.get(native_id) if order.status == 'FINISHED' else None
        if cached is not None and cached[0] == sig:
            result.append(cached[1])
            continue
        if (
            order.order_id != native_id
            or contract_code(order) != binding['contract_id']
            or order.direction != binding['direction']
            or order.offset != binding['native_offset']
            or native_integer(order.volume_orign, minimum=1) != binding['original_qty']
            or number(order.limit_price) != binding['limit_price']
        ):
            if owner_mode == 'STANDALONE':
                continue
            raise TraderError('E_DSV_SDK_FACT', 'SDK order differs from the durable original child')
        filled = binding['original_qty'] - native_integer(order.volume_left)
        rejected = getattr(order, 'is_error', None) is True
        if type(stamp) is int and stamp > 0:
            explicit_day = explicit_broker_trading_day(order)
            cal_for_contract = calendar_for(binding['contract_id']) or default_calendar
            if explicit_day is not None:
                actual = explicit_day
            else:
                try:
                    actual = native_day(cal_for_contract, binding['contract_id'], str(stamp))['trading_day']
                except TraderError:
                    if owner_mode == 'STANDALONE':
                        actual = binding['native_trading_day']
                    else:
                        raise
            if actual != binding['native_trading_day'] and owner_mode != 'STANDALONE':
                raise TraderError('E_DSV_SDK_FACT', 'SDK order belongs to a different cabinet day')
        elif not rejected:
            is_synthetic_local = (
                order.status == 'ALIVE'
                and filled == 0
                and (stamp is None or type(stamp) is int and stamp == 0)
                and getattr(order, '_this_session', False) is True
                and not getattr(order, 'exchange_order_id', None)
            )
            if is_synthetic_local and (
                (
                    binding['send_state'] == 'DEFINITELY_NOT_SENT'
                    and (binding.get('local_send_rejection') or {}).get('rejection_reason')
                    == 'BROKER_NEGATIVE_RECONCILED'
                )
                or (
                    isinstance(binding.get('cross_day_manual_resolution'), dict)
                    and not binding['cross_day_manual_resolution'].get('superseded_by_native')
                    and not binding['cross_day_manual_resolution'].get('superseded_by_broker_presence')
                )
                or (
                    isinstance(binding.get('cross_day_local_expiry'), dict)
                    and not binding['cross_day_local_expiry'].get('superseded_by_native')
                    and not binding['cross_day_local_expiry'].get('superseded_by_broker_presence')
                )
                or (
                    binding['send_state'] == 'NATIVE_SEEN'
                    and binding.get('native_order_time_ns') is None
                    and int(binding.get('filled_qty') or 0) > 0
                )
            ):
                continue
            is_local_pending = is_synthetic_local and (
                (
                    binding['send_state'] == 'CALL_RETURNED'
                    and (binding['child_order_id'] in local_returns or owner_mode == 'STANDALONE')
                )
                or binding['send_state'] == 'UNKNOWN'
            )
            if is_local_pending:
                result.append(
                    build_fact_header(
                        'LOCAL_ORDER', binding, native_id, account_key=account_key, provider=provider,
                    )
                )
                continue
            if owner_mode != 'STANDALONE':
                raise TraderError('E_DSV_SDK_FACT', 'SDK order is missing its native acceptance time')
        if (
            not 0 <= filled <= binding['original_qty']
            or order.status not in {'ALIVE', 'FINISHED'}
            or (rejected and (filled or order.status != 'FINISHED'))
        ):
            if owner_mode == 'STANDALONE':
                filled = max(0, min(binding['original_qty'], filled))
                if order.status not in {'ALIVE', 'FINISHED'}:
                    continue
                if rejected and (filled or order.status != 'FINISHED'):
                    rejected = False
            else:
                raise TraderError('E_DSV_SDK_FACT', 'SDK order cumulative status is contradictory')
        status = (
            'REJECTED' if rejected else 'FILLED' if filled == binding['original_qty'] else 'CANCELLED'
        ) if order.status == 'FINISHED' else 'ALIVE'
        local_returns.discard(binding['child_order_id'])
        temporal: dict[str, Any] = {'source_time_ns': str(stamp)} if type(stamp) is int and stamp > 0 else {}
        if isinstance(last_msg, str) and last_msg:
            temporal['native_message'] = last_msg[:200]
        rejection: dict[str, Any] = {}
        if status == 'REJECTED':
            category, detail = classify_broker_rejection(last_msg)
            rejection = {'rejection_category': category, 'rejection_detail': detail}
            if owner_mode == 'STANDALONE':
                record_phase_rejection(binding['contract_id'], last_msg)
        elif status == 'CANCELLED':
            category, detail = classify_broker_rejection(last_msg)
            if category != 'UNCLASSIFIED':
                rejection = {'rejection_category': category, 'rejection_detail': detail}
            if owner_mode == 'STANDALONE':
                record_phase_rejection(binding['contract_id'], last_msg)
        fact = (
            build_fact_header('ORDER', binding, native_id, account_key=account_key, provider=provider)
            | {'status': status, 'filled_qty': filled}
            | temporal
            | rejection
        )
        if order.status == 'FINISHED':
            cache[native_id] = (sig, fact)
        result.append(fact)
    return result


def collect_trade_facts(
    trades: Mapping[str, Any],
    bindings: Mapping[str, ChildOrderRecord | Mapping[str, Any]],
    day: str,
    accepted: Mapping[str, Any],
    *,
    needs_recovery: bool,
    day_held: bool,
    cache: MutableMapping[str, tuple[tuple[Any, ...], BrokerTradeFactRecord]],
    legacy_native_orders: Mapping[str, Any],
    contracts: Sequence[str],
    owner_mode: str | None,
    calendar_for: Callable[[str], Any],
    default_calendar: Any,
    account_key: str,
    provider: str,
    grant: Any,
    foreign_trades: set[str] | None,
) -> tuple[list[BrokerTradeFactRecord], set[str], set[str], set[str]]:
    facts: list[tuple[Any, dict[str, Any]]] = []
    foreign: dict[str, tuple[str, Any]] = {}
    deferred: set[str] = set()
    for native_trade, trade in trades.items():
        binding = bindings.get(trade.order_id)
        if binding is None:
            if trade.order_id in legacy_native_orders:
                continue
            code = contract_code(trade)
            if code in contracts:
                foreign[native_trade] = code, getattr(trade, 'trade_date_time', None)
            continue
        stamp = getattr(trade, 'trade_date_time', None)
        ordered = accepted.get(trade.order_id)
        sig = (
            trade.trade_id,
            trade.order_id,
            getattr(trade, 'exchange_id', None),
            getattr(trade, 'instrument_id', None),
            trade.direction,
            trade.offset,
            stamp,
            trade.price,
            trade.volume,
            ordered,
            day,
            binding['native_trading_day'],
        )
        cached = cache.get(native_trade)
        if cached is not None and cached[0] == sig:
            facts.append((stamp, cached[1]))
            continue
        if (
            trade.trade_id != native_trade
            or contract_code(trade) != binding['contract_id']
            or trade.direction != binding['direction']
            or trade.offset != binding['native_offset']
        ):
            if owner_mode == 'STANDALONE':
                continue
            raise TraderError(
                'E_DSV_SDK_FACT',
                f'SDK trade does not match the durable original child ({binding["contract_id"]} {native_trade})',
            )
        if type(stamp) is not int or stamp <= 0:
            if owner_mode == 'STANDALONE':
                stamp = int(ordered) if ordered is not None and int(ordered) > 0 else max(1, time.time_ns())
            else:
                raise TraderError(
                    'E_DSV_SDK_FACT',
                    f'SDK trade needs an exact positive nanosecond timestamp '
                    f'({binding["contract_id"]} {native_trade}: {stamp})',
                )
        if ordered is not None and stamp + 5_000_000_000 < int(ordered):
            if owner_mode == 'STANDALONE':
                stamp = int(ordered)
            else:
                raise TraderError(
                    'E_DSV_SDK_FACT',
                    f'Native trade precedes its original order timestamp '
                    f'({binding["contract_id"]} {native_trade}: {stamp} < {ordered})',
                )
        explicit_day = explicit_broker_trading_day(trade)
        cal_for_contract = calendar_for(binding['contract_id']) or default_calendar
        if explicit_day is not None:
            proof = {'trading_day': explicit_day}
        else:
            try:
                proof = native_day(cal_for_contract, binding['contract_id'], str(stamp))
            except TraderError:
                if owner_mode == 'STANDALONE':
                    proof = {'trading_day': day or binding['native_trading_day']}
                else:
                    raise
        if proof['trading_day'] < binding['native_trading_day']:
            if owner_mode == 'STANDALONE':
                proof = {'trading_day': binding['native_trading_day']}
            else:
                raise TraderError(
                    'E_DSV_SDK_FACT',
                    f'SDK trade precedes its original order cabinet day ({binding["contract_id"]} {native_trade}: '
                    f'{proof["trading_day"]} < {binding["native_trading_day"]})',
                )
        if proof['trading_day'] > day:
            if owner_mode == 'STANDALONE':
                proof = {'trading_day': day}
            elif day_held:
                deferred.add(binding['contract_id'])
                continue
            else:
                raise TraderError('E_DSV_SDK_FACT', 'SDK trade belongs to an unobserved future cabinet day')
        price = number(trade.price)
        decimal_value(price, positive=True)
        fact = build_fact_header(
            'TRADE', binding, trade.order_id, account_key=account_key, provider=provider,
        ) | {
            'native_trade_id': native_trade,
            'quantity': native_integer(trade.volume, minimum=1),
            'price': price,
            'fill_day': proof['trading_day'],
            'source_time_ns': str(stamp),
        }
        cache[native_trade] = (sig, fact)
        facts.append((stamp, fact))
    if foreign_trades is None:
        foreign_trades = set()
        for identity, (code, stamp) in foreign.items():
            if not needs_recovery and grant is None:
                foreign_trades.add(identity)
            elif type(stamp) is int and stamp > 0:
                try:
                    dated = native_day(default_calendar, code, str(stamp))['trading_day']
                except TraderError:
                    continue
                if dated < day and not any(
                    order['contract_id'] == code and order['native_trading_day'] <= dated
                    for order in bindings.values()
                ):
                    foreign_trades.add(identity)
    sorted_facts = [fact for _, fact in sorted(facts, key=lambda item: item[0])]
    foreign_codes = {code for native_trade, (code, _) in foreign.items() if native_trade not in foreign_trades}
    return sorted_facts, foreign_codes, deferred, foreign_trades
