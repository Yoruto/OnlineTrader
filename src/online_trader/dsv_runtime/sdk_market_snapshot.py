"""Market snapshot, quote observation, chart cache, and auxiliary feed helpers (M01).

No threads, no SDK lifecycle ownership, and no send/cancel authority live here.
"""

from __future__ import annotations

from collections.abc import Mapping
import copy
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
import time
from typing import Any

from online_trader.configuration.rollover import expiry_date
from online_trader.domain.values import decimal_text
from online_trader.dsv_core.transition import price_value
from online_trader.dsv_runtime.order_risk import execution_resolved
from online_trader.dsv_runtime.sdk_native_facts import (
    BEIJING,
    CLOSE_FROZEN_FIELDS,
    POSITION_FIELDS,
    ZERO_POSITION_FIELDS,
    close_freezes,
    format_amount,
    phase_query,
    session_phase_query,
)
from online_trader.errors import TraderError
from online_trader.gateway.dsv_facts import native_integer, utc
from online_trader.gateway.native_days import (
    ATTRIBUTION_CONFIRMED_OTHER_DAY,
    classify_trading_day_attribution,
)
from online_trader.gateway.tqkq import number
from online_trader.scheduling.clock import ClockSample, quote_age_quality, source_age_ns, source_fraction_tail, utc_text
from online_trader.scheduling.calendar import is_night_session


def observe_quote(
    adapter: Any,
    code: str,
    sample: Any,
    current_window: dict[str, Any],
    day: str,
    *,
    cal: Any = None,
) -> tuple[datetime | None, dict[str, Any]]:
    cal_obj = cal if cal is not None else adapter.calendar
    quote = adapter.quotes[code]
    previous = adapter.quote_observations.get(code)
    last_change = None if previous is None else previous[2]
    raw = getattr(quote, 'datetime', None)
    malformed = False
    try:
        source = adapter._quote_time(quote)
    except (TypeError, ValueError, OverflowError):
        source, malformed = None, True
    session = None
    source_phase = None
    if source is not None:
        source_phase = session_phase_query(cal_obj, code, utc(source))
        session = source_phase['session']
    raw_age = None if source is None else source_age_ns(sample.utc, source, raw)
    quality, reason = 'UNKNOWN', 'QUOTE_UNAVAILABLE'
    if malformed:
        quality, reason = 'SOURCE_ANOMALY', 'QUOTE_TIMESTAMP_INVALID'
    elif source is not None:
        precise_time = source, source_fraction_tail(raw)
        active = current_window['session']
        if session is None:
            if source_phase and source_phase.get('market_phase') in {'AUCTION_ORDERING', 'AUCTION_MATCH'}:
                quality, age_reason = quote_age_quality(raw_age, adapter._health)
                reason = 'AUCTION_QUOTE' if quality == 'VALID' else age_reason
                if quality != 'SOURCE_ANOMALY' and (previous is None or raw != previous[1]):
                    last_change = sample.monotonic
                    adapter.quote_observations[code] = precise_time, raw, last_change
            else:
                quality, reason = 'SOURCE_ANOMALY', 'QUOTE_SESSION_UNKNOWN'
        elif active is None:
            reason = 'QUOTE_OUTSIDE_CURRENT_SESSION'
        elif (session['session_id'], session['trading_day']) != (active['session_id'], day):
            quality, reason = 'SOURCE_ANOMALY', 'QUOTE_SESSION_MISMATCH'
        elif previous is not None and precise_time < previous[0]:
            quality, reason = 'SOURCE_ANOMALY', 'QUOTE_TIME_REGRESSION'
        else:
            quality, reason = quote_age_quality(raw_age, adapter._health)
            if quality != 'SOURCE_ANOMALY' and (previous is None or raw != previous[1]):
                last_change = sample.monotonic
                adapter.quote_observations[code] = precise_time, raw, last_change
    observation = {
        'source_time_raw': raw if source is not None else None,
        'source_time_utc': None if source is None else utc(source),
        'observed_at_utc': sample.now_utc,
        'observed_mono_ns': sample.monotonic_ns,
        'source_epoch': adapter.epoch,
        'quote_identity': raw if source is not None else None,
        'last_distinct_quote_mono_ns': None if last_change is None else str(last_change),
        'source_age_raw_ns': None if raw_age is None else str(raw_age),
        'silence_ns': None if last_change is None else str(max(0, sample.monotonic - last_change)),
        'age_quality': quality,
        'reason': reason,
        'quote_session': None if session is None else session['session_id'],
    }
    return (source if quality in {'VALID', 'CLOCK_UNVERIFIED'} else None), observation


