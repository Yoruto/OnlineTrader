"""Derive a lower bound on today's local manual inventory from broker fills."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping

from online_trader.gateway.native_days import ATTRIBUTION_CONFIRMED_TODAY
from online_trader.contracts.codec import content_hash


def update_account_close_rows(state: dict, markets: list[dict]) -> None:
    previous = state.get('account_close_rows', {})
    current = {}
    for market in markets:
        code = market['contract_id']
        row = state['symbols'].get(code, {})
        if market.get('position_known') is False:
            continue
        position = row.get('position') or {}
        for side in ('LONG', 'SHORT'):
            key = side.lower()
            actual = market[key + '_qty']
            manual = min(actual, max(0, market.get('manual_' + key, 0)))
            owned = position.get('owned', 0) if position.get('direction') == side else 0
            for origin, qty in [('MANUAL', manual), ('EXTERNAL', max(0, actual - manual - owned))]:
                if not qty:
                    continue
                identity = 'inventory-' + content_hash([state['trading_day'], code, side, origin])[:32]
                record = {'position_cycle_id': identity, 'contract_id': code, 'direction': side,
                          'inventory_source': origin, 'remaining_quantity': qty, 'actual_quantity': actual,
                          'trading_day': state['trading_day']}
                prior = previous.get(identity) or {}
                rev = prior.get('plan_revision') if all(prior.get(k) == v for k, v in record.items()) else None
                current[identity] = record | {'plan_revision': rev or str(max(1, state['sequence']))}
    state['account_close_rows'] = current


def classify_manual_inventory(
    trades: list[dict], origins: Mapping[str, tuple[str, str, str, str]], *, contract: str,
) -> tuple[dict[str, int], list[dict]]:
    """Return proven remaining manual lots and the fills relevant to strategy inference."""
    retained, _, strategy_trades = replay_manual_inventory(trades, origins, contract=contract)
    return retained, strategy_trades


def replay_manual_inventory(
    trades: list[dict],
    origins: Mapping[str, tuple[str, str, str, str]],
    *,
    contract: str,
    prior_close_ns: int | None = None,
) -> tuple[dict[str, int], dict[str, int], list[dict]]:
    """Return remaining manual lots, overdue manual lots, and strategy fills."""
    retained = {'LONG': 0, 'SHORT': 0}
    overdue = dict(retained)
    if not origins:
        return retained, overdue, trades
    by_time: dict[int, list[dict]] = defaultdict(list)
    strategy_trades = []
    for idx, trade in enumerate(trades):
        origin = origins.get(trade.get('order_id'))
        is_local_manual = bool(origin and origin[3] in {'MANUAL_OPEN', 'MANUAL_CLOSE'})
        if not is_local_manual and (trade['attribution'] != ATTRIBUTION_CONFIRMED_TODAY or not trade.get('source_time_ns')):
            strategy_trades.append(trade)
            continue
        stamp = int(trade['source_time_ns']) if trade.get('source_time_ns') else idx
        by_time[stamp].append(trade)
    separated = contract.partition('.')[0] in {'SHFE', 'INE'}
    for stamp in sorted(by_time):
        # At equal timestamps, counting opens before ambiguous closes gives the provable lower bound.
        for tr in sorted(by_time[stamp], key=lambda item: item['offset'] != 'OPEN'):
            direction, offset, qty = tr['direction'], tr['offset'], tr['quantity']
            origin = origins.get(tr['order_id'])
            source = origin[3] if origin and origin[:3] == (contract, direction, offset) else None
            if offset == 'OPEN':
                if source == 'MANUAL_OPEN':
                    side = 'LONG' if direction == 'BUY' else 'SHORT'
                    retained[side] += qty
                    if prior_close_ns is not None and tr.get('source_time_ns') and stamp < prior_close_ns:
                        overdue[side] += qty
                    continue
            elif offset != 'CLOSEYESTERDAY' and (not separated or offset == 'CLOSETODAY'):
                if source != 'STRATEGY_CLOSE':
                    side = 'SHORT' if direction == 'BUY' else 'LONG'
                    consumed = min(qty, retained[side])
                    retained[side] -= consumed
                    overdue[side] = max(0, overdue[side] - consumed)
                    if source == 'MANUAL_CLOSE' and consumed:
                        if qty == consumed:
                            continue
                        tr = tr | {'quantity': qty - consumed}
            strategy_trades.append(tr)
    return retained, overdue, strategy_trades
