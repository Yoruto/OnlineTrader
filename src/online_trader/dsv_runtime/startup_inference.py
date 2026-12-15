"""Reduce broker-confirmed daily trade facts for account-level strategy statistics."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from online_trader.domain.values import decimal_text
from online_trader.dsv_core.business_statistics import daily_loss_stop_evaluation
from online_trader.dsv_core.transition import price_value
from online_trader.gateway.native_days import (
    ATTRIBUTION_CONFIRMED_OTHER_DAY,
    ATTRIBUTION_CONFIRMED_TODAY,
    ATTRIBUTION_UNCONFIRMED,
)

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


def summarize_today_trades(
    *,
    contract_id: str,
    spec: dict,
    trade_settings: dict,
    trading_day: str,
    today_trades: list[dict] | None,
) -> dict:
    """Reduce confirmed daily fills without restoring a strategy position."""
    parsed = []
    unconfirmed_count = 0
    for sequence, trade in enumerate(today_trades or ()):
        attribution = trade.get('attribution') or TRADE_ATTRIBUTION_CONFIRMED_TODAY
        if attribution == TRADE_ATTRIBUTION_CONFIRMED_OTHER_DAY:
            continue
        direction = trade.get('direction')
        offset = trade.get('offset')
        quantity = int(trade.get('quantity') or 0)
        if direction not in {'BUY', 'SELL'} or offset not in {
            'OPEN', 'CLOSE', 'CLOSETODAY', 'CLOSEYESTERDAY',
        }:
            continue
        if quantity <= 0 or price_value(trade.get('price')) is None:
            continue
        if attribution == TRADE_ATTRIBUTION_UNCONFIRMED:
            unconfirmed_count += 1
            continue
        parsed.append({
            'sequence': sequence,
            'target_id': trade.get('target_id'),
            'locally_booked': bool(trade.get('locally_booked')),
            'order_id': str(trade.get('order_id') or trade.get('native_order_id') or sequence),
            'direction': direction,
            'offset': offset,
            'quantity': quantity,
            'price': Decimal(str(trade['price'])),
            'time': _trade_time_utc(trade),
        })
    parsed.sort(key=lambda row: (
        row['time'] or datetime.min.replace(tzinfo=timezone.utc), row['sequence'],
    ))

    open_lots = {'LONG': [], 'SHORT': []}
    active_open_identity = {'LONG': None, 'SHORT': None}
    open_targets = set()
    external_opens = set()
    target_count = 0
    external_loss = Decimal(0)
    net_loss = Decimal(0)
    stop_streak = 0
    day_stop = False
    day_stop_reason = None
    night_had_open_fill = False
    profit_offset = Decimal(str(spec.get('profit_offset') or 0))
    stop_offset = Decimal(str(spec.get('stop_offset') or 0))

    for trade in parsed:
        if trade['offset'] == 'OPEN':
            if trade['time'] is not None:
                local_hour = trade['time'].astimezone(timezone(timedelta(hours=8))).hour
                if local_hour >= 18 or local_hour < 3:
                    night_had_open_fill = True
            side = 'LONG' if trade['direction'] == 'BUY' else 'SHORT'
            if trade['target_id']:
                identity = (side, trade['target_id'])
            elif active_open_identity[side] is not None:
                identity = active_open_identity[side]
            else:
                identity = (side, trade['order_id'])
            active_open_identity[side] = identity
            if not trade['locally_booked']:
                external_opens.add(identity)
            if identity not in open_targets:
                open_targets.add(identity)
                target_count += 1
            open_lots[side].append({'quantity': trade['quantity'], 'price': trade['price']})
            continue

        side = 'SHORT' if trade['direction'] == 'BUY' else 'LONG'
        if trade['offset'] == 'CLOSEYESTERDAY' or (
            contract_id.partition('.')[0] in {'INE', 'SHFE'} and trade['offset'] == 'CLOSE'
        ):
            continue
        remaining = trade['quantity']
        lots = open_lots[side]
        matched_pnl = Decimal(0)
        matched_quantity = 0
        while remaining > 0 and lots:
            lot = lots[0]
            take = min(remaining, lot['quantity'])
            price_move = trade['price'] - lot['price']
            if side == 'SHORT':
                price_move = -price_move
            matched_pnl += price_move * take
            matched_quantity += take
            remaining -= take
            lot['quantity'] -= take
            if lot['quantity'] <= 0:
                lots.pop(0)
        if not lots:
            active_open_identity[side] = None
        if matched_quantity <= 0:
            continue
        average_move = matched_pnl / Decimal(matched_quantity)
        net_loss -= average_move
        if not trade['locally_booked']:
            external_loss -= average_move
        stop_streak = stop_streak + 1 if average_move < 0 else 0
        if profit_offset > 0 and average_move >= profit_offset and trade_settings.get('stop_day_on_profit', True):
            day_stop = True
            day_stop_reason = '止盈触发'

    max_daily = int(trade_settings.get('max_daily_orders') or 0)
    if max_daily > 0 and target_count >= max_daily:
        day_stop = True
        day_stop_reason = day_stop_reason or 'DAILY_TARGET_LIMIT'
    stop_eval = daily_loss_stop_evaluation(
        loss=net_loss, stop_streak=stop_streak, stop_offset=stop_offset, trade=trade_settings,
    )
    if stop_eval['net_loss_triggered']:
        day_stop = True
        day_stop_reason = day_stop_reason or 'NET_LOSS_STOP'
    if stop_eval['streak_triggered']:
        day_stop = True
        day_stop_reason = day_stop_reason or 'CONSECUTIVE_LOSS_STOP'

    return {
        'external_open_count': len(external_opens),
        'external_net_loss': decimal_text(external_loss),
        'target_count': target_count,
        'net_loss': decimal_text(net_loss),
        'stop_streak': stop_streak,
        'day_stop': day_stop,
        'day_stop_reason': day_stop_reason,
        'night_had_open_fill': night_had_open_fill,
        'unconfirmed_trade_count': unconfirmed_count,
    }


def infer_startup_symbol_state(
    *,
    contract_id,
    spec,
    trade_settings,
    trading_day,
    market,
    today_trades=None,
    minute_bars=None,
    session_windows=None,
    calendar=None,
    evidence=None,
):
    """Compatibility summary retained for callers while historical position inference is retired."""
    del minute_bars, session_windows, calendar, evidence
    stats = summarize_today_trades(
        contract_id=contract_id,
        spec=spec,
        trade_settings=trade_settings,
        trading_day=trading_day,
        today_trades=today_trades,
    )
    actual_long = int(market.get('long_qty') or 0)
    actual_short = int(market.get('short_qty') or 0)
    verdict = STARTUP_VERDICT_PROVED if actual_long == 0 and actual_short == 0 else STARTUP_VERDICT_UNPROVED
    return stats | {
        'contract_id': contract_id,
        'trading_day': trading_day,
        'actual_long': actual_long,
        'actual_short': actual_short,
        'target_long': 0,
        'target_short': 0,
        'proved_position': None,
        'pending_reasons': [],
        'evidence_complete': True,
        'verdict': verdict,
        'reason': 'FLAT_BASELINE' if verdict == STARTUP_VERDICT_PROVED else 'HISTORICAL_POSITION_NOT_RESTORED',
    }
