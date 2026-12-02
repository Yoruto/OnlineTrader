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
from online_trader.dsv_runtime.market_permissions import infer_offline_market_permission
from online_trader.dsv_runtime.order_diagnostics import OrderDiagnosticTracker
from online_trader.dsv_runtime.target_execution import (
    account_target,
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


def terminal(order):
    resolution = order.get('cross_day_manual_resolution')
    if isinstance(resolution, dict):
        order_day = order.get('native_trading_day')
        resolved_day = resolution.get('resolved_on_day')
        # Restricted cross-day manual resolution NEVER overrides real broker facts,
        # native identity, observed broker presence, fills, or terminal conflicts.
        if (
            resolution.get('operator_confirmed') is True
            and not resolution.get('superseded_by_native')
            and not resolution.get('superseded_by_broker_presence')
            and isinstance(order_day, str)
            and resolution.get('original_trading_day') == order_day
            and isinstance(resolved_day, str)
            and resolved_day > order_day
            and bool(resolution.get('command_id'))
            and order.get('send_state') in {'UNKNOWN', 'CALL_RETURNED'}
            and order.get('native_id') is None
            and order.get('broker_state') in {None, 'NOT_SEEN'}
            and int(order.get('filled_qty') or 0) == 0
            and not bool(order.get('broker_presence_observed'))
            and not bool(order.get('terminal_conflict'))
        ):
            return True
    if order['send_state'] == 'DEFINITELY_NOT_SENT':
        proof = order.get('local_send_rejection', {})
        return (proof.get('effect_id') == order['child_order_id'] + '-send'
                and order.get('native_id') is None and order['filled_qty'] == 0)
    return (order['terminal_confirmed'] and order['reported_fill_qty'] == order['filled_qty']
            and order['send_state'] not in {'UNKNOWN', 'SEND_POSSIBLE'})


def cross_day_unresolved_orders(state: dict) -> list[dict]:
    """Return non-terminal child orders whose native trading day precedes the active day."""
    current_day = state.get('trading_day')
    if not isinstance(current_day, str) or not current_day:
        return []
    result = []
    for child_id, order in sorted((state.get('orders') or {}).items()):
        if terminal(order):
            continue
        order_day = order.get('native_trading_day')
        if isinstance(order_day, str) and order_day and order_day < current_day:
            result.append({
                'child_order_id': child_id,
                'contract_id': order['contract_id'],
                'position_id': order.get('position_id'),
                'effect': order.get('effect'),
                'direction': order.get('direction'),
                'original_qty': int(order.get('original_qty') or 0),
                'filled_qty': int(order.get('filled_qty') or 0),
                'send_state': order.get('send_state'),
                'broker_state': order.get('broker_state'),
                'native_trading_day': order_day,
                'current_trading_day': current_day,
                'broker_presence_observed': bool(order.get('broker_presence_observed')),
            })
    return result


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


class ExplicitOrderController:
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

    def _supersede_manual_resolution(
        self,
        state,
        order,
        *,
        fact_kind: str,
        native_id: str,
        source: str | None = None,
    ) -> None:
        """Invalidate prior cross-day manual resolution when real broker evidence arrives.

        Restores cancel lifecycle state conservatively and globally disarms remaining opens
        across all contracts while keeping protective exits and risk-reducing cancels active.
        """
        resolution = order.get('cross_day_manual_resolution')
        if not isinstance(resolution, dict):
            return
        flag_key = 'superseded_by_broker_presence' if fact_kind == 'BROKER_PRESENCE' else 'superseded_by_native'
        if resolution.get(flag_key):
            return
        resolution[flag_key] = True
        if fact_kind != 'BROKER_PRESENCE':
            resolution['superseded_by_kind'] = fact_kind
            resolution['superseded_native_order_id'] = native_id
        # Restore cancel lifecycle so an order revived as ALIVE can still be cancelled or retried.
        if order.get('cancel_status') == 'NOT_NEEDED':
            if 'prior_cancel_status' in resolution:
                restored_cancel = resolution['prior_cancel_status']
            elif order.get('cancel_seq') or order.get('cancel_attempt'):
                restored_cancel = 'UNKNOWN'
            else:
                restored_cancel = None
            order['cancel_status'] = restored_cancel
            resolution['cancel_status_restored'] = True
        self._disarm_all_entries(state)
        payload = {
            'child_order_id': order['child_order_id'],
            'contract_id': order['contract_id'],
            'native_order_id': native_id,
            'fact_kind': fact_kind,
            'command_id': resolution.get('command_id'),
        }
        if source is not None:
            payload['source'] = source
        self.journal.event('CROSS_DAY_MANUAL_RESOLUTION_SUPERSEDED', payload)

    def record_broker_presence(self, state, observations, *, frame):
        """Persist positive broker existence evidence into the current boot Journal."""
        for obs in observations or ():
            child_id = obs['child_order_id']
            order = state['orders'].get(child_id)
            if order is None:
                raise TraderError('E_DSV_NATIVE_ID', 'Broker presence observation references an unknown child')
            native_id = _native_id(obs['native_order_id'])
            source = obs['source']
            obs_day = obs.get('trading_day') or frame.get('trading_day', state['trading_day'])
            if order['send_state'] == 'DEFINITELY_NOT_SENT':
                self._diag().emit(
                    'NEGATIVE_RECONCILED_LATE_BROKER_CONFLICT',
                    level=logging.ERROR,
                    component='ORDER',
                    priority='HIGH',
                    contract_id=order['contract_id'],
                    position_id=order.get('position_id'),
                    child_order_id=child_id,
                    native_order_id=native_id,
                    source=source,
                    reason='BROKER_PRESENCE_AFTER_DEFINITELY_NOT_SENT',
                    sequence=frame['sequence'],
                )
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Broker presence contradicts prior negative reconciliation ({order["contract_id"]} {child_id} -> {native_id})',
                )
            existing = order.get('broker_presence_observed')
            if isinstance(existing, dict):
                if existing.get('native_order_id') not in {None, native_id}:
                    raise TraderError('E_DSV_NATIVE_ID', 'Broker presence native identity changed for child')
                sources = list(existing.get('sources') or ())
                if source not in sources:
                    sources.append(source)
                    existing['sources'] = sources
                continue
            record = {
                'native_order_id': native_id,
                'source': source,
                'sources': [source],
                'trading_day': obs_day,
                'frame_id': frame['id'],
                'sequence': frame['sequence'],
            }
            order['broker_presence_observed'] = record
            self._supersede_manual_resolution(
                state,
                order,
                fact_kind='BROKER_PRESENCE',
                native_id=native_id,
                source=source,
            )
            self.journal.event('ORDER_BROKER_PRESENCE_OBSERVED', {
                'child_order_id': child_id,
                'contract_id': order['contract_id'],
                'effect': order['effect'],
                **record,
            })
            self._diag().emit(
                'ORDER_BROKER_PRESENCE_OBSERVED',
                level=logging.WARNING,
                component='ORDER',
                priority='HIGH',
                contract_id=order['contract_id'],
                position_id=order.get('position_id'),
                child_order_id=child_id,
                native_order_id=native_id,
                source=source,
                reason='ORDER_CONFIRMED_PRESENT_ON_BROKER',
                sequence=frame['sequence'],
            )

    def confirm_absent(self, state, child_id, *, frame):
        """Release an UNKNOWN or unconfirmed CALL_RETURNED child after a complete broker snapshot proves absence."""
        order = state['orders'].get(child_id)
        if order is None:
            raise TraderError('E_DSV_NATIVE_ID', 'Negative reconciliation references an unknown child')
        if frame.get('broker_order_snapshot_complete') is not True:
            raise TraderError('E_DSV_ROUND', 'Negative reconciliation requires a complete broker order snapshot')
        frame_day = frame.get('trading_day', state['trading_day'])
        if frame_day != order['native_trading_day']:
            raise TraderError('E_DSV_SCOPE', 'Negative reconciliation requires a broker snapshot on the original order day')
        if order.get('broker_presence_observed'):
            raise TraderError(
                'E_DSV_NATIVE_FACT',
                'Negative reconciliation is forbidden after broker presence was observed for this child',
            )
        if (order['send_state'] not in {'UNKNOWN', 'CALL_RETURNED'}
                or order.get('native_id') is not None
                or order['filled_qty'] or order['terminal_confirmed']
                or order.get('broker_state') not in {None, 'NOT_SEEN'}):
            raise TraderError('E_DSV_NATIVE_FACT', 'Negative reconciliation contradicts an active or bound child')
        order['send_state'] = 'DEFINITELY_NOT_SENT'
        order.pop('local_order_id', None)
        if order.get('cancel_status'):
            order['cancel_status'] = 'NOT_NEEDED'
        order['local_send_rejection'] = {
            'effect_id': child_id + '-send',
            'stage': 'BROKER_NEGATIVE_RECONCILIATION',
            'error_code': 'E_DSV_BROKER_ORDER_ABSENT',
            'rejection_reason': 'BROKER_NEGATIVE_RECONCILED',
            'frame_id': frame['id'],
            'sequence': frame['sequence'],
        }
        if order['effect'] == 'OPEN':
            row = state['symbols'].get(order['contract_id'])
            position = None if row is None else row.get('position')
            if position is not None and position['id'] == order['position_id']:
                position.update(entry_stopped=True, preserve_open_on_stop=False,
                                execution_reason='BROKER_NEGATIVE_RECONCILED')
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

    def resolve_cross_day_manual(
        self,
        state,
        *,
        child_order_ids: list[str],
        expected_order_days: dict[str, str],
        operator_confirmed: bool,
        command_id: str,
        resolution_note: str | None = None,
        broker_positions_by_contract: dict[str, dict] | None = None,
    ) -> list[dict]:
        """Restricted cross-day closeout for prior-day unconfirmed children without mutating ledger lots.

        Allowed ONLY when:
        - The child has no broker identity, no observed broker presence, no broker state, and 0 fills;
        - Current broker actual position for every affected contract is known and strictly matches
          internal ledger ``owned`` (and lot replay); never rewrites ``position['owned']``;
        - Entries remain ``DISARMED`` and late real broker facts supersede the manual resolution.
        """
        if operator_confirmed is not True:
            raise TraderError('E_DSV_COMMAND', 'Cross-day manual resolution requires explicit operator confirmation')
        if type(child_order_ids) is not list or not child_order_ids or len(set(child_order_ids)) != len(child_order_ids):
            raise TraderError('E_DSV_COMMAND', 'Cross-day manual resolution requires unique child_order_ids')
        if type(expected_order_days) is not dict or set(expected_order_days) != set(child_order_ids):
            raise TraderError('E_DSV_SCOPE', 'Cross-day manual resolution requires expected_order_days for every child')
        current_day = state.get('trading_day')
        if not isinstance(current_day, str) or not current_day:
            raise TraderError('E_DSV_SCOPE', 'Current trading day is unavailable for cross-day resolution')
        if resolution_note is not None and (type(resolution_note) is not str or len(resolution_note) > 256):
            raise TraderError('E_DSV_COMMAND', 'Cross-day resolution note must be a string up to 256 characters')
        if not isinstance(broker_positions_by_contract, dict):
            raise TraderError(
                'E_DSV_SYNC',
                'Cross-day manual resolution requires current broker position facts for every affected contract',
            )

        # Validate every target and contract ledger consistency BEFORE mutating any state (atomic fail-closed).
        targets = []
        affected_contracts: set[str] = set()
        for child_id in child_order_ids:
            order = state['orders'].get(child_id)
            if order is None:
                raise TraderError('E_DSV_NATIVE_ID', f'Unknown child order for cross-day resolution: {child_id}')
            if terminal(order):
                raise TraderError('E_DSV_NATIVE_FACT', f'Child order is already terminal: {child_id}')
            order_day = order.get('native_trading_day')
            if not isinstance(order_day, str) or order_day >= current_day:
                raise TraderError(
                    'E_DSV_SCOPE',
                    f'Manual cross-day resolution is only permitted for prior-day orders ({child_id}: {order_day} vs {current_day})',
                )
            if expected_order_days.get(child_id) != order_day:
                raise TraderError(
                    'E_DSV_SCOPE',
                    f'Expected trading day mismatch for cross-day child {child_id}',
                )
            if order.get('broker_presence_observed'):
                raise TraderError(
                    'E_DSV_SYNC',
                    f'Order {child_id} has observed broker presence; manual cross-day resolution is forbidden',
                )
            if (
                order.get('send_state') not in {'UNKNOWN', 'CALL_RETURNED'}
                or order.get('native_id') is not None
                or order.get('broker_state') not in {None, 'NOT_SEEN'}
                or int(order.get('filled_qty') or 0) > 0
            ):
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Order {child_id} already has broker state, identity, or fills; resolve via broker facts instead',
                )
            contract_id = order['contract_id']
            affected_contracts.add(contract_id)
            broker_pos = broker_positions_by_contract.get(contract_id)
            if not isinstance(broker_pos, dict) or broker_pos.get('position_known') is False:
                raise TraderError('E_DSV_SYNC', f'Broker position for {contract_id} is currently unknown')
            resolved_broker_qty = None
            if order.get('convergence_order'):
                conv_side = order.get('convergence_side')
                if conv_side not in {'LONG', 'SHORT'}:
                    conv_side = 'SHORT' if order['direction'] == 'BUY' else 'LONG'
                side_key = 'long_qty' if conv_side == 'LONG' else 'short_qty'
                if side_key not in broker_pos or broker_pos[side_key] is None:
                    raise TraderError('E_DSV_SYNC', f'Broker position side {side_key} for {contract_id} is unavailable')
                # Convergence orders reduce unowned/excess broker inventory and carry no strategy lot ledger.
                # Releasing an unconfirmed prior-day convergence order while globally DISARMED allows
                # plan_convergence() to recompute fresh excess directly from true live broker positions.
                resolved_broker_qty = quantity(broker_pos[side_key])
            else:
                row = state['symbols'].get(contract_id)
                position = None if row is None else row.get('position')
                if position is not None:
                    own_key = 'long_qty' if position['direction'] == 'LONG' else 'short_qty'
                    if own_key not in broker_pos or broker_pos[own_key] is None:
                        raise TraderError('E_DSV_SYNC', f'Broker position side {own_key} for {contract_id} is unavailable')
                    actual_qty = quantity(broker_pos[own_key])
                    resolved_broker_qty = actual_qty
                    internal_owned = int(position.get('owned') or 0)
                    buckets = self.position_buckets(state, position, contract_id)
                    if sum(buckets.values()) != internal_owned:
                        raise TraderError(
                            'E_DSV_OWNERSHIP',
                            f'Contract {contract_id} internal lot ledger ({sum(buckets.values())}) disagrees with owned ({internal_owned})',
                        )
                    if actual_qty != internal_owned:
                        raise TraderError(
                            'E_DSV_OWNERSHIP',
                            f'Contract {contract_id} broker position ({actual_qty}) disagrees with internal ledger ({internal_owned}); '
                            'manual cross-day resolution forbids rewriting owned quantity',
                        )
                else:
                    order_is_long = (order['direction'] == 'BUY') == (order['effect'] == 'OPEN')
                    side_key = 'long_qty' if order_is_long else 'short_qty'
                    if side_key not in broker_pos or broker_pos[side_key] is None:
                        raise TraderError('E_DSV_SYNC', f'Broker position side {side_key} for {contract_id} is unavailable')
                    actual_qty = quantity(broker_pos[side_key])
                    resolved_broker_qty = actual_qty
                    if actual_qty != 0:
                        raise TraderError(
                            'E_DSV_OWNERSHIP',
                            f'Contract {contract_id} broker position ({actual_qty}) disagrees with flat internal ledger (0); '
                            'manual cross-day resolution forbids hiding unbooked broker positions',
                        )
            targets.append((child_id, order, resolved_broker_qty))

        self._disarm_all_entries(state)
        pending_map = state.get('sync_pending_by_contract') or {}
        resolved_records: list[dict] = []
        for child_id, order, resolved_broker_qty in targets:
            order_day = order['native_trading_day']
            contract_id = order['contract_id']
            prior_cancel_status = order.get('cancel_status')
            record = {
                'resolved_on_day': current_day,
                'original_trading_day': order_day,
                'command_id': command_id,
                'operator_confirmed': True,
                'note': resolution_note,
                'prior_send_state': order.get('send_state'),
                'prior_broker_state': order.get('broker_state'),
                'prior_cancel_status': prior_cancel_status,
                'prior_filled_qty': int(order.get('filled_qty') or 0),
                'broker_presence_observed': False,
                'convergence_order': bool(order.get('convergence_order')),
                'resolved_broker_qty': resolved_broker_qty,
            }
            if order.get('convergence_order'):
                record['convergence_side'] = order.get('convergence_side')
                record['baseline_broker_qty'] = order.get('baseline_broker_qty')
            order['cross_day_manual_resolution'] = record
            order.pop('local_order_id', None)
            if prior_cancel_status:
                order['cancel_status'] = 'NOT_NEEDED'
            if contract_id in pending_map:
                remaining = [cid for cid in pending_map[contract_id] if cid != child_id]
                if remaining:
                    pending_map[contract_id] = remaining
                else:
                    pending_map.pop(contract_id, None)
            self.journal.event('CROSS_DAY_ORDER_MANUALLY_RESOLVED', {
                'child_order_id': child_id,
                'contract_id': contract_id,
                'position_id': order.get('position_id'),
                'effect': order.get('effect'),
                **record,
            })
            self._diag().emit(
                'CROSS_DAY_ORDER_MANUALLY_RESOLVED',
                level=logging.WARNING,
                component='ORDER',
                priority='HIGH',
                contract_id=contract_id,
                position_id=order.get('position_id'),
                child_order_id=child_id,
                effect=order.get('effect'),
                original_trading_day=order_day,
                resolved_on_day=current_day,
                reason='OPERATOR_CROSS_DAY_MANUAL_RESOLUTION',
            )
            resolved_records.append({'child_order_id': child_id, 'contract_id': contract_id, **record})

        if not pending_map:
            state.pop('sync_pending_by_contract', None)

        for contract_id in sorted(affected_contracts):
            row = state['symbols'].get(contract_id)
            position = None if row is None else row.get('position')
            if position is None:
                continue
            if position['owned'] == 0 and all(terminal(o) for o in self.child_orders(state, position)):
                position.pop('close_request_at', None)
                position.pop('protection_request_quote', None)
                if isinstance(position.get('timers'), dict):
                    prot_timer = position['timers'].get('protection_sync')
                    if isinstance(prot_timer, dict):
                        prot_timer['phase'] = 'INVALIDATED'
                position['today'] = 0
                position['historical'] = 0
                self.settle(state, row)

        return resolved_records

    def child_orders(self, state, position, effect=None):
        return [state['orders'][child] for child in position['children']
                if effect is None or state['orders'][child]['effect'] == effect]

    def accept_native(self, state, facts):
        for fact in facts:
            child_id = fact['child_order_id']
            order = state['orders'].get(child_id)
            if order is None:
                raise TraderError('E_DSV_NATIVE_ID', 'Native update lacks a prepared child')
            order_day = order['native_trading_day']
            if fact.get('trading_day', state['trading_day']) != order_day:
                raise TraderError('E_DSV_SCOPE', 'Native update must identify its original order day')
            if any(key in fact and fact[key] != order[key] for key in ('contract_id', 'direction', 'native_offset')):
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Native contract, side or offset differs from the child ({order["contract_id"]} {child_id})',
                )
            if fact['kind'] == 'LOCAL_ORDER':
                local = _native_id(fact['native_order_id'])
                if (order['send_state'] not in {'CALL_RETURNED', 'UNKNOWN'} or order['native_id'] is not None
                        or order.get('local_order_id', local) != local):
                    raise TraderError(
                        'E_DSV_NATIVE_FACT',
                        f'Local SDK order must match the original returned or unknown send ({order["contract_id"]} {child_id}: {local})',
                    )
                order['local_order_id'] = local
                continue
            native_id = _bind_native(order, fact['native_order_id'])
            order.pop('local_order_id', None)
            self._supersede_manual_resolution(
                state,
                order,
                fact_kind=fact['kind'],
                native_id=native_id,
            )
            if fact['kind'] == 'ORDER':
                if stamp := fact.get('source_time_ns'):
                    prior_stamp = order.get('native_order_time_ns')
                    if prior_stamp is not None and prior_stamp != stamp:
                        skew_ns = abs(int(stamp) - int(prior_stamp))
                        # CTP/SimNow OnRtnOrder packets can adjust InsertTime across front/exchange acks.
                        if skew_ns > 60_000_000_000:
                            raise TraderError(
                                'E_DSV_NATIVE_FACT',
                                f'Original native order timestamp changed ({order["contract_id"]} {native_id}: {prior_stamp} -> {stamp})',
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
        if (status not in {'ALIVE', 'FILLED', 'CANCELLED', 'REJECTED'}
                or filled > order['original_qty'] or status == 'FILLED' and filled != order['original_qty']
                or status == 'REJECTED' and filled):
            raise TraderError(
                'E_DSV_NATIVE_FACT',
                f'Invalid native order status or cumulative fill ({order["contract_id"]} {order["child_order_id"]}: {status}/{filled})',
            )
        if order['terminal_confirmed']:
            if status == 'ALIVE' and filled <= order['reported_fill_qty']:
                return
            if order['broker_state'] == 'CANCELLED' and status in {'CANCELLED', 'FILLED'} and filled > order['reported_fill_qty']:
                order.update(broker_state=status, reported_fill_qty=filled, terminal_conflict=True)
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
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Conflicting terminal order evidence ({order["contract_id"]} {order.get("native_id") or order["child_order_id"]}: '
                    f'{order["broker_state"]}/{order["reported_fill_qty"]} -> {status}/{filled})',
                )
            return
        if status == 'ALIVE' and filled < max(order['filled_qty'], order['reported_fill_qty'] or 0):
            return
        if status != 'ALIVE' and filled < max(order['filled_qty'], order['reported_fill_qty'] or 0):
            raise TraderError(
                'E_DSV_NATIVE_FACT',
                f'Terminal quantity contradicts accepted fills ({order["contract_id"]} {order.get("native_id") or order["child_order_id"]}: {filled} < {max(order["filled_qty"], order["reported_fill_qty"] or 0)})',
            )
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
            raise TraderError('E_DSV_NATIVE_FACT', 'A fill needs a positive native price')
        order_day = order['native_trading_day']
        fill_day = fact.get('fill_day', order_day)
        if not order_day <= fill_day <= state['trading_day']:
            raise TraderError('E_DSV_SCOPE', 'Fill day is outside its order and observed cabinet days')
        if order_day != state['trading_day'] and 'fill_day' not in fact:
            raise TraderError('E_DSV_SCOPE', 'Late trade requires the original fill day')
        if 'source_time_ns' in fact and 'native_order_time_ns' in order:
            skew_limit_ns = 5_000_000_000 if order_day == fill_day else 0
            anchor_time_ns = int(order['native_order_time_ns'])
            adjusted_time_ns = int(order.get('native_order_adjusted_time_ns', anchor_time_ns))
            # Match sdk_adapter's latest accepted OnRtnOrder timestamp when CTP/SimNow
            # adjusted InsertTime earlier within the 60s NATIVE_ORDER_CLOCK_SKEW bound.
            effective_order_time_ns = min(anchor_time_ns, adjusted_time_ns) if order_day == fill_day else anchor_time_ns
            if int(fact['source_time_ns']) + skew_limit_ns < effective_order_time_ns:
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Native trade precedes its original order timestamp ({order["contract_id"]} {native_id}/{trade_id}: '
                    f'{fact["source_time_ns"]} < {effective_order_time_ns})',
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
        separated = order['contract_id'].split('.')[0] in {'SHFE', 'INE'}
        if fill_day != order_day and separated and order['effect'] == 'REDUCE':
            raise TraderError('E_DSV_NATIVE_FACT', 'A split-offset child cannot spend lots on a different cabinet day')
        normalized = {key: fact[key] for key in ('kind', 'child_order_id', 'native_order_id', 'native_trade_id', 'quantity', 'price')}
        normalized['fill_day'] = fill_day
        if 'source_time_ns' in fact:
            normalized['source_time_ns'] = fact['source_time_ns']
        if not self.journal.record_trade(order_day, native_id, trade_id, normalized):
            return
        if order.get('convergence_order'):
            if order['filled_qty'] + qty > order['original_qty']:
                raise TraderError('E_DSV_NATIVE_FACT', 'Trade would exceed original child quantity')
            order['filled_qty'] += qty
            fills = order.setdefault('convergence_fills', [])
            fills.append({
                'event_seq': max(len(fills) + 1, int(state.get('sequence') or 0)),
                'contract_id': order['contract_id'],
                'child_order_id': order['child_order_id'],
                'direction': order['convergence_side'],
                'trade_key': [order_day, native_id, trade_id],
                'native_trade_id': trade_id,
                'source_time_ns': fact.get('source_time_ns'),
                'trading_day': fill_day,
                'quantity': qty,
                'price': fact['price'],
                'effect': 'REDUCE',
                'offset_kind': order['native_offset'],
                'position_cycle_id': order['position_id'],
                'order_source': 'CONVERGENCE',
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
            self._record_detached_late_open(state, row, position, order, qty, fact, fill_day)
            self._reconcile_pending_reduces(state, row, state['retired_positions'][order['position_id']])
            return
        matching = position is not None and position['id'] == order['position_id']
        if order['effect'] == 'REDUCE' and (
                not matching or not self._allocate_reduce(state, position, order, fact, fill_day)):
            self._review_late_reduce(state, row, order, qty, fact, fill_day)
            return
        was_within_terminal = order['terminal_confirmed'] and order['filled_qty'] + qty <= limit
        if position is None or position['id'] != order['position_id'] or order['filled_qty'] + qty > limit:
            position = self._recover_late_trade(state, row, order, qty)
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
            self._reconcile_pending_reduces(state, row, position)
        else:
            position['consecutive_exit_rejections'] = 0
            position.pop('exit_manual_takeover', None)
        if order.get('terminal_conflict') and terminal(order):
            order.pop('terminal_conflict')
        self.journal.event('NATIVE_TRADE', fact)
        self._emit_trade_fill(order, native_id, trade_id, qty, fact['price'], owned_after=position['owned'])

    def _review_late_reduce(self, state, row, order, qty, fact, fill_day):
        original = state['retired_positions'].get(order['position_id'])
        detached = row.get('detached_positions', [])
        if (original is not None and original['id'] in detached and
                self._allocate_reduce(state, original, order, fact, fill_day)):
            self._accept_corrected_total(order, qty)
            if not original['owned']:
                detached.remove(original['id'])
            self.journal.event('DETACHED_NATIVE_REDUCE_APPLIED', fact)
            return
        self._accept_corrected_total(order, qty)
        entry = {'position_id': order['position_id'], 'order_day': order['native_trading_day'],
                 'fill_day': fill_day, 'fact': fact}
        row.setdefault('native_conflicts', []).append(entry)
        if row['position'] is not None:
            row['position'].update(entry_stopped=True, preserve_open_on_stop=False)
        self.journal.event('NATIVE_REDUCE_ALLOCATION_CONFLICT', entry)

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

    def _reconcile_pending_reduces(self, state, row, position):
        remaining = []
        for entry in row.get('native_conflicts', []):
            fact = entry['fact']
            order = state['orders'][fact['child_order_id']]
            if entry['position_id'] == position['id'] and self._allocate_reduce(state, position, order, fact, entry['fill_day']):
                self.journal.event('NATIVE_REDUCE_ALLOCATION_RECONCILED', entry)
            else:
                remaining.append(entry)
        if remaining:
            row['native_conflicts'] = remaining
        else:
            row.pop('native_conflicts', None)
        detached = row.get('detached_positions', [])
        if not position['owned'] and position['id'] in detached:
            detached.remove(position['id'])

    @staticmethod
    def _accept_corrected_total(order, qty):
        order['filled_qty'] += qty
        if order['terminal_confirmed'] and order['filled_qty'] > order['reported_fill_qty']:
            order.update(terminal_confirmed=False, terminal_conflict=True)
        if order.get('terminal_conflict') and terminal(order):
            order.pop('terminal_conflict')

    @staticmethod
    def _position_fill(position, order, fact, fill_day, *, state_seq=None):
        seq = max(len(position['fills']) + 1, int(state_seq or 0))
        record = {
            'event_seq': seq, 'contract_id': order['contract_id'],
            'child_order_id': order['child_order_id'],
            'direction': position['direction'],
            'trade_key': [order['native_trading_day'], fact['native_order_id'], fact['native_trade_id']],
            'trading_day': fill_day, 'quantity': fact['quantity'], 'price': fact['price'],
            'effect': order['effect'],
            'offset_kind': order['native_offset'],
        }
        if fact.get('native_trade_id') is not None:
            record['native_trade_id'] = fact['native_trade_id']
        if 'source_time_ns' in fact:
            record['source_time_ns'] = fact['source_time_ns']
        position['fills'].append(record)

    def _record_detached_late_open(self, state, row, current, order, qty, fact, fill_day):
        original = state['retired_positions'].get(order['position_id'])
        if original is None:
            raise TraderError('E_DSV_NATIVE_FACT', 'Terminal correction lacks its original strategy position')
        if order['terminal_confirmed']:
            order.update(terminal_confirmed=False, terminal_conflict=True)
        order['filled_qty'] += qty
        original['entry_filled'] += qty
        original['owned'] += qty
        original['entry_notional'] = decimal_text(Decimal(original['entry_notional']) + Decimal(fact['price']) * qty)
        self._position_fill(original, order, fact, fill_day, state_seq=state.get('sequence'))
        if fill_day == state.get('trading_day'):
            fill_utc = _source_time_utc(fact.get('source_time_ns'))
            if fill_utc is not None and is_night_session(fill_utc):
                row['night_had_open_fill'] = True
        # Keep detached cycles distinct; the current position may be another side.
        detached = row.setdefault('detached_positions', [])
        if original['id'] not in detached:
            detached.append(original['id'])
        current.update(entry_stopped=True, preserve_open_on_stop=False)
        self.journal.event('DETACHED_NATIVE_TRADE_REVIEW', fact)

    def _recover_late_trade(self, state, row, order, qty):
        position = row['position']
        had_manual_resolution = isinstance(order.get('cross_day_manual_resolution'), dict)
        was_terminal_confirmed = bool(order['terminal_confirmed'])
        if (not was_terminal_confirmed and not had_manual_resolution) or (
            position is not None and position['id'] != order['position_id']
        ):
            raise TraderError('E_DSV_NATIVE_FACT', 'Trade would exceed its bound order or position')
        if position is None:
            if order['effect'] != 'OPEN':
                raise TraderError('E_DSV_NATIVE_FACT', 'Late closing trade has no remaining owned inventory')
            position = state['retired_positions'].pop(order['position_id'], None)
            if position is None:
                raise TraderError('E_DSV_NATIVE_FACT', 'Terminal correction lacks its original strategy position')
            row['position'] = position
            tighten_target(position, 0)
        if was_terminal_confirmed:
            order.update(terminal_confirmed=False, terminal_conflict=True)
            self.journal.event('NATIVE_TERMINAL_CONFLICT', {'child_order_id': order['child_order_id'],
                                                            'reported_fill_qty': order['reported_fill_qty'],
                                                            'new_fill_qty': order['filled_qty'] + qty})
        else:
            # Manual cross-day resolution was superseded by a real late fill; the broker never
            # confirmed a conflicting terminal state, so do not mislabel as terminal_conflict
            # (which would otherwise block risk-reducing cancels on remaining ALIVE qty).
            order['terminal_confirmed'] = False
            self.journal.event('LATE_TRADE_RECOVERED_AFTER_MANUAL_RESOLUTION', {
                'child_order_id': order['child_order_id'],
                'position_id': position['id'],
                'contract_id': order['contract_id'],
                'new_fill_qty': order['filled_qty'] + qty,
                'command_id': order['cross_day_manual_resolution'].get('command_id'),
            })
        position.update(entry_stopped=True, preserve_open_on_stop=False)
        return position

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

    @staticmethod
    def _is_cancel_risk_blocked(order) -> bool:
        if 'cancel_risk_blocked' in order:
            return bool(order['cancel_risk_blocked'])
        last_dispatch = order.get('last_cancel_dispatch')
        if isinstance(last_dispatch, dict):
            return (
                last_dispatch.get('result') == 'DEFINITELY_NOT_SENT'
                and last_dispatch.get('error_code') == 'E_DSV_SDK_CANCEL_RISK'
            )
        return order.get('local_cancel_rejection', {}).get('error_code') == 'E_DSV_SDK_CANCEL_RISK'

    @staticmethod
    def _cancel_elapsed_seconds(order, *, mono_time=None, wall_time=None) -> float | None:
        throttled_mono = order.get('cancel_throttled_mono_s')
        if mono_time is not None and throttled_mono is not None:
            return float(mono_time) - float(throttled_mono)
        requested_at = order.get('cancel_requested_at')
        if wall_time is not None and requested_at is not None:
            return float(wall_time) - float(requested_at)
        return None

    def cancel(self, order, reason, *, retry_risk_refusal=False, wall_time=None, mono_time=None):
        identity = None
        if order['send_state'] == 'NATIVE_SEEN':
            identity = order['native_id']
        elif order['send_state'] == 'CALL_RETURNED':
            identity = order.get('local_order_id')
        if order['terminal_confirmed'] or order['cancel_status'] or identity is None:
            return None
        if not retry_risk_refusal and self._is_cancel_risk_blocked(order):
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
    def _reduction_routes_with_reason(state, position, market, needed, *, include_pending_orders=True):
        day = state['trading_day']
        side = position['direction'].lower()
        today = market.get(f'{side}_today')
        historical = market.get(f'{side}_historical')
        if today is None or historical is None:
            if position['open_day'] != day or any(fill['trading_day'] != day for fill in position['fills']):
                return [], 'MISSING_TODAY_HIS_BUCKETS'
            today, historical = position['owned'], 0
        fills = ExplicitOrderController._position_fills(position, market['contract_id'])
        pending_orders = []
        target_quantity = needed
        native_today, native_hist = today, historical
        if include_pending_orders and 'orders' in state:
            pending_orders = [
                order | {'contract_id': market['contract_id'], 'direction': position['direction'],
                         'trading_day': order.get('native_trading_day', day)}
                for child_id in position.get('children', ())
                if (order := state['orders'].get(child_id)) is not None
                and order['effect'] == 'REDUCE' and not terminal(order)
            ]
            if pending_orders and position.get('exit_target') is not None:
                target_quantity = max(needed, position['owned'] - position['exit_target'])
            # Account for active convergence close orders on the same contract/side
            # so strategy reductions and convergence closes never double-spend broker buckets.
            close_dir = 'SELL' if position['direction'] == 'LONG' else 'BUY'
            conv_today = conv_hist = 0
            for order in state['orders'].values():
                if (order.get('convergence_order')
                        and order.get('contract_id') == market['contract_id']
                        and order.get('effect') == 'REDUCE'
                        and order.get('direction') == close_dir
                        and not terminal(order)):
                    rem = max(0, int(order['original_qty']) - int(order['filled_qty']))
                    if order.get('native_offset') == 'CLOSETODAY':
                        conv_today += rem
                    else:
                        conv_hist += rem
            if conv_today or conv_hist:
                if market['contract_id'].split('.')[0] in {'SHFE', 'INE'}:
                    native_today = max(0, today - conv_today)
                    native_hist = max(0, historical - conv_hist)
                else:
                    rem_comb = conv_today + conv_hist
                    take_hist = min(native_hist, rem_comb)
                    native_hist -= take_hist
                    rem_comb -= take_hist
                    native_today = max(0, native_today - rem_comb)
        try:
            result = close_routes(contract_id=market['contract_id'], direction=position['direction'], current_day=day,
                                  fills=fills, native={'today': native_today, 'historical': native_hist,
                                                       'total': native_today + native_hist},
                                  orders=pending_orders, target_quantity=target_quantity,
                                  allow_external=bool(market.get('standalone_external_model')),
                                  historical_first_on_combined=True)
        except TraderError as error:
            if error.code in {'E_OWNERSHIP', 'E_FACT_BARRIER'}:
                return [], error.code
            raise
        if not result['routes']:
            return [], 'EMPTY_CLOSE_ROUTES'
        return result['routes'], None

    @staticmethod
    def _reduction_routes(state, position, market, needed, *, include_pending_orders=True):
        routes, _ = ExplicitOrderController._reduction_routes_with_reason(
            state, position, market, needed, include_pending_orders=include_pending_orders)
        return routes

    def plan_detached(self, state, row, market, wall_time):
        positions = [state['retired_positions'][identity] for identity in row.get('detached_positions', [])]
        if row['position'] is not None:
            positions.append(row['position'])
        children = [order for position in positions for order in self.child_orders(state, position) if not terminal(order)]
        if children or row.get('native_conflicts') or market.get('external_orders'):
            return []
        contract, day = market['contract_id'], state['trading_day']
        buckets = {key: 0 for key in ('long_today', 'long_historical', 'short_today', 'short_historical')}
        for position in positions:
            for bucket, count in self.position_buckets(state, position, contract).items():
                buckets[position['direction'].lower() + '_' + bucket] += count
        if any(market.get(bucket) != quantity for bucket, quantity in buckets.items()):
            return []
        for position in positions:
            target = position.get('reviewed_exit_target')
            if target is None or target >= position['owned']:
                continue
            old = self.child_orders(state, position, 'REDUCE')
            if old and old[-1]['filled_qty'] < old[-1]['original_qty']:
                last = old[-1]
                newer_target = position.get('exit_revision', 0) > last.get('exit_revision', 0)
                rejected_retry = self._retry_broker_exit_failure(
                    position, last, market, newer_target, wall_time=wall_time)
                if not rejected_retry and not self._retry_unsent_exit(last, market, newer_target) and (
                        last['broker_state'] != 'CANCELLED' or not newer_target):
                    continue
            side = position['direction'].lower()
            fills = [fill | {'position_cycle_id': candidate['id'], 'event_seq': index}
                     for index, (candidate, fill) in enumerate(
                         (candidate, fill) for candidate in positions if candidate['direction'] == position['direction']
                         for fill in self._position_fills(candidate, contract))]
            native = {bucket: buckets[f'{side}_{bucket}'] for bucket in ('today', 'historical')}
            native['total'] = native['today'] + native['historical']
            result = close_routes(contract_id=contract, direction=position['direction'], current_day=day, fills=fills,
                                  native=native, orders=[], target_quantity=position['owned'] - target,
                                  position_cycle_id=position['id'], historical_first_on_combined=True)
            desired = self._desired(position, market, 'REDUCE', wall_time)
            if result['routes'] and desired is not None:
                route = result['routes'][0]
                return [self.new_order(state, position, market, 'REDUCE',
                                       min(route['quantity'], market.get('max_order_qty', 2_147_483_647)),
                                       desired, route['native_offset'])]
        return []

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
                pending_open = sum(max(0, int(order['original_qty']) - int(order['filled_qty']))
                                   for order in orders if not terminal(order))
                target = min(position['quantity'], position['entry_filled'] + pending_open)
            else:
                target = position['entry_filled'] if entry_stopped else position['quantity']
            confirmed = position['entry_filled']
        else:
            confirmed = 0
            target = 0 if position['exit_target'] is None else position['owned'] - position['exit_target']
        return account_target(confirmed_qty=confirmed, target_qty=target,
                              orders=orders, terminal=terminal)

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
                'E_ENTRY_PRICE_CAP', 'REDUCTION_ROUTE_UNAVAILABLE'}:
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

    _CANCEL_RETRY_INTERVAL_SECONDS = 5.0
    _MAX_CANCEL_ATTEMPTS = 4
    _CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS = 120.0
    _MAX_CANCEL_TOTAL_ATTEMPTS = 12

    def _retry_stale_cancellations(
        self, state, contract_id, *, allow_cancel, wall_time, mono_time=None, convergence=False,
    ):
        if mono_time is None and wall_time is None:
            return []
        effects = []
        sync_missing = set((state.get('sync_pending_by_contract') or {}).get(contract_id) or ())
        for order in state['orders'].values():
            if (order['contract_id'] != contract_id or terminal(order)
                    or bool(order.get('convergence_order')) != bool(convergence)
                    or order.get('terminal_conflict')
                    or order['child_order_id'] in sync_missing):
                continue
            if order.get('cancel_status') not in {'CALL_RETURNED', 'UNKNOWN'}:
                continue
            if order.get('broker_state') != 'ALIVE':
                continue
            elapsed = self._cancel_elapsed_seconds(order, mono_time=mono_time, wall_time=wall_time)
            if elapsed is None:
                if mono_time is not None and order.get('cancel_throttled_mono_s') is None:
                    order['cancel_throttled_mono_s'] = str(float(mono_time))
                elif wall_time is not None and order.get('cancel_requested_at') is None:
                    order['cancel_requested_at'] = str(float(wall_time))
                continue
            if not allow_cancel or elapsed < self._CANCEL_RETRY_INTERVAL_SECONDS:
                continue
            attempt = int(order.get('cancel_attempt') or 1)
            if attempt >= self._MAX_CANCEL_ATTEMPTS:
                self._diag().emit_transition(
                    ('cancel_timeout', order['child_order_id']),
                    attempt,
                    'ORDER_CANCEL_TIMEOUT_EXHAUSTED',
                    level=logging.WARNING,
                    contract_id=contract_id,
                    position_id=order.get('position_id'),
                    child_order_id=order['child_order_id'],
                    attempt=attempt,
                    cancel_status=order.get('cancel_status'),
                )
                if (attempt >= self._MAX_CANCEL_TOTAL_ATTEMPTS
                        or elapsed < self._CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS):
                    continue
            reason = order.get('cancel_reason') or 'CANCEL_TIMEOUT_RETRY'
            prior_status = order['cancel_status']
            order['prior_cancel_status'] = prior_status
            order['cancel_status'] = None
            request = self.cancel(order, reason, wall_time=wall_time, mono_time=mono_time)
            if request is not None:
                effects.append(request)
            else:
                order.pop('prior_cancel_status', None)
                order['cancel_status'] = prior_status
        return effects

    @staticmethod
    def _order_has_remaining_exposure(order) -> bool:
        """Return whether a non-terminal order still carries unresolved remaining quantity risk.

        Does NOT alter ``terminal(order)``: a fully-filled ``NATIVE_SEEN`` order missing only
        its ``ORDER`` terminal ack remains non-terminal for audit/settlement, yet carries 0
        remaining open/reduce exposure and must not block protective exits on confirmed lots.
        """
        if terminal(order):
            return False
        original = int(order.get('original_qty') or 0)
        filled = int(order.get('filled_qty') or 0)
        if (
            order.get('send_state') == 'NATIVE_SEEN'
            and order.get('native_id') is not None
            and not order.get('terminal_conflict')
            and original > 0
            and filled >= original
        ):
            return False
        return True

    def plan_maintenance(self, state, row, market, *, wall_time=None, mono_time=None):
        """Cancel provably owned residual orders using identity and quantity alone."""
        allow_cancel = market.get('allow_cancel', True) and (
            market.get('market_permission') or {}).get('can_cancel', True)
        retry_effects = self._retry_stale_cancellations(
            state, market['contract_id'], allow_cancel=allow_cancel, wall_time=wall_time, mono_time=mono_time)
        position = row['position']
        prior = [
            order for order in state['orders'].values()
            if order['contract_id'] == market['contract_id'] and not terminal(order)
            and not order.get('convergence_order')
            and (position is None or order['position_id'] != position['id'])]
        if prior:
            if not allow_cancel:
                return retry_effects, False
            current = [] if position is None else self.child_orders(state, position)
            cancel_targets = [
                order for order in prior
                if order['effect'] in {'OPEN', 'REDUCE'} and not order.get('terminal_conflict')
            ] + [
                order for order in current
                if order['effect'] == 'OPEN' and not order.get('terminal_conflict')
            ]
            return retry_effects + [
                request for order in cancel_targets
                if (request := self.cancel(order, 'TARGET_REDUCED', wall_time=wall_time, mono_time=mono_time))
            ], False
        if row.get('detached_positions') or row.get('native_conflicts'):
            if not allow_cancel:
                return retry_effects, False
            owners = [state['retired_positions'][identity] for identity in row.get('detached_positions', [])]
            if position is not None:
                owners.append(position)
            opening = [order for owner in owners for order in self.child_orders(state, owner, 'OPEN')
                       if not terminal(order)]
            return retry_effects + [request for order in opening if not order.get('terminal_conflict')
                    and (request := self.cancel(order, 'TARGET_REDUCED', wall_time=wall_time, mono_time=mono_time))], not opening and not row.get('native_conflicts')
        if position is None:
            return retry_effects, False
        children = self.child_orders(state, position)
        has_cross_day_exposure = any(
            order['native_trading_day'] != state['trading_day']
            and self._order_has_remaining_exposure(order)
            for order in children
        )
        if any(order.get('terminal_conflict') and not terminal(order) for order in children):
            if not allow_cancel:
                return retry_effects, False
            return retry_effects + [request for order in children if not order.get('terminal_conflict')
                    and (request := self.cancel(order, 'TARGET_REDUCED', wall_time=wall_time, mono_time=mono_time))], False
        effects = list(retry_effects)
        for effect in ('OPEN', 'REDUCE'):
            accounting = self.target_accounting(state, position, effect)
            excess = accounting.excess_pending_qty
            if not excess:
                continue
            if not allow_cancel:
                continue
            # A cancellation does not release capacity. Cancel newest children
            # first and let later native facts drive a fresh calculation.
            # Only count orders that either emitted a cancel request now OR
            # have an active (non-exhausted) in-flight cancel toward shrinking excess;
            # uncancellable orders (UNKNOWN lacking native_id, cancel_risk_blocked,
            # or cancel retries exhausted at _MAX_CANCEL_TOTAL_ATTEMPTS) must NOT
            # consume excess and skip older cancellable ALIVE orders (while never
            # releasing their own reservation).
            for order in reversed(self.child_orders(state, position, effect)):
                if terminal(order):
                    continue
                remaining = max(0, int(order['original_qty']) - int(order['filled_qty']))
                if not remaining:
                    continue
                cancel_status = order.get('cancel_status')
                cancel_exhausted = (
                    cancel_status in {'CALL_RETURNED', 'UNKNOWN'}
                    and int(order.get('cancel_attempt') or 0) >= self._MAX_CANCEL_TOTAL_ATTEMPTS
                )
                already_cancelling = (
                    cancel_status in {'SEND_POSSIBLE', 'CALL_RETURNED', 'UNKNOWN'}
                    and not cancel_exhausted
                )
                request = None if (already_cancelling or cancel_exhausted) else self.cancel(
                    order, 'TARGET_REDUCED', wall_time=wall_time, mono_time=mono_time,
                )
                if request is not None:
                    effects.append(request)
                    position['execution_reason'] = 'TARGET_REDUCED'
                if request is not None or already_cancelling:
                    excess -= remaining
                    if excess <= 0:
                        break
        if has_cross_day_exposure:
            return effects, False
        return effects, True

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

    def plan_priced_effects(self, state, row, market, wall_time, *, mono_time=None):
        if row.get('detached_positions'):
            return self.plan_detached(state, row, market, wall_time)
        position = row['position']
        effects = []
        for effect in ('OPEN', 'REDUCE'):
            opening = effect == 'OPEN'
            contract_id = market['contract_id']
            diag = self._diag()
            block_key = ('controller', contract_id, effect)
            has_cross_day_unconfirmed = any(
                o['native_trading_day'] != state['trading_day'] and not terminal(o)
                for o in self.child_orders(state, position)
            )
            if opening and ((state.get('sync_pending_by_contract') or {}).get(contract_id)
                            or has_cross_day_unconfirmed
                            or market.get('feed_entry_blocked')
                            or not market.get('allow_new_entry', market.get('allow_new_order', True))):
                accounting = self.target_accounting(state, position, effect)
                self._sync_algo_open_progress(state, position, contract_id, accounting, diag)
                self._observe_algo_market_pause(state, position, market)
                sync_blocked = bool((state.get('sync_pending_by_contract') or {}).get(contract_id))
                feed_blocked = bool(market.get('feed_entry_blocked', False))
                fresh_reason = market.get('quote_fresh_reason') if not self._is_quote_fresh_for_open(market) else None
                if sync_blocked:
                    block_detail = 'SYNCHRONIZE_PENDING_CHILDREN_MISSING'
                elif has_cross_day_unconfirmed:
                    block_detail = 'CROSS_DAY_UNCONFIRMED_ORDER_PENDING'
                elif feed_blocked:
                    feed_status = market.get('feed_health_status')
                    block_detail = f'FEED_HEALTH_BLOCK:{feed_status}' if feed_status else 'FEED_HEALTH_BLOCK'
                else:
                    block_detail = fresh_reason or 'ALLOW_NEW_ENTRY_FALSE'
                diag.observe_block(
                    block_key, active=accounting.needed_qty > 0, contract_id=contract_id,
                    position_id=position['id'], effect=effect, reason='ENTRY_NOT_ALLOWED',
                    detail=block_detail,
                    needed_qty=accounting.needed_qty)
                continue
            if not opening and ((state.get('sync_pending_by_contract') or {}).get(contract_id)
                                or not market.get('allow_protective_exit', market.get('allow_new_order', True))):
                accounting = self.target_accounting(state, position, effect)
                sync_blocked = bool((state.get('sync_pending_by_contract') or {}).get(contract_id))
                diag.observe_block(
                    block_key, active=accounting.needed_qty > 0, contract_id=contract_id,
                    position_id=position['id'], effect=effect, reason='PROTECTIVE_EXIT_NOT_ALLOWED',
                    detail='SYNCHRONIZE_PENDING_CHILDREN_MISSING' if sync_blocked else 'ALLOW_PROTECTIVE_EXIT_FALSE',
                    needed_qty=accounting.needed_qty)
                continue
            proven_position = self.proves_position(state, position, market, for_effect=effect)
            proof_reason = (None if proven_position else
                            self._position_proof_reason(state, position, market, for_effect=effect))
            previous = self.child_orders(state, position, effect)
            outstanding = [order for order in previous if not terminal(order)]
            accounting = self.target_accounting(state, position, effect)
            needed = accounting.needed_qty
            if opening:
                self._sync_algo_open_progress(state, position, contract_id, accounting, diag)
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
                    allow_cancel = market.get('allow_cancel', True) and (
                        market.get('market_permission') or {}).get('can_cancel', True)
                    if allow_cancel:
                        for order in reversed(outstanding):
                            if not order.get('terminal_conflict') and (
                                request := self.cancel(
                                    order, 'TARGET_REDUCED', wall_time=wall_time, mono_time=mono_time,
                                )
                            ):
                                effects.append(request)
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
                    pending = order['original_qty'] - order['filled_qty']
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
            if (not proven_position or desired is None or accounting.cancel_pending_children
                    or accounting.uncertain_children or repricing):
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
                    and terminal(old)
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
                routes = self._reduction_routes(state, position, market, needed)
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
                    _, route_reason = self._reduction_routes_with_reason(state, position, market, needed)
                    position['execution_reason'] = 'REDUCTION_ROUTE_UNAVAILABLE'
                    diag.observe_block(
                        block_key, active=True, contract_id=contract_id,
                        position_id=position['id'], effect=effect,
                        reason='REDUCTION_ROUTE_UNAVAILABLE', detail=route_reason or 'EMPTY_CLOSE_ROUTES',
                        dedupe_signature=('REDUCTION_ROUTE_UNAVAILABLE', (route_reason or 'EMPTY_CLOSE_ROUTES').split('(', 1)[0]),
                        needed_qty=needed)
        return effects

    def plan(self, state, row, market, wall_time, *, mono_time=None):
        if row.get('position') is not None:
            row['position'].pop('execution_reason', None)
        maintenance, can_price = self.plan_maintenance(
            state, row, market, wall_time=wall_time, mono_time=mono_time,
        )
        contract_id = market['contract_id']
        diag = self._diag()
        pos = row.get('position')
        allow_any = (market.get('allow_new_order', True)
                     or market.get('allow_new_entry', False)
                     or market.get('allow_protective_exit', False))
        if pos is not None:
            pending_needed = {
                eff: self.target_accounting(state, pos, eff).needed_qty
                for eff in ('OPEN', 'REDUCE')
            }
            if can_price and market.get('tick') is None and any(pending_needed.values()):
                pos['execution_reason'] = 'NO_LEGAL_PRICE'
                diag.observe_block(
                    ('plan_gate', contract_id), active=True, contract_id=contract_id,
                    position_id=pos['id'], reason='NO_LEGAL_PRICE', detail='TICK_MISSING',
                    open_needed=pending_needed['OPEN'], reduce_needed=pending_needed['REDUCE'])
            elif not can_price and any(pending_needed.values()):
                diag.observe_block(
                    ('plan_gate', contract_id), active=True, contract_id=contract_id,
                    position_id=pos['id'], reason='MAINTENANCE_GATE_BLOCKED',
                    detail='PRIOR_OR_CONFLICT_OR_DAY_ROLLOVER',
                    open_needed=pending_needed['OPEN'], reduce_needed=pending_needed['REDUCE'])
            elif can_price and not allow_any and any(pending_needed.values()):
                diag.observe_block(
                    ('plan_gate', contract_id), active=True, contract_id=contract_id,
                    position_id=pos['id'], reason='ORDER_POLICY_DISALLOWED',
                    detail='ALLOW_NEW_ORDER_FALSE',
                    open_needed=pending_needed['OPEN'], reduce_needed=pending_needed['REDUCE'])
            else:
                diag.observe_block(('plan_gate', contract_id), active=False,
                                   contract_id=contract_id, position_id=pos['id'])
        else:
            diag.observe_block(('plan_gate', contract_id), active=False, contract_id=contract_id)
            for eff in ('OPEN', 'REDUCE'):
                diag.observe_block(('controller', contract_id, eff), active=False, contract_id=contract_id)
        if can_price and market.get('tick') is not None and allow_any:
            maintenance.extend(self.plan_priced_effects(state, row, market, wall_time, mono_time=mono_time))
        elif pos is not None:
            self._observe_algo_market_pause(state, pos, market)
        if can_price and not row.get('detached_positions'):
            self.settle(state, row)
        return maintenance

    def settle(self, state, row):
        position = row['position']
        if position is None or row.get('native_conflicts') or 'close_request_at' in position:
            return
        if position['owned'] == 0 and position['entry_stopped'] and not position['children']:
            row['position'] = None
            return
        if (position['owned'] == 0 and position['children']
                and all(terminal(order) for order in self.child_orders(state, position))):
            opens = self.child_orders(state, position, 'OPEN')
            retryable_open_unsent = (
                opens and not position['entry_filled'] and not position['entry_stopped']
                and opens[-1]['send_state'] == 'DEFINITELY_NOT_SENT'
                and opens[-1].get('local_send_rejection', {}).get('rejection_reason') in self._RETRYABLE_UNSENT_OPEN_REASONS)
            if not retryable_open_unsent and (
                    position['entry_filled'] or position['entry_stopped'] or
                    opens[-1]['cancel_reason'] != 'REPRICE' or opens[-1]['broker_state'] != 'CANCELLED'):
                if position.get('gap_exit', {}).get('day_stop'):
                    row['day_stop'] = True
                state['retired_positions'][position['id']] = position
                row['position'] = None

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

    @staticmethod
    def _convergence_close_price(market, pos_side):
        ticks = market.get('ticks') or ()
        tick = market.get('tick') or (ticks[-1] if ticks else None)
        if tick is None:
            return None, 'DEFERRED_QUOTE_UNAVAILABLE'
        buy = pos_side == 'SHORT'
        if ExplicitOrderController._convergence_limit_locked(tick, buy):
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
            raw = _clamp_to_limits(tick, raw)
        price = legal_price(tick, raw)
        if price is None:
            return None, 'DEFERRED_NO_LEGAL_PRICE'
        return price, None

    def new_convergence_order(self, state, contract_id, pos_side, market, qty, price, offset, *, cond_fp=None):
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
            order_source='CONVERGENCE',
        )
        baseline_key = 'long_qty' if pos_side == 'LONG' else 'short_qty'
        if baseline_key in market and market[baseline_key] is not None and market.get('position_known') is not False:
            order['baseline_broker_qty'] = quantity(market[baseline_key])
        if cond_fp is not None:
            order['convergence_cond_fp'] = cond_fp
        ticks = market.get('ticks') or ()
        tick = market.get('tick') or (ticks[-1] if ticks else None)
        if tick is not None and tick.get('native_time') is not None:
            order['quote_at'] = tick['native_time']
        state['orders'][child_id] = order
        return self._prepare(
            order, 'SEND', quantity=qty, limit_price=price, native_offset=offset,
            direction=side, order_source='CONVERGENCE',
        )

    def _cancel_non_strategy_order(self, state, ext_order, *, perm=None, wall_time=None, mono_time=None):
        if perm is not None and not perm.get('can_cancel', False):
            return None
        native_id = str(ext_order['native_order_id'])
        cancels = state.setdefault('convergence_cancels', {})
        rec = cancels.get(native_id)
        prior_status = None
        if rec is not None:
            if rec.get('cancel_status') == 'SEND_POSSIBLE':
                return None
            if self._is_cancel_risk_blocked(rec):
                return None
            fail_count = int(rec.get('cancel_failure_count') or 0)
            if fail_count >= 3:
                return None
            if rec.get('cancel_status') in {'CALL_RETURNED', 'UNKNOWN'}:
                if mono_time is None and wall_time is None:
                    return None
                elapsed = self._cancel_elapsed_seconds(rec, mono_time=mono_time, wall_time=wall_time)
                if elapsed is None:
                    if mono_time is not None and rec.get('cancel_throttled_mono_s') is None:
                        rec['cancel_throttled_mono_s'] = str(float(mono_time))
                    elif wall_time is not None and rec.get('cancel_requested_at') is None:
                        rec['cancel_requested_at'] = str(float(wall_time))
                    return None
                if elapsed < self._CANCEL_RETRY_INTERVAL_SECONDS:
                    return None
                attempt = int(rec.get('cancel_attempt') or 1)
                if attempt >= self._MAX_CANCEL_ATTEMPTS:
                    self._diag().emit_transition(
                        ('ext_cancel_timeout', native_id),
                        attempt,
                        'ORDER_CANCEL_TIMEOUT_EXHAUSTED',
                        level=logging.WARNING,
                        contract_id=ext_order['contract_id'],
                        native_order_id=native_id,
                        attempt=attempt,
                        cancel_status=rec.get('cancel_status'),
                    )
                    if (attempt >= self._MAX_CANCEL_TOTAL_ATTEMPTS
                            or elapsed < self._CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS):
                        return None
                prior_status = rec['cancel_status']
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
    def _convergence_cond_fp(offset, desired, free_today, free_hist, excess_qty, has_ext, perm, tick):
        return '|'.join(str(part) for part in (
            offset,
            desired,
            free_today,
            free_hist,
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
        active_conv_cids = {
            order['contract_id']
            for order in state['orders'].values()
            if order.get('convergence_order') and not terminal(order)
        }
        for cid in sorted(active_conv_cids):
            perm = perm_by_cid.get(cid)
            if perm is None:
                continue
            effects.extend(self._retry_stale_cancellations(
                state, cid, allow_cancel=bool(perm.get('can_cancel', False)),
                wall_time=wall_time, mono_time=mono_time, convergence=True,
            ))
        for order in state['orders'].values():
            if not order.get('convergence_order') or terminal(order):
                continue
            perm = perm_by_cid.get(order['contract_id'])
            if perm is None or not perm.get('can_cancel', False):
                continue
            if req := self.cancel(order, 'USER_STOPPED', wall_time=wall_time, mono_time=mono_time):
                effects.append(req)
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

        # Cancel non-strategy active orders only when market permission permits cancelling.
        for cid in sorted(ext_by_contract):
            perm = perm_by_cid.get(cid)
            if perm is None or not perm.get('can_cancel', False):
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
                        'native_order_id': req['native_order_id'],
                        'direction': ext_order.get('direction'),
                        'volume_left': ext_order.get('volume_left'),
                    })

        separated_exchanges = {'SHFE', 'INE'}
        all_orders = list(state['orders'].values())
        for cid, market, is_configured in all_targets:
            perm = perm_by_cid[cid]
            pos = state['symbols'][cid]['position'] if (is_configured and cid in state['symbols']) else None
            pos_orders = self.child_orders(state, pos) if pos is not None else ()
            target_long, target_short = effective_position_target(
                pos, orders=pos_orders, terminal=terminal)
            owned_long = pos['owned'] if (pos is not None and pos['direction'] == 'LONG') else 0
            owned_short = pos['owned'] if (pos is not None and pos['direction'] == 'SHORT') else 0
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
            conv_excess_long = min(excess_long, max(0, actual_long - owned_long))
            conv_excess_short = min(excess_short, max(0, actual_short - owned_short))
            conv_orders = [
                o for o in all_orders
                if o.get('convergence_order') and o['contract_id'] == cid and not terminal(o)
            ]
            pending_summary = contract_pending_summary(all_orders, cid, terminal)
            has_ext = cid in ext_by_contract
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
            sync_pending = bool((state.get('sync_pending_by_contract') or {}).get(cid))
            if market.get('position_known') is False or sync_pending:
                defer_reason = (
                    'SYNCHRONIZE_PENDING_CHILDREN_MISSING'
                    if sync_pending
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

            stale_conv_cancels = self._retry_stale_cancellations(
                state, cid, allow_cancel=bool(perm.get('can_cancel', False)),
                wall_time=wall_time, mono_time=mono_time, convergence=True,
            )
            for req in stale_conv_cancels:
                effects.append(req)
                events.append({
                    'event': 'CONVERGENCE_ACTION',
                    'contract_id': cid,
                    'action': 'RETRY_STALE_CONVERGENCE_CANCEL',
                    'child_order_id': req['child_order_id'],
                    'native_order_id': req.get('native_order_id'),
                    'cancel_attempt': req.get('cancel_attempt'),
                })

            # Always check active convergence orders FIRST — even when conv_excess == 0 —
            # so redundant working close orders are cancelled promptly before alignment.
            excess_cancel_status = None
            excess_cancel_wait = None
            for pos_side, conv_excess in (('LONG', conv_excess_long), ('SHORT', conv_excess_short)):
                side_orders = [o for o in conv_orders if o.get('convergence_side') == pos_side]
                if not side_orders:
                    continue
                side_pending = sum(max(0, o['original_qty'] - o['filled_qty']) for o in side_orders)
                if side_pending <= conv_excess:
                    continue
                uncertain_side = [
                    o['child_order_id'] for o in side_orders
                    if o['send_state'] in {'SEND_POSSIBLE', 'UNKNOWN'}
                    or o.get('cancel_status') in {'SEND_POSSIBLE', 'CALL_RETURNED', 'UNKNOWN'}
                ]
                if uncertain_side:
                    excess_cancel_status = (
                        'SEND_RESULT_UNKNOWN'
                        if any(o['send_state'] in {'SEND_POSSIBLE', 'UNKNOWN'} for o in side_orders)
                        else 'CANCELLING_EXCESS_CLOSE'
                    )
                    continue
                if perm.get('can_cancel', False):
                    over = side_pending - conv_excess
                    for order in reversed(side_orders):
                        if req := self.cancel(order, 'TARGET_REDUCED', wall_time=wall_time, mono_time=mono_time):
                            effects.append(req)
                            events.append({
                                'event': 'CONVERGENCE_ACTION',
                                'contract_id': cid,
                                'action': 'CANCEL_EXCESS_CONVERGENCE_CLOSE',
                                'side': pos_side,
                                'child_order_id': order['child_order_id'],
                                'native_order_id': order.get('native_id'),
                            })
                        over -= max(0, order['original_qty'] - order['filled_qty'])
                        if over <= 0:
                            break
                    excess_cancel_status = 'CANCELLING_EXCESS_CLOSE'
                else:
                    excess_cancel_status = self._convergence_deferred_status(perm)
                    excess_cancel_wait = perm.get('wait_reason')

            if conv_excess_long == 0 and conv_excess_short == 0 and not has_ext:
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
            if has_ext:
                if not perm.get('can_cancel', False):
                    defer_status = self._convergence_deferred_status(perm)
                    defer_reason = perm.get('wait_reason') or 'DEFERRED_CANCEL_DISALLOWED'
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
                        'pending_orders': len(ext_by_contract[cid]),
                    })
                else:
                    statuses[cid] = {
                        'configured': is_configured,
                        'status': 'CANCELLING_NON_STRATEGY_ORDERS',
                        'wait_reason': 'WAITING_NON_STRATEGY_CANCEL',
                        'failure_count': 0,
                        **qty_meta,
                        **perm_meta,
                    }
                    events.append({
                        'event': 'CONVERGENCE_DEFERRED',
                        'contract_id': cid,
                        'reason': 'WAITING_NON_STRATEGY_CANCEL',
                        'pending_orders': len(ext_by_contract[cid]),
                    })
                continue

            ticks = market.get('ticks') or ()
            if not perm.get('can_close', False) or not ticks:
                defer_status = excess_cancel_status or self._convergence_deferred_status(perm)
                defer_reason = excess_cancel_wait or perm.get('wait_reason') or 'OUTSIDE_SESSION_OR_NO_QUOTE'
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

            owned_today_bucket = owned_hist_bucket = 0
            if pos is not None and pos['owned'] > 0:
                try:
                    pb = self.position_buckets(state, pos, cid)
                    owned_today_bucket = int(pb.get('today', 0))
                    owned_hist_bucket = int(pb.get('historical', 0))
                except TraderError:
                    owned_today_bucket = pos['owned']
                    owned_hist_bucket = 0

            contract_status = excess_cancel_status or 'CONVERGING'
            contract_wait_reason = excess_cancel_wait
            contract_failures = 0
            tick = market.get('tick') or ticks[-1]
            for pos_side, excess_qty in (('LONG', conv_excess_long), ('SHORT', conv_excess_short)):
                if excess_qty <= 0:
                    continue
                side_orders = [o for o in conv_orders if o.get('convergence_side') == pos_side]
                close_dir = 'SELL' if pos_side == 'LONG' else 'BUY'
                # Unified non-terminal close orders for this contract/side (strategy + convergence + UNKNOWN/CancelPending).
                all_side_close = [
                    o for o in state['orders'].values()
                    if o.get('contract_id') == cid and o.get('effect') == 'REDUCE'
                    and o.get('direction') == close_dir and not terminal(o)
                ]
                strat_side_close = [o for o in all_side_close if not o.get('convergence_order')]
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

                uncertain = [
                    o['child_order_id'] for o in side_orders
                    if o['send_state'] in {'SEND_POSSIBLE', 'UNKNOWN'}
                    or o.get('cancel_status') in {'SEND_POSSIBLE', 'CALL_RETURNED', 'UNKNOWN'}
                ]
                pending_qty = sum(max(0, o['original_qty'] - o['filled_qty']) for o in side_orders)
                if pending_qty > excess_qty:
                    if uncertain:
                        contract_status = (
                            'SEND_RESULT_UNKNOWN'
                            if any(o['send_state'] in {'SEND_POSSIBLE', 'UNKNOWN'} for o in side_orders)
                            else 'CANCELLING_EXCESS_CLOSE'
                        )
                    else:
                        contract_status = excess_cancel_status or 'CANCELLING_EXCESS_CLOSE'
                    continue

                repricing = False
                if not uncertain and perm.get('can_cancel', False) and perm.get('continuous_matching', False):
                    for order in side_orders:
                        if order.get('native_id') is None or order['broker_state'] != 'ALIVE':
                            continue
                        cur_px = Decimal(order['limit_price'])
                        prop_px = Decimal(desired)
                        worse = prop_px > cur_px if order['direction'] == 'BUY' else prop_px < cur_px
                        if worse and (req := self.cancel(order, 'REPRICE', wall_time=wall_time, mono_time=mono_time)):
                            effects.append(req)
                            repricing = True
                if uncertain or repricing:
                    contract_status = 'SEND_RESULT_UNKNOWN' if uncertain else 'REPRICING'
                    continue

                needed = max(0, excess_qty - pending_qty)
                if needed <= 0:
                    contract_status = 'CONVERGING_FILL_PENDING'
                    continue

                side_key = pos_side.lower()
                actual_side_qty = actual_long if pos_side == 'LONG' else actual_short
                owned_side_qty = owned_long if pos_side == 'LONG' else owned_short
                m_today = int(market.get(f'{side_key}_today', actual_side_qty))
                m_hist = int(market.get(f'{side_key}_historical', 0))
                res_today = owned_today_bucket if (pos is not None and pos['direction'] == pos_side) else 0
                res_hist = owned_hist_bucket if (pos is not None and pos['direction'] == pos_side) else 0
                strat_today = sum(
                    max(0, o['original_qty'] - o['filled_qty'])
                    for o in strat_side_close if o.get('native_offset') == 'CLOSETODAY'
                )
                strat_hist = sum(
                    max(0, o['original_qty'] - o['filled_qty'])
                    for o in strat_side_close if o.get('native_offset') != 'CLOSETODAY'
                )
                all_today = sum(
                    max(0, o['original_qty'] - o['filled_qty'])
                    for o in all_side_close if o.get('native_offset') == 'CLOSETODAY'
                )
                all_hist = sum(
                    max(0, o['original_qty'] - o['filled_qty'])
                    for o in all_side_close if o.get('native_offset') != 'CLOSETODAY'
                )
                keep_today = max(0, res_today - strat_today)
                keep_hist = max(0, res_hist - strat_hist)
                free_today = max(0, m_today - all_today - keep_today)
                free_hist = max(0, m_hist - all_hist - keep_hist)
                if free_today + free_hist < needed:
                    keep_total = max(0, owned_side_qty - (strat_today + strat_hist))
                    rem_total = max(0, m_today + m_hist - (all_today + all_hist) - keep_total)
                    needed = min(needed, rem_total) if rem_total > 0 else 0
                if needed <= 0:
                    continue

                min_qty = int(market.get('min_order_qty', 1))
                max_qty = int(market.get('max_order_qty', 2_147_483_647))
                is_sep = cid.split('.')[0] in separated_exchanges
                if is_sep:
                    if free_hist > 0:
                        offset = 'CLOSE'
                        send_qty = min(needed, free_hist, max_qty)
                    elif free_today > 0:
                        offset = 'CLOSETODAY'
                        send_qty = min(needed, free_today, max_qty)
                    else:
                        contract_status = 'DEFERRED_FACTS_INCOMPLETE'
                        contract_wait_reason = 'CLOSE_BUCKET_UNPROVED'
                        events.append({
                            'event': 'CONVERGENCE_DEFERRED',
                            'contract_id': cid,
                            'side': pos_side,
                            'reason': 'CLOSE_BUCKET_UNPROVED',
                            'needed': needed,
                        })
                        continue
                else:
                    offset = 'CLOSE'
                    send_qty = min(needed, max_qty)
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

                cond_fp = self._convergence_cond_fp(
                    offset, desired, free_today, free_hist, excess_qty, has_ext, perm, tick,
                )

                # Classify prior unfilled convergence failures on this side (since last fill, current day).
                side_history = [
                    o for o in state['orders'].values()
                    if o.get('convergence_order') and o['contract_id'] == cid
                    and o.get('convergence_side') == pos_side
                    and o.get('native_trading_day') == state['trading_day']
                    and terminal(o)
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

                req = self.new_convergence_order(
                    state, cid, pos_side, market, send_qty, desired, offset, cond_fp=cond_fp)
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

            post_pending = contract_pending_summary(state['orders'].values(), cid, terminal)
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
