"""Native fact ingestion, broker presence, and cross-day reconciliation mixin (M03).

Mixed into ``ExplicitOrderController``; retains zero standalone SDK or dispatch
authority.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging

from online_trader.domain.values import decimal_text, quantity
from online_trader.dsv_core.transition import price_value
from online_trader.dsv_runtime.order_risk import execution_resolved, terminal
from online_trader.errors import TraderError
from online_trader.strategy.entry import is_night_session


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


def cross_day_unresolved_orders(state: dict) -> list[dict]:
    """Return non-terminal child orders whose native trading day precedes the active day."""
    current_day = state.get('trading_day')
    if not isinstance(current_day, str) or not current_day:
        return []
    result = []
    for child_id, order in sorted((state.get('orders') or {}).items()):
        if execution_resolved(order):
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


class ControllerReconciliationMixin:
    """Broker presence, negative/cross-day reconciliation, and native order/trade ingestion."""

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
            resolution['restored_cancel_seq'] = order.get('cancel_seq', order.get('cancel_attempt', 0))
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

    def _reactivate_cross_day_cleanup(self, state, *, reason: str, contract_id: str | None = None) -> None:
        if not self._is_standalone():
            return
        current_day = state.get('trading_day')
        if not isinstance(current_day, str) or not current_day:
            return
        cleanup = state.get('cross_day_cleanup')
        if not isinstance(cleanup, dict) or cleanup.get('trading_day') != current_day:
            cleanup = {
                'active': True,
                'from_day': None,
                'trading_day': current_day,
                'status': 'ACTIVE',
                'started_at_sequence': int(state.get('sequence') or 0),
                'completed_at_sequence': None,
                'contracts': {},
            }
            state['cross_day_cleanup'] = cleanup
        else:
            cleanup['active'] = True
            cleanup['status'] = 'ACTIVE'
            cleanup['completed_at_sequence'] = None
        cleanup['retriggered_by'] = reason
        if contract_id:
            cleanup.setdefault('contracts', {}).setdefault(contract_id, {})['retriggered_by'] = reason

    def _supersede_cross_day_local_expiry(
        self,
        state,
        order,
        *,
        fact_kind: str,
        native_id: str,
        status: str | None = None,
        source: str | None = None,
    ) -> None:
        """Re-bind late real broker ORDER / TRADE / BROKER_PRESENCE after local cross-day expiry."""
        expiry = order.get('cross_day_local_expiry')
        order_day = order.get('native_trading_day')
        current_day = state.get('trading_day')
        is_prior_day = isinstance(order_day, str) and isinstance(current_day, str) and order_day < current_day
        if not isinstance(expiry, dict):
            if is_prior_day and self._is_standalone():
                self._reactivate_cross_day_cleanup(
                    state, reason=f'LATE_PRIOR_DAY_{fact_kind}', contract_id=order.get('contract_id'),
                )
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
            self._reactivate_cross_day_cleanup(
                state, reason='LATE_ORDER', contract_id=order.get('contract_id'),
            )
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
            self._reactivate_cross_day_cleanup(
                state, reason='LATE_TRADE', contract_id=order.get('contract_id'),
            )
            if first_trade:
                self.journal.event('CROSS_DAY_LATE_TRADE_REBOUND', {
                    'child_order_id': order['child_order_id'],
                    'contract_id': order['contract_id'],
                    'native_order_id': native_id,
                    'original_trading_day': expiry.get('original_trading_day'),
                    'expired_on_day': expiry.get('expired_on_day'),
                })
        elif fact_kind == 'BROKER_PRESENCE':
            already = bool(expiry.get('broker_presence_observed'))
            expiry['broker_presence_observed'] = True
            expiry['broker_presence_source'] = source
            if (
                source in {'MAIN_ORDER', 'PROBE_ORDER'}
                and order.get('broker_state') in {None, 'NOT_SEEN', 'ALIVE'}
                and not order.get('terminal_confirmed')
            ):
                expiry['superseded_by_broker_presence'] = True
                if order.get('cancel_status') == 'NOT_NEEDED':
                    order['cancel_status'] = expiry.get('prior_cancel_status')
                    expiry['cancel_status_restored'] = True
            self._reactivate_cross_day_cleanup(
                state, reason='LATE_BROKER_PRESENCE', contract_id=order.get('contract_id'),
            )
            if not already:
                self.journal.event('CROSS_DAY_LOCAL_EXPIRY_BROKER_PRESENCE', {
                    'child_order_id': order['child_order_id'],
                    'contract_id': order['contract_id'],
                    'native_order_id': native_id,
                    'source': source,
                    'original_trading_day': expiry.get('original_trading_day'),
                    'expired_on_day': expiry.get('expired_on_day'),
                })

    def record_broker_presence(self, state, observations, *, frame):
        """Persist positive broker existence evidence into the current boot Journal."""
        standalone = self._is_standalone()
        for obs in observations or ():
            child_id = obs['child_order_id']
            order = state['orders'].get(child_id)
            if order is None:
                if standalone:
                    continue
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
                if standalone:
                    continue
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Broker presence contradicts prior negative reconciliation ({order["contract_id"]} {child_id} -> {native_id})',
                )
            existing = order.get('broker_presence_observed')
            if isinstance(existing, dict):
                if existing.get('native_order_id') not in {None, native_id}:
                    if standalone:
                        continue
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
            self._supersede_cross_day_local_expiry(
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
        standalone = self._is_standalone()
        order = state['orders'].get(child_id)
        if order is None:
            if standalone:
                return
            raise TraderError('E_DSV_NATIVE_ID', 'Negative reconciliation references an unknown child')
        if frame.get('broker_order_snapshot_complete') is not True:
            if standalone:
                return
            raise TraderError('E_DSV_ROUND', 'Negative reconciliation requires a complete broker order snapshot')
        frame_day = frame.get('trading_day', state['trading_day'])
        if frame_day != order['native_trading_day'] and not standalone:
            raise TraderError('E_DSV_SCOPE', 'Negative reconciliation requires a broker snapshot on the original order day')
        if order.get('broker_presence_observed') and not standalone:
            raise TraderError(
                'E_DSV_NATIVE_FACT',
                'Negative reconciliation is forbidden after broker presence was observed for this child',
            )
        if (order['send_state'] not in {'UNKNOWN', 'CALL_RETURNED'}
                or order.get('native_id') is not None
                or order['filled_qty'] or order['terminal_confirmed']
                or order.get('broker_state') not in {None, 'NOT_SEEN'}):
            if standalone:
                return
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
            if execution_resolved(order):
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
            if position['owned'] == 0 and all(execution_resolved(o) for o in self.child_orders(state, position)):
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

    def accept_native(self, state, facts):
        standalone = self._is_standalone()
        for fact in facts:
            child_id = fact['child_order_id']
            order = state['orders'].get(child_id)
            if order is None:
                if standalone:
                    continue
                raise TraderError('E_DSV_NATIVE_ID', 'Native update lacks a prepared child')
            order_day = order['native_trading_day']
            if fact.get('trading_day', state['trading_day']) != order_day and not standalone:
                raise TraderError('E_DSV_SCOPE', 'Native update must identify its original order day')
            if any(key in fact and fact[key] != order[key] for key in ('contract_id', 'direction', 'native_offset')):
                if standalone:
                    continue
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Native contract, side or offset differs from the child ({order["contract_id"]} {child_id})',
                )
            if fact['kind'] == 'LOCAL_ORDER':
                local = _native_id(fact['native_order_id'])
                if (order['send_state'] not in {'CALL_RETURNED', 'UNKNOWN'} or order['native_id'] is not None
                        or order.get('local_order_id', local) != local):
                    if standalone:
                        continue
                    raise TraderError(
                        'E_DSV_NATIVE_FACT',
                        f'Local SDK order must match the original returned or unknown send ({order["contract_id"]} {child_id}: {local})',
                    )
                order['local_order_id'] = local
                continue
            if standalone and order['send_state'] == 'DEFINITELY_NOT_SENT':
                # Allow late native evidence to re-bind cleanly after short TTL release in Standalone.
                order['send_state'] = 'CALL_RETURNED'
                order.pop('local_send_rejection', None)
            try:
                native_id = _bind_native(order, fact['native_order_id'])
            except TraderError:
                if standalone:
                    continue
                raise
            order.pop('local_order_id', None)
            self._supersede_manual_resolution(
                state,
                order,
                fact_kind=fact['kind'],
                native_id=native_id,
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
                        skew_ns = abs(int(stamp) - int(prior_stamp))
                        # CTP/SimNow OnRtnOrder packets can adjust InsertTime across front/exchange acks.
                        if skew_ns > 60_000_000_000 and not standalone:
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
                self._order_update(order, fact, standalone=standalone)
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
    def _order_update(order, fact, *, standalone: bool = False):
        status = fact['status']
        filled = quantity(fact['filled_qty'])
        if (status not in {'ALIVE', 'FILLED', 'CANCELLED', 'REJECTED'}
                or filled > order['original_qty'] or status == 'FILLED' and filled != order['original_qty']
                or status == 'REJECTED' and filled):
            if standalone:
                if status not in {'ALIVE', 'FILLED', 'CANCELLED', 'REJECTED'}:
                    return
                filled = max(0, min(order['original_qty'], filled))
                if status == 'REJECTED' and filled:
                    status = 'CANCELLED'
                elif status == 'FILLED' and filled != order['original_qty']:
                    status = 'CANCELLED'
            else:
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Invalid native order status or cumulative fill ({order["contract_id"]} {order["child_order_id"]}: {status}/{filled})',
                )
        if order['terminal_confirmed']:
            if status == 'ALIVE' and filled <= order['reported_fill_qty']:
                return
            if order['broker_state'] == 'CANCELLED' and status in {'CANCELLED', 'FILLED'} and filled > order['reported_fill_qty']:
                order.update(broker_state=status, reported_fill_qty=filled)
                if not standalone:
                    order['terminal_conflict'] = True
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
                if standalone:
                    order.update(
                        broker_state=status,
                        reported_fill_qty=max(int(order['reported_fill_qty'] or 0), filled),
                    )
                    return
                raise TraderError(
                    'E_DSV_NATIVE_FACT',
                    f'Conflicting terminal order evidence ({order["contract_id"]} {order.get("native_id") or order["child_order_id"]}: '
                    f'{order["broker_state"]}/{order["reported_fill_qty"]} -> {status}/{filled})',
                )
            return
        if status == 'ALIVE' and filled < max(order['filled_qty'], order['reported_fill_qty'] or 0):
            return
        if status != 'ALIVE' and filled < max(order['filled_qty'], order['reported_fill_qty'] or 0):
            if standalone:
                filled = max(order['filled_qty'], order['reported_fill_qty'] or 0)
            else:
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
        standalone = self._is_standalone()
        trade_id = _native_id(fact['native_trade_id'])
        qty = quantity(fact['quantity'], positive=True)
        price = price_value(fact['price'])
        if price is None:
            if standalone:
                return
            raise TraderError('E_DSV_NATIVE_FACT', 'A fill needs a positive native price')
        order_day = order['native_trading_day']
        fill_day = fact.get('fill_day', order_day)
        if not order_day <= fill_day <= state['trading_day']:
            if standalone:
                fill_day = state['trading_day']
            else:
                raise TraderError('E_DSV_SCOPE', 'Fill day is outside its order and observed cabinet days')
        if order_day != state['trading_day'] and 'fill_day' not in fact:
            if standalone:
                fill_day = state['trading_day']
            else:
                raise TraderError('E_DSV_SCOPE', 'Late trade requires the original fill day')
        if 'source_time_ns' in fact and 'native_order_time_ns' in order:
            skew_limit_ns = 5_000_000_000 if order_day == fill_day else 0
            anchor_time_ns = int(order['native_order_time_ns'])
            adjusted_time_ns = int(order.get('native_order_adjusted_time_ns', anchor_time_ns))
            # Match sdk_adapter's latest accepted OnRtnOrder timestamp when CTP/SimNow
            # adjusted InsertTime earlier within the 60s NATIVE_ORDER_CLOCK_SKEW bound.
            effective_order_time_ns = min(anchor_time_ns, adjusted_time_ns) if order_day == fill_day else anchor_time_ns
            if int(fact['source_time_ns']) + skew_limit_ns < effective_order_time_ns and not standalone:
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
        if fill_day != order_day and separated and order['effect'] == 'REDUCE' and not standalone:
            raise TraderError('E_DSV_NATIVE_FACT', 'A split-offset child cannot spend lots on a different cabinet day')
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
            if standalone:
                order['filled_qty'] += qty
                self.journal.event('NATIVE_TRADE', fact)
                self._emit_trade_fill(order, native_id, trade_id, qty, fact['price'])
                return
            self._record_detached_late_open(state, row, position, order, qty, fact, fill_day)
            self._reconcile_pending_reduces(state, row, state['retired_positions'][order['position_id']])
            return
        matching = position is not None and position['id'] == order['position_id']
        if order['effect'] == 'REDUCE' and (
                not matching or not self._allocate_reduce(state, position, order, fact, fill_day)):
            if standalone:
                order['filled_qty'] += qty
                if matching and position is not None:
                    position['owned'] = max(0, int(position.get('owned') or 0) - qty)
                    position['consecutive_exit_rejections'] = 0
                    position.pop('exit_manual_takeover', None)
                self.journal.event('NATIVE_TRADE', fact)
                self._emit_trade_fill(
                    order, native_id, trade_id, qty, fact['price'],
                    owned_after=None if position is None else position.get('owned'),
                )
                return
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
