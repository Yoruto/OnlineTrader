"""Unified account convergence and explicit manual-inventory close mixin (M05).

Mixed into ``ExplicitOrderController``; retains zero standalone SDK or dispatch
authority. All prepared effects flow through ``Journal -> Controller.dispatch``.

Enforces the iron law:
- ``NOT_STARTED``: zero automatic closes and zero automatic cancels (only explicit
  operator ``MANUAL_CLOSE`` requests execute).
- ``TRADING``: single unified convergence path closes all non-manual excess
  (overnight, today, external, unconfigured, restart residual) while reserving
  local same-day manual lots until their liquidation window.
- ``USER_STOPPED``: cancels in-flight automatic convergence orders, runs no new
  automatic convergence, and allows explicit ``MANUAL_CLOSE`` requests.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from online_trader.domain.orders import OrderState
from online_trader.dsv_core.price_rules import strategy_price
from online_trader.dsv_core.transition import price_value
from online_trader.dsv_runtime.execution_planner import cancel_retry_due, external_may_cross
from online_trader.dsv_runtime.market_permissions import infer_offline_market_permission
from online_trader.dsv_runtime.order_risk import PENDING_CANCEL, execution_resolved, order_risk
from online_trader.dsv_runtime.target_execution import (
    account_position_target,
    close_budget,
    contract_pending_summary,
)

_TERMINAL_DISPOSAL_STATUSES = frozenset({'COMPLETED', 'CANCELLED', 'EXPIRED'})


def _disposal_entry_remaining(entry: dict, side: str) -> int:
    if 'remaining' in entry and entry['remaining'] is not None:
        return max(0, int(entry['remaining']))
    max_val = entry.get('max_close')
    if max_val is not None:
        return max(0, int(max_val) - int(entry.get('filled') or 0))
    return 0


def startup_disposal_map(rec: dict | None, mode_name: str) -> dict[str, dict]:
    """Return mutable per-side manual close map (AUTHORIZE_CONVERGENCE retired)."""
    if not isinstance(rec, dict) or mode_name != 'MANUAL_CLOSE':
        return {}
    side_map = rec.get('manual_close_requests')
    if not isinstance(side_map, dict):
        side_map = {}
        rec['manual_close_requests'] = side_map
    return side_map


def active_startup_disposals(
    rec: dict | None,
    mode_name: str,
    *,
    trading_day: str | None = None,
) -> dict[str, dict]:
    """Return active per-side manual close requests without mutating ``rec``."""
    if not isinstance(rec, dict) or mode_name != 'MANUAL_CLOSE':
        return {}
    side_map = rec.get('manual_close_requests')
    if not isinstance(side_map, dict):
        return {}
    active: dict[str, dict] = {}
    for side, entry in side_map.items():
        if side not in {'LONG', 'SHORT'} or not isinstance(entry, dict):
            continue
        if entry.get('status') in _TERMINAL_DISPOSAL_STATUSES:
            continue
        auth_day = entry.get('trading_day')
        if trading_day is not None and auth_day is not None and auth_day != trading_day:
            continue
        active[side] = entry
    return active


def _record_last_disposal(rec: dict, side: str, auth: dict) -> None:
    rec['last_disposal'] = dict(auth)
    last_map = rec.get('last_disposals')
    if not isinstance(last_map, dict):
        last_map = {}
        rec['last_disposals'] = last_map
    last_map[side] = dict(auth)


def sync_startup_disposal_state(state: dict, cid: str, market: dict | None = None) -> None:
    """Synchronize remaining quantity and lifecycle status for active MANUAL_CLOSE requests."""
    rec = (state.get('startup_recovery') or {}).get(cid)
    if not isinstance(rec, dict):
        return
    trading_day = state.get('trading_day')
    position_known = (
        isinstance(market, dict)
        and market.get('position_known') is not False
        and market.get('long_qty') is not None
        and market.get('short_qty') is not None
    )
    actual_long = int(market['long_qty']) if position_known else None
    actual_short = int(market['short_qty']) if position_known else None
    all_orders = list((state.get('orders') or {}).values())

    side_map = startup_disposal_map(rec, 'MANUAL_CLOSE')
    for side in list(side_map.keys()):
        auth = side_map.get(side)
        if not isinstance(auth, dict) or side not in {'LONG', 'SHORT'}:
            side_map.pop(side, None)
            continue
        cmd_id = auth.get('command_id')
        auth_orders = [
            o for o in all_orders
            if o.get('convergence_order')
            and o.get('contract_id') == cid
            and o.get('convergence_side') == side
            and (
                (cmd_id and o.get('disposal_command_id') == cmd_id)
                or (o.get('disposal_command_id') is None and o.get('order_source') == 'MANUAL_PENDING_CLOSE')
            )
        ]
        side_lower = side.lower()
        actual_side = actual_long if side == 'LONG' else actual_short
        max_close = max(0, int(auth.get('max_close') or 0))
        filled = sum(int(o.get('filled_qty') or 0) for o in auth_orders)
        active_orders = [o for o in auth_orders if not execution_resolved(o)]
        remaining = max(0, max_close - filled)
        if position_known and actual_side == 0 and not active_orders:
            remaining = 0

        auth['side'] = side
        auth['max_close'] = max_close
        auth['filled'] = filled
        auth['remaining'] = remaining
        auth[f'max_close_{side_lower}'] = max_close
        auth[f'filled_{side_lower}'] = filled
        auth[f'remaining_{side_lower}'] = remaining

        any_active = bool(active_orders)
        user_cancelled = any(
            o.get('broker_state') == 'CANCELLED' and o.get('cancel_reason') in {'USER_CANCEL', 'USER_STOP'}
            for o in auth_orders
        )
        auth_day = auth.get('trading_day')
        if auth_day is not None and trading_day is not None and auth_day != trading_day and not any_active:
            auth['status'] = 'EXPIRED'
        elif user_cancelled and not any_active:
            auth['status'] = 'CANCELLED'
        elif auth.get('status') in _TERMINAL_DISPOSAL_STATUSES and not any_active:
            pass
        elif remaining == 0 and not any_active:
            auth['status'] = 'COMPLETED'
        elif any_active or filled > 0:
            auth['status'] = 'ACTIVE'
        else:
            auth.setdefault('status', 'PENDING')

        if auth.get('status') in _TERMINAL_DISPOSAL_STATUSES and not any_active:
            _record_last_disposal(rec, side, auth)
            side_map.pop(side, None)


class ControllerConvergenceMixin:
    """Single unified convergence and manual-inventory close executor."""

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
    def _convergence_close_price(cls, market, pos_side, *, price_mode=None):
        ticks = market.get('ticks') or ()
        tick = market.get('tick') or (ticks[-1] if ticks else None)
        if tick is None:
            return None, 'DEFERRED_QUOTE_UNAVAILABLE'
        buy = pos_side == 'SHORT'
        if cls._convergence_limit_locked(tick, buy):
            return None, 'DEFERRED_LIMIT_LOCKED'
        if price_mode in {'对手价', '排队价', '最新价'}:
            if price_mode == '对手价':
                raw_quote = tick.get('ask1' if buy else 'bid1') or tick.get('last')
            elif price_mode == '排队价':
                raw_quote = tick.get('bid1' if buy else 'ask1') or tick.get('last')
            else:
                raw_quote = tick.get('last') or tick.get('ask1' if buy else 'bid1')
            if price_value(raw_quote) is None:
                return None, 'DEFERRED_NO_LEGAL_PRICE'
            raw = cls._clamp_to_limits(tick, Decimal(str(raw_quote)))
            price = cls._legal_price(tick, raw)
            return (price, None) if price is not None else (None, 'DEFERRED_NO_LEGAL_PRICE')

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
        return (price, None) if price is not None else (None, 'DEFERRED_NO_LEGAL_PRICE')

    @classmethod
    def _startup_pending_manual_closes(cls, state, cid):
        return active_startup_disposals(
            (state.get('startup_recovery') or {}).get(cid) or {},
            'MANUAL_CLOSE',
            trading_day=state.get('trading_day'),
        )

    def _check_convergence_rejection_backoff(self, state, cid, pos_side, *, market, wall_time, needed):
        """Unified bounded rejection backoff for convergence and manual close retries."""
        side_history = [
            o for o in state['orders'].values()
            if o.get('convergence_order')
            and o['contract_id'] == cid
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
            if prev['send_state'] == 'DEFINITELY_NOT_SENT' and (
                local_rej.get('error_code') == 'E_DSV_MARKET_PHASE'
                or local_rej.get('rejection_reason') in self._RETRYABLE_UNSENT_OPEN_REASONS
            ):
                continue
            if prev.get('convergence_failure_at') is None and wall_time is not None:
                prev['convergence_failure_at'] = str(wall_time)
            recent_failures.append(prev)
        if not recent_failures:
            return None

        last_fail = recent_failures[-1]
        last_local = last_fail.get('local_send_rejection') or {}
        last_cat = last_fail.get('broker_rejection_category')
        last_detail = last_fail.get('broker_rejection_detail') or last_local.get('rejection_reason')
        last_code = last_local.get('error_code')
        if last_detail in {'NO_TRADING_PERMISSION', 'SDK_PERMISSION_REFUSED'}:
            return (
                'DEFERRED_NO_TRADING_PERMISSION',
                'NO_TRADING_PERMISSION',
                1,
                {
                    'event': 'CONVERGENCE_DEFERRED',
                    'contract_id': cid,
                    'side': pos_side,
                    'reason': 'NO_TRADING_PERMISSION',
                    'excess_qty': needed,
                },
            )

        elapsed = (
            0.0
            if wall_time is None
            else float(wall_time) - float(last_fail.get('convergence_failure_at') or wall_time)
        )
        is_transient = (
            last_cat == 'TRANSIENT'
            or (last_fail['broker_state'] == 'CANCELLED' and last_fail.get('cancel_reason') is None)
        )
        if is_transient:
            streak = 0
            for prev in reversed(recent_failures):
                p_cat = prev.get('broker_rejection_category')
                if p_cat == 'TRANSIENT' or (prev['broker_state'] == 'CANCELLED' and prev.get('cancel_reason') is None):
                    streak += 1
                else:
                    break
            delay = 5 if last_detail == 'BROKER_MARKET_PHASE' else (0, 1, 2, 4, 8, 15, 30)[min(streak - 1, 6)]
            if elapsed < delay:
                wait_reason = last_detail or 'TRANSIENT_RETRY_BACKOFF'
                return (
                    'DEFERRED_TRANSIENT_RETRY_BACKOFF',
                    wait_reason,
                    0 if last_detail in {'BROKER_MARKET_PHASE', 'BROKER_TEMP_STATE'} else streak,
                    {
                        'event': 'CONVERGENCE_DEFERRED',
                        'contract_id': cid,
                        'side': pos_side,
                        'reason': wait_reason,
                        'excess_qty': needed,
                    },
                )
            return None

        is_structural = (
            last_cat == 'STRUCTURAL'
            or last_code in {'E_DSV_SDK_SEND_VALIDATION', 'E_DSV_SDK_SEND_RISK'}
        )
        side_key = pos_side.lower()
        cur_buckets = [
            int(market.get(f'{side_key}_qty') or 0),
            market.get(f'{side_key}_today'),
            market.get(f'{side_key}_historical'),
        ]
        prev_buckets = last_fail.get('convergence_bucket_state')
        if is_structural and prev_buckets is not None and prev_buckets != cur_buckets:
            return None
        streak = 0
        for prev in reversed(recent_failures):
            p_local = prev.get('local_send_rejection') or {}
            p_struct = (
                prev.get('broker_rejection_category') == 'STRUCTURAL'
                or p_local.get('error_code') in {'E_DSV_SDK_SEND_VALIDATION', 'E_DSV_SDK_SEND_RISK'}
            )
            if is_structural and not p_struct:
                break
            streak += 1
        cap = 2 if is_structural else 3
        if streak >= cap and elapsed < 30.0:
            wait_reason = last_detail or 'STRUCTURAL_REJECTION_CAP'
            return (
                'DEFERRED_STRUCTURAL_REJECTION',
                wait_reason,
                streak,
                {
                    'event': 'CONVERGENCE_DEFERRED',
                    'contract_id': cid,
                    'side': pos_side,
                    'reason': wait_reason,
                    'excess_qty': needed,
                },
            )
        if streak >= 1 and elapsed < 1.0:
            return ('DEFERRED_TRANSIENT_RETRY_BACKOFF', last_detail or 'RETRY_BACKOFF', streak, None)
        return None

    def new_convergence_order(
        self, state, contract_id, pos_side, market, qty, price, offset, *,
        order_source='CONVERGENCE', disposal_command_id=None,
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
        if disposal_command_id is not None:
            order['disposal_command_id'] = disposal_command_id
        side_key = pos_side.lower()
        order['convergence_bucket_state'] = [
            int(market.get(f'{side_key}_qty') or 0),
            market.get(f'{side_key}_today'),
            market.get(f'{side_key}_historical'),
        ]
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
            if status == 'SEND_POSSIBLE':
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
        if rec is not None and rec.get('cancel_requested_at') is not None:
            new_rec['cancel_requested_at'] = rec['cancel_requested_at']
        if rec is not None and rec.get('cancel_throttled_mono_s') is not None:
            new_rec['cancel_throttled_mono_s'] = rec['cancel_throttled_mono_s']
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
    def _reconcile_convergence_cancels(state, non_strategy_orders):
        active_ext_ids = {str(item['native_order_id']) for item in (non_strategy_orders or ())}
        cancels = state.setdefault('convergence_cancels', {})
        for nid in [k for k in cancels if k not in active_ext_ids]:
            cancels.pop(nid, None)

    def _available_account_close(self, state, market, ext_orders, owned_positions, pos_side, *, inventory_source=None):
        budget_market = market | {'external_order_reservations': ext_orders}
        budget = close_budget(
            market=budget_market, orders=state['orders'].values(), direction=pos_side,
            trading_day=state['trading_day'],
        )
        same_side = [p for p in owned_positions if p['direction'] == pos_side and p['owned']]
        exclude_manual = inventory_source not in {'MANUAL', 'ALL'}
        if budget.separated:
            free_today = budget.available('CLOSETODAY', exclude_manual=exclude_manual)
            free_hist = 0 if inventory_source == 'MANUAL' else budget.available('CLOSE', exclude_manual=exclude_manual)
        else:
            free_today = 0
            free_hist = budget.available('CLOSE', exclude_manual=exclude_manual)
        owned_total = sum(int(p.get('owned') or 0) for p in same_side)
        if owned_total > 0 and inventory_source != 'MANUAL':
            close_dir = 'SELL' if pos_side == 'LONG' else 'BUY'
            strat_reduce = [
                o for o in state['orders'].values()
                if o.get('contract_id') == market['contract_id']
                and not o.get('convergence_order')
                and o.get('effect') == 'REDUCE'
                and o.get('direction') == close_dir
            ]
            if budget.separated:
                day = state['trading_day']
                owned_today = sum(int(p.get('owned') or 0) for p in same_side if p.get('open_day', day) == day)
                owned_hist = owned_total - owned_today
                res_today = sum(order_risk(o).reservation_qty for o in strat_reduce if o.get('native_offset') == 'CLOSETODAY')
                res_hist = sum(order_risk(o).reservation_qty for o in strat_reduce if o.get('native_offset') != 'CLOSETODAY')
                free_today = max(0, free_today - max(0, owned_today - res_today))
                free_hist = max(0, free_hist - max(0, owned_hist - res_hist))
            else:
                strategy_reserved = sum(order_risk(o).reservation_qty for o in strat_reduce)
                free_hist = max(0, free_hist - max(0, owned_total - strategy_reserved))
        return free_today, free_hist, budget

    def _plan_side_close(
        self,
        state,
        *,
        cid: str,
        market: dict,
        perm: dict,
        pos_side: str,
        target_close_qty: int,
        side_orders: list[dict],
        owned_positions: list[dict],
        ext_orders: list[dict],
        wall_time,
        mono_time,
        is_configured: bool,
        order_source: str,
        action_name: str,
        price_mode: str | None = None,
        inventory_source: str | None = None,
        disposal_command_id: str | None = None,
        wait_crossing_ext: bool = False,
        effects: list[dict],
        events: list[dict],
    ) -> tuple[str | None, str | None, int, bool]:
        """Single shared close-intent planner for both unified convergence and explicit MANUAL_CLOSE."""
        desired, price_reason = self._convergence_close_price(market, pos_side, price_mode=price_mode)
        if desired is None:
            events.append({
                'event': 'CONVERGENCE_DEFERRED',
                'contract_id': cid,
                'side': pos_side,
                'reason': price_reason,
                'excess_qty': target_close_qty,
            })
            return price_reason, price_reason, 0, False

        risks = [order_risk(order) for order in side_orders]
        pending_qty = sum(risk.reservation_qty for risk in risks)
        if pending_qty > target_close_qty:
            return None, None, 0, False
        uncertain = any(
            risk.reservation_qty and (risk.send_uncertain or risk.cancel_pending or risk.fact_conflict)
            for risk in risks
        )
        close_dir = 'SELL' if pos_side == 'LONG' else 'BUY'
        if wait_crossing_ext and any(external_may_cross(order, close_dir, desired) for order in ext_orders):
            return 'CANCELLING_NON_STRATEGY_ORDERS', 'WAITING_NON_STRATEGY_CANCEL', 0, False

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
            return 'REPRICING', None, 0, False

        needed = max(0, target_close_qty - pending_qty)
        if needed <= 0:
            return ('SEND_RESULT_UNKNOWN' if uncertain else 'CONVERGING_FILL_PENDING'), None, 0, False

        free_today, free_hist, budget = self._available_account_close(
            state, market, ext_orders, owned_positions, pos_side, inventory_source=inventory_source,
        )
        if not (free_today or free_hist):
            wait_reason = 'MISSING_TODAY_HIS_BUCKETS' if budget.buckets_incomplete else 'CLOSE_BUDGET_EXHAUSTED'
            events.append({
                'event': 'CONVERGENCE_DEFERRED',
                'contract_id': cid,
                'side': pos_side,
                'reason': wait_reason,
                'needed': needed,
                'reserved_qty': sum(item.quantity for item in budget.reservations),
                'budget': budget.bucket_summary(),
            })
            return 'DEFERRED_FACTS_INCOMPLETE', wait_reason, 0, False

        min_qty = int(market.get('min_order_qty', 1))
        max_qty = int(market.get('max_order_qty', 2_147_483_647))
        offset = 'CLOSE' if free_hist else 'CLOSETODAY'
        send_qty = min(needed, free_hist or free_today, max_qty)
        if send_qty < min_qty:
            events.append({
                'event': 'CONVERGENCE_DEFERRED',
                'contract_id': cid,
                'side': pos_side,
                'reason': 'BELOW_MIN_ORDER_QTY',
                'needed': send_qty,
                'min_order_qty': min_qty,
            })
            return 'DEFERRED_BELOW_MIN_QTY', 'BELOW_MIN_ORDER_QTY', 0, False

        backoff = self._check_convergence_rejection_backoff(
            state, cid, pos_side, market=market, wall_time=wall_time, needed=needed,
        )
        if backoff is not None:
            b_status, b_reason, b_failures, b_event = backoff
            if b_event is not None:
                events.append(b_event)
            return b_status, b_reason, b_failures, False

        send_req = self.new_convergence_order(
            state, cid, pos_side, market, send_qty, desired, offset,
            order_source=order_source, disposal_command_id=disposal_command_id,
        )
        if inventory_source is not None:
            state['orders'][send_req['child_order_id']]['inventory_source'] = inventory_source
        effects.append(send_req)
        events.append({
            'event': 'CONVERGENCE_ACTION',
            'contract_id': cid,
            'action': action_name,
            'side': pos_side,
            'direction': send_req['direction'],
            'native_offset': offset,
            'quantity': send_qty,
            'limit_price': desired,
            'configured': is_configured,
            'target_close_qty': target_close_qty,
            'manual_qty': market.get(f'manual_{pos_side.lower()}', 0),
            'protected_manual_qty': budget.manual_protected,
            'manual_force_close': bool(market.get('manual_force_close')),
        })
        return None, None, 0, True

    def _plan_inventory_close(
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
        manual_by_side = self._startup_pending_manual_closes(state, cid)
        if not manual_by_side:
            return None
        row = state['symbols'].get(cid, {})
        position_unproved = market.get('position_known') is False
        actual_long = 0 if position_unproved else int(market.get('long_qty') or 0)
        actual_short = 0 if position_unproved else int(market.get('short_qty') or 0)
        needed_by_side = {
            pos_side: (
                0 if position_unproved or pos_side not in manual_by_side
                else min(
                    actual_long if pos_side == 'LONG' else actual_short,
                    _disposal_entry_remaining(manual_by_side[pos_side], pos_side),
                )
            )
            for pos_side in ('LONG', 'SHORT')
        }
        for side, req in manual_by_side.items():
            source = req.get('inventory_source')
            if source is None:
                continue
            manual = market.get('manual_' + side.lower(), 0)
            position = row.get('position') or {}
            owned = position.get('owned', 0) if position.get('direction') == side else 0
            available = manual if source == 'MANUAL' else max(0, market[side.lower() + '_qty'] - manual - owned)
            if source == 'ALL':
                available = max(0, market[side.lower() + '_qty'] - owned)
            needed_by_side[side] = min(needed_by_side[side], available)
        manual_orders = [
            o for o in state['orders'].values()
            if o.get('convergence_order')
            and o['contract_id'] == cid
            and not execution_resolved(o)
            and o.get('convergence_side') in manual_by_side
            and (
                o.get('disposal_command_id') == manual_by_side[o['convergence_side']].get('command_id')
                if (
                    manual_by_side[o['convergence_side']].get('command_id')
                    and o.get('disposal_command_id') is not None
                )
                else o.get('order_source') == 'MANUAL_PENDING_CLOSE'
            )
        ]
        if not position_unproved and needed_by_side['LONG'] == 0 and needed_by_side['SHORT'] == 0 and not manual_orders:
            rec = (state.get('startup_recovery') or {}).get(cid)
            if isinstance(rec, dict):
                side_map = startup_disposal_map(rec, 'MANUAL_CLOSE')
                for pos_side, req in list(side_map.items()):
                    req['status'] = 'COMPLETED'
                    _record_last_disposal(rec, pos_side, req)
                    side_map.pop(pos_side, None)
            return None

        effects, events = [], []
        pos = row.get('position')
        owned_positions = [pos] if pos is not None else []
        excess_cancel_status = None
        excess_cancel_wait = None
        for pos_side in ('LONG', 'SHORT'):
            if pos_side not in manual_by_side:
                continue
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
        contract_failures = 0
        ticks = market.get('ticks') or ()
        if position_unproved:
            contract_status = 'DEFERRED_FACTS_INCOMPLETE'
            contract_wait_reason = 'POSITION_FACTS_UNAVAILABLE'
        elif not perm.get('can_close', False) or not ticks:
            contract_status = excess_cancel_status or self._convergence_deferred_status(perm)
            contract_wait_reason = excess_cancel_wait or perm.get('wait_reason') or 'OUTSIDE_SESSION_OR_NO_QUOTE'
        else:
            for pos_side in ('LONG', 'SHORT'):
                side_needed = needed_by_side[pos_side]
                if side_needed <= 0 or pos_side not in manual_by_side:
                    continue
                req = manual_by_side[pos_side]
                side_orders = [o for o in manual_orders if o.get('convergence_side') == pos_side]
                st, wait_r, fails, sent = self._plan_side_close(
                    state,
                    cid=cid,
                    market=market,
                    perm=perm,
                    pos_side=pos_side,
                    target_close_qty=side_needed,
                    side_orders=side_orders,
                    owned_positions=owned_positions,
                    ext_orders=ext_by_contract.get(cid, ()),
                    wall_time=wall_time,
                    mono_time=mono_time,
                    is_configured=True,
                    order_source='MANUAL_PENDING_CLOSE',
                    action_name='MANUAL_CLOSE_PENDING_POSITION',
                    price_mode=req.get('price_mode'),
                    inventory_source=req.get('inventory_source'),
                    disposal_command_id=req.get('command_id'),
                    wait_crossing_ext=False,
                    effects=effects,
                    events=events,
                )
                contract_failures += fails
                if st is not None:
                    contract_status = st
                    contract_wait_reason = wait_r
                if sent:
                    req['status'] = 'ACTIVE'
        post_pending = contract_pending_summary(state['orders'].values(), cid)
        status_payload = {
            'configured': True,
            'status': contract_status,
            'wait_reason': contract_wait_reason,
            'failure_count': contract_failures,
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
        wall_time=None, wall_iso=None, mono_time=None, status_out=None, events_out=None,
    ):
        """When not TRADING: cancel active auto-convergence (only if USER_STOPPED) and run explicit MANUAL_CLOSE."""
        del status_out, events_out
        self._reconcile_convergence_cancels(state, non_strategy_orders)
        if wall_time is None and wall_iso is not None:
            wall_time = datetime.fromisoformat(wall_iso.replace('Z', '+00:00')).timestamp()
        effects = []
        perm_by_cid = {}
        for cid, market in (configured_markets or {}).items():
            perm_by_cid[cid] = market.get('market_permission') or infer_offline_market_permission(
                market, wall_iso, clock_unverified=False)
        for market in (unconfigured_markets or ()):
            cid = market['contract_id']
            perm_by_cid[cid] = market.get('market_permission') or infer_offline_market_permission(
                market, wall_iso, clock_unverified=False)
        ext_by_contract = {}
        for item in (non_strategy_orders or ()):
            ext_by_contract.setdefault(item['contract_id'], []).append(item)
        for cid, market in (configured_markets or {}).items():
            if cid in (state.get('symbols') or {}):
                sync_startup_disposal_state(state, cid, market)

        # Iron law: NOT_STARTED performs ZERO automatic cancels and ZERO automatic closes.
        # Only USER_STOPPED cancels leftover automatic convergence orders from the stopped session.
        auth_mode = state.get('auth_mode')
        if auth_mode != 'NOT_STARTED' or state.get('running'):
            for cid, perm in perm_by_cid.items():
                manual_by_side = self._startup_pending_manual_closes(state, cid)
                orders = [
                    order for order in state['orders'].values()
                    if order.get('convergence_order')
                    and order['contract_id'] == cid
                    and not execution_resolved(order)
                    and not (
                        order.get('order_source') == 'MANUAL_PENDING_CLOSE'
                        and order.get('convergence_side') in manual_by_side
                        and (
                            order.get('disposal_command_id') is None
                            or order.get('disposal_command_id') == manual_by_side[order['convergence_side']].get('command_id')
                        )
                    )
                ]
                effects.extend(self._plan_owned_cancellations(
                    state, orders, excess_qty=sum(order_risk(order).reservation_qty for order in orders),
                    permitted=bool(perm.get('can_cancel')), wall_time=wall_time, mono_time=mono_time,
                    reason='USER_STOPPED',
                ))

        markets = dict(configured_markets or {}) | {m['contract_id']: m for m in (unconfigured_markets or ())}
        for cid, market in sorted(markets.items()):
            if self._startup_pending_manual_closes(state, cid):
                manual_res = self._plan_inventory_close(
                    state, cid, market, perm_by_cid[cid], ext_by_contract, wall_time, mono_time,
                )
                if manual_res is not None:
                    effects.extend(manual_res[0])
        return effects

    def plan_convergence(self, state, configured_markets, unconfigured_markets, non_strategy_orders, wall_time,
                         *, wall_iso=None, mono_time=None):
        """Unified target convergence executor (TRADING only): Actual -> Strategy + ProtectedManual."""
        effects, statuses, events = [], {}, []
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

        perm_by_cid = {
            cid: market.get('market_permission') or infer_offline_market_permission(
                market, wall_iso, clock_unverified=False)
            for cid, market in market_by_cid.items()
        }
        ext_by_contract: dict[str, list[dict]] = {}
        for item in (non_strategy_orders or ()):
            ext_by_contract.setdefault(item['contract_id'], []).append(item)
        for cid, market in (configured_markets or {}).items():
            if cid in (state.get('symbols') or {}):
                sync_startup_disposal_state(state, cid, market)

        # P0: Cancel active non-strategy orders when market permission permits cancelling.
        for cid in sorted(ext_by_contract):
            perm = perm_by_cid.get(cid)
            mkt = market_by_cid.get(cid) or {}
            if perm is None or not perm.get('can_cancel', False) or mkt.get('position_known') is False:
                continue
            for ext_order in ext_by_contract[cid]:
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
            target_long, target_short = account_position_target(pos, market, orders=pos_orders)
            actual_long = int(market.get('long_qty') or 0)
            actual_short = int(market.get('short_qty') or 0)
            excess_long = max(0, actual_long - target_long)
            excess_short = max(0, actual_short - target_short)
            deficit_long = max(0, target_long - actual_long)
            deficit_short = max(0, target_short - actual_short)
            conv_orders = [
                o for o in all_orders
                if o.get('convergence_order') and o['contract_id'] == cid and not execution_resolved(o)
            ]
            pending_summary = contract_pending_summary(all_orders, cid)
            owned_positions = [pos] if pos is not None else []
            manual_long, manual_short = account_position_target(None, market)
            conv_excess_long = min(
                excess_long,
                max(0, actual_long - manual_long - pending_summary['open_long'] - sum(
                    p['owned'] for p in owned_positions if p['direction'] == 'LONG')),
            )
            conv_excess_short = min(
                excess_short,
                max(0, actual_short - manual_short - pending_summary['open_short'] - sum(
                    p['owned'] for p in owned_positions if p['direction'] == 'SHORT')),
            )
            has_ext = bool(ext_by_contract.get(cid))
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
            position_unproved = market.get('position_known') is False
            manual_by_side = self._startup_pending_manual_closes(state, cid)
            excess_cancel_status = None
            excess_cancel_wait = None
            for pos_side, conv_excess in (('LONG', conv_excess_long), ('SHORT', conv_excess_short)):
                manual_req = manual_by_side.get(pos_side)
                side_orders = [
                    order for order in conv_orders
                    if order.get('convergence_side') == pos_side
                    and not (
                        manual_req is not None
                        and order.get('order_source') == 'MANUAL_PENDING_CLOSE'
                        and (
                            order.get('disposal_command_id') is None
                            or order.get('disposal_command_id') == manual_req.get('command_id')
                        )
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
                statuses[cid] = {
                    'configured': is_configured,
                    'status': 'DEFERRED_FACTS_INCOMPLETE',
                    'wait_reason': 'POSITION_FACTS_UNAVAILABLE',
                    'failure_count': 0,
                    **qty_meta,
                    **perm_meta,
                }
                events.append({'event': 'CONVERGENCE_DEFERRED', 'contract_id': cid, 'reason': 'POSITION_FACTS_UNAVAILABLE'})
                continue

            if manual_by_side:
                manual_res = self._plan_inventory_close(
                    state, cid, market, perm, ext_by_contract, wall_time, mono_time,
                    qty_meta=qty_meta, perm_meta=perm_meta,
                )
                if manual_res is not None:
                    effects.extend(manual_res[0])
                    statuses[cid] = manual_res[1]
                    events.extend(manual_res[2])
                    continue

            if conv_excess_long == 0 and conv_excess_short == 0 and not has_ext:
                if excess_cancel_status is not None:
                    st_name, st_wait = excess_cancel_status, excess_cancel_wait
                elif conv_orders or pending_summary['close_long'] or pending_summary['close_short']:
                    st_name, st_wait = 'CONVERGING_FILL_PENDING', None
                elif deficit_long or deficit_short or pending_summary['open_long'] or pending_summary['open_short']:
                    st_name, st_wait = 'OPENING', None
                elif excess_long or excess_short:
                    st_name, st_wait = 'CONVERGING_FILL_PENDING', None
                else:
                    st_name, st_wait = 'ALIGNED', None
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
                    'status': (
                        'CANCELLING_NON_STRATEGY_ORDERS'
                        if perm.get('can_cancel')
                        else self._convergence_deferred_status(perm)
                    ),
                    'wait_reason': (
                        'WAITING_NON_STRATEGY_CANCEL'
                        if perm.get('can_cancel')
                        else perm.get('wait_reason')
                    ),
                    'failure_count': 0,
                    **qty_meta,
                    **perm_meta,
                }
                continue

            ticks = market.get('ticks') or ()
            if not perm.get('can_close', False) or not ticks:
                if excess_cancel_status is not None:
                    defer_status, defer_reason = excess_cancel_status, excess_cancel_wait
                elif has_ext and perm.get('can_cancel', False):
                    defer_status, defer_reason = 'CANCELLING_NON_STRATEGY_ORDERS', 'WAITING_NON_STRATEGY_CANCEL'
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
            for pos_side, excess_qty in (('LONG', conv_excess_long), ('SHORT', conv_excess_short)):
                if excess_qty <= 0:
                    continue
                side_orders = [o for o in conv_orders if o.get('convergence_side') == pos_side]
                st, wait_r, fails, _sent = self._plan_side_close(
                    state,
                    cid=cid,
                    market=market,
                    perm=perm,
                    pos_side=pos_side,
                    target_close_qty=excess_qty,
                    side_orders=side_orders,
                    owned_positions=owned_positions,
                    ext_orders=ext_by_contract.get(cid, ()),
                    wall_time=wall_time,
                    mono_time=mono_time,
                    is_configured=is_configured,
                    order_source='CONVERGENCE',
                    action_name='CLOSE_EXCESS_OR_UNOWNED',
                    wait_crossing_ext=True,
                    effects=effects,
                    events=events,
                )
                contract_failures += fails
                if st is not None:
                    contract_status = st
                    contract_wait_reason = wait_r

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
