"""Position protection maintenance, timed/scheduled close, and session transition mixin (M03).

Mixed into ``DsvSession``; retains zero standalone owner or SQLite writer authority.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from online_trader.contracts.codec import content_hash
from online_trader.domain.values import decimal_text
from online_trader.dsv_core.business_statistics import reduce_stops
from online_trader.dsv_core.price_rules import scheduled_close_mode
from online_trader.dsv_core.transition import price_value, protect
from online_trader.dsv_runtime.controller import tighten_target
from online_trader.dsv_runtime.controller_convergence import active_startup_disposals
from online_trader.dsv_runtime.execution_planner import SymbolExecution
from online_trader.dsv_runtime.order_risk import execution_resolved
from online_trader.errors import TraderError
from online_trader.scheduling.clock import NS_PER_SECOND
from online_trader.strategy.entry import is_night_session


def _utc(value):
    if type(value) is not str or not value.endswith('Z'):
        raise TraderError('E_DSV_ROUND', 'Expected an explicit UTC timestamp ending in Z')
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise TraderError('E_DSV_ROUND', 'Invalid UTC timestamp') from error
    if parsed.utcoffset() != timedelta(0):
        raise TraderError('E_DSV_ROUND', 'Expected a UTC timestamp')
    return parsed


def _initial_symbol():
    return {'position': None, 'last_signal_bar': None, 'last_order_ms': None, 'target_count': 0,
            'net_loss': '0', 'day_stop': False, 'last_stop': None, 'tick': None, 'tick_session': None,
            'night_reference': None, 'night_had_open_fill': False,
            'continuation_attempted': False, 'continuation_stopped': False,
            'stop_streak': 0, 'month_stop': None, 'stop_days': []}


class RunnerProtectionMixin:
    """Position protection, stop cooldown, timed close, and day/session observation methods."""

    def _timed_symbol_execution(self, state, row, market, timing, values) -> SymbolExecution:
        position = row['position']
        if position and position.get('gap_exit') and (
                market['tick'] is None or not self._fresh_after_gap(market, position['gap_exit'])):
            market['allow_new_order'] = False
            market['allow_new_entry'] = False
            market['allow_protective_exit'] = False
        if position:
            if timing.due(position, 'price_context', position['id'], consume=True):
                position['price_context_expired'] = True
            market['price_context_expired'] = position.get('price_context_expired', False)
            mode = position.get('close_mode')
            if seconds := {'AGGR1': 60, 'MARKET': 120}.get(mode):
                age = timing.elapsed(position, 'close_refresh')
                market['close_price_mode'] = mode if age is not None and age <= seconds * NS_PER_SECOND else 'ACTIVE'
        active_exit = position and position['exit_target'] is not None and position['owned'] > position['exit_target']
        reason = None
        if active_exit:
            perm = market.get('market_permission') or {}
            if not market.get('market_session_active') or perm.get('market_phase') in {
                'AUCTION_ORDERING', 'AUCTION_MATCH', 'PRE_OPEN', 'INTRADAY_BREAK', 'HALTED', 'CLOSED',
            }:
                reason = 'EXIT_WAITING_FOR_SESSION'
            elif state.get('clock_recovery_required') and not market.get('allow_protective_exit', False):
                reason = 'EXIT_WAITING_FOR_CLOCK_REVIEW'
            elif (market.get('quote_observation') or {}).get('reason') == 'CLOCK_PROTECTION_WINDOW_EXPIRED':
                reason = 'EXIT_WAITING_FOR_UTC_REFERENCE'
            elif market['tick'] is None or not market.get('allow_protective_exit', market.get('allow_new_order')):
                reason = 'EXIT_WAITING_FOR_PRICE'
        row['exit_wait_reason'] = reason
        self._diag().observe_block(
            ('timed_exit_gate', market['contract_id']),
            active=bool(reason),
            contract_id=market['contract_id'],
            position_id=None if position is None else position.get('id'),
            effect='REDUCE' if reason else None,
            reason=reason,
        )
        if reason:
            values.append({'reason': reason, 'rule_ids': ['D06', 'I02']})
        unresolved = [timer['kind'] for responsibility in (row, row['position']) if responsibility
                      for timer in responsibility.get('timers', {}).values() if timer['phase'] == 'RECOVERY_UNCERTAIN']
        row['timer_recovery_uncertain'] = unresolved
        return SymbolExecution(row, market, timing.sample.utc.timestamp(), timing.sample.monotonic / NS_PER_SECOND)

    def _identify_legacy_timers(self, row, contract, timing):
        if (row.get('last_stop') or {}).get('until') is not None:
            timing.missing_legacy_start(row, 'stop_cooldown', contract, float(self._trade['stop_cooldown_minutes']) * 60)
        position = row['position']
        if position is None:
            return
        identity = position['id']
        timing.missing_legacy_start(position, 'entry_confirm', identity, self._trade['entry_confirm_timeout'], strict=True)
        if position['mode'] == 'PASSIVE':
            timing.missing_legacy_start(position, 'passive_wait', identity, self._trade.get('passive_wait_seconds', '3'))
        if position['mode'] != 'ACTIVE':
            timing.missing_legacy_start(position, 'price_context', identity, 90, strict=True)
        if 'close_request_at' in position:
            timing.missing_legacy_start(position, 'protection_sync', identity, 5)
        if 'close_started' in position:
            timing.missing_legacy_start(position, 'close_span', identity, self._trade['close_before_seconds'])
            timing.missing_legacy_start(position, 'close_refresh', identity, 3)

    def _update_stops(self, row, contract, day, spec, calendar):
        result = reduce_stops(
            contract, day, loss=Decimal(row['net_loss']), stop_streak=row.get('stop_streak', 0),
            continuation_stopped=row.get('continuation_stopped', False), day_stopped=row['day_stop'],
            day_stopped_reason=row.get('day_stop_reason'), history=row.get('stop_days', []),
            month_stop=row.get('month_stop'), calendar=calendar, stop_offset=spec['stop_offset'],
            trade=self._trade | {'month_stop_days': 0})
        # Monthly tracking already ran at the source's earlier phase. The
        # legacy reducer remains unchanged for the not-yet-retired Kernel.
        # Do not overwrite a stop cause that was established before this phase.
        if row['day_stop']:
            result['state']['day_stopped_reason'] = row.get('day_stop_reason')
        stops = result['state']
        row.update(day_stop=stops['day_stopped'], day_stop_reason=stops['day_stopped_reason'],
                   stop_days=stops['stop_days'], month_stop=stops['month_stop'])

    @staticmethod
    def _fresh_after_gap(market, gap):
        native = _utc(market['tick']['native_time'])
        previous = gap['last_native_time']
        return (_utc(market['session_open']) <= native < _utc(market['session_close'])
                and (previous is None or native > _utc(previous)))

    def _expire_prior_day_local_orders(
        self,
        state,
        day: str,
        *,
        active_native_children: set[str] | frozenset[str] = frozenset(),
        present_children: set[str] | frozenset[str] = frozenset(),
    ) -> list[str]:
        """Mark prior-day absent local child orders with explicit local cross-day expiry facts.

        Preserves original ``send_state``, ``broker_state``, ``native_id``, and ``filled_qty``
        instead of fabricating ``DEFINITELY_NOT_SENT`` or broker ``CANCELLED`` facts.
        """
        if not getattr(self, '_standalone_convergence', False):
            return []
        journal = getattr(self, '_journal', None)
        expired: list[str] = []
        for child_id, order in list((state.get('orders') or {}).items()):
            if execution_resolved(order):
                continue
            order_day = order.get('native_trading_day')
            if not isinstance(order_day, str) or not order_day or order_day >= day:
                continue
            if child_id in active_native_children or child_id in present_children:
                continue
            prior_cancel = order.get('cancel_status')
            order['cross_day_local_expiry'] = {
                'original_trading_day': order_day,
                'expired_on_day': day,
                'prior_send_state': order.get('send_state'),
                'prior_broker_state': order.get('broker_state'),
                'prior_cancel_status': prior_cancel,
                'prior_filled_qty': int(order.get('filled_qty') or 0),
                'prior_native_id': order.get('native_id'),
                'superseded_by_native': False,
                'superseded_by_broker_presence': False,
            }
            order.pop('local_order_id', None)
            order.pop('terminal_conflict', None)
            if prior_cancel is not None:
                order['cancel_status'] = 'NOT_NEEDED'
            expired.append(child_id)
            if journal is not None:
                journal.event('CROSS_DAY_ORDER_AUTO_EXPIRED', {
                    'child_order_id': child_id,
                    'contract_id': order.get('contract_id'),
                    'native_id': order.get('native_id'),
                    'filled_qty': int(order.get('filled_qty') or 0),
                    'prior_send_state': order.get('send_state'),
                    'prior_broker_state': order.get('broker_state'),
                    'original_trading_day': order_day,
                    'new_trading_day': day,
                })
        return expired

    def _roll_day(self, state, day, *, expire_prior_orders: bool = True):
        old_day = state.get('trading_day')
        self._mark_unsynchronized(state)
        state['trading_day'] = day
        inferred = state.get('startup_inference')
        recovery = state.get('startup_recovery')
        is_standalone = bool(getattr(self, '_standalone_convergence', False))
        journal = getattr(self, '_journal', None)
        if is_standalone:
            state['cross_day_cleanup'] = {
                'active': True,
                'from_day': old_day,
                'trading_day': day,
                'status': 'ACTIVE',
                'started_at_sequence': int(state.get('sequence') or 0),
                'completed_at_sequence': None,
                'contracts': {},
            }
            if journal is not None:
                journal.event('CROSS_DAY_ROLLOVER_CLEANUP_ACTIVATED', {
                    'from_day': old_day,
                    'trading_day': day,
                })
            if expire_prior_orders:
                self._expire_prior_day_local_orders(state, day)
                state.pop('sync_pending_by_contract', None)
        for contract, row in state['symbols'].items():
            position, last_stop = row['position'], row['last_stop']
            history = row.get('stop_days', [])
            month = row.get('month_stop')
            reviews = {} if is_standalone else {key: row[key] for key in ('detached_positions', 'native_conflicts') if row.get(key)}
            if 'expiry_days_checked' in row:
                reviews['expiry_days_checked'] = row['expiry_days_checked']
            if cooldown := row.get('timers', {}).get('stop_cooldown'):
                reviews['timers'] = {'stop_cooldown': cooldown}
            prev_rec = recovery.get(contract) if isinstance(recovery, dict) else None
            if isinstance(prev_rec, dict) and (
                active_startup_disposals(prev_rec, 'MANUAL_CLOSE')
                or active_startup_disposals(prev_rec, 'AUTHORIZE_CONVERGENCE')
            ):
                if journal is not None:
                    journal.event('STARTUP_DISPOSAL_EXPIRED_ON_ROLL_DAY', {
                        'contract_id': contract,
                        'trading_day': day,
                    })
            has_unresolved_strategy_orders = any(
                o.get('contract_id') == contract
                and not o.get('convergence_order')
                and not execution_resolved(o)
                for o in (state.get('orders') or {}).values()
            )
            has_position_conflicts = bool(row.get('detached_positions') or row.get('native_conflicts'))
            if (
                is_standalone
                and position is not None
                and (True if is_standalone else (not has_unresolved_strategy_orders and not has_position_conflicts))
            ):
                if journal is not None:
                    journal.event('CROSS_DAY_RESIDUAL_POSITION_RESET', {
                        'contract_id': contract,
                        'prior_position_id': position.get('id'),
                        'prior_direction': position.get('direction'),
                        'prior_owned': position.get('owned'),
                        'trading_day': day,
                    })
                position = None
            row.clear()
            row.update(_initial_symbol(), position=position, last_stop=last_stop, month_stop=month, stop_days=history, **reviews)
            if position is not None:
                position.update(entry_stopped=True, preserve_open_on_stop=False)
                for key in ('close_started', 'close_refresh', 'close_mode'):
                    position.pop(key, None)
                if is_standalone and int(position.get('owned') or 0) > 0 and position.get('exit_target') != 0:
                    tighten_target(position, 0)
                    position['target_reason'] = 'CROSS_DAY_RESIDUAL_FLATTEN'
                    position['awaiting_start_arm'] = True
                if isinstance(recovery, dict):
                    base_rec = dict(prev_rec) if isinstance(prev_rec, dict) else {}
                    base_rec.pop('authorized_convergence_to_zero', None)
                    base_rec.pop('manual_close_request', None)
                    base_rec.update({
                        'contract_id': contract,
                        'trading_day': day,
                        'status': 'EVIDENCE_PENDING',
                        'lifecycle_state': 'ACTIVE_IN_BOOT',
                        'reason': 'CROSS_DAY_RESIDUAL_FLATTEN',
                        'pending_reasons': ['CROSS_DAY_RESIDUAL_FLATTEN'],
                        'unconfirmed_trade_count': 0,
                        'unconfirmed_trades': [],
                        'evidence_complete': False,
                        'fact_signature': None,
                        'locked_by_boot': True,
                        'last_refresh_seq': int(state.get('startup_recovery_refresh_seq') or 0),
                        'authorized_convergence_requests': {},
                        'manual_close_requests': {},
                        'recovery_deferred_by_disposal': False,
                    })
                    recovery[contract] = base_rec
            else:
                if isinstance(inferred, dict):
                    inferred.pop(contract, None)
                if isinstance(recovery, dict):
                    recovery.pop(contract, None)
        if 'startup_inferred' in state:
            state['startup_inferred'] = bool(state['symbols']) and isinstance(recovery, dict) and all(
                (recovery.get(c) or {}).get('status') in {'PROVED', 'UNPROVED'}
                for c in state['symbols']
            )

    def _observe_market(self, row, market, frame):
        session, opening = frame['session_id'], market['session_open']
        wall = _utc(market.get('wall_reads', {}).get('stale', frame['wall_time']))
        sample = {'wall': wall.isoformat(), 'mono': str(frame['monotonic_ms'])}
        clock = row.get('quote_clock')
        if clock is None or (clock['session'], clock['opening']) != (session, opening):
            clock = {'session': session, 'opening': opening, 'native_time': None, 'anchor': sample}
            if market.get('native_coverage') is True:
                row.update(tick=None, tick_session=None)
        previous = clock.get('previous')
        if previous is not None and not frame.get('market_clock'):
            wall_gap = (wall - datetime.fromisoformat(previous['wall'])).total_seconds()
            mono_gap = (int(sample['mono']) - int(previous['mono'])) / 1000
            if wall_gap < 0 or wall_gap > 300 and 0 < mono_gap < wall_gap * 0.5:
                clock['anchor'] = sample
        clock['previous'] = sample
        row['quote_clock'] = clock
        for tick in market['ticks']:
            identity = tick.get('native_quote_stamp', tick['native_time'])
            if identity != clock.get('quote_identity', clock['native_time']):
                clock.update(native_time=tick['native_time'], quote_identity=identity, anchor=sample)
            if is_night_session(_utc(opening)):
                self._observe_night(row, market, tick)
        if market['ticks']:
            row.update(tick=copy.deepcopy(market['ticks'][-1]), tick_session=session)
        if boundary := market.get('night_boundary'):
            night = row.get('night_reference')
            if (night is None or night['native_time'] != boundary or not _utc(boundary) < _utc(opening)
                    or is_night_session(_utc(opening))):
                if getattr(self, '_standalone_convergence', False):
                    if night is not None and not is_night_session(_utc(opening)):
                        night['complete'] = True
                else:
                    raise TraderError('E_DSV_NIGHT_BOUNDARY', 'Night boundary must match the observed same-day tail')
            else:
                night['complete'] = True

    @staticmethod
    def _observe_night(row, market, tick):
        time = tick['native_time']
        if not _utc(market['session_open']) <= _utc(time) < _utc(market['session_close']):
            return
        last, high, low = (tick.get(key) for key in ('last', 'day_high', 'day_low'))
        if any(price_value(value) is None for value in (last, high, low)):
            return
        if not Decimal(low) <= Decimal(last) <= Decimal(high):
            return
        night = row.get('night_reference')
        if night is None:
            row['night_reference'] = {'native_time': time, 'high': high, 'low': low, 'last': last, 'complete': False}
        elif not night['complete']:
            if _utc(time) >= _utc(night['native_time']):
                night.update(native_time=time, last=last)
            night['high'] = decimal_text(max(Decimal(high), Decimal(night['high'])))
            night['low'] = decimal_text(min(Decimal(low), Decimal(night['low'])))

    def _synchronize_protection_exit(self, state, position, market, frame, spec, *, timing=None, trade=None):
        """Keep the strategy exit pending while preserving the native flat facts."""
        trade = self._trade if trade is None else trade
        reads = market.get('wall_reads', {})
        ext_orders = (market.get('external_active_orders')
                      if market.get('standalone_external_model') else market.get('external_orders'))
        broker_snapshot_usable = market.get('position_known') is not False and (
            bool(market.get('standalone_external_model'))
            or not market['long_qty'] and not market['short_qty'] and not ext_orders
        )
        children = self._controller.child_orders(state, position)
        all_terminal = all(execution_resolved(order) for order in children)
        # _run line 6236 guards the account read for five seconds. The
        # position mismatch (booked side versus native flat) takes the
        # reconciliation branch regardless of POSITION_ACT_GRACE.
        if broker_snapshot_usable and not position['owned'] and all_terminal:
            if timing:
                due = timing.due(position, 'protection_sync', position['id'], consume=True)
            else:
                sync_time = _utc(reads.get('position_sync', frame['wall_time']))
                due = (sync_time - _utc(position['close_request_at'])).total_seconds() >= 5
            if due:
                position.pop('close_request_at')
                return {'reason': 'PROTECTION_EXIT_SYNCHRONIZED', 'rule_ids': ['D08', 'I02']}
        quote_revision = (content_hash([frame['session_id'], market['tick']]) if timing and market['tick'] else None)
        if (market['tick'] is not None and self._in_session(frame, market)
                and (not timing or position.get('protection_request_quote') != quote_revision)):
            # The original may renew the same zero target before its account
            # sync is due. Recheck the trigger for timing without booking or
            # sending another target.
            original_position = position | {'owned': position['entry_filled'], 'exit_target': None}
            _, events = protect(original_position, market['tick'], trade, spec)
            if any(event.get('remaining') == 0 for event in events):
                position['close_request_at'] = reads.get('protection', frame['wall_time'])
                if timing:
                    position['protection_request_quote'] = quote_revision
                    if not (broker_snapshot_usable and not position['owned'] and all_terminal):
                        timing.arm(position, 'protection_sync', position['id'], 5)
        if not position['owned']:
            return {'reason': 'PROTECTION_EXIT_AWAITING_SYNC', 'rule_ids': ['D08', 'I02']}
        return None

    def _record_stop_cooldown(self, row, position, market, frame, timing):
        cooldown = float(self._trade['stop_cooldown_minutes']) * 60
        stop_at = market.get('wall_reads', {}).get('protection', frame['wall_time'])
        until = None
        if self._trade['stop_cooldown_enabled'] and cooldown > 0:
            until = str(_utc(stop_at).timestamp() + cooldown)
            if timing:
                timing.arm(row, 'stop_cooldown', market['contract_id'], cooldown)
        row['last_stop'] = {'direction': position['direction'], 'theory': position['theory'], 'until': until}

    @staticmethod
    def _has_current_day_night_open_fill(position, market, trading_day):
        in_night_session = is_night_session(_utc(market['session_open']))
        fills = position.get('fills') or ()
        open_fills = [fill for fill in fills if fill.get('effect') == 'OPEN']
        if open_fills:
            for fill in open_fills:
                if trading_day is not None and fill.get('trading_day') != trading_day:
                    continue
                stamp = fill.get('source_time_ns')
                if stamp is None or isinstance(stamp, bool):
                    continue
                try:
                    ns = int(stamp)
                except (TypeError, ValueError):
                    continue
                if ns <= 0:
                    continue
                sec, rem = divmod(ns, 1_000_000_000)
                fill_utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
                    seconds=sec, microseconds=rem // 1000
                )
                if is_night_session(fill_utc):
                    return True
            return False
        if not in_night_session:
            return False
        if not position.get('entry_filled'):
            return False
        if trading_day is not None and position.get('open_day') != trading_day:
            return False
        return True

    def _maintain_position(self, row, position, market, frame, spec, *, timing=None, trade=None, trading_day=None):
        trade = self._trade if trade is None else trade
        if not row.get('night_had_open_fill') and self._has_current_day_night_open_fill(position, market, trading_day):
            row['night_had_open_fill'] = True
        if timing and position['owned']:
            close = self._timed_close(row, position, market, frame, timing)
            if close is not None:
                return [close]
        elif not timing and market['tick'] is not None and position['owned'] and self._in_session(frame, market):
            close = self._scheduled_close(row, position, market, frame)
            if close is not None:
                return [close]
        pre_exempt_slip = bool(position.get('entry_slip_checked') and 'entry_slip_checked_qty' not in position)
        if (position['entry_filled'] and not pre_exempt_slip and not position.get('entry_slip_aborted')
                and position['entry_filled'] > int(position.get('entry_slip_checked_qty', 0))):
            position['entry_slip_checked'] = True
            position['entry_slip_checked_qty'] = int(position['entry_filled'])
            if self._trade['entry_slip_abort'] and position['exit_target'] != 0:
                actual = float(position['entry_notional']) / position['entry_filled']
                theory = float(position['theory'])
                slip = actual - theory if position['direction'] == 'LONG' else theory - actual
                cap = max(2.0, float(position['stop']) * float(self._trade['entry_slip_abort_ratio']))
                if slip > cap:
                    position['entry_slip_aborted'] = True
                    tighten_target(position, 0)
                    position['rollback_exit'] = {'reason': 'ADVERSE_SLIPPAGE', 'at': frame['wall_time'],
                                                 'price': None, 'slip': str(slip)}
                    row['net_loss'] = decimal_text(Decimal(row['net_loss']) + Decimal(str(slip)))
                    if self._trade['entry_slip_abort_stop_day']:
                        row.update(day_stop=True, day_stop_reason='ADVERSE_SLIPPAGE')
                    return [{'reason': 'ADVERSE_SLIPPAGE', 'remaining': 0, 'slip': str(slip), 'rule_ids': ['D04', 'D08']}]
        if position.get('gap_exit'):
            return [{'reason': 'DATA_GAP_EXIT_PENDING', 'remaining': 0, 'rule_ids': ['D10', 'I01']}]
        if self._stale_position(row, position, market, frame, timing=timing):
            clock = row['quote_clock']
            position['gap_exit'] = {'last_native_time': clock['native_time'], 'day_stop': self._trade['stale_close_day_stop']}
            position['rollback_exit'] = {'reason': 'DATA_GAP_EXIT', 'at': frame['wall_time'], 'price': None, 'slip': None}
            tighten_target(position, 0)
            return [{'reason': 'DATA_GAP_EXIT', 'remaining': 0, 'rule_ids': ['D10', 'I01']}]
        if timing:
            if not position['entry_filled'] and not position['entry_stopped']:
                if timing.due(position, 'entry_confirm', position['id'], consume=True):
                    position['entry_stopped'] = True
                    timing.retire(position, 'passive_wait', 'price_context')
                    return [{'reason': 'ENTRY_CONFIRM_TIMEOUT', 'rule_ids': ['D12']}]
                if (position['mode'] == 'PASSIVE'
                        and not position.get('algo_execution_active')
                        and timing.due(position, 'passive_wait', position['id'], consume=True)):
                    position.update(mode='CAP', context_at=str(timing.sample.utc.timestamp()))
                    position.pop('price_context_expired', None)
                    timing.arm(position, 'price_context', position['id'], 90, strict=True)
            else:
                timing.retire(position, 'entry_confirm', 'passive_wait')
        else:
            now = _utc(market.get('wall_reads', {}).get('pending', frame['wall_time'])).timestamp()
            elapsed = now - float(position['submitted_at'])
            if not position['entry_stopped'] and not position['entry_filled'] and elapsed > self._trade['entry_confirm_timeout']:
                position['entry_stopped'] = True
                return [{'reason': 'ENTRY_CONFIRM_TIMEOUT', 'rule_ids': ['D12']}]
            if (position['mode'] == 'PASSIVE'
                    and not position.get('algo_execution_active')
                    and not position['entry_filled']
                    and elapsed >= float(self._trade.get('passive_wait_seconds', '3'))):
                position.update(mode='CAP', context_at=str(now))
        if market['tick'] is None or not self._in_session(frame, market):
            return [{'reason': 'POSITION_WAITING_FOR_MARKET', 'rule_ids': ['D06']}]
        previous_target = position['exit_target']
        position, results = protect(position, market['tick'], trade, spec)
        row['position'] = position
        if position['exit_target'] != previous_target:
            position.pop('manual_close_mode', None)
            position.pop('manual_close_started_at', None)
            position.pop('exit_manual_takeover', None)
            position['exit_revision'] = position.get('exit_revision', 0) + 1
            position['target_revision'] = position.get('target_revision', 1) + 1
            position['consecutive_exit_rejections'] = 0
        for result in results:
            reason = result['reason']
            if 'remaining' in result:
                position['entry_stopped'] = True
            if reason == 'PROTECTION_ACTIVATED' and trade['protect_stop_day']:
                row['day_stop'] = True
            if reason == 'TRAILING_STOP' and trade['stop_day_on_trailing']:
                row['day_stop'] = True
            if reason == 'STOP_LOSS':
                row['stop_streak'] = row.get('stop_streak', 0) + 1
                if position.get('entry_kind') == 'CONTINUATION_ENTRY' and trade['cont_stop_day_stop']:
                    row.update(continuation_stopped=True, day_stop=True)
                self._record_stop_cooldown(row, position, market, frame, timing)
            if result.get('remaining') == 0:
                reference, nominal_move = market['tick']['last'], result['move']
                if reason == 'PROTECTED_FLOOR':
                    # DSV _run 7733-7735 books this exit at the protection line,
                    # not the quote that may have jumped through it. Keep source
                    # float operation order; native fills and prices are untouched.
                    theory = float(position['theory'])
                    distance = float(position['profit']) * (float(trade['protect_keep_ratio']) or 0.5)
                    level = theory + distance if position['direction'] == 'LONG' else theory - distance
                    reference = decimal_text(Decimal(str(level)))
                    nominal_move = str(level - theory if position['direction'] == 'LONG' else theory - level)
                result.update(nominal_reference_price=reference, nominal_move=nominal_move)
                position['rollback_exit'] = {'reason': reason,
                                             'at': market.get('wall_reads', {}).get('protection', frame['wall_time']),
                                             'price': reference, 'slip': None}
                position['close_request_at'] = position['rollback_exit']['at']
                if timing:
                    position['protection_request_quote'] = content_hash([frame['session_id'], market['tick']])
                    timing.arm(position, 'protection_sync', position['id'], 5)
                if reason in {'TAKE_PROFIT', 'TRAILING_STOP', 'PROTECTED_FLOOR'}:
                    row['stop_streak'] = 0
                loss = (Decimal(position['stop']) if reason == 'STOP_LOSS' else
                        -Decimal(position['profit']) if reason == 'TAKE_PROFIT' else -Decimal(nominal_move))
                row['net_loss'] = decimal_text(Decimal(row['net_loss']) + loss)
                # Frozen _run 7825-7830: ordinary take-profit, not trailing
                # or the 80% floor; do not overwrite an existing day-stop cause.
                if (reason == 'TAKE_PROFIT' and self._trade.get('stop_day_on_profit', True)
                        and not row['day_stop']):
                    row.update(day_stop=True, day_stop_reason='止盈触发')
        return [result | {'rule_ids': ['D08', 'D09', 'D10']} for result in results] or [
            {'reason': 'POSITION_OR_ENTRY_PENDING', 'rule_ids': ['D08', 'D12']}]

    def _stale_position(self, row, position, market, frame, *, timing=None):
        limit = Decimal(self._trade['stale_force_close_seconds'])
        if not position['owned'] or not limit or not self._in_session(frame, market) or position['exit_target'] == 0:
            return False
        clock = row['quote_clock']
        anchor = clock['anchor']
        start = _utc(market['session_open'])
        if timing:
            quote = market.get('quote_observation') or {}
            silence = quote.get('silence_ns')
            if not clock.get('native_time'):
                silence = str(timing.sample.monotonic - int(anchor['mono']) * 1_000_000)
            return (timing.sample.utc - start).total_seconds() > 60 and (
                silence is not None and Decimal(silence) > limit * NS_PER_SECOND)
        anchor_time = datetime.fromisoformat(anchor['wall'])
        elapsed = Decimal(int(frame['monotonic_ms']) - int(anchor['mono'])) / 1000
        if frame.get('market_clock'):
            # A frozen feed cannot advance exchange time. Measure silence since
            # the last distinct quote using the local monotonic counter.
            warmup_left = (start + timedelta(seconds=60) - anchor_time).total_seconds()
            return elapsed > warmup_left and elapsed > limit
        wall = datetime.fromisoformat(clock['previous']['wall'])
        quiet = (wall - max(start, anchor_time)).total_seconds()
        return (wall - start).total_seconds() > 60 and quiet > limit and elapsed > limit

    def _timed_close(self, row, position, market, frame, timing):
        """Latch a single session exit, including a trusted crossing with no price."""
        close = position.get('calendar_exit')
        tick = market['tick']
        sample = timing.sample
        window = self._trade['close_before_seconds']
        first = close is None
        if first:
            if not getattr(self, '_standalone_convergence', False):
                reason = frame['clock_health'].get('reason')
                if market.get('calendar_clock_unverified') or (
                        reason and reason != 'OWNER_SCHEDULING_GAP'):
                    return None
            end = market.get('liquidation_at')
            source = (market.get('quote_observation') or {}).get('age_quality')
            moments = [sample.utc]
            if tick is not None and source == 'VALID':
                moments.append(_utc(tick['native_time']))
            due = end is not None and any(0 < (_utc(end) - at).total_seconds() <= window for at in moments)
            session_id = market.get('calendar_session_id')
            is_night = is_night_session(_utc(market['session_open']))
            missed = False
            if not due:
                prior = market.get('prior_liquidation')
                created = timing.get(position, 'entry_confirm')
                if (not window or not prior or not created or created['start_utc'] is None
                        or _utc(prior['close_utc']) <= _utc(created['start_utc'])):
                    return None
                end, session_id = prior['close_utc'], prior['session_id']
                is_night = is_night_session(_utc(prior['open_utc']))
                missed = True
            identity = content_hash([self._scope['account_key'], self._scope['configuration_id'],
                                     market['contract_id'], frame['trading_day'], session_id, 'SESSION_CLOSE'])
            seen = row.setdefault('calendar_exit_ids', {})
            if session_id in seen:
                return None
            seen[session_id] = identity
            close = {'id': identity, 'session_id': session_id, 'end_utc': end, 'registered_at_utc': sample.now_utc,
                     'missed_window': missed}
            position['calendar_exit'] = close
            last = None if tick is None or missed else price_value(tick.get('last'))
            had_prior_exit = 'rollback_exit' in position
            if not had_prior_exit:
                position['rollback_exit'] = {'reason': 'SESSION_CLOSE', 'at': sample.now_utc,
                                             'price': None if last is None else tick['last'], 'slip': None}
                if last is not None:
                    movement = Decimal(str(last)) - Decimal(position['theory'])
                    if position['direction'] == 'SHORT':
                        movement = -movement
                    row['net_loss'] = decimal_text(Decimal(row['net_loss']) - movement)
            close['nominal_price_status'] = 'UNDETERMINED' if last is None else 'BOOKED'
            if is_night and row.get('night_reference'):
                row['night_reference']['fallback'] = position['direction']
            timing.arm(position, 'close_span', position['id'], window)
            timing.events.append({'result': 'MISSED_CALENDAR_EVENT' if missed else 'CALENDAR_EXIT_LATCHED',
                                  'calendar_event_id': identity, 'contract_id': market['contract_id'],
                                  'end_utc': end, 'handled_utc': sample.now_utc})
            position['close_started'] = str(sample.utc.timestamp())  # Existing rollback display.
        refresh = first
        if not first and self._in_session(frame, market):
            checks = position.get('close_native_checks', 0)
            if checks and not frame['clock_health'].get('reason'):
                # The source gives its position reconciliation up to six
                # actual SDK pumps before returning to the outer loop.
                position['close_native_checks'] = checks - 1
            else:
                refresh = timing.due(position, 'close_refresh', position['id'], consume=True)
        mode_escalated = False
        if refresh:
            elapsed = timing.elapsed(position, 'close_span')
            if elapsed is not None:
                span_remaining_ms = window * 1000 - elapsed // 1_000_000
                if close and close.get('end_utc') and not close.get('missed_window'):
                    end_remaining_ms = max(0, int((_utc(close['end_utc']) - sample.utc).total_seconds() * 1000))
                    remaining_ms = min(span_remaining_ms, end_remaining_ms)
                else:
                    remaining_ms = span_remaining_ms
                new_mode = scheduled_close_mode(remaining_ms)
                if new_mode != position.get('close_mode'):
                    mode_escalated = True
                position['close_mode'] = new_mode
            timing.arm(position, 'close_refresh', position['id'], 3)
            position['close_refresh'] = str(sample.utc.timestamp())
            position['close_native_checks'] = 6 if tick is not None and self._in_session(frame, market) else 0
        tighten_target(position, 0, new_request=first or mode_escalated)
        result = {'reason': 'SCHEDULED_CLOSE' if first else 'SCHEDULED_CLOSE_PENDING',
                  'price_mode': position.get('close_mode'), 'rule_ids': ['D06', 'D11']}
        if refresh:
            result['remaining'] = 0
        return result

    def _scheduled_close(self, row, position, market, frame):
        end = market.get('liquidation_at')
        if end is None or (position['exit_target'] == 0 and 'close_started' not in position):
            return None
        end = _utc(end)
        wall = _utc(market.get('wall_reads', {}).get('close', frame['wall_time']))
        native = _utc(market['tick']['native_time'])
        window = self._trade['close_before_seconds']
        if not any(0 < (end - moment).total_seconds() <= window for moment in (wall, native)):
            return None
        now = wall.timestamp()
        first = 'close_started' not in position
        if first:
            position['close_started'] = str(now)
            position['rollback_exit'] = {'reason': 'SESSION_CLOSE',
                                         'at': market.get('wall_reads', {}).get('close', frame['wall_time']),
                                         'price': market['tick']['last'], 'slip': None}
            if is_night_session(_utc(market['session_open'])) and row.get('night_reference'):
                row['night_reference']['fallback'] = position['direction']
        if first or now - float(position['close_refresh']) >= 3:
            remaining_ms = window * 1000 - int((now - float(position['close_started'])) * 1000)
            position.update(close_mode=scheduled_close_mode(remaining_ms), close_refresh=str(now))
        tighten_target(position, 0)
        if first:
            last = price_value(market['tick'].get('last'))
            if last is not None:
                movement = Decimal(str(last)) - Decimal(position['theory'])
                if position['direction'] == 'SHORT':
                    movement = -movement
                row['net_loss'] = decimal_text(Decimal(row['net_loss']) - movement)
        return {'reason': 'SCHEDULED_CLOSE' if first else 'SCHEDULED_CLOSE_PENDING',
                'remaining': 0, 'price_mode': position['close_mode'], 'rule_ids': ['D06', 'D11']}
