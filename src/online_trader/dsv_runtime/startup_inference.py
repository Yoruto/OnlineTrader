"""Strict strategy-proved Plan B startup inference for Standalone Runtime.

Pure deterministic module: no SDK, SQLite, UI, I/O or system clock access.
Infers which existing broker positions and intraday counters can be strictly
proved under the configured DSV strategy rules; any unprovable or excess
holdings resolve to target 0 so they flatten upon strategy ARM.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from online_trader.domain.values import decimal_text
from online_trader.dsv_core.entry_rules import geometry_limit, trigger_prices
from online_trader.dsv_core.transition import price_value, protect
from online_trader.gateway.native_days import (
    ATTRIBUTION_CONFIRMED_OTHER_DAY,
    ATTRIBUTION_CONFIRMED_TODAY,
    ATTRIBUTION_UNCONFIRMED,
    classify_trading_day_attribution,
)


_BEIJING = timezone(timedelta(hours=8))

TRADE_ATTRIBUTION_CONFIRMED_TODAY = ATTRIBUTION_CONFIRMED_TODAY
TRADE_ATTRIBUTION_CONFIRMED_OTHER_DAY = ATTRIBUTION_CONFIRMED_OTHER_DAY
TRADE_ATTRIBUTION_UNCONFIRMED = ATTRIBUTION_UNCONFIRMED

STARTUP_VERDICT_PROVED = 'PROVED'
STARTUP_VERDICT_UNPROVED = 'UNPROVED'
STARTUP_VERDICT_EVIDENCE_PENDING = 'EVIDENCE_PENDING'


def _utc(value):
    if type(value) is not str:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _trade_time_utc(trade):
    if 'timestamp_utc' in trade and trade['timestamp_utc']:
        return _utc(trade['timestamp_utc'])
    stamp = trade.get('source_time_ns')
    if stamp is not None:
        try:
            ns = int(stamp)
            if ns > 0:
                sec, rem = divmod(ns, 1_000_000_000)
                return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
                    seconds=sec, microseconds=rem // 1000)
        except (TypeError, ValueError):
            pass
    return None


def _minute_floor(dt):
    return dt.replace(second=0, microsecond=0)


def _bar_time_utc(bar):
    if bar.get('time_utc'):
        return _utc(bar['time_utc'])
    stamp = bar.get('datetime_ns') or bar.get('datetime')
    if stamp is not None:
        try:
            ns = int(stamp)
            if ns > 0:
                sec, rem = divmod(ns, 1_000_000_000)
                return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
                    seconds=sec, microseconds=rem // 1000)
        except (TypeError, ValueError):
            pass
    return None


def _classify_trading_day_attribution(
    dt: datetime | None,
    *,
    item_trading_day: str | None,
    trading_day: str,
    parsed_windows: list[tuple[datetime, datetime]] | list[dict],
    calendar=None,
    contract_id: str = '',
) -> str:
    """Classify an event into CONFIRMED_TODAY, CONFIRMED_OTHER_DAY, or UNCONFIRMED."""
    session_windows: list[dict] = []
    for item in (parsed_windows or ()):
        if isinstance(item, dict):
            session_windows.append(item)
        elif isinstance(item, tuple) and len(item) >= 2:
            o_dt, c_dt = item[0], item[1]
            is_open = bool(item[2]) if len(item) >= 3 else False
            if isinstance(o_dt, datetime) and isinstance(c_dt, datetime):
                session_windows.append({
                    'trading_day': str(trading_day),
                    'open_utc': o_dt,
                    'close_utc': c_dt,
                    'is_opening_session': is_open,
                })
    attribution, _reason = classify_trading_day_attribution(
        calendar,
        contract_id,
        target_trading_day=str(trading_day),
        timestamp_utc=dt,
        item_trading_day=item_trading_day,
        session_windows=session_windows or None,
    )
    return attribution


def _belongs_to_trading_day(
    dt: datetime | None,
    *,
    item_trading_day: str | None,
    trading_day: str,
    parsed_windows: list[tuple[datetime, datetime]] | list[dict],
    calendar=None,
    contract_id: str = '',
) -> bool:
    """Return True if ``dt`` is confirmed to belong to ``trading_day``."""
    return (
        _classify_trading_day_attribution(
            dt,
            item_trading_day=item_trading_day,
            trading_day=trading_day,
            parsed_windows=parsed_windows,
            calendar=calendar,
            contract_id=contract_id,
        )
        == TRADE_ATTRIBUTION_CONFIRMED_TODAY
    )


def _parse_day_session_windows(raw_windows, calendar, contract_id: str, trading_day: str) -> list[tuple[datetime, datetime]]:
    """Return sorted UTC (open_dt, close_dt) tuples for ``trading_day``."""
    items = list(raw_windows or ())
    if not items and calendar is not None and hasattr(calendar, 'contract_sessions'):
        items = [
            p for p in (calendar.contract_sessions(contract_id) or ())
            if p.get('trading_day') == trading_day
        ]
    windows: list[tuple[datetime, datetime]] = []
    for item in items:
        if isinstance(item, dict):
            item_day = item.get('trading_day')
            if item_day is not None and str(item_day) != str(trading_day):
                continue
            raw_o, raw_c = item.get('open_utc'), item.get('close_utc')
            o_dt = raw_o.astimezone(timezone.utc) if isinstance(raw_o, datetime) else _utc(raw_o)
            c_dt = raw_c.astimezone(timezone.utc) if isinstance(raw_c, datetime) else _utc(raw_c)
        elif isinstance(item, tuple) and len(item) >= 2:
            o_dt, c_dt = item[0], item[1]
        else:
            continue
        if isinstance(o_dt, datetime) and isinstance(c_dt, datetime):
            if o_dt.utcoffset() is None:
                o_dt = o_dt.replace(tzinfo=timezone.utc)
            if c_dt.utcoffset() is None:
                c_dt = c_dt.replace(tzinfo=timezone.utc)
            windows.append((o_dt.astimezone(timezone.utc), c_dt.astimezone(timezone.utc)))
    windows.sort(key=lambda pair: pair[0])
    return windows


def _replay_protection_prices(position: dict, prices: tuple, settings: dict, spec: dict) -> tuple[dict, str | None]:
    for price in prices:
        position, events = protect(position, {'last': str(price)}, settings, spec)
        for event in events:
            remaining = event.get('remaining')
            if remaining == 0:
                return position, event['reason']
            if remaining is not None and remaining < position['owned']:
                position = position | {'owned': remaining, 'exit_target': None}
    return position, None


def _evaluate_side_plan_b(
    *,
    side: str,
    today_qty: int,
    open_lots: list[dict],
    spec: dict,
    trade_settings: dict,
    market: dict,
    bars: list[dict],
):
    """Strictly verify whether ``today_qty`` on ``side`` is strategy-proved."""
    if today_qty <= 0:
        return 0, None, 'FLAT_SIDE'
    if not open_lots:
        return 0, None, 'UNPROVED_NO_TODAY_FILL'
    lot_qty = sum(int(lot['qty']) for lot in open_lots)
    if lot_qty <= 0:
        return 0, None, 'UNPROVED_NO_TODAY_FILL'

    open_offset = float(spec.get('open_offset') or 0)
    stop_offset = float(spec.get('stop_offset') or 0)
    profit_offset = float(spec.get('profit_offset') or 0)
    if min(open_offset, stop_offset, profit_offset) <= 0:
        return 0, None, 'UNPROVED_OFFSETS_UNAVAILABLE'

    earliest_lot = open_lots[0]
    t_open = earliest_lot['time']
    if t_open is None or any(lot.get('time') is None for lot in open_lots):
        return 0, None, 'UNPROVED_MISSING_FILL_TIME'

    # Check entry trading window constraints.
    civil = t_open.astimezone(_BEIJING)
    if not trade_settings.get('participate_auction', True):
        if civil.hour in (8, 20) and civil.minute >= 55:
            return 0, None, 'UNPROVED_OUTSIDE_ENTRY_WINDOW'
    sess_open = _utc(market.get('session_open'))
    sess_close = _utc(market.get('session_close'))
    if sess_open is not None and sess_close is not None:
        if sess_open <= t_open < sess_close:
            if trade_settings.get('no_open_after_open') and market.get('opening_session', True):
                wait = float(trade_settings.get('no_open_after_open_minutes') or 0) * 60
                if wait > 0 and 0 <= (t_open - sess_open).total_seconds() <= wait:
                    return 0, None, 'UNPROVED_OUTSIDE_ENTRY_WINDOW'
            no_before_close = float(trade_settings.get('no_open_before_close_minutes') or 0) * 60
            if no_before_close > 0 and 0 <= (sess_close - t_open).total_seconds() <= no_before_close:
                return 0, None, 'UNPROVED_OUTSIDE_ENTRY_WINDOW'

    # Find matching minute bar for opening fill.
    if not bars:
        return 0, None, 'UNPROVED_NO_KLINE_EVIDENCE'
    open_minute = _minute_floor(t_open)
    open_bar_idx = None
    for idx, bar in enumerate(bars):
        b_time = bar['time']
        if b_time is not None and _minute_floor(b_time) == open_minute:
            open_bar_idx = idx
            break
    if open_bar_idx is None:
        return 0, None, 'UNPROVED_NO_KLINE_EVIDENCE'

    prefix_bars = bars[:open_bar_idx + 1]
    cum_high = max(b['high'] for b in prefix_bars)
    cum_low = min(b['low'] for b in prefix_bars)
    lines = trigger_prices(cum_high, cum_low, open_offset)
    geom = geometry_limit(open_offset, stop_offset)
    if geom > 0 and (cum_high - cum_low) >= geom:
        return 0, None, 'UNPROVED_SIGNAL_MISMATCH'

    open_bar = bars[open_bar_idx]
    theory = float(lines[side])
    if side == 'LONG' and open_bar['high'] < theory:
        return 0, None, 'UNPROVED_SIGNAL_MISMATCH'
    if side == 'SHORT' and open_bar['low'] > theory:
        return 0, None, 'UNPROVED_SIGNAL_MISMATCH'

    total_notional = sum(Decimal(str(lot['price'])) * int(lot['qty']) for lot in open_lots)
    avg_entry = float(total_notional / Decimal(lot_qty))
    slip_ratio = max(
        float(trade_settings.get('entry_slip_ratio') or 0),
        float(trade_settings.get('chase_slip_ratio') or 0),
    )
    cap_dist = max(1.0, round(open_offset * slip_ratio))
    if side == 'LONG' and (avg_entry > theory + cap_dist or avg_entry < cum_low - cap_dist):
        return 0, None, 'UNPROVED_SIGNAL_MISMATCH'
    if side == 'SHORT' and (avg_entry < theory - cap_dist or avg_entry > cum_high + cap_dist):
        return 0, None, 'UNPROVED_SIGNAL_MISMATCH'

    # Cap by strategy configured volume.
    order_vol = int(spec.get('order_volume') or 0)
    max_vol = int(trade_settings.get('max_volume') or 0)
    if order_vol > 0 and max_vol > 0:
        qty_cap = min(order_vol, max_vol)
    elif order_vol > 0:
        qty_cap = order_vol
    elif max_vol > 0:
        qty_cap = max_vol
    else:
        qty_cap = today_qty
    proved_base_qty = min(today_qty, lot_qty, qty_cap)
    if proved_base_qty <= 0:
        return 0, None, 'UNPROVED_QUANTITY_ZERO'

    # Replay subsequent bars + current tick through protection rules.
    sim_pos = {
        'direction': side,
        'theory': decimal_text(Decimal(str(theory))),
        'stop': decimal_text(Decimal(str(stop_offset))),
        'profit': decimal_text(Decimal(str(profit_offset))),
        'owned': proved_base_qty,
        'peak': '0',
        'protected': False,
        'half_stage': 0,
        'exit_target': None,
    }
    # Extremes in the entry minute may precede or follow the fill.
    # Only compare protection-relevant state; peak alone does not change behavior unless trailing stop is enabled.
    trailing_on = float(trade_settings.get('trailing_activate_ratio') or 0) > 0

    def _state_sig(pos: dict) -> tuple:
        base = (pos['owned'], pos['protected'], pos['half_stage'], pos.get('exit_target'))
        return (*base, pos['peak']) if trailing_on else base

    entry_paths = [(open_bar['close'],), (open_bar['high'], open_bar['close']),
                   (open_bar['low'], open_bar['close']),
                   (open_bar['high'], open_bar['low'], open_bar['close']),
                   (open_bar['low'], open_bar['high'], open_bar['close'])]
    outcomes = [_replay_protection_prices(sim_pos, path, trade_settings, spec) for path in entry_paths]
    sim_pos, exit_reason = outcomes[0]
    base_sig = _state_sig(sim_pos)
    if any(reason != exit_reason or (reason is None and _state_sig(position) != base_sig) for position, reason in outcomes):
        return 0, None, 'UNPROVED_INTRABAR_PROTECTION_ORDER'
    for bar in bars[open_bar_idx + 1:]:
        if exit_reason is not None:
            break
        high_first, high_exit = _replay_protection_prices(
            sim_pos, (bar['open'], bar['high'], bar['low'], bar['close']), trade_settings, spec,
        )
        low_first, low_exit = _replay_protection_prices(
            sim_pos, (bar['open'], bar['low'], bar['high'], bar['close']), trade_settings, spec,
        )
        if high_exit != low_exit or (high_exit is None and _state_sig(high_first) != _state_sig(low_first)):
            return 0, None, 'UNPROVED_INTRABAR_PROTECTION_ORDER'
        sim_pos, exit_reason = high_first, high_exit
        if exit_reason is not None:
            break
    tick = market.get('tick')
    if exit_reason is None and tick is not None and price_value(tick.get('last')) is not None:
        sim_pos, exit_reason = _replay_protection_prices(sim_pos, (tick['last'],), trade_settings, spec)
    if exit_reason is not None:
        return 0, {
            'exit_reason': exit_reason,
            'day_stop_triggered': (
                (exit_reason == 'TAKE_PROFIT' and bool(trade_settings.get('stop_day_on_profit', True)))
                or (exit_reason == 'TRAILING_STOP' and bool(trade_settings.get('stop_day_on_trailing')))
                or (exit_reason in {'PROTECTION_ACTIVATED', 'PROTECTED_FLOOR'} and bool(trade_settings.get('protect_stop_day')))
            ),
        }, 'PROVED_SHOULD_HAVE_EXITED'

    final_qty = min(today_qty, int(sim_pos['owned']))
    if final_qty <= 0:
        return 0, None, 'PROVED_SHOULD_HAVE_EXITED'

    return final_qty, {
        'direction': side,
        'quantity': final_qty,
        'theory': sim_pos['theory'],
        'stop': sim_pos['stop'],
        'profit': sim_pos['profit'],
        'peak': sim_pos['peak'],
        'protected': bool(sim_pos['protected']),
        'half_stage': int(sim_pos['half_stage']),
        'entry_avg': decimal_text(Decimal(str(avg_entry))),
        'entry_ms': str(int(t_open.timestamp() * 1000)),
        'entry_at': str(t_open.timestamp()),
    }, 'PROVED_OPEN_MATCH'


def summarize_today_trades(
    *,
    contract_id: str,
    spec: dict,
    trade_settings: dict,
    today_trades: list[dict] | None,
) -> dict:
    """Lightweight FIFO summary of today's broker trades for intraday business statistics."""
    parsed_trades = []
    unconfirmed_count = 0
    for idx, tr in enumerate(today_trades or ()):
        attribution = tr.get('attribution') or TRADE_ATTRIBUTION_CONFIRMED_TODAY
        if attribution == TRADE_ATTRIBUTION_CONFIRMED_OTHER_DAY:
            continue
        direction = tr.get('direction')
        offset = tr.get('offset')
        qty = int(tr.get('quantity') or 0)
        if direction not in {'BUY', 'SELL'} or offset not in {'OPEN', 'CLOSE', 'CLOSETODAY', 'CLOSEYESTERDAY'}:
            continue
        if qty <= 0 or price_value(tr.get('price')) is None:
            continue
        if attribution == TRADE_ATTRIBUTION_UNCONFIRMED:
            unconfirmed_count += 1
            continue
        parsed_trades.append({
            'seq': idx,
            'target_id': tr.get('target_id'),
            'locally_booked': bool(tr.get('locally_booked')),
            'order_id': str(tr.get('order_id') or tr.get('native_order_id') or idx),
            'direction': direction,
            'offset': offset,
            'qty': qty,
            'price': Decimal(str(tr['price'])),
            'time': _trade_time_utc(tr),
        })
    parsed_trades.sort(key=lambda r: (r['time'] or datetime.min.replace(tzinfo=timezone.utc), r['seq']))

    open_lots: dict[str, list[dict]] = {'LONG': [], 'SHORT': []}
    open_targets: set[tuple[str, str]] = set()
    external_opens: set[tuple[str, str]] = set()
    target_count = 0
    external_loss = Decimal(0)
    net_loss = Decimal(0)
    stop_streak = 0
    day_stop = False
    day_stop_reason = None
    profit_offset = Decimal(str(spec.get('profit_offset') or 0))
    stop_offset = Decimal(str(spec.get('stop_offset') or 0))

    for tr in parsed_trades:
        if tr['offset'] == 'OPEN':
            side = 'LONG' if tr['direction'] == 'BUY' else 'SHORT'
            identity = (side, tr['target_id'] or tr['order_id'])
            if not tr['locally_booked']:
                external_opens.add(identity)
            if identity not in open_targets:
                open_targets.add(identity)
                target_count += 1
            open_lots[side].append({'qty': tr['qty'], 'price': tr['price']})
        else:
            side = 'SHORT' if tr['direction'] == 'BUY' else 'LONG'
            if tr['offset'] == 'CLOSEYESTERDAY' or (
                contract_id.partition('.')[0] in {'INE', 'SHFE'} and tr['offset'] == 'CLOSE'
            ):
                continue
            rem = tr['qty']
            lots = open_lots[side]
            matched_pnl = Decimal(0)
            matched_qty = 0
            while rem > 0 and lots:
                head = lots[0]
                take = min(rem, head['qty'])
                diff = (tr['price'] - head['price']) if side == 'LONG' else (head['price'] - tr['price'])
                matched_pnl += diff * take
                matched_qty += take
                rem -= take
                head['qty'] -= take
                if head['qty'] <= 0:
                    lots.pop(0)
            if matched_qty > 0:
                avg_move = matched_pnl / Decimal(matched_qty)
                net_loss -= avg_move
                if not tr['locally_booked']:
                    external_loss -= avg_move
                stop_streak = stop_streak + 1 if avg_move < 0 else 0
                if profit_offset > 0 and avg_move >= profit_offset and trade_settings.get('stop_day_on_profit', True):
                    day_stop = True
                    day_stop_reason = '止盈触发'

    max_daily = int(trade_settings.get('max_daily_orders') or 0)
    if max_daily > 0 and target_count >= max_daily:
        day_stop = True
        day_stop_reason = day_stop_reason or 'DAILY_TARGET_LIMIT'
    max_stops = Decimal(str(trade_settings.get('max_net_loss_stops') or 0))
    if max_stops > 0 and stop_offset > 0 and net_loss >= stop_offset * max_stops:
        day_stop = True
        day_stop_reason = day_stop_reason or 'NET_LOSS_STOP'
    return {
        'external_open_count': len(external_opens),
        'external_net_loss': decimal_text(external_loss),
        'target_count': target_count,
        'net_loss': decimal_text(net_loss),
        'stop_streak': stop_streak,
        'day_stop': day_stop,
        'day_stop_reason': day_stop_reason,
        'unconfirmed_trade_count': unconfirmed_count,
    }


