"""Execution order and cancellation selection inside the Owner transaction."""

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Iterable, Mapping

from online_trader.dsv_core.transition import price_value
from online_trader.dsv_runtime.order_risk import (
    CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS,
    CANCEL_RETRY_INTERVAL_SECONDS,
    MAX_CANCEL_ATTEMPTS,
    MAX_CANCEL_TOTAL_ATTEMPTS,
    order_risk,
)


def plan_excess_cancellations(
    orders: Iterable[dict], *, excess_qty: int, allow_cancel: bool,
    request: Callable[[dict], dict | None],
    sync_missing_ids: Iterable[str] = (),
    prepared_cancel_ids: Iterable[str] = (),
) -> list[dict]:
    """Select newest cancellable orders without releasing their reservations."""
    if excess_qty <= 0 or not allow_cancel:
        return []
    missing_ids = frozenset(sync_missing_ids)
    prepared_ids = frozenset(prepared_cancel_ids)
    candidates = [
        (order, order_risk(order, sync_missing=order['child_order_id'] in missing_ids))
        for order in orders
    ]
    excess_qty -= sum(
        risk.reservation_qty if risk.child_order_id in prepared_ids else risk.cancel_coverage_qty
        for _, risk in candidates
    )
    effects = []
    for order, risk in reversed(candidates):
        if excess_qty <= 0:
            break
        if risk.cancel_capability == 'READY' and (effect := request(order)) is not None:
            effects.append(effect)
            excess_qty -= risk.reservation_qty
    return effects


def cancel_elapsed_seconds(
    record: Mapping[str, Any], *, mono_time: float | None = None, wall_time: float | None = None,
) -> float | None:
    since_mono = record.get('cancel_throttled_mono_s')
    since_wall = record.get('cancel_requested_at')
    if mono_time is not None and since_mono is not None:
        return float(mono_time) - float(since_mono)
    if wall_time is not None and since_wall is not None:
        return float(wall_time) - float(since_wall)
    return None


def cancel_retry_due(
    record: dict, *, diag: Any, contract_id: str, identity: str, external: bool,
    wall_time: float | None, mono_time: float | None,
) -> bool:
    if mono_time is None and wall_time is None:
        return False
    elapsed = cancel_elapsed_seconds(record, mono_time=mono_time, wall_time=wall_time)
    if elapsed is None:
        if mono_time is not None:
            record['cancel_throttled_mono_s'] = str(float(mono_time))
        else:
            record['cancel_requested_at'] = str(float(wall_time))
        return False
    if elapsed < CANCEL_RETRY_INTERVAL_SECONDS:
        return False
    attempt = int(record.get('cancel_attempt') or 1)
    if attempt < MAX_CANCEL_ATTEMPTS:
        return True
    diag.emit_transition(
        ('ext_cancel_timeout' if external else 'cancel_timeout', identity), attempt,
        'ORDER_CANCEL_TIMEOUT_EXHAUSTED', level=logging.WARNING, contract_id=contract_id,
        position_id=record.get('position_id'), child_order_id=None if external else identity,
        native_order_id=identity if external else None, attempt=attempt, cancel_status=record.get('cancel_status'),
    )
    return attempt < MAX_CANCEL_TOTAL_ATTEMPTS and elapsed >= CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS


@dataclass(frozen=True)
class SymbolExecution:
    row: dict
    market: dict
    wall_time: float
    mono_time: float | None
    allow_pricing: bool = True


def protection_priority(position: Mapping[str, Any] | None) -> bool:
    """Return the sort key for forced exits ahead of other reductions."""
    if position is None:
        return True
    reason = (position.get('rollback_exit') or {}).get('reason')
    return not (position.get('calendar_exit') or reason in {'STOP_LOSS', 'DATA_GAP_EXIT', 'ADVERSE_SLIPPAGE'})


def plan_execution_round(
    controller: Any, state: dict, symbols: Iterable[SymbolExecution], *,
    converge: Callable[[], list[dict]] | None = None,
) -> list[dict]:
    """Budget reductions before convergence and opening using prepared children."""
    work = tuple(symbols)
    effects = []
    for item in work:
        if position := item.row.get('position'):
            position.pop('execution_reason', None)
        effects.extend(controller.plan_maintenance(
            state, item.row, item.market, wall_time=item.wall_time, mono_time=item.mono_time,
        ))
    priced = [item for item in work if item.allow_pricing]
    for item in sorted(priced, key=lambda item: protection_priority(item.row.get('position'))):
        effects.extend(controller.plan_protective(state, item))
    if converge is not None:
        effects.extend(converge())
    for item in priced:
        effects.extend(controller.plan_opening(state, item))
    for item in work:
        if not item.allow_pricing and (position := item.row.get('position')):
            controller._observe_algo_market_pause(state, position, item.market)
    for item in work:
        controller.settle(state, item.row)
    # Prepared cancels retain their budget until a later native fact. This order
    # prioritizes all cancels at dispatch, including price changes found late.
    return sorted(effects, key=lambda effect: effect['kind'] != 'CANCEL')


def allow_cancel(market: Mapping[str, Any]) -> bool:
    return bool(market.get('allow_cancel', True) and (market.get('market_permission') or {}).get('can_cancel', True))


def external_may_cross(order: Mapping[str, Any], direction: str, limit_price: str) -> bool:
    ext_direction = order.get('direction')
    if ext_direction not in {'BUY', 'SELL'}:
        return True
    if ext_direction == direction:
        return False
    price = order.get('limit_price')
    if price_value(price) is None:
        return True
    return Decimal(limit_price) >= Decimal(str(price)) if direction == 'BUY' else (
        Decimal(limit_price) <= Decimal(str(price)))
