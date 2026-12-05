"""Account convergence planning and non-strategy order cancellation mixin (M03).

Mixed into ``ExplicitOrderController``; retains zero standalone SDK or dispatch
authority. All prepared effects continue flowing through ``Journal -> Controller.dispatch``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from online_trader.domain.orders import OrderState
from online_trader.domain.values import quantity
from online_trader.dsv_core.price_rules import strategy_price
from online_trader.dsv_core.transition import price_value
from online_trader.dsv_runtime.execution_planner import cancel_retry_due, external_may_cross
from online_trader.dsv_runtime.market_permissions import infer_offline_market_permission
from online_trader.dsv_runtime.order_risk import PENDING_CANCEL, execution_resolved, order_risk
from online_trader.dsv_runtime.target_execution import (
    close_budget,
    contract_pending_summary,
    effective_position_target,
)
from online_trader.errors import TraderError


_TERMINAL_DISPOSAL_STATUSES = frozenset({'COMPLETED', 'CANCELLED', 'EXPIRED'})


def external_order_position_side(ext_order: dict) -> str | None:
    """Return the position side ('LONG' or 'SHORT') affected by an external order."""
    direction = ext_order.get('direction')
    offset = ext_order.get('native_offset')
    if direction == 'BUY':
        if offset == 'OPEN':
            return 'LONG'
        if offset in {'CLOSE', 'CLOSETODAY', 'CLOSEYESTERDAY'}:
            return 'SHORT'
        return None
    if direction == 'SELL':
        if offset == 'OPEN':
            return 'SHORT'
        if offset in {'CLOSE', 'CLOSETODAY', 'CLOSEYESTERDAY'}:
            return 'LONG'
        return None
    return None


def disposal_authorized_sides(auth: dict | None) -> set[str]:
    """Return currently active authorized sides for a startup pending disposal record."""
    if not isinstance(auth, dict):
        return set()
    if auth.get('status') in _TERMINAL_DISPOSAL_STATUSES:
        return set()
    if 'remaining_long' in auth or 'remaining_short' in auth:
        sides = set()
        if int(auth.get('remaining_long') or 0) > 0:
            sides.add('LONG')
        if int(auth.get('remaining_short') or 0) > 0:
            sides.add('SHORT')
        return sides
    side = auth.get('side')
    if side == 'LONG':
        return {'LONG'}
    if side == 'SHORT':
        return {'SHORT'}
    if side == 'BOTH':
        return {'LONG', 'SHORT'}
    return set()


def _legacy_max_close_for_side(
    auth: dict,
    mode_name: str,
    side: str,
    actual_qty: int | None,
) -> int:
    side_lower = side.lower()
    explicit_max = auth.get(f'max_close_{side_lower}')
    if explicit_max is not None:
        return max(0, int(explicit_max))
    auth_side = auth.get('side')
    if auth_side not in {side, 'BOTH'}:
        return 0
    if mode_name == 'AUTHORIZE_CONVERGENCE':
        return max(0, int(auth.get(f'expected_{side_lower}_qty') or 0))
    target = auth.get(f'target_{side_lower}')
    if target is None:
        return 0
    expected = auth.get(f'expected_{side_lower}_qty')
    if expected is not None:
        return max(0, int(expected) - int(target))
    if actual_qty is not None:
        return max(0, int(actual_qty) - int(target))
    return 0


def sync_startup_disposal_state(state: dict, cid: str, market: dict | None = None) -> None:
    """Synchronize remaining authority and lifecycle status for startup pending disposals."""
    rec = (state.get('startup_recovery') or {}).get(cid)
    if not isinstance(rec, dict):
        return
    row = (state.get('symbols') or {}).get(cid) or {}
    trading_day = state.get('trading_day')
    position_known = (
        isinstance(market, dict)
        and market.get('position_known') is not False
        and not row.get('native_conflicts')
        and market.get('long_qty') is not None
        and market.get('short_qty') is not None
    )
    actual_long = int(market['long_qty']) if position_known else None
    actual_short = int(market['short_qty']) if position_known else None
    all_orders = list((state.get('orders') or {}).values())

    for field, mode_name in (
        ('manual_close_request', 'MANUAL_CLOSE'),
        ('authorized_convergence_to_zero', 'AUTHORIZE_CONVERGENCE'),
    ):
        auth = rec.get(field)
        if not isinstance(auth, dict):
            continue
        cmd_id = auth.get('command_id')
        if cmd_id:
            auth_orders = [
                o for o in all_orders
                if o.get('convergence_order')
                and o.get('contract_id') == cid
                and (
                    o.get('disposal_command_id') == cmd_id
                    or (
                        o.get('disposal_command_id') is None
                        and mode_name == 'MANUAL_CLOSE'
                        and o.get('order_source') == 'MANUAL_PENDING_CLOSE'
                    )
                )
            ]
        elif mode_name == 'MANUAL_CLOSE':
            auth_orders = [
                o for o in all_orders
                if o.get('convergence_order')
                and o.get('contract_id') == cid
                and o.get('order_source') == 'MANUAL_PENDING_CLOSE'
            ]
        else:
            auth_orders = []

        max_long = _legacy_max_close_for_side(auth, mode_name, 'LONG', actual_long)
        max_short = _legacy_max_close_for_side(auth, mode_name, 'SHORT', actual_short)
        long_orders = [o for o in auth_orders if o.get('convergence_side') == 'LONG']
        short_orders = [o for o in auth_orders if o.get('convergence_side') == 'SHORT']
        filled_long = sum(int(o.get('filled_qty') or 0) for o in long_orders)
        filled_short = sum(int(o.get('filled_qty') or 0) for o in short_orders)
        active_long = [o for o in long_orders if not execution_resolved(o)]
        active_short = [o for o in short_orders if not execution_resolved(o)]
        remaining_long = max(0, max_long - filled_long)
        remaining_short = max(0, max_short - filled_short)
        if position_known and actual_long == 0 and not active_long:
            remaining_long = 0
        if position_known and actual_short == 0 and not active_short:
            remaining_short = 0

        auth['max_close_long'] = max_long
        auth['max_close_short'] = max_short
        auth['filled_long'] = filled_long
        auth['filled_short'] = filled_short
        auth['remaining_long'] = remaining_long
        auth['remaining_short'] = remaining_short

        any_active = bool(active_long or active_short)
        user_cancelled = (
            mode_name == 'MANUAL_CLOSE'
            and any(
                o.get('broker_state') == 'CANCELLED'
                and o.get('cancel_reason') in {'USER_CANCEL', 'USER_STOP'}
                for o in auth_orders
            )
        )
        auth_day = auth.get('trading_day')
        if auth_day is not None and trading_day is not None and auth_day != trading_day and not any_active:
            auth['status'] = 'EXPIRED'
        elif user_cancelled and not any_active:
            auth['status'] = 'CANCELLED'
        elif auth.get('status') in _TERMINAL_DISPOSAL_STATUSES and not any_active:
            pass
        elif remaining_long == 0 and remaining_short == 0 and not any_active:
            auth['status'] = 'COMPLETED'
        elif any_active or filled_long > 0 or filled_short > 0:
            auth['status'] = 'ACTIVE'
        else:
            auth.setdefault('status', 'PENDING')

        if auth.get('status') in _TERMINAL_DISPOSAL_STATUSES and not any_active:
            rec['last_disposal'] = dict(auth)
            rec[field] = None


class ControllerConvergenceMixin:
    """Account convergence and external-order cancellation methods for ExplicitOrderController."""

    @staticmethod
    def _convergence_limit_locked(tick, close_buy):
        if tick is None:
            return False
        last = tick.get('last')
        if price_value(last) is None:
            return False
        last_dec = Decimal(last)
        if close_buy:
            upper = tick.get('upper_limit')
            if price_value(upper) is not None and last_dec >= Decimal(upper) and price_value(tick.get('ask1')) is None:
                return True
        else:
            lower = tick.get('lower_limit')
            if price_value(lower) is not None and last_dec <= Decimal(lower) and price_value(tick.get('bid1')) is None:
                return True
        return False

    @classmethod
    def _convergence_close_price(cls, market, pos_side):
        ticks = market.get('ticks') or ()
        tick = market.get('tick') or (ticks[-1] if ticks else None)
        if tick is None:
            return None, 'DEFERRED_QUOTE_UNAVAILABLE'
        buy = pos_side == 'SHORT'
        if cls._convergence_limit_locked(tick, buy):
            return None, 'DEFERRED_LIMIT_LOCKED'
        quote = tick.get('ask1' if buy else 'bid1')
        if price_value(quote) is None:
            quote = tick.get('last')
        if price_value(quote) is None:
            return None, 'DEFERRED_NO_LEGAL_PRICE'

        def positive(value):
            return Decimal(value) if price_value(value) is not None else None

        mode = market.get('close_price_mode') or 'MARKET'
        if mode not in {'AGGR1', 'MARKET'}:
            mode = 'MARKET'
        raw = strategy_price(
            'BUY' if buy else 'SELL',
            mode,
            opponent=positive(quote),
            tick=positive(tick.get('tick_size')),
            limit=positive(tick.get('upper_limit' if buy else 'lower_limit')),
            reference=None,
        )
        if mode == 'AGGR1':
            raw = cls._clamp_to_limits(tick, raw)
        price = cls._legal_price(tick, raw)
        if price is None:
            return None, 'DEFERRED_NO_LEGAL_PRICE'
        return price, None

    @staticmethod
    def _startup_recovery_entry(state, cid):
        return (state.get('startup_recovery') or {}).get(cid) or {}

    @classmethod
    def _startup_evidence_pending(cls, state, cid):
        return cls._startup_recovery_entry(state, cid).get('status') == 'EVIDENCE_PENDING'

    @classmethod
    def _startup_authorized_convergence(cls, state, cid):
        auth = cls._startup_recovery_entry(state, cid).get('authorized_convergence_to_zero')
        if not isinstance(auth, dict):
            return None
        if auth.get('status') in _TERMINAL_DISPOSAL_STATUSES:
            return None
        trading_day = state.get('trading_day')
        if auth.get('trading_day') is not None and trading_day is not None and auth['trading_day'] != trading_day:
            return None
        return auth

    @classmethod
    def _startup_authorized_sides(cls, state, cid):
        auth = cls._startup_authorized_convergence(state, cid)
        sides = disposal_authorized_sides(auth)
        if isinstance(auth, dict) and auth.get('command_id'):
            cmd_id = auth['command_id']
            for order in (state.get('orders') or {}).values():
                if (
                    order.get('convergence_order')
                    and order.get('contract_id') == cid
                    and order.get('disposal_command_id') == cmd_id
                    and not execution_resolved(order)
                    and order.get('convergence_side') in {'LONG', 'SHORT'}
                ):
                    sides.add(order['convergence_side'])
        return sides

    @classmethod
    def _startup_pending_manual_close(cls, state, cid):
        req = cls._startup_recovery_entry(state, cid).get('manual_close_request')
        if not isinstance(req, dict):
            return None
        if req.get('status') in _TERMINAL_DISPOSAL_STATUSES:
            return None
        trading_day = state.get('trading_day')
        if req.get('trading_day') is not None and trading_day is not None and req['trading_day'] != trading_day:
            return None
        return req

    @classmethod
    def _manual_pending_close_price(cls, market, pos_side, price_mode):
        if price_mode not in {'对手价', '排队价', '最新价'}:
            return cls._convergence_close_price(market, pos_side)
        ticks = market.get('ticks') or ()
        tick = market.get('tick') or (ticks[-1] if ticks else None)
        if tick is None:
            return None, 'DEFERRED_QUOTE_UNAVAILABLE'
        buy = pos_side == 'SHORT'
        if cls._convergence_limit_locked(tick, buy):
            return None, 'DEFERRED_LIMIT_LOCKED'
        if price_mode == '对手价':
            raw_quote = tick.get('ask1' if buy else 'bid1') or tick.get('last')
        elif price_mode == '排队价':
            raw_quote = tick.get('bid1' if buy else 'ask1') or tick.get('last')
        else:
            raw_quote = tick.get('last') or tick.get('ask1' if buy else 'bid1')
        if price_value(raw_quote) is None:
            return None, 'DEFERRED_NO_LEGAL_PRICE'
        raw_dec = cls._clamp_to_limits(tick, Decimal(str(raw_quote)))
        price = cls._legal_price(tick, raw_dec)
        if price is None:
            return None, 'DEFERRED_NO_LEGAL_PRICE'
        return price, None

    def new_convergence_order(
        self, state, contract_id, pos_side, market, qty, price, offset, *,
        cond_fp=None, order_source='CONVERGENCE', disposal_command_id=None,
    ):
        child_id = 'child-' + uuid4().hex
        side = 'BUY' if pos_side == 'SHORT' else 'SELL'
        chain = [
            o for o in state['orders'].values()
            if o.get('convergence_order') and o['contract_id'] == contract_id and o.get('convergence_side') == pos_side
        ]
        parent = chain[-1]['child_order_id'] if chain else None
        order = OrderState(
            child_id,
            f'conv-{contract_id}-{pos_side.lower()}',
            child_id,
            'REDUCE',
            qty,
            price,
            parent_child_order_id=parent,
            ordinal=len(chain) + 1,
            native_offset=offset,
            native_trading_day=state['trading_day'],
        ).to_dict()
        order.update(
            contract_id=contract_id,
            direction=side,
            position_id=f'conv-{contract_id}-{pos_side.lower()}',
            native_id=None,
            cancel_reason=None,
            convergence_order=True,
            convergence_side=pos_side,
            order_source=order_source,
        )
        baseline_key = 'long_qty' if pos_side == 'LONG' else 'short_qty'
        if baseline_key in market and market[baseline_key] is not None and market.get('position_known') is not False:
            order['baseline_broker_qty'] = quantity(market[baseline_key])
        if cond_fp is not None:
            order['convergence_cond_fp'] = cond_fp
        if disposal_command_id is not None:
            order['disposal_command_id'] = disposal_command_id
        ticks = market.get('ticks') or ()
        tick = market.get('tick') or (ticks[-1] if ticks else None)
        if tick is not None and tick.get('native_time') is not None:
            order['quote_at'] = tick['native_time']
        state['orders'][child_id] = order
        return self._prepare(
            order, 'SEND', quantity=qty, limit_price=price, native_offset=offset,
            direction=side, order_source=order_source,
        )

    def _cancel_non_strategy_order(self, state, ext_order, *, perm=None, wall_time=None, mono_time=None):
        if perm is not None and not perm.get('can_cancel', False):
            return None
        native_id = str(ext_order['native_order_id'])
        cancels = state.setdefault('convergence_cancels', {})
        rec = cancels.get(native_id)
        prior_status = None
        if rec is not None:
            status = rec.get('cancel_status')
            if (status == 'SEND_POSSIBLE' or self._is_cancel_risk_blocked(rec)
                    or int(rec.get('cancel_failure_count') or 0) >= 3):
                return None
            if status in PENDING_CANCEL:
                if not cancel_retry_due(
                    rec, diag=self._diag(), contract_id=ext_order['contract_id'], identity=native_id,
                    external=True, wall_time=wall_time, mono_time=mono_time,
                ):
                    return None
                prior_status = status
        seq = (0 if rec is None else int(rec.get('cancel_seq', rec.get('cancel_attempt', 0)))) + 1
        fail_count = 0 if rec is None else int(rec.get('cancel_failure_count') or 0)
        next_attempt = (0 if rec is None else int(rec.get('cancel_attempt') or 0)) + 1
        effect_id = f'conv-cancel-{native_id}-{seq}'
        effect = {
            'id': effect_id,
            'kind': 'CANCEL',
            'child_order_id': f'ext-{native_id}',
            'contract_id': ext_order['contract_id'],
            'account_key': self.scope['account_key'],
            'provider': self.scope['provider'],
            'trading_day': state['trading_day'],
            'native_order_id': native_id,
            'external_order': True,
            'reason': 'CONVERGENCE_CANCEL_NON_STRATEGY',
            'cancel_attempt': next_attempt,
            'cancel_seq': seq,
        }
        if mono_time is not None:
            effect['throttle_mono_s'] = str(float(mono_time))
        if wall_time is not None:
            effect['requested_wall_time'] = str(float(wall_time))
        self.journal.prepare(effect)
        prior_requested = None if rec is None else rec.get('cancel_requested_at')
        prior_throttled = None if rec is None else rec.get('cancel_throttled_mono_s')
        new_rec = {
            'native_order_id': native_id,
            'contract_id': ext_order['contract_id'],
            'direction': ext_order.get('direction'),
            'native_offset': ext_order.get('native_offset'),
            'volume_left': ext_order.get('volume_left'),
            'cancel_status': 'SEND_POSSIBLE',
            'cancel_attempt': next_attempt,
            'cancel_seq': seq,
            'cancel_failure_count': fail_count,
            'cancel_effect_id': effect_id,
        }
        if prior_requested is not None:
            new_rec['cancel_requested_at'] = prior_requested
        if prior_throttled is not None:
            new_rec['cancel_throttled_mono_s'] = prior_throttled
        if prior_status is not None:
            new_rec['prior_cancel_status'] = prior_status
        cancels[native_id] = new_rec
        return effect

    @staticmethod
    def _convergence_deferred_status(perm):
        reason = (perm or {}).get('wait_reason')
        if reason in {
            'DEFERRED_AUCTION_ORDERING',
            'DEFERRED_AUCTION_MATCH',
            'DEFERRED_HALTED',
            'DEFERRED_STATUS_UNKNOWN',
        }:
            return reason
        return 'DEFERRED_SESSION_OR_QUOTE'

    @staticmethod
    def _convergence_cond_fp(offset, desired, free_today, free_hist, excess_qty, has_ext, perm, tick,
                             *, broker_today=None, broker_hist=None):
        return '|'.join(str(part) for part in (
            offset,
            desired,
            free_today,
            free_hist,
            '' if broker_today is None else broker_today,
            '' if broker_hist is None else broker_hist,
            excess_qty,
            int(bool(has_ext)),
            (perm or {}).get('market_phase') or 'UNKNOWN',
            '' if tick is None else tick.get('lower_limit', ''),
            '' if tick is None else tick.get('upper_limit', ''),
            '' if tick is None else tick.get('tick_size', ''),
        ))

    @staticmethod
    def _reconcile_convergence_cancels(state, non_strategy_orders):
        active_ext_ids = {str(item['native_order_id']) for item in (non_strategy_orders or ())}
        cancels = state.setdefault('convergence_cancels', {})
        for nid in [k for k in cancels if k not in active_ext_ids]:
            cancels.pop(nid, None)

    def _plan_pending_manual_close_for_contract(
        self,
        state,
        cid,
        market,
        perm,
        ext_by_contract,
        wall_time,
        mono_time,
        *,
        qty_meta=None,
        perm_meta=None,
    ):
        sync_startup_disposal_state(state, cid, market)
        req = self._startup_pending_manual_close(state, cid)
        if req is None:
            return None
        row = state['symbols'].get(cid, {})
        position_unproved = market.get('position_known') is False or bool(row.get('native_conflicts'))
        actual_long = 0 if position_unproved else int(market.get('long_qty') or 0)
        actual_short = 0 if position_unproved else int(market.get('short_qty') or 0)
        needed_by_side = (
            {'LONG': 0, 'SHORT': 0}
            if position_unproved
            else {
                'LONG': min(actual_long, int(req.get('remaining_long') or 0)),
                'SHORT': min(actual_short, int(req.get('remaining_short') or 0)),
            }
        )
        cmd_id = req.get('command_id')
        manual_orders = [
            o for o in state['orders'].values()
            if o.get('convergence_order')
            and o['contract_id'] == cid
            and not execution_resolved(o)
            and (
                o.get('disposal_command_id') == cmd_id
                if cmd_id and o.get('disposal_command_id') is not None
                else o.get('order_source') == 'MANUAL_PENDING_CLOSE'
            )
        ]
        if not position_unproved and needed_by_side['LONG'] == 0 and needed_by_side['SHORT'] == 0 and not manual_orders:
            rec = (state.get('startup_recovery') or {}).get(cid)
            if isinstance(rec, dict):
                req['status'] = 'COMPLETED'
                rec['last_disposal'] = dict(req)
                rec['manual_close_request'] = None
            return None

        effects = []
        events = []
        pos = row.get('position')
        owned_positions = ([pos] if pos is not None else []) + [
            state['retired_positions'][pid] for pid in row.get('detached_positions', ())
        ]
        excess_cancel_status = None
        excess_cancel_wait = None
        for pos_side in ('LONG', 'SHORT'):
            side_orders = [o for o in manual_orders if o.get('convergence_side') == pos_side]
            risks = [order_risk(order) for order in side_orders]
            over = 0 if position_unproved else sum(risk.reservation_qty for risk in risks) - needed_by_side[pos_side]
            requests = self._plan_owned_cancellations(
                state, side_orders, excess_qty=over, permitted=bool(perm.get('can_cancel')),
                wall_time=wall_time, mono_time=mono_time,
            )
            effects.extend(requests)
            if over > 0:
                if not perm.get('can_cancel'):
                    excess_cancel_status = self._convergence_deferred_status(perm)
                    excess_cancel_wait = perm.get('wait_reason')
                elif any(risk.send_uncertain for risk in risks) and not requests:
                    excess_cancel_status = 'SEND_RESULT_UNKNOWN'
                else:
                    excess_cancel_status = 'CANCELLING_EXCESS_CLOSE'

        contract_status = excess_cancel_status or 'CONVERGING'
        contract_wait_reason = excess_cancel_wait
        ticks = market.get('ticks') or ()
        if position_unproved:
            contract_status = 'DEFERRED_FACTS_INCOMPLETE'
            contract_wait_reason = 'NATIVE_POSITION_CONFLICT' if row.get('native_conflicts') else 'POSITION_FACTS_UNAVAILABLE'
        elif not perm.get('can_close', False) or not ticks:
            contract_status = excess_cancel_status or self._convergence_deferred_status(perm)
            contract_wait_reason = excess_cancel_wait or perm.get('wait_reason') or 'OUTSIDE_SESSION_OR_NO_QUOTE'
        else:
            for pos_side in ('LONG', 'SHORT'):
                side_needed = needed_by_side[pos_side]
                if side_needed <= 0:
                    continue
                side_orders = [o for o in manual_orders if o.get('convergence_side') == pos_side]
                close_dir = 'SELL' if pos_side == 'LONG' else 'BUY'
                desired, price_reason = self._manual_pending_close_price(market, pos_side, req.get('price_mode'))
                if desired is None:
                    contract_status = price_reason
                    contract_wait_reason = price_reason
                    continue
                risks = [order_risk(order) for order in side_orders]
                pending_qty = sum(risk.reservation_qty for risk in risks)
                if pending_qty > side_needed:
                    continue
                uncertain = any(
                    risk.reservation_qty and (risk.send_uncertain or risk.cancel_pending or risk.fact_conflict)
                    for risk in risks
                )
                if any(external_may_cross(order, close_dir, desired) for order in ext_by_contract.get(cid, ())):
                    contract_status = 'EXTERNAL_ORDER_PRICE_CONFLICT'
                    contract_wait_reason = 'EXTERNAL_ORDER_PRICE_CONFLICT'
                    continue
                repricing = False
                if perm.get('can_cancel', False) and perm.get('continuous_matching', False):
                    for order in side_orders:
                        if order.get('native_id') is None or order['broker_state'] != 'ALIVE':
                            continue
                        cur_px = Decimal(order['limit_price'])
                        prop_px = Decimal(desired)
                        worse = prop_px > cur_px if order['direction'] == 'BUY' else prop_px < cur_px
                        if worse and (cancel_req := self.cancel(order, 'REPRICE', wall_time=wall_time, mono_time=mono_time)):
                            effects.append(cancel_req)
                            repricing = True
                if repricing:
                    contract_status = 'REPRICING'
                    continue
                needed = max(0, side_needed - pending_qty)
                if needed <= 0:
                    contract_status = 'SEND_RESULT_UNKNOWN' if uncertain else 'CONVERGING_FILL_PENDING'
                    continue
                budget_market = market | {'external_order_reservations': ext_by_contract.get(cid, ())}
                budget = close_budget(
                    market=budget_market, orders=state['orders'].values(), direction=pos_side,
                    trading_day=state['trading_day'],
                )
                same_side = [p for p in owned_positions if p['direction'] == pos_side and p['owned']]
                budget_fact_reason = None
                try:
                    if budget.separated:
                        owner_buckets = {p['id']: self.position_buckets(state, p, cid) for p in same_side}
                        free_today = budget.available('CLOSETODAY', owned_buckets={
                            identity: lots['today'] for identity, lots in owner_buckets.items()
                        })
                        free_hist = budget.available('CLOSE', owned_buckets={
                            identity: lots['historical'] for identity, lots in owner_buckets.items()
                        })
                    else:
                        free_today = 0
                        free_hist = budget.available('CLOSE', owned_buckets={p['id']: p['owned'] for p in same_side})
                except TraderError as error:
                    if error.code not in {'E_OWNERSHIP', 'E_FACT_BARRIER'}:
                        raise
                    budget_fact_reason = error.code
                    free_today = free_hist = 0
                if not (free_today or free_hist):
                    contract_status = 'DEFERRED_FACTS_INCOMPLETE'
                    contract_wait_reason = (
                        budget_fact_reason
                        or ('MISSING_TODAY_HIS_BUCKETS' if budget.buckets_incomplete else 'CLOSE_BUDGET_EXHAUSTED')
                    )
                    continue
                min_qty = int(market.get('min_order_qty', 1))
                max_qty = int(market.get('max_order_qty', 2_147_483_647))
                offset = 'CLOSE' if free_hist else 'CLOSETODAY'
                send_qty = min(needed, free_hist or free_today, max_qty)
                if send_qty < min_qty:
                    contract_status = 'DEFERRED_BELOW_MIN_QTY'
                    contract_wait_reason = 'BELOW_MIN_ORDER_QTY'
                    continue
                send_req = self.new_convergence_order(
                    state, cid, pos_side, market, send_qty, desired, offset,
                    order_source='MANUAL_PENDING_CLOSE',
                    disposal_command_id=cmd_id,
                )
                req['status'] = 'ACTIVE'
                effects.append(send_req)
                events.append({
                    'event': 'CONVERGENCE_ACTION',
                    'contract_id': cid,
                    'action': 'MANUAL_CLOSE_PENDING_POSITION',
                    'side': pos_side,
                    'direction': send_req['direction'],
                    'native_offset': offset,
                    'quantity': send_qty,
                    'limit_price': desired,
                    'configured': True,
                })
        post_pending = contract_pending_summary(state['orders'].values(), cid)
        status_payload = {
            'configured': True,
            'status': contract_status,
            'wait_reason': contract_wait_reason,
            'failure_count': 0,
            **(qty_meta or {}),
            'pending_open_long': post_pending['open_long'],
            'pending_open_short': post_pending['open_short'],
            'pending_close_long': post_pending['close_long'],
            'pending_close_short': post_pending['close_short'],
            **(perm_meta or {}),
        }
        return effects, status_payload, events

    def reconcile_stopped_convergence(
        self, state, configured_markets, unconfigured_markets, non_strategy_orders, *,
        wall_time=None, wall_iso=None, mono_time=None,
    ):
        """Reconcile convergence responsibilities while DISARMED (no new opens/closes/reprices)."""
        self._reconcile_convergence_cancels(state, non_strategy_orders)
        if wall_time is None and wall_iso is not None:
            wall_time = datetime.fromisoformat(wall_iso.replace('Z', '+00:00')).timestamp()
        effects = []
        perm_by_cid = {}
        for cid, market in (configured_markets or {}).items():
            perm_by_cid[cid] = market.get('market_permission') or infer_offline_market_permission(
                market, wall_iso, clock_unverified=bool(state.get('clock_recovery_required')))
        for market in (unconfigured_markets or ()):
            cid = market['contract_id']
            perm_by_cid[cid] = market.get('market_permission') or infer_offline_market_permission(
                market, wall_iso, clock_unverified=bool(state.get('clock_recovery_required')))
        ext_by_contract = {}
        for item in (non_strategy_orders or ()):
            ext_by_contract.setdefault(item['contract_id'], []).append(item)
        for cid, market in (configured_markets or {}).items():
            if cid in (state.get('symbols') or {}):
                sync_startup_disposal_state(state, cid, market)
        for cid, perm in perm_by_cid.items():
            manual_req = (
                self._startup_pending_manual_close(state, cid)
                if self._startup_evidence_pending(state, cid) else None
            )
            orders = [
                order for order in state['orders'].values()
                if order.get('convergence_order') and order['contract_id'] == cid
                and not execution_resolved(order)
                and not (manual_req is not None and order.get('order_source') == 'MANUAL_PENDING_CLOSE')
            ]
            effects.extend(self._plan_owned_cancellations(
                state, orders, excess_qty=sum(order_risk(order).reservation_qty for order in orders),
                permitted=bool(perm.get('can_cancel')), wall_time=wall_time, mono_time=mono_time,
                reason='USER_STOPPED',
            ))
        for cid, market in sorted((configured_markets or {}).items()):
            if self._startup_evidence_pending(state, cid) and self._startup_pending_manual_close(state, cid) is not None:
                manual_res = self._plan_pending_manual_close_for_contract(
                    state, cid, market, perm_by_cid[cid], ext_by_contract, wall_time, mono_time,
                )
                if manual_res is not None:
                    effects.extend(manual_res[0])
        return effects

    def plan_convergence(self, state, configured_markets, unconfigured_markets, non_strategy_orders, wall_time,
                         *, wall_iso=None, mono_time=None):
        """Plan non-blocking per-contract convergence orders and external cancellations (ARMED only)."""
        effects = []
        statuses = {}
        events = []
        if wall_iso is None and wall_time is not None:
            wall_iso = datetime.fromtimestamp(float(wall_time), tz=timezone.utc).isoformat().replace('+00:00', 'Z')
        self._reconcile_convergence_cancels(state, non_strategy_orders)

        all_targets = []
        market_by_cid = {}
        for cid in sorted(configured_markets):
            m = configured_markets[cid]
            all_targets.append((cid, m, True))
            market_by_cid[cid] = m
        unconf_map = {m['contract_id']: m for m in (unconfigured_markets or ())}
        for cid in sorted(unconf_map):
            m = unconf_map[cid]
            all_targets.append((cid, m, False))
            market_by_cid[cid] = m

        perm_by_cid = {}
        for cid, market in market_by_cid.items():
            perm_by_cid[cid] = market.get('market_permission') or infer_offline_market_permission(
                market, wall_iso, clock_unverified=bool(state.get('clock_recovery_required')))

        ext_by_contract = {}
        for item in (non_strategy_orders or ()):
            cid = item['contract_id']
            ext_by_contract.setdefault(cid, []).append(item)

        for cid, market in (configured_markets or {}).items():
            if cid in (state.get('symbols') or {}):
                sync_startup_disposal_state(state, cid, market)

        # Cancel non-strategy active orders only when market permission permits cancelling
        # and the contract's facts and startup recovery are verified (or explicitly authorized
        # for the matching side).
        eligible_ext_by_contract = {}
        for cid in sorted(ext_by_contract):
            is_pending = (
                cid in market_by_cid
                and cid in state['symbols']
                and self._startup_evidence_pending(state, cid)
            )
            auth_sides = self._startup_authorized_sides(state, cid) if is_pending else set()
            if is_pending:
                if not auth_sides:
                    continue
                eligible = [
                    ext_order for ext_order in ext_by_contract[cid]
                    if auth_sides == {'LONG', 'SHORT'}
                    or external_order_position_side(ext_order) in auth_sides
                ]
            else:
                eligible = list(ext_by_contract[cid])
            if not eligible:
                continue
            eligible_ext_by_contract[cid] = eligible
            perm = perm_by_cid.get(cid)
            if perm is None or not perm.get('can_cancel', False):
                continue
            mkt = market_by_cid.get(cid) or {}
            sym_row = state['symbols'].get(cid, {})
            if mkt.get('position_known') is False or sym_row.get('native_conflicts'):
                continue
            for ext_order in eligible:
                req = self._cancel_non_strategy_order(
                    state, ext_order, perm=perm, wall_time=wall_time, mono_time=mono_time,
                )
                if req is not None:
                    effects.append(req)
                    events.append({
                        'event': 'CONVERGENCE_ACTION',
                        'contract_id': cid,
                        'action': 'CANCEL_NON_STRATEGY_ORDER',
                        'effect_id': req['id'],
                        'native_order_id': req['native_order_id'],
                        'direction': ext_order.get('direction'),
                        'volume_left': ext_order.get('volume_left'),
                    })

        all_orders = list(state['orders'].values())
        for cid, market, is_configured in all_targets:
            perm = perm_by_cid[cid]
            pos = state['symbols'][cid]['position'] if (is_configured and cid in state['symbols']) else None
            pos_orders = self.child_orders(state, pos) if pos is not None else ()
            target_long, target_short = effective_position_target(
                pos, orders=pos_orders)
            actual_long = int(market.get('long_qty') or 0)
            actual_short = int(market.get('short_qty') or 0)
            # Desired-based excess/deficit for unified Account vs Desired reporting.
            excess_long = max(0, actual_long - target_long)
            excess_short = max(0, actual_short - target_short)
            deficit_long = max(0, target_long - actual_long)
            deficit_short = max(0, target_short - actual_short)
            # Convergence only closes holdings above strategy-owned quantity and
            # above active strategy target (e.g. when broker position snapshot
            # leads fill facts during an in-flight open).
            conv_orders = [
                o for o in all_orders
                if o.get('convergence_order') and o['contract_id'] == cid and not execution_resolved(o)
            ]
            pending_summary = contract_pending_summary(all_orders, cid)
            row = state['symbols'].get(cid, {})
            owned_positions = ([pos] if pos is not None else []) + [
                state['retired_positions'][position_id] for position_id in row.get('detached_positions', ())
            ]
            # A snapshot can lead an opening TRADE. Convergence cannot claim
            # lots that may still belong to that opening or a detached cycle.
            conv_excess_long = min(excess_long, max(0, actual_long - pending_summary['open_long'] - sum(
                p['owned'] for p in owned_positions if p['direction'] == 'LONG')))
            conv_excess_short = min(excess_short, max(0, actual_short - pending_summary['open_short'] - sum(
                p['owned'] for p in owned_positions if p['direction'] == 'SHORT')))
            startup_auth = self._startup_authorized_convergence(state, cid) if is_configured else None
            auth_sides = self._startup_authorized_sides(state, cid) if is_configured else set()
            if is_configured and self._startup_evidence_pending(state, cid):
                if startup_auth and auth_sides:
                    conv_excess_long = (
                        min(conv_excess_long, int(startup_auth.get('remaining_long') or 0))
                        if 'LONG' in auth_sides else 0
                    )
                    conv_excess_short = (
                        min(conv_excess_short, int(startup_auth.get('remaining_short') or 0))
                        if 'SHORT' in auth_sides else 0
                    )
                elif auth_sides:
                    if 'LONG' not in auth_sides:
                        conv_excess_long = 0
                    if 'SHORT' not in auth_sides:
                        conv_excess_short = 0
                else:
                    conv_excess_long = 0
                    conv_excess_short = 0
            has_ext = bool(eligible_ext_by_contract.get(cid))
            perm_meta = {
                'market_phase': perm.get('market_phase'),
                'evidence_state': perm.get('evidence_state'),
                'status_source': perm.get('status_source'),
                'continuous_matching': bool(perm.get('continuous_matching')),
                'can_open': bool(perm.get('can_open')),
                'can_close': bool(perm.get('can_close')),
                'can_cancel': bool(perm.get('can_cancel')),
            }
            qty_meta = {
                'actual_long': actual_long,
                'actual_short': actual_short,
                'target_long': target_long,
                'target_short': target_short,
                'excess_long': excess_long,
                'excess_short': excess_short,
                'deficit_long': deficit_long,
                'deficit_short': deficit_short,
                'pending_open_long': pending_summary['open_long'],
                'pending_open_short': pending_summary['open_short'],
                'pending_close_long': pending_summary['close_long'],
                'pending_close_short': pending_summary['close_short'],
            }
            position_unproved = market.get('position_known') is False or bool(row.get('native_conflicts'))
            manual_req = (
                self._startup_pending_manual_close(state, cid)
                if (is_configured and self._startup_evidence_pending(state, cid)) else None
            )
            manual_sides = disposal_authorized_sides(manual_req)
            excess_cancel_status = None
            excess_cancel_wait = None
            for pos_side, conv_excess in (('LONG', conv_excess_long), ('SHORT', conv_excess_short)):
                side_orders = [
                    order for order in conv_orders
                    if order.get('convergence_side') == pos_side
                    and not (
                        manual_req is not None
                        and pos_side in manual_sides
                        and order.get('order_source') == 'MANUAL_PENDING_CLOSE'
                    )
                ]
                risks = [order_risk(order) for order in side_orders]
                over = 0 if position_unproved else sum(risk.reservation_qty for risk in risks) - conv_excess
                requests = self._plan_owned_cancellations(
                    state, side_orders, excess_qty=over, permitted=bool(perm.get('can_cancel')),
                    wall_time=wall_time, mono_time=mono_time,
                )
                for request in requests:
                    effects.append(request)
                    events.append({
                        'event': 'CONVERGENCE_ACTION',
                        'contract_id': cid,
                        'action': 'CANCEL_EXCESS_CONVERGENCE_CLOSE',
                        'side': pos_side,
                        'effect_id': request['id'],
                        'child_order_id': request['child_order_id'],
                        'native_order_id': request['native_order_id'],
                        'cancel_attempt': request.get('cancel_attempt'),
                    })
                if over > 0:
                    if not perm.get('can_cancel'):
                        excess_cancel_status = self._convergence_deferred_status(perm)
                        excess_cancel_wait = perm.get('wait_reason')
                    elif any(risk.send_uncertain for risk in risks) and not requests:
                        excess_cancel_status = 'SEND_RESULT_UNKNOWN'
                    else:
                        excess_cancel_status = 'CANCELLING_EXCESS_CLOSE'

            if position_unproved:
                defer_reason = (
                    'NATIVE_POSITION_CONFLICT'
                    if row.get('native_conflicts')
                    else 'POSITION_FACTS_UNAVAILABLE'
                )
                statuses[cid] = {
                    'configured': is_configured,
                    'status': 'DEFERRED_FACTS_INCOMPLETE',
                    'wait_reason': defer_reason,
                    'failure_count': 0,
                    **qty_meta,
                    **perm_meta,
                }
                events.append({
                    'event': 'CONVERGENCE_DEFERRED',
                    'contract_id': cid,
                    'reason': defer_reason,
                })
                continue

            if is_configured and self._startup_evidence_pending(state, cid) and manual_req is not None:
                manual_res = self._plan_pending_manual_close_for_contract(
                    state, cid, market, perm, ext_by_contract, wall_time, mono_time,
                    qty_meta=qty_meta, perm_meta=perm_meta,
                )
                if manual_res is not None:
                    manual_effects, manual_status, manual_events = manual_res
                    effects.extend(manual_effects)
                    events.extend(manual_events)
                    if not auth_sides:
                        statuses[cid] = manual_status
                        continue

            if is_configured and self._startup_evidence_pending(state, cid) and not auth_sides:
                rec = self._startup_recovery_entry(state, cid)
                pend_reasons = rec.get('pending_reasons') or ()
                pend_reason = pend_reasons[0] if pend_reasons else (rec.get('reason') or 'STARTUP_EVIDENCE_PENDING')
                statuses[cid] = {
                    'configured': True,
                    'status': 'DEFERRED_STARTUP_EVIDENCE_PENDING',
                    'wait_reason': pend_reason,
                    'failure_count': 0,
                    **qty_meta,
                    **perm_meta,
                }
                events.append({
                    'event': 'CONVERGENCE_DEFERRED',
                    'contract_id': cid,
                    'reason': pend_reason,
                    'excess_long': excess_long,
                    'excess_short': excess_short,
                })
                continue

            if conv_excess_long == 0 and conv_excess_short == 0 and not has_ext:
                if (
                    is_configured
                    and self._startup_evidence_pending(state, cid)
                    and (excess_long > 0 or excess_short > 0)
                    and not conv_orders
                    and not pending_summary['close_long']
                    and not pending_summary['close_short']
                ):
                    rec = self._startup_recovery_entry(state, cid)
                    pend_reasons = rec.get('pending_reasons') or ()
                    pend_reason = pend_reasons[0] if pend_reasons else (rec.get('reason') or 'STARTUP_EVIDENCE_PENDING')
                    statuses[cid] = {
                        'configured': True,
                        'status': 'DEFERRED_STARTUP_EVIDENCE_PENDING',
                        'wait_reason': pend_reason,
                        'failure_count': 0,
                        **qty_meta,
                        **perm_meta,
                    }
                    continue
                if excess_cancel_status is not None:
                    st_name = excess_cancel_status
                    st_wait = excess_cancel_wait
                elif conv_orders or pending_summary['close_long'] or pending_summary['close_short']:
                    st_name = 'CONVERGING_FILL_PENDING'
                    st_wait = None
                elif deficit_long or deficit_short or pending_summary['open_long'] or pending_summary['open_short']:
                    st_name = 'OPENING'
                    st_wait = None
                elif excess_long or excess_short:
                    st_name = 'CONVERGING_FILL_PENDING'
                    st_wait = None
                else:
                    st_name = 'ALIGNED'
                    st_wait = None
                statuses[cid] = {
                    'configured': is_configured,
                    'status': st_name,
                    'wait_reason': st_wait,
                    'failure_count': 0,
                    **qty_meta,
                    **perm_meta,
                }
                continue
            if has_ext and not conv_excess_long and not conv_excess_short:
                statuses[cid] = {
                    'configured': is_configured,
                    'status': 'CANCELLING_NON_STRATEGY_ORDERS' if perm.get('can_cancel')
                    else self._convergence_deferred_status(perm),
                    'wait_reason': 'WAITING_NON_STRATEGY_CANCEL' if perm.get('can_cancel') else perm.get('wait_reason'),
                    'failure_count': 0,
                    **qty_meta,
                    **perm_meta,
                }
                continue

            ticks = market.get('ticks') or ()
            if not perm.get('can_close', False) or not ticks:
                if excess_cancel_status is not None:
                    defer_status = excess_cancel_status
                    defer_reason = excess_cancel_wait
                elif has_ext and perm.get('can_cancel', False):
                    defer_status = 'CANCELLING_NON_STRATEGY_ORDERS'
                    defer_reason = 'WAITING_NON_STRATEGY_CANCEL'
                else:
                    defer_status = self._convergence_deferred_status(perm)
                    defer_reason = perm.get('wait_reason') or 'OUTSIDE_SESSION_OR_NO_QUOTE'
                statuses[cid] = {
                    'configured': is_configured,
                    'status': defer_status,
                    'wait_reason': defer_reason,
                    'failure_count': 0,
                    **qty_meta,
                    **perm_meta,
                }
                events.append({
                    'event': 'CONVERGENCE_DEFERRED',
                    'contract_id': cid,
                    'reason': defer_reason,
                    'market_phase': perm.get('market_phase'),
                    'excess_long': excess_long,
                    'excess_short': excess_short,
                })
                continue

            contract_status = excess_cancel_status or 'CONVERGING'
            contract_wait_reason = excess_cancel_wait
            contract_failures = 0
            tick = market.get('tick') or ticks[-1]
            for pos_side, excess_qty in (('LONG', conv_excess_long), ('SHORT', conv_excess_short)):
                if excess_qty <= 0:
                    continue
                side_orders = [o for o in conv_orders if o.get('convergence_side') == pos_side]
                close_dir = 'SELL' if pos_side == 'LONG' else 'BUY'
                desired, price_reason = self._convergence_close_price(market, pos_side)
                if desired is None:
                    contract_status = price_reason
                    contract_wait_reason = price_reason
                    events.append({
                        'event': 'CONVERGENCE_DEFERRED',
                        'contract_id': cid,
                        'side': pos_side,
                        'reason': price_reason,
                        'excess_qty': excess_qty,
                    })
                    continue

                risks = [order_risk(order) for order in side_orders]
                pending_qty = sum(risk.reservation_qty for risk in risks)
                if pending_qty > excess_qty:
                    continue
                uncertain = any(risk.reservation_qty and (risk.send_uncertain or risk.cancel_pending or risk.fact_conflict)
                                for risk in risks)
                crossing_ext = [
                    order for order in ext_by_contract.get(cid, ())
                    if external_may_cross(order, close_dir, desired)
                ]
                if crossing_ext:
                    eligible_ids = {
                        str(item['native_order_id'])
                        for item in eligible_ext_by_contract.get(cid, ())
                    }
                    if all(str(item['native_order_id']) in eligible_ids for item in crossing_ext):
                        contract_status = 'CANCELLING_NON_STRATEGY_ORDERS'
                        contract_wait_reason = 'WAITING_NON_STRATEGY_CANCEL'
                    else:
                        contract_status = 'EXTERNAL_ORDER_PRICE_CONFLICT'
                        contract_wait_reason = 'EXTERNAL_ORDER_PRICE_CONFLICT'
                    continue

                repricing = False
                if perm.get('can_cancel', False) and perm.get('continuous_matching', False):
                    for order in side_orders:
                        if order.get('native_id') is None or order['broker_state'] != 'ALIVE':
                            continue
                        cur_px = Decimal(order['limit_price'])
                        prop_px = Decimal(desired)
                        worse = prop_px > cur_px if order['direction'] == 'BUY' else prop_px < cur_px
                        if worse and (req := self.cancel(order, 'REPRICE', wall_time=wall_time, mono_time=mono_time)):
                            effects.append(req)
                            repricing = True
                if repricing:
                    contract_status = 'REPRICING'
                    continue

                needed = max(0, excess_qty - pending_qty)
                if needed <= 0:
                    contract_status = 'SEND_RESULT_UNKNOWN' if uncertain else 'CONVERGING_FILL_PENDING'
                    continue

                budget_market = market | {'external_order_reservations': ext_by_contract.get(cid, ())}
                budget = close_budget(
                    market=budget_market, orders=state['orders'].values(), direction=pos_side,
                    trading_day=state['trading_day'],
                )
                same_side = [p for p in owned_positions if p['direction'] == pos_side and p['owned']]
                budget_fact_reason = None
                try:
                    if budget.separated:
                        owner_buckets = {p['id']: self.position_buckets(state, p, cid) for p in same_side}
                        free_today = budget.available('CLOSETODAY', owned_buckets={
                            identity: lots['today'] for identity, lots in owner_buckets.items()
                        })
                        free_hist = budget.available('CLOSE', owned_buckets={
                            identity: lots['historical'] for identity, lots in owner_buckets.items()
                        })
                    else:
                        free_today = 0
                        free_hist = budget.available('CLOSE', owned_buckets={p['id']: p['owned'] for p in same_side})
                except TraderError as error:
                    if error.code not in {'E_OWNERSHIP', 'E_FACT_BARRIER'}:
                        raise
                    budget_fact_reason = error.code
                    free_today = free_hist = 0
                if not (free_today or free_hist):
                    contract_status = 'DEFERRED_FACTS_INCOMPLETE'
                    contract_wait_reason = (
                        budget_fact_reason
                        or ('MISSING_TODAY_HIS_BUCKETS' if budget.buckets_incomplete else 'CLOSE_BUDGET_EXHAUSTED')
                    )
                    events.append({
                        'event': 'CONVERGENCE_DEFERRED',
                        'contract_id': cid,
                        'side': pos_side,
                        'reason': contract_wait_reason,
                        'needed': needed,
                        'reserved_qty': sum(item.quantity for item in budget.reservations),
                        'budget': budget.bucket_summary(),
                    })
                    continue
                min_qty = int(market.get('min_order_qty', 1))
                max_qty = int(market.get('max_order_qty', 2_147_483_647))
                offset = 'CLOSE' if free_hist else 'CLOSETODAY'
                send_qty = min(needed, free_hist or free_today, max_qty)
                if send_qty < min_qty:
                    contract_status = 'DEFERRED_BELOW_MIN_QTY'
                    contract_wait_reason = 'BELOW_MIN_ORDER_QTY'
                    events.append({
                        'event': 'CONVERGENCE_DEFERRED',
                        'contract_id': cid,
                        'side': pos_side,
                        'reason': 'BELOW_MIN_ORDER_QTY',
                        'needed': send_qty,
                        'min_order_qty': min_qty,
                    })
                    continue

                side_key = pos_side.lower()
                cond_fp = self._convergence_cond_fp(
                    offset, desired, free_today, free_hist, excess_qty, has_ext, perm, tick,
                    broker_today=market.get(f'{side_key}_today'),
                    broker_hist=market.get(f'{side_key}_historical'),
                )

                # Classify prior unfilled convergence failures on this side (since last fill, current day).
                side_history = [
                    o for o in state['orders'].values()
                    if o.get('convergence_order') and o['contract_id'] == cid
                    and o.get('convergence_side') == pos_side
                    and o.get('native_trading_day') == state['trading_day']
                    and execution_resolved(o)
                ]
                recent_failures = []
                for prev in side_history:
                    if prev['filled_qty'] > 0:
                        recent_failures.clear()
                        continue
                    local_rej = prev.get('local_send_rejection') or {}
                    local_code = local_rej.get('error_code')
                    local_reason = local_rej.get('rejection_reason')
                    # Market phase pre-send guards and quote-race unsent proofs never count as failures.
                    if prev['send_state'] == 'DEFINITELY_NOT_SENT' and (
                        local_code == 'E_DSV_MARKET_PHASE'
                        or local_reason in self._RETRYABLE_UNSENT_OPEN_REASONS
                    ):
                        continue
                    if prev.get('convergence_failure_at') is None:
                        prev['convergence_failure_at'] = str(wall_time)
                    recent_failures.append(prev)

                if recent_failures:
                    last_fail = recent_failures[-1]
                    last_local = last_fail.get('local_send_rejection') or {}
                    last_cat = last_fail.get('broker_rejection_category')
                    last_detail = last_fail.get('broker_rejection_detail') or last_local.get('rejection_reason')
                    last_code = last_local.get('error_code')
                    if last_detail in {'NO_TRADING_PERMISSION', 'SDK_PERMISSION_REFUSED'}:
                        contract_failures += 1
                        contract_status = 'DEFERRED_NO_TRADING_PERMISSION'
                        contract_wait_reason = 'NO_TRADING_PERMISSION'
                        events.append({
                            'event': 'CONVERGENCE_DEFERRED',
                            'contract_id': cid,
                            'side': pos_side,
                            'reason': 'NO_TRADING_PERMISSION',
                            'excess_qty': needed,
                        })
                        continue

                    is_phase_temp = (
                        last_cat == 'TRANSIENT'
                        and last_detail in {'BROKER_MARKET_PHASE', 'BROKER_TEMP_STATE'}
                    )
                    is_transient = (
                        last_cat == 'TRANSIENT'
                        or (last_fail['broker_state'] == 'CANCELLED' and last_fail.get('cancel_reason') is None)
                    )
                    if is_transient:
                        # Count consecutive transient failures; BROKER_MARKET_PHASE / BROKER_TEMP_STATE do not penalize failure count.
                        trans_streak = 0
                        for item in reversed(recent_failures):
                            icat = item.get('broker_rejection_category')
                            if icat == 'TRANSIENT' or (item['broker_state'] == 'CANCELLED' and item.get('cancel_reason') is None):
                                trans_streak += 1
                            else:
                                break
                        if not is_phase_temp:
                            contract_failures += trans_streak
                        if last_detail == 'BROKER_MARKET_PHASE':
                            delay = 5
                        else:
                            schedule = (0, 1, 2, 4, 8, 15, 30)
                            delay = schedule[min(max(0, trans_streak - 1), len(schedule) - 1)]
                        fail_at = float(last_fail.get('convergence_failure_at') or wall_time)
                        if float(wall_time) - fail_at < delay:
                            contract_status = 'DEFERRED_TRANSIENT_RETRY_BACKOFF'
                            contract_wait_reason = last_detail or 'TRANSIENT_RETRY_BACKOFF'
                            events.append({
                                'event': 'CONVERGENCE_DEFERRED',
                                'contract_id': cid,
                                'side': pos_side,
                                'reason': contract_wait_reason,
                                'excess_qty': needed,
                            })
                            continue
                    else:
                        is_structural = (
                            last_cat == 'STRUCTURAL'
                            or last_code in {'E_DSV_SDK_SEND_VALIDATION', 'E_DSV_SDK_SEND_RISK'}
                        )
                        matching = 0
                        for item in reversed(recent_failures):
                            icat = item.get('broker_rejection_category')
                            icode = (item.get('local_send_rejection') or {}).get('error_code')
                            item_fp = item.get('convergence_cond_fp')
                            if icat == 'TRANSIENT':
                                break
                            if item_fp is not None and item_fp != cond_fp:
                                break
                            if icat == 'STRUCTURAL' or icode in {'E_DSV_SDK_SEND_VALIDATION', 'E_DSV_SDK_SEND_RISK'} or not is_structural:
                                matching += 1
                        contract_failures += matching
                        cap = 2 if is_structural else 3
                        if matching >= cap:
                            contract_status = 'DEFERRED_STRUCTURAL_REJECTION'
                            contract_wait_reason = last_detail or 'STRUCTURAL_REJECTION_CAP'
                            events.append({
                                'event': 'CONVERGENCE_DEFERRED',
                                'contract_id': cid,
                                'side': pos_side,
                                'reason': contract_wait_reason,
                                'excess_qty': needed,
                            })
                            continue
                        fail_at = float(last_fail.get('convergence_failure_at') or wall_time)
                        if matching >= 1 and float(wall_time) - fail_at < 1:
                            contract_status = 'DEFERRED_TRANSIENT_RETRY_BACKOFF'
                            contract_wait_reason = last_detail or 'RETRY_BACKOFF'
                            continue

                disposal_cmd_id = (
                    startup_auth.get('command_id')
                    if is_configured and self._startup_evidence_pending(state, cid) and startup_auth is not None
                    else None
                )
                req = self.new_convergence_order(
                    state, cid, pos_side, market, send_qty, desired, offset,
                    cond_fp=cond_fp, disposal_command_id=disposal_cmd_id,
                )
                if disposal_cmd_id is not None and startup_auth is not None:
                    startup_auth['status'] = 'ACTIVE'
                effects.append(req)
                events.append({
                    'event': 'CONVERGENCE_ACTION',
                    'contract_id': cid,
                    'action': 'CLOSE_EXCESS_OR_UNOWNED',
                    'side': pos_side,
                    'direction': req['direction'],
                    'native_offset': offset,
                    'quantity': send_qty,
                    'limit_price': desired,
                    'configured': is_configured,
                })

            post_pending = contract_pending_summary(state['orders'].values(), cid)
            statuses[cid] = {
                'configured': is_configured,
                'status': contract_status,
                'wait_reason': contract_wait_reason,
                'failure_count': contract_failures,
                **qty_meta,
                'pending_open_long': post_pending['open_long'],
                'pending_open_short': post_pending['open_short'],
                'pending_close_long': post_pending['close_long'],
                'pending_close_short': post_pending['close_short'],
                **perm_meta,
            }
        return effects, statuses, events
