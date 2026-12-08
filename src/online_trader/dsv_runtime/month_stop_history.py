"""Best-effort restore of month-stop day history from cached official settlement trades.

``stop_days`` / ``month_stop`` live only in process memory. After a restart they are rebuilt here from the
T-1-and-earlier settlement cache (``account-history.db``). The cache is not an execution authority, and the
loss figure is an approximation of the DSV ``net_loss`` (realized average points per lot over a flat day,
manual fills cannot be excluded). Anything unreliable is never counted as a stop day, so a failed or partial
restore can only miss a month stop and never invent one.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from online_trader.dsv_core.month_stop import observe_month_stop
from online_trader.errors import TraderError
from online_trader.runtime.account_cache import read_settlement_trades

_RELIABLE_STATUSES = frozenset({'COMPLETE', 'COMPLETE_EMPTY'})
_LOOKBACK_CIVIL_DAYS = 40
_MAX_STOP_DAYS = 12


def day_loss_points(trades: list[dict]) -> Decimal | None:
    """Average realized loss in points per lot for one flat contract-day; ``None`` when not provable."""
    buy_qty = sell_qty = 0
    buy_notional = sell_notional = Decimal(0)
    for trade in trades:
        try:
            qty = int(trade['quantity'])
            price = Decimal(str(trade['price']))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return None
        if qty <= 0 or not price.is_finite():
            return None
        if trade['direction'] == 'BUY':
            buy_qty += qty
            buy_notional += price * qty
        elif trade['direction'] == 'SELL':
            sell_qty += qty
            sell_notional += price * qty
        else:
            return None
    if buy_qty == 0 or buy_qty != sell_qty:
        return None
    return (buy_notional - sell_notional) / buy_qty


def rebuild_stop_days(
    trades: list[dict], day_status: dict[str, str], *, stop_offset: str, max_net_loss_stops: int | float,
    contract_id: str,
) -> list[str]:
    """Return the trading days whose provable loss reached the stop threshold for one contract."""
    threshold = Decimal(str(stop_offset)) * Decimal(str(max_net_loss_stops))
    if threshold <= 0:
        return []
    by_day: dict[str, list[dict]] = defaultdict(list)
    for trade in trades:
        if trade['contract_id'] == contract_id:
            by_day[trade['trading_day']].append(trade)
    days = []
    for day in sorted(by_day):
        if day_status.get(day) not in _RELIABLE_STATUSES:
            continue
        loss = day_loss_points(by_day[day])
        if loss is not None and loss >= threshold:
            days.append(day)
    return days[-_MAX_STOP_DAYS:]


def restore_month_stop_history(session, *, history_path, account_key: str, trading_day: str) -> dict:
    """Seed ``stop_days`` / ``month_stop`` of a fresh session; never raises and never blocks trading."""
    trade_config = session._trade
    count = trade_config['month_stop_days']
    journal = getattr(session, '_journal', None)
    if count <= 0 or history_path is None:
        return {'status': 'SKIPPED'}
    first = (date.fromisoformat(trading_day) - timedelta(days=_LOOKBACK_CIVIL_DAYS - 1)).isoformat()
    last = (date.fromisoformat(trading_day) - timedelta(days=1)).isoformat()
    try:
        data = read_settlement_trades(history_path, account_key, from_day=first, to_day=last)
    except (TraderError, OSError) as error:
        result = {'status': 'NOT_RESTORED', 'reason': getattr(error, 'code', type(error).__name__)}
        if journal is not None:
            journal.event('MONTH_STOP_HISTORY_NOT_RESTORED', result | {'trading_day': trading_day})
        return result
    day_status = data['day_status']
    # Days known to the cache but not reliably synced stay in the calendar, so they break a streak.
    known_days = sorted(day_status)
    restored = {}
    for contract, spec in session._symbols.items():
        stop_days = rebuild_stop_days(
            data['trades'], day_status, stop_offset=spec['stop_offset'],
            max_net_loss_stops=trade_config['max_net_loss_stops'], contract_id=contract,
        )
        month_stop = None
        if known_days:
            # Rebuild the DSV observation on the latest completed historical day.
            # Preserve the rolling stop-day history across month boundaries, but do
            # not carry the previous month's marker into the current month.
            month_stop = observe_month_stop(
                known_days[-1], loss='0', stop_offset=spec['stop_offset'], trade=trade_config,
                history=stop_days, month_stop=None, day_stopped=False, day_stopped_reason=None,
                calendar=known_days,
            )['month_stop']
            if month_stop != trading_day[:7]:
                month_stop = None
        row = session._state['symbols'][contract]
        row['stop_days'] = stop_days
        row['month_stop'] = month_stop
        restored[contract] = {'stop_days': stop_days, 'month_stop': month_stop}
    result = {'status': 'RESTORED', 'known_days': len(known_days), 'contracts': restored}
    if journal is not None:
        journal.event('MONTH_STOP_HISTORY_RESTORED', result | {'trading_day': trading_day})
    return result
