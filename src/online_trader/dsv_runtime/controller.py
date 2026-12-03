"""Plan explicit child orders and reconcile only bound native facts."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import logging
import sqlite3
import time
from uuid import uuid4
from typing import NamedTuple

from online_trader.domain.orders import OrderState
from online_trader.domain.values import decimal_text, quantity
from online_trader.dsv_core.price_rules import strategy_price
from online_trader.dsv_core.transition import entry_price, price_value
from online_trader.dsv_runtime.controller_convergence import ControllerConvergenceMixin
from online_trader.dsv_runtime.controller_reconciliation import (
    ControllerReconciliationMixin,
    _bind_native,
    _native_id,
    _source_time_utc,
    cross_day_unresolved_orders,
    tighten_target,
)
from online_trader.dsv_runtime.market_permissions import infer_offline_market_permission
from online_trader.dsv_runtime.order_diagnostics import OrderDiagnosticTracker
from online_trader.dsv_runtime.execution_planner import (
    SymbolExecution, allow_cancel, cancel_elapsed_seconds, cancel_retry_due, external_may_cross, plan_execution_round,
    plan_excess_cancellations, protection_priority,
)
from online_trader.dsv_runtime.order_risk import (
    PENDING_CANCEL, cancel_risk_blocked, execution_resolved, order_risk, terminal as terminal,
)
from online_trader.dsv_runtime.target_execution import (
    account_target,
    close_budget,
    contract_pending_summary,
    effective_position_target,
)
from online_trader.errors import TraderError, exception_record
from online_trader.execution.algorithm_port import (
    ActiveOrderSummary,
    ExecutionSnapshot,
    TickObservation,
)
from online_trader.execution.close_routes import close_routes, replay_lots
from online_trader.strategy.entry import is_night_session


_ALGO_STOP_REMAINING_REASONS = frozenset({
    'ALGO_MAX_CHILD_BELOW_MIN_ORDER',
    'ALGO_REMAINDER_BELOW_MIN_ORDER',
})
_ALGO_FAULT_REASONS = frozenset({
    'ALGO_RUNTIME_EXCEPTION',
    'ALGO_INVALID_RETURN_TYPE',
    'ALGO_PLAN_FAULTED',
    'PROPOSAL_TYPE_INVALID',
    'EXECUTION_CATEGORY_DISALLOWED',
    'PLAN_REVISION_MISMATCH',
    'INVALID_URGENCY',
    'INVALID_ALGORITHM',
    'INVALID_PRICE_INTENT',
    'INVALID_REASON_CODE',
    'INVALID_RELEASE_QTY',
    'NEGATIVE_RELEASE_QTY',
    'CANDIDATE_PRICE_INVALID',
})


class _AlgoOpenDecision(NamedTuple):
    outcome: str  # 'NATIVE' | 'PROPOSAL' | 'WAIT' | 'STOP_REMAINING'
    proposal: object = None
    config: object = None
    now_mono_ns: int | None = None
    reason: str | None = None
    detail: str | None = None


class SendNotAttempted(NamedTuple):
    """Adapter proof, returned only before entering the native insert call.

    A generic exception (including a TraderError from inside the SDK) is not
    this proof. Cancellation outcomes never use this send-only result.
    """
    effect_id: str
    error_code: str
    exception: dict
    rejection_reason: str | None = None


class CancelNotAttempted(NamedTuple):
    """Proof bound to a prepared cancellation before its native request is queued."""
    effect_id: str
    native_order_id: str
    error_code: str
    exception: dict



def legal_price(tick, raw):
    if raw is None or any(price_value(tick.get(key)) is None for key in ('tick_size', 'lower_limit', 'upper_limit')):
        return None
    value, step, lo, hi = map(lambda v: Decimal(str(v)), (raw, tick['tick_size'], tick['lower_limit'], tick['upper_limit']))
    with localcontext() as ctx:
        ctx.prec = 80
        return decimal_text(value) if lo <= value <= hi and value % step == 0 else None


def _align_reference_to_tick(tick, reference, direction):
    """Align a strategy reference price to tick_size without exceeding its cap."""
    if reference is None or price_value(tick.get('tick_size')) is None:
        return reference
    value = Decimal(str(reference))
    step = Decimal(str(tick['tick_size']))
    if step <= 0:
        return reference
    with localcontext() as ctx:
        ctx.prec = 80
        if value % step == 0:
            return float(value)
        quotient = value // step
        aligned = quotient * step if direction == 'LONG' else (quotient + (1 if value % step != 0 else 0)) * step
        return float(aligned)


def _clamp_to_limits(tick, raw):
    if raw is None:
        return None
    value = Decimal(str(raw))
    lo = Decimal(str(tick['lower_limit'])) if price_value(tick.get('lower_limit')) is not None else None
    hi = Decimal(str(tick['upper_limit'])) if price_value(tick.get('upper_limit')) is not None else None
    if lo is not None and value < lo:
        value = lo
    if hi is not None and value > hi:
        value = hi
    return value


class ExplicitOrderController(ControllerConvergenceMixin, ControllerReconciliationMixin):
    _legal_price = staticmethod(legal_price)
    _clamp_to_limits = staticmethod(_clamp_to_limits)

    def __init__(self, scope, journal, port, *, algo_supervisor=None):
        self.scope = scope
        self.journal = journal
        self.port = port
        self._algo_supervisor = algo_supervisor
        self._diagnostics = OrderDiagnosticTracker(account_key=scope.get('account_key'))

    def _diag(self):
        tracker = getattr(self, '_diagnostics', None)
        if tracker is None:
            scope = getattr(self, 'scope', {}) or {}
            tracker = OrderDiagnosticTracker(account_key=scope.get('account_key'))
            self._diagnostics = tracker
        return tracker

    @staticmethod
    def _disarm_all_entries(state) -> None:
        """Globally disarm new entries and stop remaining open targets across every active contract."""
        state['running'] = False
        for sym_row in (state.get('symbols') or {}).values():
            pos = None if sym_row is None else sym_row.get('position')
            if pos is not None:
                pos.update(entry_stopped=True, preserve_open_on_stop=False)

    def child_orders(self, state, position, effect=None):
        return [state['orders'][child] for child in position['children']
                if effect is None or state['orders'][child]['effect'] == effect]

    def new_order(self, state, position, market, effect, qty, price, offset, *, price_intent=None):
        child_id = 'child-' + uuid4().hex
        opening = effect == 'OPEN'
        side = 'BUY' if (position['direction'] == 'LONG') == opening else 'SELL'
        contract = market['contract_id']
        chain = self.child_orders(state, position, effect)
        parent = chain[-1]['child_order_id'] if chain else None
        order = OrderState(child_id, position['id'] + '-' + effect.lower(), child_id, effect, qty, price,
                           parent_child_order_id=parent, ordinal=len(chain) + 1,
                           native_offset=offset, native_trading_day=state['trading_day']).to_dict()
        order.update(contract_id=contract, direction=side, position_id=position['id'], native_id=None, cancel_reason=None)
        if price_intent is not None:
            order['price_intent'] = price_intent
        if not opening:
            order['exit_revision'] = position.get('exit_revision', 0)
        tick = market.get('tick')
        if tick is not None and tick.get('native_time') is not None:
            order['quote_at'] = tick['native_time']
        state['orders'][child_id] = order
        position['children'].append(child_id)
        extra = {'price_intent': price_intent} if price_intent is not None else {}
        effect_record = self._prepare(order, 'SEND', quantity=qty, limit_price=price, native_offset=offset,
                                      direction=side, **extra)
        self._diag().emit(
            'ORDER_PREPARED',
            level=logging.INFO,
            component='ORDER',
            priority='HIGH',
            log_to_logger=False,
            contract_id=contract,
            position_id=position['id'],
            child_order_id=child_id,
            effect_id=effect_record['id'],
            effect=effect,
            direction=side,
            quantity=qty,
            limit_price=str(price),
            native_offset=offset,
            sequence=state.get('sequence'),
        )
        return effect_record

    _is_cancel_risk_blocked = staticmethod(cancel_risk_blocked)

    _cancel_elapsed_seconds = staticmethod(cancel_elapsed_seconds)

    def cancel(self, order, reason, *, retry_risk_refusal=False, wall_time=None, mono_time=None):
        risk = order_risk(order)
        identity = risk.cancel_identity
        if risk.cancel_capability != 'READY' and not (
            retry_risk_refusal and risk.cancel_capability == 'RISK_REFUSED'
            and identity is not None and not order.get('cancel_status')
        ):
            return None
        order['cancel_seq'] = order.get('cancel_seq', order.get('cancel_attempt', 0)) + 1
        order['cancel_attempt'] = order.get('cancel_attempt', 0) + 1
        order.update(cancel_status='SEND_POSSIBLE', cancel_reason=reason)
        extra = {}
        if mono_time is not None:
            extra['throttle_mono_s'] = str(float(mono_time))
        if wall_time is not None:
            extra['requested_wall_time'] = str(float(wall_time))
        effect_record = self._prepare(order, 'CANCEL', native_order_id=identity, reason=reason, **extra)
        self._diag().emit(
            'ORDER_CANCEL_REQUESTED',
            level=logging.INFO,
            component='ORDER',
            priority='HIGH',
            log_to_logger=False,
            contract_id=order['contract_id'],
            position_id=order['position_id'],
            child_order_id=order['child_order_id'],
            effect_id=effect_record['id'],
            native_order_id=identity,
            effect=order['effect'],
            reason=reason,
            cancel_reason=reason,
            attempt=order['cancel_attempt'],
        )
        return effect_record

    def _prepare(self, order, kind, **parameters):
        effect_id = order['child_order_id'] + '-' + kind.lower()
        cancel_seq = order.get('cancel_seq', order.get('cancel_attempt', 1))
        if kind == 'CANCEL' and cancel_seq > 1:
            effect_id += '-' + str(cancel_seq)
        effect = {'id': effect_id, 'kind': kind,
                  'child_order_id': order['child_order_id'], 'contract_id': order['contract_id'],
                  'account_key': self.scope['account_key'], 'provider': self.scope['provider'],
                  'trading_day': order['native_trading_day'], **parameters}
        if kind == 'CANCEL':
            effect['cancel_attempt'] = order['cancel_attempt']
            effect['cancel_seq'] = cancel_seq
            order['cancel_effect_id'] = effect_id
        self.journal.prepare(effect)
        return effect

    @staticmethod
    def _position_proof_reason(state, position, market, *, for_effect=None):
        if market.get('position_known') is False:
            return 'POSITION_FACTS_UNAVAILABLE'
        own = 'long_qty' if position['direction'] == 'LONG' else 'short_qty'
        other = 'short_qty' if own == 'long_qty' else 'long_qty'
        if market.get('standalone_external_model'):
            if for_effect == 'REDUCE':
                if market[own] < position['owned']:
                    return f'OWN_QTY_UNDERCOVERED({position["owned"]}>{market[own]})'
                if not position['owned']:
                    return None
                routes, reason = ExplicitOrderController._reduction_routes_with_reason(
                    state, position, market, position['owned'], include_pending_orders=False)
                return None if routes else (reason or 'REDUCTION_ROUTES_EMPTY')
            if market[own] != position['owned']:
                return f'OWN_QTY_MISMATCH({position["owned"]}!={market[own]})'
            if market[other]:
                return f'OPPOSITE_SIDE_PRESENT({market[other]})'
            if market.get('external_active_orders'):
                return 'EXTERNAL_ACTIVE_ORDERS'
            if not position['owned']:
                return None
            routes, reason = ExplicitOrderController._reduction_routes_with_reason(
                state, position, market, position['owned'], include_pending_orders=False)
            return None if routes else (reason or 'REDUCTION_ROUTES_EMPTY')
        if market[own] != position['owned']:
            return f'OWN_QTY_MISMATCH({position["owned"]}!={market[own]})'
        if market[other]:
            return f'OPPOSITE_SIDE_PRESENT({market[other]})'
        if market.get('external_orders'):
            return 'EXTERNAL_ORDERS'
        if not position['owned']:
            return None
        routes, reason = ExplicitOrderController._reduction_routes_with_reason(
            state, position, market, position['owned'], include_pending_orders=False)
        return None if routes else (reason or 'REDUCTION_ROUTES_EMPTY')

    @staticmethod
    def proves_position(state, position, market, *, for_effect=None):
        return ExplicitOrderController._position_proof_reason(
            state, position, market, for_effect=for_effect) is None

    @staticmethod
    def _position_fills(position, contract):
        fills = [fill | {'trade_key': tuple(fill['trade_key'])} for fill in position['fills']]
        if position.get('legacy_owned'):
            fills.insert(0, {'contract_id': contract, 'direction': position['direction'],
                             'trade_key': ('legacy-checkpoint', position['id']), 'trading_day': position['open_day'],
                             'effect': 'OPEN', 'quantity': position['legacy_owned'], 'event_seq': 0})
        # Backfilled prior-day fills keep their original acquisition bucket.
        ordered = sorted(fills, key=lambda fill: (fill['trading_day'], fill['event_seq']))
        return [fill | {'event_seq': index} for index, fill in enumerate(ordered)]

    @staticmethod
    def position_buckets(state, position, contract):
        day = state['trading_day']
        lots = replay_lots(contract, position['direction'], day,
                           ExplicitOrderController._position_fills(position, contract),
                           require_allocations=False, historical_first_on_combined=True)
        today = sum(lot['quantity'] for lot in lots if lot['day'] == day and not lot['already_historical'])
        return {'today': today, 'historical': sum(lot['quantity'] for lot in lots) - today}

    @staticmethod
    def _reduction_routes_with_reason(state, position, market, needed, *, include_pending_orders=True,
                                      positions=None):
        day, contract = state['trading_day'], market['contract_id']
        side = position['direction'].lower()
        if market.get('position_known') is False:
            return [], 'POSITION_FACTS_UNAVAILABLE'
        if (include_pending_orders and market.get('external_active_orders')
                and not market.get('external_order_reservations')):
            return [], 'EXTERNAL_ORDER_DETAILS_UNAVAILABLE'
        today, historical = market.get(f'{side}_today'), market.get(f'{side}_historical')
        if today is None or historical is None:
            if positions is not None or position['open_day'] != day or any(
                fill['trading_day'] != day for fill in position['fills']
            ):
                return [], 'MISSING_TODAY_HIS_BUCKETS'
            today, historical = position['owned'], 0
            market = market | {f'{side}_today': today, f'{side}_historical': historical}
        if positions is None:
            fills = ExplicitOrderController._position_fills(position, contract)
        else:
            same_side = [candidate for candidate in positions if candidate['direction'] == position['direction']]
            fills = [
                fill | {'position_cycle_id': candidate['id'], 'event_seq': index}
                for index, (candidate, fill) in enumerate(
                    (candidate, fill) for candidate in same_side
                    for fill in ExplicitOrderController._position_fills(candidate, contract)
                )
            ]
        try:
            result = close_routes(
                contract_id=contract, direction=position['direction'], current_day=day, fills=fills,
                native={'today': today, 'historical': historical, 'total': today + historical},
                orders=[], target_quantity=position['owned'],
                position_cycle_id=None if positions is None else position['id'],
                allow_external=bool(market.get('standalone_external_model')) and positions is None,
                historical_first_on_combined=True,
            )
        except TraderError as error:
            if error.code in {'E_OWNERSHIP', 'E_FACT_BARRIER'}:
                return [], error.code
            raise
        budget = close_budget(
            market=market, orders=state.get('orders', {}).values(), direction=position['direction'],
            trading_day=day,
        ) if include_pending_orders else None
        routes = []
        for route in result['routes']:
            offset, owned_qty = route['native_offset'], route['quantity']
            free = owned_qty if budget is None else budget.owned_available(
                offset=offset, position_id=position['id'], owned_qty=owned_qty,
            )
            qty = min(free, needed)
            if qty:
                routes.append({'native_offset': offset, 'quantity': qty})
                needed -= qty
        if not routes:
            if not result['routes']:
                return [], 'EMPTY_CLOSE_ROUTES'
            if budget is None:
                return [], 'CLOSE_BUDGET_EXHAUSTED'
            if budget.buckets_incomplete:
                return [], 'MISSING_TODAY_HIS_BUCKETS'
            summary = budget.bucket_summary()
            offsets = ','.join(route['native_offset'] for route in result['routes'])
            detail = (
                f"offsets={offsets},cap=({summary['today_capacity']},{summary['historical_capacity']},"
                f"{summary['total_capacity']}),res=({summary['reserved_today']},{summary['reserved_historical']},"
                f"{summary['reserved_combined']},{summary['reserved_unknown']}),"
                f"frozen=({summary['unattributed_frozen_today']},{summary['unattributed_frozen_historical']},"
                f"{summary['unattributed_frozen_total']})"
            )
            return [], f'CLOSE_BUDGET_EXHAUSTED({detail})'
        return routes, None

    def plan_detached(self, state, row, market, wall_time):
        if (row.get('native_conflicts') or market.get('tick') is None
                or market.get('external_orders') and not market.get('standalone_external_model')
                or not market.get('allow_protective_exit', market.get('allow_new_order', True))):
            return []
        positions = [state['retired_positions'][identity] for identity in row['detached_positions']]
        if row['position'] is not None:
            positions.append(row['position'])
        effects = []
        for position in sorted(positions, key=protection_priority):
            target = position.get('reviewed_exit_target')
            if position is row['position'] and target is None:
                target = position['exit_target']
            if target is None or target >= position['owned']:
                continue
            accounting = self.target_accounting(state, position, 'REDUCE')
            if accounting.needed_qty <= 0:
                continue
            old = self.child_orders(state, position, 'REDUCE')
            if old and execution_resolved(old[-1]) and old[-1]['filled_qty'] < old[-1]['original_qty']:
                last = old[-1]
                newer_target = position.get('exit_revision', 0) > last.get('exit_revision', 0)
                rejected_retry = self._retry_broker_exit_failure(
                    position, last, market, newer_target, wall_time=wall_time)
                if not rejected_retry and not self._retry_unsent_exit(last, market, newer_target) and (
                        last['broker_state'] != 'CANCELLED' or not newer_target):
                    continue
            routes, _ = self._reduction_routes_with_reason(
                state, position, market, accounting.needed_qty, positions=positions,
            )
            desired = self._desired(position, market, 'REDUCE', wall_time)
            close_direction = 'SELL' if position['direction'] == 'LONG' else 'BUY'
            crossing_external = (
                [
                    str(order.get('native_order_id') or '')
                    for order in market.get('external_order_reservations', ())
                    if external_may_cross(order, close_direction, desired)
                ]
                if desired is not None else []
            )
            block_key = ('controller', market['contract_id'], f"DETACHED_REDUCE:{position['id']}")
            if routes and desired is not None and not crossing_external:
                self._diag().observe_block(
                    block_key, active=False, contract_id=market['contract_id'],
                    position_id=position['id'], effect='REDUCE',
                )
                route = routes[0]
                effects.append(self.new_order(state, position, market, 'REDUCE',
                                              min(route['quantity'], market.get('max_order_qty', 2_147_483_647)),
                                              desired, route['native_offset']))
            elif crossing_external:
                block_detail = (
                    f"manual_cancel_required={','.join(oid for oid in crossing_external if oid) or 'EXTERNAL_ORDER'}"
                )
                position['execution_reason'] = 'EXTERNAL_ORDER_PRICE_CONFLICT'
                self._diag().observe_block(
                    block_key, active=True, contract_id=market['contract_id'],
                    position_id=position['id'], effect='REDUCE',
                    reason='EXTERNAL_ORDER_PRICE_CONFLICT', detail=block_detail,
                    dedupe_signature=('EXTERNAL_ORDER_PRICE_CONFLICT', block_detail),
                    needed_qty=accounting.needed_qty,
                )
        return effects

    @staticmethod
    def _has_fresh_quote_for_order(order, market):
        tick = market['tick']
        opponent = 'ask1' if order['direction'] == 'BUY' else 'bid1'
        if price_value(tick.get(opponent)) is None and price_value(tick.get('last')) is None:
            return False
        quote_at = tick.get('native_time')
        previous = order.get('quote_at')
        return quote_at is not None and (
            previous is None or datetime.fromisoformat(quote_at) > datetime.fromisoformat(previous))

    @classmethod
    def _retry_unsent_exit(cls, order, market, newer_target):
        if order['effect'] != 'REDUCE' or order['send_state'] != 'DEFINITELY_NOT_SENT' or not terminal(order):
            return False
        if newer_target:
            return True
        return cls._has_fresh_quote_for_order(order, market)

    _RETRYABLE_UNSENT_OPEN_REASONS = frozenset({
        'QUOTE_REVISION_CHANGED',
        'NATIVE_QUOTE_NOT_CURRENT',
        'QUOTE_AGE',
    })

    @staticmethod
    def _is_quote_fresh_for_open(market):
        if 'quote_fresh_for_open' in market:
            return bool(market['quote_fresh_for_open'])
        quote_obs = market.get('quote_observation') or {}
        quality = quote_obs.get('age_quality', 'VALID')
        if quality == 'VALID':
            return True
        return quality == 'CLOCK_UNVERIFIED' and quote_obs.get('reason') == 'QUOTE_LEADS_LOCAL_UTC'

    @staticmethod
    def _quote_version_key(market, tick):
        quote_obs = market.get('quote_observation') or {}
        quote_identity = quote_obs.get('quote_identity')
        last_distinct = quote_obs.get('last_distinct_quote_mono_ns')
        if quote_identity is not None or last_distinct is not None:
            return (quote_obs.get('source_epoch'), quote_identity, last_distinct)
        if tick is not None:
            stamp = tick.get('native_quote_stamp') or tick.get('native_time')
            if stamp is not None:
                return (stamp,)
        return None

    def _observe_algo_market_pause(self, state, position, market):
        supervisor = getattr(self, '_algo_supervisor', None)
        if supervisor is None or not supervisor.active or position is None:
            return
        if position.get('exit_target') is not None or position.get('entry_stopped'):
            return
        contract_id = market['contract_id']
        now_mono_ns = (
            int(state['monotonic_ms']) * 1_000_000
            if state.get('monotonic_ms') is not None
            else time.monotonic_ns()
        )
        perm = market.get('market_permission') or {}
        continuous_matching = bool(perm.get('continuous_matching', True))
        quote_fresh = market.get('tick') is not None and self._is_quote_fresh_for_open(market)
        feed_blocked = bool(market.get('feed_entry_blocked', False))
        if not quote_fresh or not continuous_matching or feed_blocked:
            supervisor.mark_quote_stale(contract_id)
        target_id = position.get('target_id', position['id'])
        target_revision = int(position.get('target_revision', 1))
        supervisor.pause_plan_clock(target_id, target_revision, now_mono_ns=now_mono_ns)

    @classmethod
    def _retry_unsent_open(cls, order, market):
        if order['effect'] != 'OPEN' or order['send_state'] != 'DEFINITELY_NOT_SENT' or not terminal(order):
            return False
        reason = order.get('local_send_rejection', {}).get('rejection_reason')
        if reason not in cls._RETRYABLE_UNSENT_OPEN_REASONS:
            return False
        if market.get('feed_entry_blocked'):
            return False
        if not cls._is_quote_fresh_for_open(market):
            return False
        return cls._has_fresh_quote_for_order(order, market)

    def _retry_broker_exit_failure(self, position, order, market, newer_target, *, wall_time=None):
        if order['effect'] != 'REDUCE' or not terminal(order):
            return False
        is_rejected = order['broker_state'] == 'REJECTED'
        is_exchange_cancel = order['broker_state'] == 'CANCELLED' and order.get('cancel_reason') is None
        if not (is_rejected or is_exchange_cancel):
            return False
        if newer_target:
            position['consecutive_exit_rejections'] = 0
            position.pop('exit_manual_takeover', None)
            return True
        category = order.get('broker_rejection_category') or (
            'TRANSIENT' if is_exchange_cancel else 'UNCLASSIFIED')
        detail = order.get('broker_rejection_detail') or (
            'EXCHANGE_CANCELLED' if is_exchange_cancel else 'UNCLASSIFIED_BROKER_REJECT')
        if not order.get('exit_failure_counted'):
            order['exit_failure_counted'] = True
            if wall_time is not None:
                order['exit_failure_at'] = str(wall_time)
            if detail != 'BROKER_MARKET_PHASE':
                position['consecutive_exit_rejections'] = position.get('consecutive_exit_rejections', 0) + 1
            self._diag().emit(
                'EXIT_FAILURE_CLASSIFIED',
                contract_id=order['contract_id'],
                position_id=position['id'],
                child_order_id=order['child_order_id'],
                effect='REDUCE',
                broker_state=order['broker_state'],
                category=category,
                detail=detail,
                attempt=position.get('consecutive_exit_rejections', 0),
            )
        count = position.get('consecutive_exit_rejections', 0)
        if category == 'STRUCTURAL':
            position['exit_manual_takeover'] = True
            position['execution_reason'] = 'EXIT_MANUAL_TAKEOVER_REQUIRED'
            return False
        if detail == 'BROKER_MARKET_PHASE':
            failed_at = order.get('exit_failure_at')
            if wall_time is not None and failed_at is not None and float(wall_time) - float(failed_at) < 5.0:
                position['execution_reason'] = 'EXIT_TRANSIENT_RETRY_BACKOFF'
                return False
            fresh = self._has_fresh_quote_for_order(order, market)
            if not fresh:
                position['execution_reason'] = 'EXIT_WAIT_FRESH_QUOTE'
            return fresh
        if category == 'TRANSIENT':
            if count > 20:
                position['exit_manual_takeover'] = True
                position['execution_reason'] = 'EXIT_MANUAL_TAKEOVER_REQUIRED'
                return False
            schedule = (0, 1, 2, 4, 8, 15, 30)
            delay = schedule[min(max(0, count - 1), len(schedule) - 1)]
            failed_at = order.get('exit_failure_at')
            if wall_time is not None and failed_at is not None and float(wall_time) - float(failed_at) < delay:
                position['execution_reason'] = 'EXIT_TRANSIENT_RETRY_BACKOFF'
                return False
            fresh = self._has_fresh_quote_for_order(order, market)
            if not fresh:
                position['execution_reason'] = 'EXIT_WAIT_FRESH_QUOTE'
            return fresh
        if count >= 3:
            position['exit_manual_takeover'] = True
            position['execution_reason'] = 'EXIT_MANUAL_TAKEOVER_REQUIRED'
            return False
        delay = 0 if count <= 1 else 1
        failed_at = order.get('exit_failure_at')
        if wall_time is not None and failed_at is not None and float(wall_time) - float(failed_at) < delay:
            position['execution_reason'] = 'EXIT_TRANSIENT_RETRY_BACKOFF'
            return False
        fresh = self._has_fresh_quote_for_order(order, market)
        if not fresh:
            position['execution_reason'] = 'EXIT_WAIT_FRESH_QUOTE'
        return fresh

    @staticmethod
    def _desired(position, market, effect, wall_time):
        tick = market['tick']
        direction = position['direction']
        if effect == 'OPEN':
            mode = position['mode']
            if mode != 'ACTIVE':
                expired = market.get('price_context_expired')
                if expired is None:
                    expired = wall_time - float(position['context_at']) > 90
                if expired:
                    mode = 'ACTIVE'
            raw_ref = position['theory'] if mode == 'PASSIVE' else position['cap']
            reference = _align_reference_to_tick(tick, raw_ref, direction) if raw_ref is not None else None
        else:
            direction = 'SHORT' if direction == 'LONG' else 'LONG'
            manual = position.get('manual_close_mode')
            if manual is not None:
                buy = direction == 'LONG'
                field = ('last' if manual == '最新价'
                         else 'bid1' if (manual == '排队价') == buy else 'ask1')
                direct = legal_price(tick, tick.get(field))
                if direct is not None:
                    return direct
                started = position.get('manual_close_started_at')
                if started is not None and wall_time is not None:
                    elapsed_ms = max(0, int((float(wall_time) - float(started)) * 1000))
                    if elapsed_ms >= 4000:
                        from online_trader.execution.policy import select_manual_price
                        fallback = select_manual_price(
                            manual, 'BUY' if buy else 'SELL', tick,
                            elapsed_ms=elapsed_ms,
                            limit_fallback_ratio=str(market.get('limit_fallback_ratio', '0.01')))
                        if fallback.get('price') is not None:
                            return legal_price(tick, fallback['price'])
                return None
            mode = market.get('close_price_mode', position.get('close_mode'))
            if mode in {'AGGR1', 'MARKET'}:
                buy = direction == 'LONG'
                quote = tick.get('ask1' if buy else 'bid1')
                if price_value(quote) is None:
                    quote = tick.get('last')

                def positive(value):
                    return Decimal(value) if price_value(value) is not None else None

                raw = strategy_price('BUY' if buy else 'SELL', mode, opponent=positive(quote),
                                     tick=positive(tick.get('tick_size')),
                                     limit=positive(tick.get('upper_limit' if buy else 'lower_limit')), reference=None)
                if mode == 'AGGR1':
                    raw = _clamp_to_limits(tick, raw)
                return legal_price(tick, raw)
            mode, reference = 'ACTIVE', None
        return legal_price(tick, entry_price(tick, direction, mode, None if reference is None else float(reference)))

    def target_accounting(self, state, position, effect):
        """Return the single quantity projection used by maintenance and pricing."""
        orders = self.child_orders(state, position, effect)
        if effect == 'OPEN':
            entry_stopped = bool(position['entry_stopped']) or not bool(state.get('running', True))
            if (position['entry_stopped'] and position.get('preserve_open_on_stop')
                    and position.get('exit_target') is None):
                pending_open = sum(order_risk(order).reservation_qty for order in orders)
                target = min(position['quantity'], position['entry_filled'] + pending_open)
            else:
                target = position['entry_filled'] if entry_stopped else position['quantity']
            confirmed = position['entry_filled']
        else:
            confirmed = 0
            target = 0 if position['exit_target'] is None else position['owned'] - position['exit_target']
        return account_target(confirmed_qty=confirmed, target_qty=target,
                              orders=orders)

    def target_projection(self, state, row):
        """Build the read-only execution projection consumed by Runtime views."""
        position = row.get('position')
        if position is None:
            return None
        opening = self.target_accounting(state, position, 'OPEN')
        reducing = self.target_accounting(state, position, 'REDUCE')
        uncertain = opening.uncertain_children + reducing.uncertain_children
        cancelling = opening.cancel_pending_children + reducing.cancel_pending_children
        sync_pending = (state.get('sync_pending_by_contract') or {}).get(position['contract_id'])
        if row.get('native_conflicts') or row.get('detached_positions') or sync_pending:
            status, reason = 'BLOCKED', 'BROKER_FACTS_INCOMPLETE'
        elif uncertain:
            status, reason = 'RECONCILING', 'SEND_RESULT_UNKNOWN'
        elif cancelling:
            status = 'CANCELLING'
            reason = (position.get('execution_reason')
                      if position.get('execution_reason') == 'PRICE_REPRICE_REQUIRED'
                      else 'CANCEL_PENDING')
        elif opening.excess_pending_qty or reducing.excess_pending_qty:
            status, reason = 'CANCELLING', 'TARGET_REDUCED'
        elif (opening.needed_qty or reducing.needed_qty) and position.get('execution_reason') in {
                'POSITION_CHANGED', 'NO_LEGAL_PRICE', 'EXIT_MANUAL_TAKEOVER_REQUIRED',
                'E_ENTRY_PRICE_CAP', 'REDUCTION_ROUTE_UNAVAILABLE',
                'EXTERNAL_ORDER_PRICE_CONFLICT'}:
            status, reason = 'BLOCKED', position['execution_reason']
        elif opening.pending_qty or reducing.pending_qty:
            status, reason = 'WORKING', 'WORKING_ORDER_COVERS_TARGET'
        elif opening.needed_qty or reducing.needed_qty:
            reason = position.get('execution_reason') or 'TARGET_GAP'
            status = 'READY'
        else:
            status, reason = 'DONE', 'TARGET_ALREADY_COVERED'
        target_owned = position['exit_target']
        if target_owned is None:
            eff_stopped = bool(position['entry_stopped']) or not bool(state.get('running', True))
            target_owned = position['entry_filled'] if eff_stopped else position['quantity']
        return {
            'target_id': position.get('target_id', position['id']),
            'target_revision': position.get('target_revision', 1),
            'position_id': position['id'],
            'contract_id': position['contract_id'],
            'direction': position['direction'],
            'target_owned_qty': target_owned,
            'confirmed_owned_qty': position['owned'],
            'open_pending_qty': opening.pending_qty,
            'reduce_pending_qty': reducing.pending_qty,
            'open_needed_qty': opening.needed_qty,
            'reduce_needed_qty': reducing.needed_qty,
            'uncertain_children': list(uncertain),
            'cancel_pending_children': list(cancelling),
            'status': status,
            'reason': reason,
            'decision_reason': position.get('execution_reason'),
            'exit_revision': position.get('exit_revision', 0),
        }

    def _plan_owned_cancellations(
        self, state, orders, *, excess_qty, permitted, wall_time, mono_time, reason='TARGET_REDUCED',
    ):
        if not permitted:
            return []
        def request(order):
            return self.cancel(order, reason, wall_time=wall_time, mono_time=mono_time)

        missing_by_contract = state.get('sync_pending_by_contract') or {}
        missing_ids = frozenset(
            child_id
            for contract_id in {order['contract_id'] for order in orders}
            for child_id in missing_by_contract.get(contract_id, ())
        )
        effects = []
        prepared_cancel_ids = set()
        for order in orders:
            risk = order_risk(order, sync_missing=order['child_order_id'] in missing_ids)
            if not risk.cancel_retry_eligible or not cancel_retry_due(
                order, diag=self._diag(), contract_id=order['contract_id'], identity=risk.child_order_id,
                external=False, wall_time=wall_time, mono_time=mono_time,
            ):
                continue
            prior_status = order['cancel_status']
            order.update(prior_cancel_status=prior_status, cancel_status=None)
            effect = self.cancel(order, order.get('cancel_reason') or 'CANCEL_TIMEOUT_RETRY',
                                 wall_time=wall_time, mono_time=mono_time)
            if effect is not None:
                effects.append(effect)
                prepared_cancel_ids.add(risk.child_order_id)
            else:
                order.pop('prior_cancel_status')
                order['cancel_status'] = prior_status
        effects.extend(plan_excess_cancellations(
            orders, excess_qty=excess_qty, allow_cancel=permitted, request=request,
            sync_missing_ids=missing_ids, prepared_cancel_ids=prepared_cancel_ids,
        ))
        return effects

    def plan_maintenance(self, state, row, market, *, wall_time=None, mono_time=None) -> list[dict]:
        """Plan cancellations independently of market pricing and settlement."""
        permitted = allow_cancel(market)
        if not permitted:
            return []
        position = row['position']
        contract = market['contract_id']
        orders = [
            order for order in state['orders'].values()
            if order['contract_id'] == contract and not order.get('convergence_order')
            and not execution_resolved(order)
        ]
        current = [] if position is None else self.child_orders(state, position)
        prior = [order for order in orders if position is None or order['position_id'] != position['id']]
        # A detached exit may remain authorized after its original cycle was retired.
        detached = state.get('retired_positions', {})
        retire = [
            order for order in prior if order['effect'] == 'OPEN'
            or detached.get(order['position_id'], {}).get('reviewed_exit_target') is None
        ]
        effects = self._plan_owned_cancellations(
            state, retire, excess_qty=sum(order_risk(order).reservation_qty for order in retire), permitted=permitted,
            wall_time=wall_time, mono_time=mono_time,
        )
        reviewed = [order for order in prior if order not in retire]
        effects.extend(self._plan_owned_cancellations(
            state, reviewed, excess_qty=0, permitted=permitted, wall_time=wall_time, mono_time=mono_time,
        ))
        if position is None:
            return effects
        for effect in ('OPEN', 'REDUCE'):
            candidates = [order for order in current if order['effect'] == effect]
            accounting = self.target_accounting(state, position, effect)
            excess = accounting.excess_pending_qty
            if row.get('native_conflicts') or (effect == 'OPEN' and (prior or row.get('detached_positions'))):
                excess = accounting.pending_qty
            requests = self._plan_owned_cancellations(
                state, candidates, excess_qty=excess, permitted=permitted, wall_time=wall_time, mono_time=mono_time,
            )
            if requests and excess:
                position['execution_reason'] = 'TARGET_REDUCED'
            effects.extend(requests)
        return effects

    def _decide_algo_open(self, state, position, market, accounting, outstanding, wall_time) -> _AlgoOpenDecision:
        """Consult the optional algorithm supervisor for ordinary NORMAL_ENTRY OPEN targets only.

        Returns an ``_AlgoOpenDecision`` whose ``outcome`` is one of:
        - ``NATIVE``: algorithm is absent/disabled/inapplicable (or DIRECT safely fell back);
          stay on the native execution path.
        - ``PROPOSAL``: validated proposal accepted; execute with ``proposal``/``config``.
        - ``WAIT``: temporary market/quote/order-state hold; do not fall back to native
          pricing or native reprice cancellation.
        - ``STOP_REMAINING``: stop further opening (``entry_stopped=True, preserve_open_on_stop=False``)
          while keeping core order management and protective exits active.
        """
        supervisor = getattr(self, '_algo_supervisor', None)
        if supervisor is None or not supervisor.active:
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('NATIVE')
        if position.get('exit_target') is not None or position.get('entry_stopped'):
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('NATIVE')
        if position.get('entry_kind') != 'NORMAL_ENTRY':
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('NATIVE')
        contract_id = market['contract_id']
        resolved_cfg = supervisor.config.resolve_for_contract(contract_id)
        if not resolved_cfg.enabled:
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('NATIVE')
        is_slicing_plan = bool(resolved_cfg.algorithm == 'TWAP' or resolved_cfg.max_child_qty is not None)
        min_order_qty = max(int(market.get('min_order_qty', 1)), int(market.get('open_min_order_qty', 1)))
        max_order_qty = min(int(market.get('max_order_qty', 2_147_483_647)),
                            int(market.get('open_max_order_qty', 2_147_483_647)))
        target_id = position.get('target_id', position['id'])
        target_revision = int(position.get('target_revision', 1))
        if accounting.uncertain_children:
            return _AlgoOpenDecision(
                'WAIT',
                reason='SEND_RESULT_UNKNOWN',
                detail=','.join(accounting.uncertain_children),
            )
        if accounting.cancel_pending_children:
            return _AlgoOpenDecision(
                'WAIT',
                reason='CANCEL_PENDING',
                detail=','.join(accounting.cancel_pending_children),
            )
        if resolved_cfg.max_child_qty is not None and resolved_cfg.max_child_qty < min_order_qty:
            position['algo_execution_active'] = False
            position['algo_execution_reason'] = 'ALGO_MAX_CHILD_BELOW_MIN_ORDER'
            return _AlgoOpenDecision(
                'STOP_REMAINING',
                reason='ALGO_MAX_CHILD_BELOW_MIN_ORDER',
                detail=f'max_child_qty={resolved_cfg.max_child_qty},min_order_qty={min_order_qty}',
            )
        if accounting.pending_qty == 0 and 0 < accounting.needed_qty < min_order_qty:
            position['algo_execution_active'] = False
            position['algo_execution_reason'] = 'ALGO_REMAINDER_BELOW_MIN_ORDER'
            return _AlgoOpenDecision(
                'STOP_REMAINING',
                reason='ALGO_REMAINDER_BELOW_MIN_ORDER',
                detail=f'needed_qty={accounting.needed_qty},min_order_qty={min_order_qty}',
            )
        prior_fault = supervisor.is_plan_faulted(target_id, target_revision)
        if prior_fault is not None:
            position['algo_execution_active'] = False
            position['algo_execution_reason'] = 'ALGO_PLAN_FAULTED'
            if is_slicing_plan:
                return _AlgoOpenDecision('STOP_REMAINING', reason='ALGO_PLAN_FAULTED', detail=prior_fault)
            return _AlgoOpenDecision('NATIVE')
        tick = market.get('tick')
        if tick is None:
            position['algo_execution_reason'] = 'ALGO_MARKET_WAIT'
            return _AlgoOpenDecision('WAIT', reason='ALGO_MARKET_WAIT', detail='TICK_UNAVAILABLE')

        now_mono_ns = (
            int(state['monotonic_ms']) * 1_000_000
            if state.get('monotonic_ms') is not None
            else time.monotonic_ns()
        )
        perm = market.get('market_permission') or {}
        quote_fresh = self._is_quote_fresh_for_open(market)
        continuous_matching = bool(perm.get('continuous_matching', True))
        allow_new_order = bool(market.get('allow_new_entry', market.get('allow_new_order', True)))
        obs = TickObservation(
            mono_ns=now_mono_ns,
            last=None if tick.get('last') is None else str(tick.get('last')),
            bid1=None if tick.get('bid1') is None else str(tick.get('bid1')),
            ask1=None if tick.get('ask1') is None else str(tick.get('ask1')),
        )
        feed_blocked = bool(market.get('feed_entry_blocked', False))
        if not quote_fresh or not continuous_matching or feed_blocked:
            supervisor.mark_quote_stale(contract_id)
        if (
            quote_fresh
            and continuous_matching
            and not feed_blocked
            and (obs.last is not None or obs.bid1 is not None or obs.ask1 is not None)
        ):
            recent = supervisor.record_tick(
                contract_id,
                obs,
                window_ms=resolved_cfg.price_velocity_window_ms,
                quote_version=self._quote_version_key(market, tick),
                source_epoch=(market.get('quote_observation') or {}).get('source_epoch'),
            )
        else:
            recent = supervisor.recent_ticks(
                contract_id,
                now_mono_ns=now_mono_ns,
                window_ms=resolved_cfg.price_velocity_window_ms,
            )
        velocity_incomplete = supervisor.is_velocity_window_incomplete(
            contract_id,
            now_mono_ns=now_mono_ns,
            window_ms=resolved_cfg.price_velocity_window_ms,
        )
        started_mono_ns, initial_remaining = supervisor.ensure_plan_tracking(
            target_id,
            target_revision,
            now_mono_ns=now_mono_ns,
            initial_remaining_qty=accounting.needed_qty + accounting.pending_qty,
        )
        slice_ms = max(
            1_000,
            (resolved_cfg.twap_duration_seconds * 1_000) // max(1, resolved_cfg.twap_slices),
        )
        active_elapsed_ms = supervisor.advance_active_elapsed_ms(
            target_id,
            target_revision,
            now_mono_ns=now_mono_ns,
            can_advance=(allow_new_order and continuous_matching and quote_fresh),
            max_step_ms=min(5_000, max(500, slice_ms // 2)),
        )
        side = 'BUY' if position['direction'] == 'LONG' else 'SELL'
        active_summaries = tuple(
            ActiveOrderSummary(
                child_order_id=order['child_order_id'],
                direction=order['direction'],
                limit_price=str(order['limit_price']),
                original_qty=int(order['original_qty']),
                filled_qty=int(order['filled_qty']),
                send_state=str(order['send_state']),
                cancel_pending=bool(order.get('cancel_status')),
            )
            for order in outstanding
        )
        uncertain_ids = set(accounting.uncertain_children)
        uncertain_qty = sum(
            max(0, int(order['original_qty']) - int(order['filled_qty']))
            for order in outstanding
            if order['child_order_id'] in uncertain_ids
        )
        snapshot = ExecutionSnapshot(
            target_id=target_id,
            target_revision=target_revision,
            contract_id=contract_id,
            direction=side,
            effect='OPEN',
            execution_category='ORDINARY_OPEN',
            target_qty=accounting.target_qty,
            confirmed_qty=accounting.confirmed_qty,
            pending_qty=accounting.pending_qty,
            needed_qty=accounting.needed_qty,
            uncertain_qty=uncertain_qty,
            has_cancel_pending=bool(accounting.cancel_pending_children),
            active_orders=active_summaries,
            tick_size=None if tick.get('tick_size') is None else str(tick.get('tick_size')),
            bid1=obs.bid1,
            ask1=obs.ask1,
            last=obs.last,
            lower_limit=None if tick.get('lower_limit') is None else str(tick.get('lower_limit')),
            upper_limit=None if tick.get('upper_limit') is None else str(tick.get('upper_limit')),
            quote_fresh=quote_fresh,
            quote_revision=tick.get('native_quote_stamp'),
            continuous_matching=continuous_matching,
            allow_new_order=allow_new_order,
            theory_price=None if position.get('theory') is None else str(position.get('theory')),
            strategy_price_cap=None if position.get('cap') is None else str(position.get('cap')),
            plan_initial_remaining_qty=initial_remaining,
            plan_started_mono_ns=started_mono_ns,
            now_mono_ns=now_mono_ns,
            min_order_qty=min_order_qty,
            max_order_qty=max_order_qty,
            config=resolved_cfg,
            plan_baseline_filled_qty=max(0, int(position.get('entry_filled', 0))),
            plan_baseline_entry_notional=str(position.get('entry_notional', '0')),
            active_elapsed_ms=active_elapsed_ms,
            recent_ticks=recent,
            velocity_data_incomplete=velocity_incomplete,
            trading_day=state.get('trading_day'),
            session_id=state.get('session_id'),
        )
        validated = supervisor.evaluate(snapshot)
        if validated.accepted:
            position['algo_execution_active'] = True
            position['algo_execution_reason'] = validated.reason_code
            return _AlgoOpenDecision('PROPOSAL', validated, resolved_cfg, now_mono_ns, validated.reason_code)

        reason_code = validated.reason_code or 'ALGO_REJECTED'
        position['algo_execution_reason'] = reason_code
        if reason_code in _ALGO_STOP_REMAINING_REASONS:
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('STOP_REMAINING', reason=reason_code, detail=validated.detail)
        if (
            reason_code in _ALGO_FAULT_REASONS
            or reason_code.startswith('ALGO_SCHEDULE_NOT_IMPLEMENTED_')
            or supervisor.is_plan_faulted(target_id, target_revision) is not None
        ):
            position['algo_execution_active'] = False
            if is_slicing_plan:
                return _AlgoOpenDecision('STOP_REMAINING', reason=reason_code, detail=validated.detail)
            return _AlgoOpenDecision('NATIVE', reason=reason_code, detail=validated.detail)
        # Temporary market/quote/price rejection: hold without falling back to native
        # pricing or triggering native reprice cancellations.
        return _AlgoOpenDecision(
            'WAIT',
            reason='ALGO_MARKET_WAIT',
            detail=f'{reason_code}:{validated.detail}' if validated.detail else reason_code,
        )

    def _evaluate_algo_open(self, state, position, market, accounting, outstanding, wall_time):
        """Backward-compatible wrapper returning ``(proposal, config, now_mono_ns)``."""
        decision = self._decide_algo_open(state, position, market, accounting, outstanding, wall_time)
        if decision.outcome == 'PROPOSAL':
            return decision.proposal, decision.config, decision.now_mono_ns
        return None, None, None

    def _sync_algo_open_progress(self, state, position, contract_id, accounting, diag):
        supervisor = getattr(self, '_algo_supervisor', None)
        if supervisor is None:
            return
        now_ns = (
            int(state['monotonic_ms']) * 1_000_000
            if state.get('monotonic_ms') is not None
            else time.monotonic_ns()
        )
        rec, newly_completed = supervisor.sync_plan_progress(
            position.get('target_id', position['id']),
            int(position.get('target_revision', 1)),
            filled_qty=int(position.get('entry_filled', 0)),
            pending_qty=accounting.pending_qty,
            entry_notional=position.get('entry_notional', '0'),
            stopped=bool(position.get('entry_stopped') or position.get('exit_target') is not None),
            now_mono_ns=now_ns,
        )
        if newly_completed and rec is not None:
            summary = rec.to_summary_dict()
            diag.emit(
                'ALGO_PLAN_COMPLETED',
                level=logging.INFO,
                component='EXECUTION',
                priority='NORMAL',
                log_to_logger=False,
                contract_id=contract_id,
                position_id=position['id'],
                algorithm=summary['algorithm'],
                status=summary['status'],
                target_qty=summary['target_qty'],
                filled_qty=summary['filled_qty'],
                unfilled_qty=summary['unfilled_qty'],
                fill_rate=summary['fill_rate'],
                slippage_ticks=summary['slippage_ticks'],
                reprice_cancels=summary['reprice_cancel_count'],
                duration_ms=summary['duration_ms'],
            )

    def plan_protective(self, state: dict, item: SymbolExecution) -> list[dict]:
        return self.plan_priced_effects(state, item.row, item.market, item.wall_time,
                                        mono_time=item.mono_time, only='REDUCE')

    def plan_opening(self, state: dict, item: SymbolExecution) -> list[dict]:
        return self.plan_priced_effects(state, item.row, item.market, item.wall_time,
                                        mono_time=item.mono_time, only='OPEN')

    def plan_priced_effects(self, state, row, market, wall_time, *, mono_time=None, only=None):
        if row.get('native_conflicts'):
            return []
        if row.get('detached_positions'):
            return [] if only == 'OPEN' else self.plan_detached(state, row, market, wall_time)
        position = row['position']
        if position is None:
            return []
        effects = []
        for effect in (('REDUCE', 'OPEN') if only is None else (only,)):
            opening = effect == 'OPEN'
            contract_id = market['contract_id']
            diag = self._diag()
            block_key = ('controller', contract_id, effect)
            accounting = self.target_accounting(state, position, effect)
            block_detail = None
            if (state.get('sync_pending_by_contract') or {}).get(contract_id):
                block_detail = 'SYNCHRONIZE_PENDING_CHILDREN_MISSING'
            elif opening:
                if not state.get('running'):
                    block_detail = 'ENTRY_NOT_ARMED'
                elif market.get('feed_entry_blocked'):
                    feed_status = market.get('feed_health_status')
                    block_detail = f'FEED_HEALTH_BLOCK:{feed_status}' if feed_status else 'FEED_HEALTH_BLOCK'
                elif not market.get('allow_new_entry', market.get('allow_new_order', True)):
                    block_detail = market.get('quote_fresh_reason') or 'ALLOW_NEW_ENTRY_FALSE'
                elif any(
                    order['contract_id'] == contract_id and not order.get('convergence_order')
                    and order_risk(order).reservation_qty
                    and (order['position_id'] != position['id']
                         or order['native_trading_day'] != state['trading_day'])
                    for order in state['orders'].values()
                ):
                    block_detail = 'UNRESOLVED_ORDER_EXPOSURE'
            elif not market.get('allow_protective_exit', market.get('allow_new_order', True)):
                block_detail = 'ALLOW_PROTECTIVE_EXIT_FALSE'
            if block_detail is None and market.get('tick') is None:
                block_detail = 'TICK_MISSING'
            if block_detail is not None:
                if opening:
                    self._sync_algo_open_progress(state, position, contract_id, accounting, diag)
                    self._observe_algo_market_pause(state, position, market)
                reason = ('NO_LEGAL_PRICE' if block_detail == 'TICK_MISSING' else
                          'ENTRY_NOT_ALLOWED' if opening else 'PROTECTIVE_EXIT_NOT_ALLOWED')
                if accounting.needed_qty and reason == 'NO_LEGAL_PRICE':
                    position['execution_reason'] = reason
                diag.observe_block(
                    block_key, active=accounting.needed_qty > 0, contract_id=contract_id,
                    position_id=position['id'], effect=effect, reason=reason, detail=block_detail,
                    needed_qty=accounting.needed_qty,
                )
                continue
            proven_position = self.proves_position(state, position, market, for_effect=effect)
            proof_reason = None if proven_position else self._position_proof_reason(
                state, position, market, for_effect=effect)
            previous = self.child_orders(state, position, effect)
            outstanding = [order for order in previous if not execution_resolved(order)]
            needed = accounting.needed_qty
            if opening:
                self._sync_algo_open_progress(state, position, contract_id, accounting, diag)
                if position['exit_target'] is not None:
                    position['algo_execution_active'] = False
                    diag.observe_block(block_key, active=False, contract_id=contract_id)
                    continue
            elif not needed and not accounting.pending_qty:
                diag.observe_block(block_key, active=False, contract_id=contract_id)
                continue
            algo_proposal = None
            algo_cfg = None
            algo_now_mono_ns = None
            price_intent = None
            if opening:
                algo_decision = self._decide_algo_open(
                    state, position, market, accounting, outstanding, wall_time,
                )
                if algo_decision.outcome == 'STOP_REMAINING':
                    stop_reason = algo_decision.reason or 'ALGO_PLAN_FAULTED'
                    position.update(
                        entry_stopped=True,
                        preserve_open_on_stop=False,
                        algo_execution_active=False,
                        execution_reason=stop_reason,
                    )
                    effects.extend(self._plan_owned_cancellations(
                        state, outstanding, excess_qty=accounting.pending_qty, permitted=allow_cancel(market),
                        wall_time=wall_time, mono_time=mono_time,
                    ))
                    diag.observe_block(
                        block_key, active=needed > 0, contract_id=contract_id,
                        position_id=position['id'], effect=effect, reason=stop_reason,
                        detail=algo_decision.detail, needed_qty=needed)
                    continue
                if algo_decision.outcome == 'WAIT':
                    wait_reason = algo_decision.reason or 'ALGO_MARKET_WAIT'
                    position['execution_reason'] = wait_reason
                    diag.observe_block(
                        block_key, active=needed > 0, contract_id=contract_id,
                        position_id=position['id'], effect=effect, reason=wait_reason,
                        detail=algo_decision.detail, needed_qty=needed)
                    continue
                if algo_decision.outcome == 'PROPOSAL':
                    algo_proposal = algo_decision.proposal
                    algo_cfg = algo_decision.config
                    algo_now_mono_ns = algo_decision.now_mono_ns
            if algo_proposal is not None:
                desired = algo_proposal.limit_price
                price_intent = algo_proposal.price_intent
            else:
                desired = self._desired(position, market, effect, wall_time)
            repricing = False
            can_reprice = (
                proven_position
                and desired is not None
                and market.get('allow_cancel', True)
                and (market.get('market_permission') or {}).get('continuous_matching', True)
            )
            if can_reprice and algo_proposal is not None and algo_cfg is not None:
                target_id = position.get('target_id', position['id'])
                target_revision = int(position.get('target_revision', 1))
                can_reprice = self._algo_supervisor.can_reprice_now(
                    target_id,
                    target_revision,
                    now_mono_ns=algo_now_mono_ns,
                    min_interval_ms=algo_cfg.min_reprice_interval_ms,
                )
            if can_reprice:
                for order in outstanding:
                    pending = order_risk(order).reservation_qty
                    current = Decimal(order['limit_price'])
                    proposed = Decimal(desired)
                    worse = proposed > current if order['direction'] == 'BUY' else proposed < current
                    # ``needed`` already subtracts all non-terminal children.  A
                    # fully covered target therefore has needed == 0, but its
                    # working child must still be cancelled when the strategy
                    # price moves against that order.  Compare the child with
                    # the target gap before pending quantity is applied.
                    target_gap = max(0, accounting.target_qty - accounting.confirmed_qty)
                    if worse and 0 < pending <= target_gap and (
                        request := self.cancel(order, 'REPRICE', wall_time=wall_time, mono_time=mono_time)
                    ):
                        effects.append(request)
                        repricing = True
                        position['execution_reason'] = 'PRICE_REPRICE_REQUIRED'
                        if algo_proposal is not None and self._algo_supervisor is not None:
                            self._algo_supervisor.mark_repriced(
                                position.get('target_id', position['id']),
                                int(position.get('target_revision', 1)),
                                now_mono_ns=algo_now_mono_ns,
                            )
            if not proven_position:
                position['execution_reason'] = 'POSITION_CHANGED'
                diag.observe_block(
                    block_key, active=needed > 0, contract_id=contract_id,
                    position_id=position['id'], effect=effect, reason='POSITION_CHANGED',
                    detail=proof_reason,
                    dedupe_signature=('POSITION_CHANGED', (proof_reason or '').split('(', 1)[0]),
                    needed_qty=needed)
            elif desired is None:
                if algo_proposal is not None and algo_proposal.release_qty <= 0:
                    position['execution_reason'] = 'ALGO_SCHEDULE_WAIT'
                else:
                    position['execution_reason'] = 'NO_LEGAL_PRICE'
                    diag.observe_block(
                        block_key, active=needed > 0, contract_id=contract_id,
                        position_id=position['id'], effect=effect, reason='NO_LEGAL_PRICE',
                        detail='TICK_OR_LIMIT_INVALID', needed_qty=needed)
            if (not proven_position or desired is None or repricing
                    or opening and (accounting.cancel_pending_children or accounting.uncertain_children)):
                if proven_position and desired is not None and needed > 0:
                    if accounting.uncertain_children:
                        diag.observe_block(
                            block_key, active=True, contract_id=contract_id,
                            position_id=position['id'], effect=effect, reason='SEND_RESULT_UNKNOWN',
                            detail=','.join(accounting.uncertain_children), needed_qty=needed)
                    elif accounting.cancel_pending_children or repricing:
                        diag.observe_block(
                            block_key, active=True, contract_id=contract_id,
                            position_id=position['id'], effect=effect,
                            reason='PRICE_REPRICE_REQUIRED' if repricing else 'CANCEL_PENDING',
                            detail=','.join(accounting.cancel_pending_children) or None,
                            needed_qty=needed)
                continue
            if needed <= 0:
                diag.observe_block(block_key, active=False, contract_id=contract_id,
                                   position_id=position['id'], effect=effect)
                continue
            maximum = market.get('max_order_qty', 2_147_483_647)
            minimum = market.get('min_order_qty', 1)
            if opening:
                minimum = max(minimum, market.get('open_min_order_qty', 1))
                maximum = min(maximum, market.get('open_max_order_qty', 2_147_483_647))
            if opening and algo_proposal is None and not minimum <= needed <= maximum:
                position.update(entry_stopped=True, preserve_open_on_stop=False)
                position['execution_reason'] = 'QUANTITY_OUT_OF_RANGE'
                diag.observe_block(
                    block_key, active=True, contract_id=contract_id,
                    position_id=position['id'], effect=effect, reason='QUANTITY_OUT_OF_RANGE',
                    detail=f'needed={needed},min={minimum},max={maximum}',
                    dedupe_signature=('QUANTITY_OUT_OF_RANGE', minimum, maximum),
                    needed_qty=needed)
                continue
            if opening and algo_proposal is not None and accounting.pending_qty == 0 and needed < minimum:
                position.update(entry_stopped=True, preserve_open_on_stop=False, algo_execution_active=False)
                position['execution_reason'] = 'ALGO_REMAINDER_BELOW_MIN_ORDER'
                diag.observe_block(
                    block_key, active=True, contract_id=contract_id,
                    position_id=position['id'], effect=effect, reason='ALGO_REMAINDER_BELOW_MIN_ORDER',
                    detail=f'needed={needed},min={minimum}',
                    dedupe_signature=('ALGO_REMAINDER_BELOW_MIN_ORDER', minimum),
                    needed_qty=needed)
                continue
            # Reconciliation proves completion independently of the result of the cancel call.
            if previous and not outstanding and previous[-1]['filled_qty'] < previous[-1]['original_qty']:
                old = previous[-1]
                allowed_retry = old['cancel_reason'] in {'REPRICE', 'TARGET_REDUCED'}
                rolled_exit = not opening and old['native_trading_day'] != state['trading_day']
                cross_day_resolved_exit = (
                    rolled_exit
                    and bool(old.get('cross_day_manual_resolution'))
                    and execution_resolved(old)
                )
                newer_target = not opening and position.get('exit_revision', 0) > old.get('exit_revision', 0)
                local_retry = self._retry_unsent_open(old, market) if opening else self._retry_unsent_exit(old, market, newer_target)
                local_reason = (old.get('local_send_rejection') or {}).get('rejection_reason')
                if (opening and not local_retry and old['send_state'] == 'DEFINITELY_NOT_SENT'
                        and local_reason in self._RETRYABLE_UNSENT_OPEN_REASONS):
                    position['execution_reason'] = local_reason or 'AWAITING_FRESH_QUOTE'
                    diag.observe_block(
                        block_key, active=True, contract_id=contract_id,
                        position_id=position['id'], child_order_id=old['child_order_id'],
                        effect=effect, reason=local_reason or 'AWAITING_FRESH_QUOTE',
                        detail='WAITING_FOR_NEWER_QUOTE', needed_qty=needed)
                    continue
                rejected_retry = not opening and self._retry_broker_exit_failure(
                    position, old, market, newer_target, wall_time=wall_time)
                if (
                    not rejected_retry
                    and not local_retry
                    and not cross_day_resolved_exit
                    and (
                        old['broker_state'] != 'CANCELLED'
                        or not (allowed_retry or newer_target or rolled_exit and old['cancel_reason'] != 'USER_CANCEL')
                    )
                ):
                    if opening:
                        position.update(entry_stopped=True, preserve_open_on_stop=False)
                        if old.get('broker_rejection_detail'):
                            position['execution_reason'] = old['broker_rejection_detail']
                        elif not position.get('execution_reason'):
                            position['execution_reason'] = 'OPEN_NOT_RETRYABLE'
                    block_reason = position.get('execution_reason') or (
                        'OPEN_NOT_RETRYABLE' if opening else 'EXIT_RETRY_BLOCKED')
                    local_reason = (old.get('local_send_rejection') or {}).get('rejection_reason')
                    block_detail = (
                        f"send_state={old['send_state']},broker_state={old['broker_state']},"
                        f"cancel_reason={old['cancel_reason']},local_reason={local_reason},"
                        f"broker_detail={old.get('broker_rejection_detail')}"
                    )
                    diag.observe_block(
                        block_key, active=True, contract_id=contract_id,
                        position_id=position['id'], child_order_id=old['child_order_id'],
                        effect=effect, reason=block_reason, detail=block_detail, needed_qty=needed)
                    continue
                if opening and local_retry and position.get('cap') is not None:
                    cap = Decimal(str(position['cap']))
                    proposed = Decimal(desired)
                    exceeds = proposed > cap if position['direction'] == 'LONG' else proposed < cap
                    if exceeds:
                        position.update(entry_stopped=True, preserve_open_on_stop=False,
                                        execution_reason='E_ENTRY_PRICE_CAP')
                        diag.observe_block(
                            block_key, active=True, contract_id=contract_id,
                            position_id=position['id'], child_order_id=old['child_order_id'],
                            effect=effect, reason='E_ENTRY_PRICE_CAP',
                            detail=f'proposed={desired},cap={position["cap"]}',
                            dedupe_signature=('E_ENTRY_PRICE_CAP', str(position['cap'])),
                            needed_qty=needed)
                        continue
            if opening:
                open_qty = needed if algo_proposal is None else min(needed, algo_proposal.release_qty)
                if open_qty <= 0:
                    if algo_proposal is not None:
                        position['execution_reason'] = 'ALGO_SCHEDULE_WAIT'
                    continue
                if algo_proposal is not None and not minimum <= open_qty <= maximum:
                    position.update(entry_stopped=True, preserve_open_on_stop=False, algo_execution_active=False)
                    position['execution_reason'] = 'QUANTITY_OUT_OF_RANGE'
                    diag.observe_block(
                        block_key, active=True, contract_id=contract_id,
                        position_id=position['id'], effect=effect, reason='QUANTITY_OUT_OF_RANGE',
                        detail=f'open_qty={open_qty},min={minimum},max={maximum}',
                        dedupe_signature=('QUANTITY_OUT_OF_RANGE', minimum, maximum),
                        needed_qty=needed)
                    continue
                diag.observe_block(block_key, active=False, contract_id=contract_id,
                                   position_id=position['id'], effect=effect)
                effects.append(
                    self.new_order(
                        state, position, market, effect, open_qty, desired, 'OPEN',
                        price_intent=price_intent,
                    )
                )
                if algo_proposal is not None and self._algo_supervisor is not None:
                    self._algo_supervisor.record_child_order(
                        position.get('target_id', position['id']),
                        int(position.get('target_revision', 1)),
                    )
            else:
                close_direction = 'SELL' if position['direction'] == 'LONG' else 'BUY'
                crossing_external = [
                    str(order.get('native_order_id') or '')
                    for order in market.get('external_order_reservations', ())
                    if external_may_cross(order, close_direction, desired)
                ]
                if crossing_external:
                    routes, route_reason = [], 'EXTERNAL_ORDER_PRICE_CONFLICT'
                else:
                    routes, route_reason = self._reduction_routes_with_reason(state, position, market, needed)
                if routes:
                    diag.observe_block(block_key, active=False, contract_id=contract_id,
                                       position_id=position['id'], effect=effect)
                    route = routes[0]
                    previous_offsets = {order['native_offset'] for order in previous}
                    if previous_offsets and route['native_offset'] not in previous_offsets:
                        position['execution_reason'] = 'OFFSET_ROUTE_CHANGED'
                    effects.append(self.new_order(state, position, market, effect,
                                                  min(route['quantity'], maximum), desired, route['native_offset']))
                else:
                    block_reason = (
                        'EXTERNAL_ORDER_PRICE_CONFLICT' if crossing_external else 'REDUCTION_ROUTE_UNAVAILABLE'
                    )
                    block_detail = (
                        f"manual_cancel_required={','.join(oid for oid in crossing_external if oid) or 'EXTERNAL_ORDER'}"
                        if crossing_external else (route_reason or 'EMPTY_CLOSE_ROUTES')
                    )
                    position['execution_reason'] = block_reason
                    diag.observe_block(
                        block_key, active=True, contract_id=contract_id,
                        position_id=position['id'], effect=effect,
                        reason=block_reason, detail=block_detail,
                        dedupe_signature=(block_reason, block_detail.split('(', 1)[0]),
                        needed_qty=needed)
        return effects

    def plan(self, state, row, market, wall_time, *, mono_time=None):
        return plan_execution_round(self, state, (SymbolExecution(row, market, wall_time, mono_time),))

    def settle(self, state, row):
        position = row['position']
        if position is None or row.get('native_conflicts') or 'close_request_at' in position:
            return
        if position['owned'] == 0 and position['entry_stopped'] and not position['children']:
            row['position'] = None
            return
        if (position['owned'] == 0 and position['children']
                and all(execution_resolved(order) for order in self.child_orders(state, position))):
            opens = self.child_orders(state, position, 'OPEN')
            retryable_open_unsent = (
                opens and not position['entry_filled'] and not position['entry_stopped']
                and opens[-1]['send_state'] == 'DEFINITELY_NOT_SENT'
                and opens[-1].get('local_send_rejection', {}).get('rejection_reason') in self._RETRYABLE_UNSENT_OPEN_REASONS)
            if not retryable_open_unsent and (
                    position['entry_filled'] or position['entry_stopped'] or
                    not opens or opens[-1]['cancel_reason'] != 'REPRICE' or opens[-1]['broker_state'] != 'CANCELLED'):
                if position.get('gap_exit', {}).get('day_stop'):
                    row['day_stop'] = True
                state['retired_positions'][position['id']] = position
                row['position'] = None

    def dispatch(self, state, effects):
        for effect in effects:
            is_ext_cancel = bool(effect.get('external_order'))
            if is_ext_cancel:
                order = state.setdefault('convergence_cancels', {})[effect['native_order_id']]
            else:
                order = state['orders'][effect['child_order_id']]
            sender = self.port.send if effect['kind'] == 'SEND' else self.port.cancel
            details = {'id': effect['id'], 'child_order_id': effect['child_order_id'],
                       'contract_id': effect['contract_id'],
                       'kind': effect['kind'], 'stage': 'PORT_CALL',
                       'dispatch_monotonic_ns': str(time.monotonic_ns())}
            try:
                outcome = sender(dict(effect))
                if isinstance(outcome, SendNotAttempted):
                    if (effect['kind'] != 'SEND' or outcome.effect_id != effect['id']
                            or order['send_state'] != 'SEND_POSSIBLE' or order.get('native_id') is not None
                            or order['filled_qty']):
                        raise TraderError('E_DSV_DISPATCH_RESULT', 'Unsent proof does not match a new prepared send')
                    result = 'DEFINITELY_NOT_SENT'
                    details.update(stage='PRE_SEND_VALIDATION', error_code=outcome.error_code,
                                   exception=outcome.exception)
                    if outcome.rejection_reason is not None:
                        details['rejection_reason'] = outcome.rejection_reason
                elif isinstance(outcome, CancelNotAttempted):
                    if (effect['kind'] != 'CANCEL' or outcome.effect_id != effect['id']
                            or outcome.native_order_id != effect['native_order_id']
                            or order['cancel_status'] != 'SEND_POSSIBLE'):
                        raise TraderError('E_DSV_DISPATCH_RESULT', 'Unattempted cancellation proof differs from its effect')
                    result = 'DEFINITELY_NOT_SENT'
                    details.update(stage='PRE_CANCEL_VALIDATION', native_order_id=outcome.native_order_id,
                                   error_code=outcome.error_code, exception=outcome.exception)
                else:
                    result = 'CALL_RETURNED'
            except Exception as error:
                result = 'UNKNOWN'
                details.update(error_code=getattr(error, 'code', 'E_DSV_PORT_CALL'),
                               exception=exception_record(error))
            if effect['kind'] == 'SEND':
                order['send_state'] = result
                if result == 'DEFINITELY_NOT_SENT':
                    # This is local proof, NOT a fabricated broker terminal or
                    # a cancelled order. Do not refund the consumed strategy target.
                    order['local_send_rejection'] = {'effect_id': effect['id'], **details}
                    sym_row = state['symbols'].get(order['contract_id'])
                    position = None if sym_row is None else sym_row['position']
                    retryable_open_race = (
                        order['effect'] == 'OPEN'
                        and details.get('rejection_reason') in self._RETRYABLE_UNSENT_OPEN_REASONS)
                    stopped_open = False
                    if (position is not None and position['id'] == order['position_id']
                            and order['effect'] == 'OPEN' and not retryable_open_race):
                        position.update(entry_stopped=True, preserve_open_on_stop=False)
                        stopped_open = True
                    self._diag().emit(
                        'EFFECT_DISPATCH_DEFINITELY_NOT_SENT',
                        contract_id=order['contract_id'],
                        position_id=order['position_id'],
                        child_order_id=order['child_order_id'],
                        effect=order['effect'],
                        stage=details.get('stage'),
                        error_code=details.get('error_code'),
                        reason=details.get('rejection_reason') or details.get('error_code'),
                        entry_stopped=stopped_open,
                    )
                elif result == 'UNKNOWN':
                    self._diag().emit(
                        'EFFECT_DISPATCH_UNKNOWN',
                        contract_id=order['contract_id'],
                        position_id=order['position_id'],
                        child_order_id=order['child_order_id'],
                        effect=order['effect'],
                        stage=details.get('stage'),
                        error_code=details.get('error_code'),
                        reason='SEND_RESULT_UNKNOWN',
                    )
            else:
                if result == 'DEFINITELY_NOT_SENT':
                    prior_cancel = order.pop('prior_cancel_status', None)
                    order['cancel_status'] = prior_cancel
                    order['local_cancel_rejection'] = {
                        'effect_id': effect['id'],
                        'cancel_seq': effect.get('cancel_seq'),
                        **details,
                    }
                    if prior_cancel is None:
                        order['cancel_attempt'] = max(0, int(order.get('cancel_attempt') or 1) - 1)
                    if details.get('error_code') == 'E_DSV_SDK_CANCEL_RISK':
                        order['cancel_risk_blocked'] = True
                        if effect.get('throttle_mono_s') is not None:
                            order['cancel_throttled_mono_s'] = str(effect['throttle_mono_s'])
                        if effect.get('requested_wall_time') is not None:
                            order['cancel_requested_at'] = str(effect['requested_wall_time'])
                    if details.get('error_code') != 'E_DSV_MARKET_PHASE' and is_ext_cancel:
                        order['cancel_failure_count'] = int(order.get('cancel_failure_count') or 0) + 1
                else:
                    order.pop('prior_cancel_status', None)
                    order['cancel_status'] = result
                    order['cancel_risk_blocked'] = False
                    if effect.get('throttle_mono_s') is not None:
                        order['cancel_throttled_mono_s'] = str(effect['throttle_mono_s'])
                    if effect.get('requested_wall_time') is not None:
                        order['cancel_requested_at'] = str(effect['requested_wall_time'])
                if not is_ext_cancel:
                    exc_msg = (details.get('exception') or {}).get('message')
                    order['last_cancel_dispatch'] = {
                        'effect_id': effect['id'],
                        'cancel_seq': effect.get('cancel_seq'),
                        'result': result,
                        'error_code': details.get('error_code'),
                        'detail': exc_msg[:160] if isinstance(exc_msg, str) and exc_msg else None,
                    }
                if is_ext_cancel and effect['kind'] == 'CANCEL':
                    order['native_order_id'] = effect['native_order_id']
            details['returned_monotonic_ns'] = str(time.monotonic_ns())
            if 'error_code' in details:
                order['last_dispatch_error'] = dict(details)
            try:
                with self.journal.transaction():
                    self.journal.resolve(effect, result)
                    self.journal.event('EFFECT_RESULT', details | {
                        'result': result, 'at': datetime.now(timezone.utc).isoformat()})
                    self.journal.save(state)
            except sqlite3.Error as error:
                raise TraderError('E_DSV_STORE', 'Dispatch outcome could not be committed; prepared effect requires reconciliation') from error
