"""Native fact ingestion, local TTL/cross-day expiry, and late-trade recovery mixin (M03/M06).

Mixed into ``ExplicitOrderController``; retains zero standalone SDK or dispatch
authority.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import time

from online_trader.domain.values import decimal_text, quantity
from online_trader.dsv_core.transition import price_value
from online_trader.dsv_runtime.order_risk import execution_resolved, terminal
from online_trader.errors import TraderError
from online_trader.scheduling.calendar import is_night_session

_OPEN_TTL_COOLDOWN_NS = 60_000_000_000


def _source_time_utc(source_time_ns):
    if source_time_ns is None or isinstance(source_time_ns, bool):
        return None
    try:
        ns = int(source_time_ns)
    except (TypeError, ValueError):
        return None
    if ns <= 0:
        return None
    sec, rem = divmod(ns, 1_000_000_000)
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=sec, microseconds=rem // 1000)


def tighten_target(position, remaining, *, new_request=False):
    # Strategy/schedule target changes supersede a prior Workbench-only price
    # preference. Manual commands set a fresh preference after tightening.
    position.pop('manual_close_mode', None)
    position.pop('manual_close_started_at', None)
    position.pop('exit_manual_takeover', None)
    previous = position['exit_target']
    target = remaining if previous is None else min(previous, remaining)
    if target != previous or new_request:
        position['exit_revision'] = position.get('exit_revision', 0) + 1
        position['target_revision'] = position.get('target_revision', 1) + 1
        position['consecutive_exit_rejections'] = 0
    position.update(exit_target=target, entry_stopped=True)


def _native_id(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 512 or not value.isprintable():
        raise TraderError('E_DSV_NATIVE_ID', 'Expected a nonempty original native identity')
    return value


def _bind_native(order, value):
    native = _native_id(value)
    if order['send_state'] == 'DEFINITELY_NOT_SENT':
        raise TraderError(
            'E_DSV_NATIVE_FACT',
            f'Native evidence contradicts a locally proved unsent child ({order["contract_id"]} {order["child_order_id"]} -> {native})',
        )
    known = order['native_id'] or order.get('local_order_id')
    if known is not None and known != native:
        raise TraderError('E_DSV_NATIVE_ID', 'A child cannot change its native order identity')
    order['native_id'] = native
    order['send_state'] = 'NATIVE_SEEN'
    return native


class ControllerReconciliationMixin:
    """Short-TTL/cross-day local expiry and native order/trade ingestion."""

    def _supersede_local_ttl_expiry(
        self,
        state,
        order,
        *,
        fact_kind: str,
        native_id: str,
        status: str | None = None,
    ) -> None:
        """Re-bind late real broker ORDER / TRADE after local short-TTL release."""
        expiry = order.get('local_ttl_expiry')
        if not isinstance(expiry, dict) or expiry.get('superseded_by_native'):
            return
        expiry['superseded_by_native'] = True
        expiry['superseded_by_kind'] = fact_kind
        expiry['superseded_native_order_id'] = native_id
        if status is not None:
            expiry['superseded_status'] = status
        if (fact_kind == 'ORDER' and status == 'ALIVE') and order.get('cancel_status') == 'NOT_NEEDED':
            order['cancel_status'] = expiry.get('prior_cancel_status')
        row = (state.get('symbols') or {}).get(order['contract_id'])
        if isinstance(row, dict) and row.get('unconfirmed_open_ttl_child_id') == order['child_order_id']:
            row.pop('unconfirmed_open_ttl_cooldown_until_mono_ns', None)
            row.pop('unconfirmed_open_ttl_child_id', None)
        self.journal.event('LOCAL_TTL_EXPIRY_SUPERSEDED', {
            'child_order_id': order['child_order_id'],
            'contract_id': order['contract_id'],
            'native_order_id': native_id,
            'fact_kind': fact_kind,
            'status': status,
        })

    def _supersede_cross_day_local_expiry(
        self,
        state,
        order,
        *,
        fact_kind: str,
        native_id: str,
        status: str | None = None,
    ) -> None:
        """Re-bind late real broker ORDER / TRADE after local cross-day expiry."""
        expiry = order.get('cross_day_local_expiry')
        if not isinstance(expiry, dict):
            return
        if fact_kind == 'ORDER':
            already = bool(expiry.get('superseded_by_native'))
            expiry['superseded_by_native'] = True
            expiry['superseded_by_kind'] = 'ORDER'
            expiry['superseded_native_order_id'] = native_id
            expiry['superseded_status'] = status
            if status == 'ALIVE' and order.get('cancel_status') == 'NOT_NEEDED':
                order['cancel_status'] = expiry.get('prior_cancel_status')
                expiry['cancel_status_restored'] = True
            if not already:
                self.journal.event('CROSS_DAY_LOCAL_EXPIRY_SUPERSEDED', {
                    'child_order_id': order['child_order_id'],
                    'contract_id': order['contract_id'],
                    'native_order_id': native_id,
                    'fact_kind': fact_kind,
                    'status': status,
                    'original_trading_day': expiry.get('original_trading_day'),
                    'expired_on_day': expiry.get('expired_on_day'),
                })
        elif fact_kind == 'TRADE':
            first_trade = not expiry.get('late_trade_seen')
            expiry['late_trade_seen'] = True
            expiry['late_trade_native_order_id'] = native_id
            if first_trade:
                self.journal.event('CROSS_DAY_LATE_TRADE_REBOUND', {
                    'child_order_id': order['child_order_id'],
                    'contract_id': order['contract_id'],
                    'native_order_id': native_id,
                    'original_trading_day': expiry.get('original_trading_day'),
                    'expired_on_day': expiry.get('expired_on_day'),
                })

    def confirm_absent(self, state, child_id, *, frame):
        """Release an unconfirmed child via local_ttl_expiry without forging DEFINITELY_NOT_SENT."""
        order = state['orders'].get(child_id)
        if order is None:
            return
        if frame.get('broker_order_snapshot_complete') is not True:
            return
        if (
            order['send_state'] not in {'SEND_POSSIBLE', 'CALL_RETURNED', 'UNKNOWN'}
            or order.get('native_id') is not None
            or order['filled_qty']
            or order['terminal_confirmed']
            or order.get('broker_state') not in {None, 'NOT_SEEN'}
            or execution_resolved(order)
        ):
            return
        now_ns = time.monotonic_ns()
        prior_cancel = order.get('cancel_status')
        order['local_ttl_expiry'] = {
            'stage': 'BROKER_NEGATIVE_RECONCILIATION',
            'error_code': 'E_DSV_BROKER_ORDER_ABSENT',
            'reason': 'STANDALONE_SHORT_TTL_ABSENT_ON_BROKER',
            'prior_send_state': order['send_state'],
            'prior_cancel_status': prior_cancel,
            'frame_id': frame['id'],
            'sequence': frame['sequence'],
            'expired_at_mono_ns': str(now_ns),
        }
        order.pop('local_order_id', None)
        if prior_cancel:
            order['cancel_status'] = 'NOT_NEEDED'
        if order['effect'] == 'OPEN':
            row = state['symbols'].get(order['contract_id'])
            if isinstance(row, dict):
                row['unconfirmed_open_ttl_cooldown_until_mono_ns'] = str(now_ns + _OPEN_TTL_COOLDOWN_NS)
                row['unconfirmed_open_ttl_child_id'] = child_id
                position = row.get('position')
                if position is not None and position['id'] == order['position_id']:
                    position.update(
                        entry_stopped=True,
                        preserve_open_on_stop=False,
                        execution_reason='BROKER_NEGATIVE_RECONCILED',
                    )
        self.journal.event('UNKNOWN_NEGATIVE_RECONCILED', {
            'child_order_id': child_id,
            'contract_id': order['contract_id'],
            'effect': order['effect'],
            'frame_id': frame['id'],
            'sequence': frame['sequence'],
        })
        self._diag().emit(
            'UNKNOWN_NEGATIVE_RECONCILED',
            level=logging.INFO,
            contract_id=order['contract_id'],
            position_id=order['position_id'],
            child_order_id=child_id,
            effect=order['effect'],
            reason='BROKER_NEGATIVE_RECONCILED',
            sequence=frame['sequence'],
        )

    def accept_native(self, state, facts):
        for fact in facts:
            child_id = fact['child_order_id']
            order = state['orders'].get(child_id)
            if order is None:
                continue
            if any(key in fact and fact[key] != order[key] for key in ('contract_id', 'direction', 'native_offset')):
                continue
            if fact['kind'] == 'LOCAL_ORDER':
                local = _native_id(fact['native_order_id'])
                if (
                    order['send_state'] not in {'CALL_RETURNED', 'UNKNOWN'}
                    or order['native_id'] is not None
                    or order.get('local_order_id', local) != local
                ):
                    continue
                order['local_order_id'] = local
                continue
            native_id = _bind_native(order, fact['native_order_id'])
            order.pop('local_order_id', None)
            self._supersede_local_ttl_expiry(
                state,
                order,
                fact_kind=fact['kind'],
                native_id=native_id,
                status=fact.get('status'),
            )
            self._supersede_cross_day_local_expiry(
                state,
                order,
                fact_kind=fact['kind'],
                native_id=native_id,
                status=fact.get('status'),
            )
            if fact['kind'] == 'ORDER':
                if stamp := fact.get('source_time_ns'):
                    prior_stamp = order.get('native_order_time_ns')
                    if prior_stamp is not None and prior_stamp != stamp:
                        if abs(int(stamp) - int(prior_stamp)) > 60_000_000_000:
                            raise TraderError(
                                'E_DSV_NATIVE_FACT',
                                f'Native order timestamp skew exceeds 60s ({order["contract_id"]} {child_id})',
                            )
                        order['native_order_adjusted_time_ns'] = stamp
                        self.journal.event('NATIVE_ORDER_CLOCK_SKEW', {
                            'child_order_id': child_id,
                            'native_order_id': native_id,
                            'prior_time_ns': str(prior_stamp),
                            'incoming_time_ns': str(stamp),
                        })
                    else:
                        order['native_order_time_ns'] = stamp
                prior_state = (order.get('broker_state'), order.get('filled_qty'), order.get('terminal_confirmed'))
                self._order_update(order, fact)
                if self.journal.record_order(child_id, native_id, order):
                    self.journal.event('NATIVE_ORDER', fact)
                current_state = (order.get('broker_state'), order.get('filled_qty'), order.get('terminal_confirmed'))
                if current_state != prior_state:
                    self._diag().emit(
                        'ORDER_NATIVE_UPDATE',
                        level=logging.INFO,
                        component='ORDER',
                        priority='HIGH' if order.get('terminal_confirmed') else 'NORMAL',
                        log_to_logger=False,
                        contract_id=order['contract_id'],
                        position_id=order['position_id'],
                        child_order_id=child_id,
                        native_order_id=native_id,
                        effect=order['effect'],
                        broker_state=order['broker_state'],
                        filled_qty=order['filled_qty'],
                        original_qty=order['original_qty'],
                        terminal_confirmed=order['terminal_confirmed'],
                        category=order.get('broker_rejection_category'),
                        reason=order.get('broker_rejection_detail'),
                    )
            else:
                self._trade_update(state, order, native_id, fact)
                self.journal.record_order(child_id, native_id, order)

    @staticmethod
    def _order_update(order, fact):
        status = fact['status']
        filled = quantity(fact['filled_qty'])
        if status not in {'ALIVE', 'FILLED', 'CANCELLED', 'REJECTED'}:
            return
        filled = max(0, min(order['original_qty'], filled))
        if status == 'REJECTED' and filled:
            raise TraderError(
                'E_DSV_NATIVE_FACT',
                f'Rejected native order cannot report fills ({order["contract_id"]} {order["child_order_id"]})',
            )
        elif status == 'FILLED' and filled != order['original_qty']:
            status = 'CANCELLED'
        if order['terminal_confirmed']:
            if status == 'ALIVE' and filled <= order['reported_fill_qty']:
                return
            if order['broker_state'] == 'CANCELLED' and status in {'CANCELLED', 'FILLED'} and filled > order['reported_fill_qty']:
                order.update(broker_state=status, reported_fill_qty=filled)
                return
            if (order['broker_state'], status) in {('CANCELLED', 'REJECTED'), ('REJECTED', 'CANCELLED')} and filled == order['reported_fill_qty'] == 0:
                if status == 'REJECTED':
                    order['broker_state'] = 'REJECTED'
                    if isinstance(fact.get('native_message'), str) and fact['native_message']:
                        order['native_message'] = fact['native_message'][:200]
                    if fact.get('rejection_category') is not None:
                        order['broker_rejection_category'] = fact['rejection_category']
                    if fact.get('rejection_detail') is not None:
                        order['broker_rejection_detail'] = fact['rejection_detail']
                return
            if (status, filled) != (order['broker_state'], order['reported_fill_qty']):
                order.update(
                    broker_state=status,
                    reported_fill_qty=max(int(order['reported_fill_qty'] or 0), filled),
                )
            return
        if status == 'ALIVE' and filled < max(order['filled_qty'], order['reported_fill_qty'] or 0):
            return
        if status != 'ALIVE' and filled < max(order['filled_qty'], order['reported_fill_qty'] or 0):
            filled = max(order['filled_qty'], order['reported_fill_qty'] or 0)
        order.update(broker_state=status, terminal_confirmed=status != 'ALIVE', reported_fill_qty=filled)
        if isinstance(fact.get('native_message'), str) and fact['native_message']:
            order['native_message'] = fact['native_message'][:200]
        if fact.get('rejection_category') is not None:
            order['broker_rejection_category'] = fact['rejection_category']
        if fact.get('rejection_detail') is not None:
            order['broker_rejection_detail'] = fact['rejection_detail']
        if order.get('terminal_conflict') and terminal(order):
            order.pop('terminal_conflict')

    def _emit_trade_fill(self, order, native_id, trade_id, qty, price, owned_after=None):
        self._diag().emit(
            'TRADE_FILL',
            level=logging.INFO,
            component='EXECUTION',
            priority='HIGH',
            log_to_logger=False,
            contract_id=order['contract_id'],
            position_id=order['position_id'],
            child_order_id=order['child_order_id'],
            native_order_id=native_id,
            native_trade_id=trade_id,
            effect=order['effect'],
            direction=order['direction'],
            quantity=qty,
            price=str(price),
            owned_after=owned_after,
        )

    def _trade_update(self, state, order, native_id, fact):
        trade_id = _native_id(fact['native_trade_id'])
        qty = quantity(fact['quantity'], positive=True)
        price = price_value(fact['price'])
        if price is None:
            return
        order_day = order['native_trading_day']
        fill_day = fact.get('fill_day', order_day)
        if not order_day <= fill_day <= state['trading_day']:
            fill_day = state['trading_day']
        if order_day != state['trading_day'] and 'fill_day' not in fact:
            fill_day = state['trading_day']
        if 'source_time_ns' in fact and 'native_order_time_ns' in order:
            anchor_time_ns = int(order['native_order_time_ns'])
            adjusted_time_ns = int(order.get('native_order_adjusted_time_ns', anchor_time_ns))
            effective_order_time_ns = min(anchor_time_ns, adjusted_time_ns) if order_day == fill_day else anchor_time_ns
            if int(fact['source_time_ns']) < effective_order_time_ns - 5_000_000_000:
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Native trade timestamp predates order anchor ({order["contract_id"]} {order["child_order_id"]})',
                )
            if int(fact['source_time_ns']) < anchor_time_ns:
                self.journal.event('NATIVE_TRADE_CLOCK_SKEW', {
                    'child_order_id': order['child_order_id'],
                    'native_order_id': native_id,
                    'native_trade_id': trade_id,
                    'order_time_ns': str(order['native_order_time_ns']),
                    'effective_order_time_ns': str(effective_order_time_ns),
                    'trade_time_ns': str(fact['source_time_ns']),
                })
        normalized = {key: fact[key] for key in ('kind', 'child_order_id', 'native_order_id', 'native_trade_id', 'quantity', 'price')}
        normalized['fill_day'] = fill_day
        if 'source_time_ns' in fact:
            normalized['source_time_ns'] = fact['source_time_ns']
        if not self.journal.record_trade(order_day, native_id, trade_id, normalized):
            return
        if order.get('convergence_order') or order.get('order_source') == 'MANUAL_OPEN':
            if order['filled_qty'] + qty > order['original_qty']:
                raise TraderError('E_DSV_NATIVE_FACT', 'Trade would exceed original child quantity')
            order['filled_qty'] += qty
            manual_open = order.get('order_source') == 'MANUAL_OPEN'
            fills = order.setdefault('manual_fills' if manual_open else 'convergence_fills', [])
            fills.append({
                'event_seq': max(len(fills) + 1, int(state.get('sequence') or 0)),
                'contract_id': order['contract_id'],
                'child_order_id': order['child_order_id'],
                'direction': ('LONG' if order['direction'] == 'BUY' else 'SHORT') if manual_open else order['convergence_side'],
                'trade_key': [order_day, native_id, trade_id],
                'native_trade_id': trade_id,
                'source_time_ns': fact.get('source_time_ns'),
                'trading_day': fill_day,
                'quantity': qty,
                'price': fact['price'],
                'effect': order['effect'],
                'offset_kind': order['native_offset'],
                'position_cycle_id': order['position_id'],
                'order_source': order.get('order_source', 'CONVERGENCE'),
            })
            if order.get('terminal_conflict') and terminal(order):
                order.pop('terminal_conflict')
            self.journal.event('NATIVE_TRADE', fact)
            self._emit_trade_fill(order, native_id, trade_id, qty, fact['price'])
            return
        row = state['symbols'][order['contract_id']]
        position = row['position']
        limit = order['reported_fill_qty'] if order['terminal_confirmed'] else order['original_qty']
        if order['filled_qty'] + qty > order['original_qty']:
            raise TraderError('E_DSV_NATIVE_FACT', 'Trade would exceed original child quantity')
        if position is not None and position['id'] != order['position_id'] and order['effect'] == 'OPEN':
            # Late open fill for a superseded cycle: record fill on order and let unified convergence reconcile excess.
            order['filled_qty'] += qty
            self.journal.event('NATIVE_TRADE', fact)
            self._emit_trade_fill(order, native_id, trade_id, qty, fact['price'])
            return
        matching = position is not None and position['id'] == order['position_id']
        if order['effect'] == 'REDUCE' and (
                not matching
                or position.get('reduce_reconciliation_required')
                or not self._allocate_reduce(state, position, order, fact, fill_day)):
            order['filled_qty'] += qty
            if matching and position is not None:
                if self._reconcile_unallocated_reduce(state, position, order, fact, fill_day, qty):
                    position['consecutive_exit_rejections'] = 0
                    position.pop('exit_manual_takeover', None)
            if order.get('terminal_conflict') and terminal(order):
                order.pop('terminal_conflict')
            self.journal.event('NATIVE_TRADE', fact)
            self._emit_trade_fill(
                order, native_id, trade_id, qty, fact['price'],
                owned_after=None if position is None else position.get('owned'),
            )
            return
        was_within_terminal = order['terminal_confirmed'] and order['filled_qty'] + qty <= limit
        if position is None or position['id'] != order['position_id'] or order['filled_qty'] + qty > limit:
            position = self._recover_late_trade(state, row, order, qty)
            if position is None:
                order['filled_qty'] += qty
                self.journal.event('NATIVE_TRADE', fact)
                self._emit_trade_fill(order, native_id, trade_id, qty, fact['price'])
                return
            if was_within_terminal:
                order['terminal_confirmed'] = True
        order['filled_qty'] += qty
        if order['effect'] == 'OPEN':
            position['entry_filled'] += qty
            position['owned'] += qty
            position['entry_notional'] = decimal_text(Decimal(position['entry_notional']) + Decimal(fact['price']) * qty)
            self._position_fill(position, order, fact, fill_day, state_seq=state.get('sequence'))
            if fill_day == state.get('trading_day'):
                fill_utc = _source_time_utc(fact.get('source_time_ns'))
                if fill_utc is not None and is_night_session(fill_utc):
                    row['night_had_open_fill'] = True
            self.position_buckets(state, position, order['contract_id'])
        else:
            position['consecutive_exit_rejections'] = 0
            position.pop('exit_manual_takeover', None)
        if order.get('terminal_conflict') and terminal(order):
            order.pop('terminal_conflict')
        self.journal.event('NATIVE_TRADE', fact)
        self._emit_trade_fill(order, native_id, trade_id, qty, fact['price'], owned_after=position['owned'])

    def _allocate_reduce(self, state, position, order, fact, fill_day):
        qty = fact['quantity']
        if qty > position['owned']:
            return False
        self._position_fill(position, order, fact, fill_day, state_seq=state.get('sequence'))
        try:
            buckets = self.position_buckets(state, position, order['contract_id'])
        except TraderError:
            position['fills'].pop()
            return False
        if sum(buckets.values()) != position['owned'] - qty:
            position['fills'].pop()
            return False
        position['owned'] -= qty
        return True

    def _mark_reduce_reconciliation_required(
        self,
        position,
        order,
        fact,
        qty: int,
        *,
        reason: str,
        owned: int | None,
        buckets_total: int | None,
        detail: str | None = None,
    ) -> None:
        position['reduce_reconciliation_required'] = True
        payload = {
            'contract_id': order['contract_id'],
            'position_id': position['id'],
            'child_order_id': order['child_order_id'],
            'native_order_id': fact.get('native_order_id'),
            'native_trade_id': fact.get('native_trade_id'),
            'quantity': qty,
            'owned': owned,
            'buckets_total': buckets_total,
            'reason': reason,
        }
        if detail is not None:
            payload['detail'] = detail
        self.journal.event('REDUCE_ALLOCATION_RECONCILIATION_REQUIRED', payload)
        self._diag().emit(
            'REDUCE_ALLOCATION_RECONCILIATION_REQUIRED',
            level=logging.WARNING,
            component='EXECUTION',
            priority='HIGH',
            contract_id=order['contract_id'],
            position_id=position['id'],
            child_order_id=order['child_order_id'],
            native_order_id=fact.get('native_order_id'),
            native_trade_id=fact.get('native_trade_id'),
            quantity=qty,
            owned=owned,
            buckets_total=buckets_total,
            reason=reason,
            detail=detail,
        )

    def _reconcile_unallocated_reduce(self, state, position, order, fact, fill_day, qty: int) -> bool:
        """Atomically allocate a fallback REDUCE fill within actual fill qty and proved buckets.

        Never fabricates synthetic fills beyond ``min(qty, old_owned)`` and never
        partially mutates ``position['owned']`` vs ``position['fills']`` when the
        prior internal ledger is inconsistent or ``position_buckets()`` fails.
        """
        del fill_day
        raw_owned = position.get('owned')
        if type(raw_owned) is not int or raw_owned < 0:
            self._mark_reduce_reconciliation_required(
                position,
                order,
                fact,
                qty,
                reason='INVALID_OWNED_LEDGER',
                owned=raw_owned if type(raw_owned) is int else None,
                buckets_total=None,
            )
            return False
        old_owned = raw_owned
        if position.get('reduce_reconciliation_required'):
            self._mark_reduce_reconciliation_required(
                position,
                order,
                fact,
                qty,
                reason='PRIOR_RECONCILIATION_REQUIRED',
                owned=old_owned,
                buckets_total=None,
            )
            return False
        contract = order['contract_id']
        try:
            old_buckets = self.position_buckets(state, position, contract)
        except TraderError as error:
            self._mark_reduce_reconciliation_required(
                position,
                order,
                fact,
                qty,
                reason='POSITION_BUCKETS_ERROR',
                owned=old_owned,
                buckets_total=None,
                detail=f'{error.code}:{error}',
            )
            return False
        today_avail = old_buckets.get('today')
        hist_avail = old_buckets.get('historical')
        if (
            type(today_avail) is not int
            or type(hist_avail) is not int
            or today_avail < 0
            or hist_avail < 0
        ):
            self._mark_reduce_reconciliation_required(
                position,
                order,
                fact,
                qty,
                reason='INVALID_POSITION_BUCKETS',
                owned=old_owned,
                buckets_total=None,
            )
            return False
        old_buckets_total = today_avail + hist_avail
        if old_buckets_total != old_owned:
            self._mark_reduce_reconciliation_required(
                position,
                order,
                fact,
                qty,
                reason='LEDGER_OWNED_BUCKET_MISMATCH',
                owned=old_owned,
                buckets_total=old_buckets_total,
            )
            return False

        alloc_qty = min(qty, old_owned)
        if alloc_qty <= 0:
            return True

        separated = contract.split('.')[0] in {'SHFE', 'INE'}
        allocations: list[tuple[str, str, int]] = []
        if not separated:
            allocations.append(('combined', 'CLOSE', alloc_qty))
        else:
            prefer_today = order.get('native_offset') in {'CLOSETODAY', 'CLOSE_TODAY'}
            plan = (
                (('today', 'CLOSETODAY', today_avail), ('historical', 'CLOSE', hist_avail))
                if prefer_today
                else (('historical', 'CLOSE', hist_avail), ('today', 'CLOSETODAY', today_avail))
            )
            remaining = alloc_qty
            for bucket_name, offset_kind, avail in plan:
                take = min(remaining, avail)
                if take <= 0:
                    continue
                allocations.append((bucket_name, offset_kind, take))
                remaining -= take
                if remaining <= 0:
                    break

        if sum(take for _, _, take in allocations) != alloc_qty:
            self._mark_reduce_reconciliation_required(
                position,
                order,
                fact,
                qty,
                reason='INCOMPLETE_BUCKET_ALLOCATION',
                owned=old_owned,
                buckets_total=old_buckets_total,
            )
            return False

        effective_day = state['trading_day']
        base_key = [order['native_trading_day'], fact['native_order_id'], fact['native_trade_id']]
        before_fill_count = len(position['fills'])
        for bucket_name, offset_kind, take in allocations:
            trade_key = base_key if len(allocations) == 1 else [*base_key, bucket_name]
            self._position_fill(
                position,
                order | {'native_offset': offset_kind},
                fact | {'quantity': take},
                effective_day,
                state_seq=state.get('sequence'),
                trade_key=trade_key,
            )

        try:
            new_buckets = self.position_buckets(state, position, contract)
        except TraderError as error:
            del position['fills'][before_fill_count:]
            self._mark_reduce_reconciliation_required(
                position,
                order,
                fact,
                qty,
                reason='POST_ALLOCATION_BUCKETS_ERROR',
                owned=old_owned,
                buckets_total=old_buckets_total,
                detail=f'{error.code}:{error}',
            )
            return False

        expected_owned = old_owned - alloc_qty
        if sum(new_buckets.values()) != expected_owned:
            del position['fills'][before_fill_count:]
            self._mark_reduce_reconciliation_required(
                position,
                order,
                fact,
                qty,
                reason='POST_ALLOCATION_MISMATCH',
                owned=old_owned,
                buckets_total=sum(new_buckets.values()),
            )
            return False

        position['owned'] = expected_owned
        return True

    @staticmethod
    def _position_fill(position, order, fact, fill_day, *, state_seq=None, trade_key=None):
        seq = max(len(position['fills']) + 1, int(state_seq or 0))
        record = {
            'event_seq': seq, 'contract_id': order['contract_id'],
            'child_order_id': order['child_order_id'],
            'direction': position['direction'],
            'trade_key': (
                list(trade_key)
                if trade_key is not None
                else [order['native_trading_day'], fact['native_order_id'], fact['native_trade_id']]
            ),
            'trading_day': fill_day, 'quantity': fact['quantity'], 'price': fact['price'],
            'effect': order['effect'],
            'offset_kind': order['native_offset'],
        }
        if fact.get('native_trade_id') is not None:
            record['native_trade_id'] = fact['native_trade_id']
        if 'source_time_ns' in fact:
            record['source_time_ns'] = fact['source_time_ns']
        position['fills'].append(record)

    def _recover_late_trade(self, state, row, order, qty):
        position = row['position']
        had_local_expiry = isinstance(order.get('local_ttl_expiry'), dict) or isinstance(
            order.get('cross_day_local_expiry'), dict
        )
        was_terminal_confirmed = bool(order['terminal_confirmed'])
        if position is not None and position['id'] != order['position_id']:
            return None
        if position is None:
            if order['effect'] != 'OPEN':
                return None
            position = state['retired_positions'].pop(order['position_id'], None)
            if position is None:
                self.journal.event('LATE_TRADE_RECOVERED_AFTER_LOCAL_EXPIRY', {
                    'child_order_id': order['child_order_id'],
                    'position_id': order['position_id'],
                    'contract_id': order['contract_id'],
                    'new_fill_qty': order['filled_qty'] + qty,
                    'retired_position_restored': False,
                })
                return None
            row['position'] = position
            tighten_target(position, 0)
        if was_terminal_confirmed and not had_local_expiry:
            order.update(terminal_confirmed=False, terminal_conflict=True)
            self.journal.event('NATIVE_TERMINAL_CONFLICT', {
                'child_order_id': order['child_order_id'],
                'reported_fill_qty': order['reported_fill_qty'],
                'new_fill_qty': order['filled_qty'] + qty,
            })
        else:
            order['terminal_confirmed'] = False
            self.journal.event('LATE_TRADE_RECOVERED_AFTER_LOCAL_EXPIRY', {
                'child_order_id': order['child_order_id'],
                'position_id': position['id'],
                'contract_id': order['contract_id'],
                'new_fill_qty': order['filled_qty'] + qty,
                'retired_position_restored': True,
            })
        position.update(entry_stopped=True, preserve_open_on_stop=False)
        return position