def infer_startup_symbol_state(
    *,
    contract_id: str,
    spec: dict,
    trade_settings: dict,
    trading_day: str,
    market: dict,
    today_trades: list[dict] | None = None,
    minute_bars: list[dict] | None = None,
    has_prior_day_force_close: bool = True,
    session_windows: list[dict] | None = None,
    calendar=None,
    evidence: dict | None = None,
) -> dict:
    """Strictly infer startup target & protection baseline for one configured contract."""
    actual_long = int(market.get('long_qty') or 0)
    actual_short = int(market.get('short_qty') or 0)
    raw_long_today = market.get('long_today')
    raw_long_hist = market.get('long_historical')
    raw_short_today = market.get('short_today')
    raw_short_hist = market.get('short_historical')
    long_today = int(actual_long if 'long_today' not in market else (raw_long_today or 0))
    long_hist = int(raw_long_hist or 0)
    short_today = int(actual_short if 'short_today' not in market else (raw_short_today or 0))
    short_hist = int(raw_short_hist or 0)

    def _bucket_valid(total: int, today_key: str, hist_key: str) -> bool:
        if today_key not in market and hist_key not in market:
            return True
        raw_t = market.get(today_key)
        raw_h = market.get(hist_key)
        if total <= 0:
            try:
                t_val = 0 if raw_t is None else int(raw_t)
                h_val = 0 if raw_h is None else int(raw_h)
            except (TypeError, ValueError):
                return False
            return t_val == 0 and h_val == 0
        if raw_t is None or raw_h is None or isinstance(raw_t, bool) or isinstance(raw_h, bool):
            return False
        try:
            t_val = int(raw_t)
            h_val = int(raw_h)
        except (TypeError, ValueError):
            return False
        return t_val >= 0 and h_val >= 0 and (t_val + h_val) == total

    raw_windows = list(session_windows or ())

    normalized_bars = []
    for raw in (minute_bars or ()):
        t = _bar_time_utc(raw)
        try:
            o, h, l, c = (float(raw['open']), float(raw['high']), float(raw['low']), float(raw['close']))
        except (KeyError, TypeError, ValueError):
            continue
        if t is None or min(o, h, l, c) <= 0 or l > h:
            continue
        raw_attr = raw.get('attribution')
        if raw_attr in {
            TRADE_ATTRIBUTION_CONFIRMED_TODAY,
            TRADE_ATTRIBUTION_CONFIRMED_OTHER_DAY,
            TRADE_ATTRIBUTION_UNCONFIRMED,
        }:
            bar_attr = raw_attr
        else:
            bar_attr = _classify_trading_day_attribution(
                t,
                item_trading_day=raw.get('trading_day'),
                trading_day=trading_day,
                parsed_windows=raw_windows,
                calendar=calendar,
                contract_id=contract_id,
            )
        if bar_attr != TRADE_ATTRIBUTION_CONFIRMED_TODAY:
            continue
        normalized_bars.append({'time': t, 'open': o, 'high': h, 'low': l, 'close': c,
                                'bar_id': raw.get('bar_id')})
    normalized_bars.sort(key=lambda b: b['time'])

    # Partition fills by 3-state trading-day attribution so timeless/unconfirmed fills
    # never corrupt intraday counters, FIFO matching, or day-stop reconstruction.
    parsed_trades = []
    unconfirmed_trades = []
    for idx, tr in enumerate(today_trades or ()):
        offset = str(tr.get('offset') or tr.get('native_offset') or '')
        direction = str(tr.get('direction') or '')
        if direction not in {'BUY', 'SELL'} or offset not in {'OPEN', 'CLOSE', 'CLOSETODAY', 'CLOSEYESTERDAY'}:
            continue
        qty = int(tr.get('quantity') or 0)
        if qty <= 0 or price_value(tr.get('price')) is None:
            continue
        t = _trade_time_utc(tr)
        tr_attr = tr.get('attribution')
        if tr_attr in {
            TRADE_ATTRIBUTION_CONFIRMED_TODAY,
            TRADE_ATTRIBUTION_CONFIRMED_OTHER_DAY,
            TRADE_ATTRIBUTION_UNCONFIRMED,
        }:
            attribution = tr_attr
        else:
            attribution = _classify_trading_day_attribution(
                t,
                item_trading_day=tr.get('trading_day'),
                trading_day=trading_day,
                parsed_windows=raw_windows,
                calendar=calendar,
                contract_id=contract_id,
            )
        if attribution == TRADE_ATTRIBUTION_CONFIRMED_OTHER_DAY:
            continue
        trade_record = {
            'seq': idx,
            'target_id': tr.get('target_id'),
            'locally_booked': bool(tr.get('locally_booked')),
            'trade_id': str(tr.get('trade_id') or tr.get('native_trade_id') or idx),
            'order_id': str(tr.get('order_id') or tr.get('native_order_id') or idx),
            'direction': direction,
            'offset': offset,
            'qty': qty,
            'price': Decimal(str(tr['price'])),
            'time': t,
        }
        if attribution == TRADE_ATTRIBUTION_UNCONFIRMED:
            unconfirmed_trades.append({
                'trade_id': trade_record['trade_id'],
                'order_id': trade_record['order_id'],
                'direction': direction,
                'offset': offset,
                'quantity': qty,
                'price': decimal_text(trade_record['price']),
                'source_time_ns': tr.get('source_time_ns'),
                'attribution': TRADE_ATTRIBUTION_UNCONFIRMED,
                'attribution_reason': tr.get('attribution_reason'),
            })
            continue
        parsed_trades.append(trade_record)
    parsed_trades.sort(key=lambda r: (r['time'] or datetime.min.replace(tzinfo=timezone.utc), r['seq']))

    open_lots: dict[str, list[dict]] = {'LONG': [], 'SHORT': []}
    active_open_identity: dict[str, tuple[str, str] | None] = {'LONG': None, 'SHORT': None}
    open_targets = set()
    target_count = 0
    external_opens = set()
    external_loss = Decimal(0)
    net_loss = Decimal(0)
    stop_streak = 0
    day_stop = False
    day_stop_reason = None
    profit_day_stop = False
    last_signal_bar = None
    night_had_open_fill = False
    profit_offset = Decimal(str(spec.get('profit_offset') or 0))
    stop_offset = Decimal(str(spec.get('stop_offset') or 0))

    for tr in parsed_trades:
        if tr['offset'] == 'OPEN':
            if tr['time'] is not None:
                tr_hour = tr['time'].astimezone(_BEIJING).hour
                if tr_hour >= 18 or tr_hour < 3:
                    night_had_open_fill = True
            side = 'LONG' if tr['direction'] == 'BUY' else 'SHORT'
            if tr['target_id']:
                identity = (side, tr['target_id'])
            elif open_lots[side] and active_open_identity[side] is not None:
                identity = active_open_identity[side]
            else:
                identity = (side, tr['order_id'])
            active_open_identity[side] = identity
            if not tr['locally_booked']:
                external_opens.add(identity)
            if identity not in open_targets:
                open_targets.add(identity)
                target_count += 1
            open_lots[side].append({
                'order_id': tr['order_id'],
                'qty': tr['qty'],
                'price': tr['price'],
                'time': tr['time'],
            })
            if tr['time'] is not None:
                m = _minute_floor(tr['time'])
                for b in normalized_bars:
                    if _minute_floor(b['time']) == m and b.get('bar_id'):
                        last_signal_bar = b['bar_id']
                        break
        else:
            side = 'SHORT' if tr['direction'] == 'BUY' else 'LONG'
            if tr['offset'] == 'CLOSEYESTERDAY' or (contract_id.partition('.')[0] in {'INE', 'SHFE'}
                    and tr['offset'] == 'CLOSE'):
                continue
            rem = tr['qty']
            lots = open_lots[side]
            matched_pnl = Decimal(0)
            matched_qty = 0
            while rem > 0 and lots:
                head = lots[0]
                take = min(rem, head['qty'])
                diff = (tr['price'] - head['price']) if side == 'LONG' else (head['price'] - tr['price'])
                matched_pnl += diff * take
                matched_qty += take
                rem -= take
                head['qty'] -= take
                if head['qty'] <= 0:
                    lots.pop(0)
            if not lots:
                active_open_identity[side] = None
            if matched_qty > 0:
                avg_move = matched_pnl / Decimal(matched_qty)
                net_loss -= avg_move
                if not tr['locally_booked']:
                    external_loss -= avg_move
                if avg_move < 0:
                    stop_streak += 1
                else:
                    stop_streak = 0
                if profit_offset > 0 and avg_move >= profit_offset and trade_settings.get('stop_day_on_profit', True):
                    day_stop = True
                    profit_day_stop = True
                    day_stop_reason = '止盈触发'

    max_daily = int(trade_settings.get('max_daily_orders') or 0)
    if max_daily > 0 and target_count >= max_daily:
        day_stop = True
        day_stop_reason = day_stop_reason or 'DAILY_TARGET_LIMIT'
    max_stops = Decimal(str(trade_settings.get('max_net_loss_stops') or 0))
    if max_stops > 0 and stop_offset > 0 and net_loss >= stop_offset * max_stops:
        day_stop = True
        day_stop_reason = day_stop_reason or 'NET_LOSS_STOP'

    pending_reasons: list[str] = []
    if market.get('position_known') is False:
        pending_reasons.append('POSITION_FACTS_UNAVAILABLE')
    elif not (
        _bucket_valid(actual_long, 'long_today', 'long_historical')
        and _bucket_valid(actual_short, 'short_today', 'short_historical')
    ):
        pending_reasons.append('POSITION_BUCKETS_INCOMPLETE')
    has_today_pos = long_today > 0 or short_today > 0
    needs_kline_evidence = has_today_pos
    if isinstance(evidence, dict):
        if evidence.get('snapshot_complete') is False:
            pending_reasons.append('BROKER_SNAPSHOT_INCOMPLETE')
        if evidence.get('invalid_trade_count', 0) > 0:
            pending_reasons.append('BROKER_TRADE_FACTS_INCOMPLETE')
        if evidence.get('calendar_complete') is False:
            pending_reasons.append('CALENDAR_INCOMPLETE')
        if evidence.get('kline_read_error') and needs_kline_evidence:
            pending_reasons.append('KLINE_READ_ERROR')
        if evidence.get('kline_serial_ready') is False and needs_kline_evidence:
            pending_reasons.append('KLINE_NOT_READY')
        if evidence.get('kline_buffer_truncated') is True and needs_kline_evidence:
            pending_reasons.append('KLINE_BUFFER_TRUNCATED')
    if unconfirmed_trades:
        pending_reasons.append('UNCONFIRMED_TRADE_ATTRIBUTION')

    active_open_sides = [
        (side, open_lots[side])
        for side, side_today in (('LONG', long_today), ('SHORT', short_today))
        if side_today > 0 and open_lots[side]
    ]
    if (
        not profit_day_stop
        and active_open_sides
        and 'KLINE_NOT_READY' not in pending_reasons
        and 'KLINE_READ_ERROR' not in pending_reasons
    ):
        if not normalized_bars:
            pending_reasons.append('KLINE_TODAY_BARS_MISSING')
        else:
            bar_minutes = {_minute_floor(b['time']): idx for idx, b in enumerate(normalized_bars)}
            for _side, lots in active_open_sides:
                t_open = lots[0].get('time')
                if t_open is not None and _minute_floor(t_open) not in bar_minutes:
                    pending_reasons.append('KLINE_OPEN_BAR_MISSING')
            if isinstance(evidence, dict) and 'KLINE_OPEN_BAR_MISSING' not in pending_reasons:
                day_windows = _parse_day_session_windows(raw_windows, calendar, contract_id, trading_day)
                earliest_bar_dt = normalized_bars[0]['time']
                latest_bar_dt = normalized_bars[-1]['time']
                tick = market.get('tick') or {}
                tick_last = float(tick['last']) if price_value(tick.get('last')) is not None else None
                day_low = float(tick['day_low']) if price_value(tick.get('day_low')) is not None else None
                day_high = float(tick['day_high']) if price_value(tick.get('day_high')) is not None else None
                all_bar_low = min(b['low'] for b in normalized_bars)
                all_bar_high = max(b['high'] for b in normalized_bars)
                if evidence.get('kline_covers_day_start') is False:
                    for side, lots in active_open_sides:
                        t_open = lots[0].get('time')
                        if t_open is not None and any(
                            w_close <= _minute_floor(t_open) and earliest_bar_dt >= w_close
                            for _w_open, w_close in day_windows
                        ):
                            pending_reasons.append('KLINE_DAY_RANGE_INCOMPLETE')
                        if (
                            side == 'LONG'
                            and day_low is not None
                            and all_bar_low > day_low
                            and (tick_last is None or tick_last > day_low)
                        ):
                            pending_reasons.append('KLINE_DAY_RANGE_INCOMPLETE')
                        if (
                            side == 'SHORT'
                            and day_high is not None
                            and all_bar_high < day_high
                            and (tick_last is None or tick_last < day_high)
                        ):
                            pending_reasons.append('KLINE_DAY_RANGE_INCOMPLETE')
                tick_dt = _utc(tick.get('native_time'))
                if tick_dt is not None:
                    for _side, lots in active_open_sides:
                        t_open = lots[0].get('time')
                        if t_open is None or tick_dt <= _minute_floor(t_open) + timedelta(minutes=5):
                            continue
                        for w_open, w_close in day_windows:
                            if (
                                w_open <= tick_dt <= w_close
                                and tick_dt - w_open > timedelta(minutes=5)
                                and latest_bar_dt < tick_dt - timedelta(minutes=5)
                            ):
                                pending_reasons.append('KLINE_PROTECTION_TAIL_INCOMPLETE')
                            if (
                                w_open <= t_open < w_close
                                and tick_dt > w_close
                                and latest_bar_dt < w_close - timedelta(minutes=5)
                            ):
                                pending_reasons.append('KLINE_PROTECTION_TAIL_INCOMPLETE')

    pending_reasons = list(dict.fromkeys(pending_reasons))

    base_summary = {
        'contract_id': contract_id,
        'trading_day': trading_day,
        'actual_long': actual_long,
        'actual_short': actual_short,
        'target_long': 0,
        'target_short': 0,
        'external_open_count': len(external_opens),
        'external_net_loss': decimal_text(external_loss),
        'target_count': target_count,
        'net_loss': decimal_text(net_loss),
        'stop_streak': stop_streak,
        'day_stop': day_stop,
        'day_stop_reason': day_stop_reason,
        'last_signal_bar': last_signal_bar,
        'night_had_open_fill': night_had_open_fill,
        'unconfirmed_trade_count': len(unconfirmed_trades),
        'unconfirmed_trades': unconfirmed_trades,
        'proved_position': None,
        'pending_reasons': pending_reasons,
        'evidence_complete': not pending_reasons,
    }

    if pending_reasons:
        return base_summary | {
            'verdict': STARTUP_VERDICT_EVIDENCE_PENDING,
            'reason': pending_reasons[0],
        }

    if actual_long == 0 and actual_short == 0:
        reason = 'FLAT_DAY_STOP_RECONSTRUCTED' if day_stop else 'FLAT_BASELINE'
        return base_summary | {'verdict': STARTUP_VERDICT_PROVED, 'reason': reason}

    # Only a realized take-profit day stop implies no further position should be retained;
    # reaching DAILY_TARGET_LIMIT or NET_LOSS_STOP blocks NEW entries without forcing
    # liquidation of an already strategy-proved open position.
    if profit_day_stop:
        return base_summary | {'verdict': STARTUP_VERDICT_UNPROVED, 'reason': 'DAY_STOP_ACTIVE'}

    if long_today == 0 and short_today == 0 and (long_hist > 0 or short_hist > 0):
        return base_summary | {'verdict': STARTUP_VERDICT_UNPROVED, 'reason': 'UNPROVED_OVERNIGHT_POSITION'}

    # Evaluate today positions per side.
    long_qty_proved, long_meta, long_reason = _evaluate_side_plan_b(
        side='LONG', today_qty=long_today, open_lots=open_lots['LONG'],
        spec=spec, trade_settings=trade_settings, market=market, bars=normalized_bars,
    )
    short_qty_proved, short_meta, short_reason = _evaluate_side_plan_b(
        side='SHORT', today_qty=short_today, open_lots=open_lots['SHORT'],
        spec=spec, trade_settings=trade_settings, market=market, bars=normalized_bars,
    )

    for meta in (long_meta, short_meta):
        if isinstance(meta, dict) and meta.get('day_stop_triggered') and not day_stop:
            base_summary['day_stop'] = True
            base_summary['day_stop_reason'] = meta.get('exit_reason') or 'PROTECT_EXIT'

    if long_qty_proved > 0 and short_qty_proved > 0:
        return base_summary | {'verdict': STARTUP_VERDICT_UNPROVED, 'reason': 'UNPROVED_TWO_SIDED_POSITION'}

    if long_qty_proved > 0:
        reason = 'PROVED_OPEN_MATCH' if actual_long == long_qty_proved and actual_short == 0 else 'PROVED_PARTIAL_RETAIN'
        if actual_short > 0:
            reason = 'PROVED_ONE_SIDE_OPPOSITE_TO_FLATTEN'
        return base_summary | {
            'verdict': STARTUP_VERDICT_PROVED,
            'target_long': long_qty_proved,
            'proved_position': long_meta,
            'reason': reason,
        }

    if short_qty_proved > 0:
        reason = 'PROVED_OPEN_MATCH' if actual_short == short_qty_proved and actual_long == 0 else 'PROVED_PARTIAL_RETAIN'
        if actual_long > 0:
            reason = 'PROVED_ONE_SIDE_OPPOSITE_TO_FLATTEN'
        return base_summary | {
            'verdict': STARTUP_VERDICT_PROVED,
            'target_short': short_qty_proved,
            'proved_position': short_meta,
            'reason': reason,
        }

    # Neither today side proved -> choose informative reason
    if long_today > 0 and long_reason != 'FLAT_SIDE':
        reason = long_reason
    elif short_today > 0 and short_reason != 'FLAT_SIDE':
        reason = short_reason
    else:
        reason = 'UNPROVED_OVERNIGHT_POSITION'
    return base_summary | {'verdict': STARTUP_VERDICT_UNPROVED, 'reason': reason}