def today_open_volume(adapter: Any, code: str, day: str, orders: Any, trades: Any) -> int:
    """Count today's broker-confirmed open fills plus pending local open order remainder."""
    opened = 0
    for tr in (trades or {}).values():
        if adapter._contract(tr) != code or getattr(tr, 'offset', '') != 'OPEN':
            continue
        stamp = getattr(tr, 'trade_date_time', None)
        attribution, _ = classify_trading_day_attribution(
            adapter.calendar,
            code,
            target_trading_day=day,
            source_time_ns=stamp if type(stamp) is int and stamp > 0 else None,
        )
        if attribution == ATTRIBUTION_CONFIRMED_OTHER_DAY:
            continue
        try:
            opened += native_integer(getattr(tr, 'volume', 0), minimum=1)
        except TraderError:
            continue
    for order in (orders or {}).values():
        if (
            order.get('contract_id') == code
            and order.get('effect') == 'OPEN'
            and not execution_resolved(order)
            and order.get('native_trading_day', day) == day
        ):
            opened += max(0, int(order.get('original_qty', 0)) - int(order.get('filled_qty', 0)))
    return opened


def build_market(
    adapter: Any,
    code: str,
    day: str,
    now: datetime,
    funds: Any,
    previous: dict[str, Any],
    external: Any,
    orders: dict[str, Any],
    *,
    quote_time: datetime | None = None,
    window: dict[str, Any] | None = None,
    observation: dict[str, Any] | None = None,
    external_active: Any = None,
    sample: Any = None,
    trades: Any = None,
    position_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if window is None:
        window = phase_query(adapter.calendar, code, utc(now))
    active = bool(window['is_trading'] and window['trading_day'] == day)
    periods = [period for period in adapter.periods[code] if period['trading_day'] == day]
    session = (
        window['session']
        if active
        else next((period for period in periods if datetime.fromisoformat(period['open_utc']) > now), periods[-1])
    )
    use_unified_snapshot = bool(
        position_snapshot is not None and position_snapshot.get('account_mapping_supported')
    )
    position_entry = position_snapshot['entries'].get(code) if use_unified_snapshot else None
    position = None if use_unified_snapshot else adapter.api.get_position(code, account=adapter.account)
    quote = adapter.quotes[code]
    tick = adapter._tick(code, quote, session, quote_time) if active else None
    active_ext = bool(external if external_active is None else external_active)
    sample_for_perm = (
        sample
        if sample is not None
        else ClockSample(utc_text(now), str(time.monotonic_ns()), getattr(adapter, '_clock_epoch', None))
    )
    has_valid_quote = bool(
        tick is not None
        and (
            observation is None
            or observation.get('age_quality') == 'VALID'
            or (
                observation.get('age_quality') == 'CLOCK_UNVERIFIED'
                and observation.get('reason') == 'QUOTE_LEADS_LOCAL_UTC'
            )
        )
    )
    result: dict[str, Any] = {
        'contract_id': code,
        'session_open': session['open_utc'],
        'session_close': session['close_utc'],
        'opening_session': session['is_opening_session'],
        'ticks': [] if tick is None else [tick],
        'external_orders': active_ext,
        'standalone_external_model': True,
        'external_active_orders': active_ext,
        'native_coverage': window['complete'],
        'market_session_active': active,
        'market_permission': adapter._current_permission(
            code,
            sample_for_perm,
            quote_time=quote_time,
            calendar_phase=window,
            has_valid_quote=has_valid_quote,
        ),
    }
    prof = getattr(adapter, 'profile', None)
    if prof is not None:
        result['limit_fallback_ratio'] = str(prof.to_record()['settings']['trade'].get('limit_fallback_ratio', '0.01'))
    if observation is not None:
        prior_liquidation = next(
            (
                period
                for period in reversed(periods)
                if period['force_close_at_end'] and datetime.fromisoformat(period['close_utc']) <= now
            ),
            None,
        )
        result.update(
            calendar_session_id=session['session_id'] if active else None,
            calendar_reason=(
                'CALENDAR_COVERAGE_UNKNOWN'
                if not window['complete']
                else 'CABINET_DAY_UNPROVED'
                if window['is_trading'] and not active
                else None
            ),
            prior_liquidation=prior_liquidation,
            quote_observation=observation
            | {
                'native_candle_id': None if tick is None else tick['candle_id'],
                'native_candle_ns': None if tick is None else tick['native_candle_ns'],
            },
        )
    if use_unified_snapshot:
        if position_entry is not None:
            for field in POSITION_FIELDS:
                result[field] = position_entry[field]
            for field in CLOSE_FROZEN_FIELDS:
                if field in position_entry:
                    result[field] = position_entry[field]
            if not position_entry.get('buckets_consistent', True):
                result['position_buckets_inconsistent'] = True
                for side in ('long', 'short'):
                    total_qty = int(result[f'{side}_qty'])
                    today_qty = min(total_qty, max(0, int(result[f'{side}_today'])))
                    result[f'{side}_today'] = today_qty
                    result[f'{side}_historical'] = max(0, total_qty - today_qty)
        else:
            result.update(ZERO_POSITION_FIELDS)
            if (
                position_snapshot.get('read_failed')
                or code in (position_snapshot.get('invalid_contracts') or ())
            ):
                result['position_known'] = False
    else:
        for field, native in POSITION_FIELDS.items():
            result[field] = native_integer(getattr(position, native))
        result.update(close_freezes(position))
    if active:
        if adapter.grant is not None and previous.get('position'):
            result['max_order_qty'] = adapter.grant.value['max_order_quantity']
        end_hour = datetime.fromisoformat(session['close_utc']).astimezone(BEIJING).hour
        if end_hour == 15 or end_hour >= 21 or end_hour < 3:
            result['entry_close'] = session['close_utc']
        if session['force_close_at_end']:
            result['liquidation_at'] = session['close_utc']
        if adapter._is_morning_opening_session(session):
            result['morning_open_price'] = adapter._morning_open_price(code, quote, periods, session)
    if (
        tick
        and (night := previous.get('night_reference'))
        and not night['complete']
        and not is_night_session(datetime.fromisoformat(session['open_utc']))
        and adapter.calendar.query(code, night['native_time'])['trading_day'] == day
    ):
        result['night_boundary'] = night['native_time']
    raw_quote_margin = format_amount(getattr(quote, 'margin', None), rounding=ROUND_CEILING)
    quote_margin = raw_quote_margin if price_value(raw_quote_margin) is not None else None
    result.update(
        available=format_amount(funds.available, rounding=ROUND_FLOOR),
        equity=format_amount(funds.balance, rounding=ROUND_FLOOR),
        margin=format_amount(funds.margin, rounding=ROUND_CEILING),
        frozen_margin=format_amount(funds.frozen_margin, rounding=ROUND_CEILING),
        margin_per_lot=quote_margin,
        margin_per_lot_source='QUOTE_INTERNAL' if quote_margin is not None else 'ESTIMATED_15PCT',
        multiplier=format_amount(getattr(quote, 'volume_multiple', None)),
        symbol_margin=format_amount(getattr(position, 'margin', None), rounding=ROUND_CEILING),
    )
    if result['symbol_margin'] is None and not (result['long_qty'] or result['short_qty']):
        result['symbol_margin'] = '0'
    risk = number(funds.risk_ratio)
    if risk is not None and -1 < Decimal(risk) < 10**16:
        result['risk_ratio'] = decimal_text(Decimal(risk).quantize(Decimal('0.000000000001'), rounding=ROUND_FLOOR))
    result['pending_margin'] = '0'
    expiry = expiry_date(getattr(quote, 'expire_datetime', None))
    if expiry is not None and now is not None:
        midnight = datetime.combine(expiry, datetime.min.time(), tzinfo=BEIJING)
        result['days_to_expiry'] = str((midnight - (quote_time or now).astimezone(BEIJING)).days)
    for field, native in (('min_order_qty', 'min_limit_order_volume'), ('max_order_qty', 'max_limit_order_volume')):
        value = getattr(quote, native, None)
        if value is not None and active and not (type(value) is int and value == 0):
            actual = native_integer(value, minimum=1)
            result[field] = min(actual, result.get(field, actual))
    if active:
        open_min_raw = getattr(quote, 'open_min_limit_order_volume', None)
        if open_min_raw is not None and not (type(open_min_raw) is int and open_min_raw == 0):
            open_min = native_integer(open_min_raw, minimum=1)
            result['open_min_order_qty'] = max(open_min, result.get('min_order_qty', open_min))
        open_max_raw = getattr(quote, 'open_max_limit_order_volume', None)
        if open_max_raw is not None and not (type(open_max_raw) is int and open_max_raw == 0):
            open_max = native_integer(open_max_raw, minimum=1)
            result['open_max_order_qty'] = min(open_max, result.get('max_order_qty', open_max))
        open_limit_raw = getattr(quote, 'open_limit', None)
        if open_limit_raw is not None and not (type(open_limit_raw) is int and open_limit_raw == 0):
            open_limit_val = native_integer(open_limit_raw, minimum=0)
            if open_limit_val > 0:
                result['open_limit'] = open_limit_val
                result['today_open_volume'] = today_open_volume(adapter, code, day, orders, trades)
    return result


def _minute_chart_rows_signature(rows: list[tuple[Any, ...]]) -> tuple[int, tuple[tuple[Any, ...], ...]]:
    normalized = tuple(
        tuple(('NaN',) if isinstance(v, float) and math.isnan(v) else v for v in row)
        for row in rows
    )
    return len(rows), normalized


def minute_chart_raw_snapshot(adapter: Any) -> dict[str, Any]:
    """Extract raw minute OHLC tuples on the Owner thread with signature + 2s cache."""
    now = time.monotonic()
    raw_cache = getattr(adapter, '_minute_chart_raw_cache', None)
    if raw_cache is None:
        raw_cache = {}
        adapter._minute_chart_raw_cache = raw_cache
    sig_cache = getattr(adapter, '_minute_chart_signature', None)
    if sig_cache is None:
        sig_cache = {}
        adapter._minute_chart_signature = sig_cache
    if adapter._minute_chart_sample_at is None:
        raw_cache.clear()
        sig_cache.clear()
    elif now - adapter._minute_chart_sample_at < 2:
        return raw_cache
    ready = getattr(adapter.api, 'is_serial_ready', None)
    raw_result: dict[str, Any] = {}
    changed = False
    for code, serial in adapter.minutes.items():
        try:
            if callable(ready) and not ready(serial):
                continue
            tail = serial.tail(48)
            rows = adapter._extract_raw_bar_rows(tail)
            sig = _minute_chart_rows_signature(rows)
            if sig_cache.get(code) == sig and code in raw_cache:
                raw_result[code] = raw_cache[code]
            else:
                raw_result[code] = rows
                sig_cache[code] = sig
                changed = True
        except (AttributeError, TypeError, ValueError, ArithmeticError):
            continue
    if set(raw_result) != set(raw_cache):
        changed = True
    adapter._minute_chart_sample_at = now
    if changed or not raw_cache:
        adapter._minute_chart_raw_cache = raw_result
        adapter._minute_chart_cache = {}
    return adapter._minute_chart_raw_cache


def minute_chart_bars(adapter: Any) -> dict[str, Any]:
    """Return a bounded display-only copy of the owner's native minute serials."""
    raw = minute_chart_raw_snapshot(adapter)
    if adapter._minute_chart_cache:
        return adapter._minute_chart_cache
    from online_trader.dsv_runtime.standalone_projection import format_minute_chart_bars

    adapter._minute_chart_cache = format_minute_chart_bars(raw)
    return adapter._minute_chart_cache


def observe_auxiliary_market_feed(adapter: Any, market: Any, sample: Any, trading_day: str) -> None:
    """P1 shadow-only observation: never alters strategy ticks or entry gates."""
    manager = getattr(adapter, '_market_feed_manager', None)
    if manager is None or not manager.observe_active:
        return
    try:
        all_codes = tuple(adapter.dispatch_market.keys()) or adapter.contracts
        manager.update_subscriptions(all_codes)
        source_epoch = adapter._current_source_epoch() or 1
        try:
            epoch_int = int(source_epoch)
        except (TypeError, ValueError):
            epoch_int = 1
        for code, entry in (market or {}).items():
            ticks = entry.get('ticks') or ()
            if not ticks:
                continue
            obs = entry.get('quote_observation') or {}
            raw_first = obs.get('last_distinct_quote_mono_ns')
            try:
                first_obs_ns = int(raw_first) if raw_first is not None else int(sample.monotonic)
            except (TypeError, ValueError):
                first_obs_ns = int(sample.monotonic)
            manager.observe_tq_tick(
                code,
                ticks[-1],
                observation=obs,
                source_epoch=epoch_int,
                received_mono_ns=first_obs_ns,
                owner_consumed_mono_ns=int(sample.monotonic),
                trading_day=trading_day,
                session_id=entry.get('calendar_session_id'),
                quote_obj=adapter.quotes.get(code),
            )
        manager.drain_auxiliary()
        if isinstance(adapter.market_health, dict):
            from online_trader.dsv_runtime.market_health import attach_auxiliary_feed_health

            adapter.market_health = attach_auxiliary_feed_health(adapter.market_health, manager.projection_summary())
    except Exception as error:
        adapter._emit_throttled_diag(
            ('aux_market_feed', 'observe'),
            'MD_AUX_OBSERVE_FAILED',
            reason=type(error).__name__,
        )


def pump_auxiliary_market_feed(adapter: Any) -> int:
    """Drain auxiliary CTP quotes independently of TQ round commits or disconnects."""
    manager = getattr(adapter, '_market_feed_manager', None)
    if manager is None or not manager.observe_active:
        return 0
    try:
        all_codes = tuple(adapter.dispatch_market.keys()) or adapter.contracts
        manager.update_subscriptions(all_codes)
        processed = manager.drain_auxiliary()
        if isinstance(adapter.market_health, dict):
            from online_trader.dsv_runtime.market_health import attach_auxiliary_feed_health

            adapter.market_health = attach_auxiliary_feed_health(adapter.market_health, manager.projection_summary())
        return processed
    except Exception as error:
        adapter._emit_throttled_diag(
            ('aux_market_feed', 'pump'),
            'MD_AUX_PUMP_FAILED',
            reason=type(error).__name__,
        )
        return 0


def safe_market_feed_summary(adapter: Any) -> Any:
    manager = getattr(adapter, '_market_feed_manager', None)
    if manager is None:
        return None
    try:
        return manager.projection_summary()
    except Exception as error:
        adapter._emit_throttled_diag(
            ('aux_market_feed', 'projection'),
            'MD_AUX_PROJECTION_FAILED',
            reason=type(error).__name__,
        )
        return None


def display_market_details(
    adapter: Any,
    code: str,
    trading_day: str | None = None,
    *,
    fresh: bool = False,
) -> dict[str, Any]:
    """Return bounded display-only quote and rollover metadata for Workbench views."""
    details: dict[str, Any] = {}
    quote = adapter.quotes.get(code)
    if fresh and quote is not None:
        for field in (
            'open',
            'pre_settlement',
            'settlement',
            'volume',
            'open_interest',
            'bid_volume1',
            'ask_volume1',
            'commission',
        ):
            try:
                value = number(getattr(quote, field, None))
            except (AttributeError, TypeError, ValueError, ArithmeticError, TraderError):
                value = None
            if value is not None:
                details[field] = value
        for side in ('ask', 'bid'):
            for level in range(2, 6):
                price = number(getattr(quote, f'{side}_price{level}', None))
                if price is None or price_value(price) is None:
                    continue
                details[f'{side}{level}'] = price
                size = number(getattr(quote, f'{side}_volume{level}', None))
                if size is not None and Decimal(size) >= 0:
                    details[f'{side}_volume{level}'] = size
    reader = getattr(adapter.connection, 'rollover_market_facts', None)
    if callable(reader) and trading_day:
        try:
            facts = reader(code, trading_day)
        except (AttributeError, TypeError, ValueError, OSError, TraderError):
            facts = None
        if facts:
            details['rollover'] = facts
    return details


def projection_market_snapshot(
    adapter: Any,
    contracts: Any,
    trading_day: str | None,
    symbols_state: dict[str, Any] | None,
) -> dict[str, Any]:
    """Capture pure-data projection inputs on the Owner thread for off-thread rendering."""
    dispatch_copy: dict[str, dict[str, Any]] = {}
    details_copy: dict[str, dict[str, Any]] = {}
    for contract in contracts:
        market = adapter.dispatch_market.get(contract) or {}
        mtick = (market.get('ticks') or [None])[-1]
        dispatch_copy[contract] = {
            key: market.get(key)
            for key in ('long_qty', 'short_qty', 'margin_per_lot', 'multiplier', 'market_session_active', 'market_permission')
        }
        if mtick is not None and mtick.get('last') is not None:
            dispatch_copy[contract]['last_price'] = mtick.get('last')
        dispatch_copy[contract].update({key: market[key] for key in
            ('manual_long', 'manual_short', 'manual_protected_long', 'manual_protected_short',
             'manual_force_close', 'position_known')
            if key in market})
        sym = (symbols_state or {}).get(contract) or {}
        tick = sym.get('tick') or {}
        quote_obs = sym.get('quote_observation') or {}
        fresh = bool(
            tick and quote_obs.get('age_quality') == 'VALID' and sym.get('market_session_active') is not False
        )
        details = adapter.display_market_details(contract, trading_day, fresh=fresh)
        if details:
            details_copy[contract] = details
    unconfigured_dispatch: dict[str, dict[str, Any]] = {}
    configured_set = set(contracts)
    for contract, market in adapter.dispatch_market.items():
        if contract in configured_set:
            continue
        utick = (market.get('ticks') or [None])[-1]
        unconfigured_dispatch[contract] = {
            'long_qty': market.get('long_qty', 0),
            'manual_long': market.get('manual_long', 0),
            'manual_short': market.get('manual_short', 0),
            'manual_protected_long': market.get('manual_protected_long', market.get('manual_long', 0)),
            'manual_protected_short': market.get('manual_protected_short', market.get('manual_short', 0)),
            'manual_force_close': market.get('manual_force_close', False),
            'short_qty': market.get('short_qty', 0),
            'long_today': market.get('long_today', 0),
            'long_historical': market.get('long_historical', 0),
            'short_today': market.get('short_today', 0),
            'short_historical': market.get('short_historical', 0),
            'market_session_active': market.get('market_session_active', True),
            'last_price': None if utick is None else utick.get('last'),
            'calendar_reason': market.get('calendar_reason'),
        }
    sched_cache = getattr(adapter, '_schedule_display_cache', None)
    if sched_cache is None:
        sched_cache = {}
        adapter._schedule_display_cache = sched_cache
    sched_key = (trading_day, tuple(contracts))
    if sched_key not in sched_cache:
        from online_trader.dsv_runtime.standalone_projection import _schedule_display

        sched_cache[sched_key] = _schedule_display(adapter, trading_day, list(contracts))
    return {
        'profile_hash': adapter.profile.content_hash,
        'calendar_hash': adapter.grant.value['calendar_hash'] if adapter.grant is not None else None,
        'broker_connected': bool(adapter.connection and adapter.connection.broker_connected),
        'adapter_synchronized': bool(adapter.synchronized),
        'clock_health': copy.deepcopy(adapter._health) if isinstance(adapter._health, dict) else None,
        'market_health': copy.deepcopy(getattr(adapter, 'market_health', None)),
        'schedule_display': sched_cache[sched_key],
        'dispatch_market': dispatch_copy,
        'unconfigured_dispatch_market': unconfigured_dispatch,
        'market_details': details_copy,
        'minute_raw': adapter.minute_chart_raw_snapshot(),
        'market_feed': adapter._safe_market_feed_summary(),
    }
