"""Operator command execution, manual cancel, and parameter-save validation mixin (M03).

Mixed into ``DsvSession``; retains zero standalone owner or SQLite writer authority.
"""

from __future__ import annotations

import logging

from online_trader.configuration.dsv import DsvProfile, MAX_SYMBOLS
from online_trader.domain.values import identifier, quantity
from online_trader.dsv_runtime.controller import tighten_target
from online_trader.dsv_runtime.controller_convergence import disposal_authorized_sides, sync_startup_disposal_state
from online_trader.dsv_runtime.order_risk import CANCEL_RETRY_INTERVAL_SECONDS, execution_resolved
from online_trader.dsv_runtime.runner_protection import _initial_symbol, _utc
from online_trader.errors import TraderError
from online_trader.scheduling.clock import NS_PER_SECOND


class RunnerCommandsMixin:
    """Operator command dispatch, manual cancellation, and live parameter-save checks."""

    def check_parameter_save(self, command):
        """Validate a live parameter save against committed state without changing it.

        Returns the candidate profile, or ``None`` when it equals the active profile.
        The caller persists the user configuration before submitting the command.
        """
        self._check_owner()
        try:
            return self._parameter_save_candidate(self._state, command)
        except (KeyError, TypeError) as error:
            raise TraderError('E_DSV_COMMAND', 'Malformed offline command') from error

    def _parameter_save_candidate(self, state, command):
        if not state['synchronized']:
            raise TraderError('E_DSV_SYNC', 'Wait for a synchronized broker frame before saving parameters')
        candidate = DsvProfile.from_record(command['profile'])
        settings = candidate.to_record()['settings']
        previous = self._profile.to_record()['settings']
        old_codes = set(self._symbols)
        new_codes = {item['code'] for item in settings['symbols']}
        if not 1 <= len(settings['symbols']) <= MAX_SYMBOLS:
            raise TraderError('E_DSV_SCOPE', f'监控合约数量必须在 1 到 {MAX_SYMBOLS} 个之间。')
        if not old_codes <= new_codes:
            raise TraderError('E_DSV_SCOPE', '运行中只能保留或新增合约，不能移除已有合约。')
        if settings['schedule'] != previous['schedule'] or any(
            settings['trade'][field] != previous['trade'][field] for field in ('holidays', 'night_session_close')
        ):
            raise TraderError('E_DSV_SCOPE', '交易日历和定时设置需在下次启动时生效。')
        if candidate.content_hash == self._profile.content_hash:
            return None
        existing_unchanged = (
            settings['trade'] == previous['trade']
            and settings['auto_offset'] == previous['auto_offset']
            and [row for row in settings['symbols'] if row['code'] in old_codes] == previous['symbols']
        )
        # Position lifetime rules (protection, timed/stale close, slip abort, cooldown)
        # read the active profile.  Purely appending new contracts keeps every existing
        # contract and account-level protection rule intact; modifying existing rules
        # remains restricted to flat/idle state.
        if not existing_unchanged and self._position_sensitive_activity(state):
            raise TraderError('E_DSV_SCOPE',
                              '存在自有持仓、待核对仓位或未终结委托时不能在运行中修改已有参数；'
                              '请在全部平仓且委托终结后再保存。')
        added_contracts = [row['code'] for row in settings['symbols'] if row['code'] not in old_codes]
        for code in added_contracts:
            has_conv_order = any(
                o.get('contract_id') == code and o.get('convergence_order') and not execution_resolved(o)
                for o in state.get('orders', {}).values()
            )
            has_conv_cancel = any(
                isinstance(rec, dict) and rec.get('contract_id') == code
                for rec in (state.get('convergence_cancels') or {}).values()
            )
            if has_conv_order or has_conv_cancel:
                raise TraderError(
                    'E_SCOPE',
                    f'合约 {code} 存在在途非配置收敛委托或撤单，请等待终结后再新增监控。',
                )
        return candidate

    @staticmethod
    def _position_sensitive_activity(state):
        if any(not execution_resolved(order) for order in state['orders'].values()):
            return True
        return any(row.get('position') is not None or row.get('detached_positions')
                   or row.get('native_conflicts') or row.get('ownership_conflict')
                   for row in state['symbols'].values())

    def command(self, command, *, broker_positions_by_contract=None):
        self._check_owner()
        try:
            if broker_positions_by_contract is not None:
                receipt = self._run(
                    'COMMAND',
                    command,
                    lambda state, cmd: self._operate(
                        state, cmd, broker_positions_by_contract=broker_positions_by_contract,
                    ),
                )
            else:
                receipt = self._run('COMMAND', command, self._operate)
        except (KeyError, TypeError) as error:
            raise TraderError('E_DSV_COMMAND', 'Malformed offline command') from error
        if command.get('action') == 'SAVE_PARAMETERS' and any(
            item.get('reason') == 'DSV_PARAMETERS_SAVED' for item in receipt.get('decisions', ())
        ):
            candidate = DsvProfile.from_record(command['profile'])
            settings = candidate.to_record()['settings']
            self._profile = candidate
            self._trade = settings['trade']
            self._symbols = {item['code']: item for item in settings['symbols']}
        return receipt

    def _command_wall_time(self, state):
        if state.get('time_sample') and state['time_sample'].get('now_utc'):
            return _utc(state['time_sample']['now_utc']).timestamp()
        return getattr(self, '_last_round_wall_time', None)

    def _command_monotonic_seconds(self, state) -> float | None:
        if self._sdk_port is not None:
            sampler = getattr(self._sdk_port, '_clock_sample', None)
            if callable(sampler):
                return sampler().monotonic / NS_PER_SECOND
        if state.get('monotonic_ms') is not None:
            return int(state['monotonic_ms']) / 1000.0
        ts = state.get('time_sample')
        if isinstance(ts, dict) and ts.get('monotonic_ns') is not None:
            return int(ts['monotonic_ns']) / NS_PER_SECOND
        return None

    def _manual_cancel_order(self, order, *, wall_time=None, mono_time=None):
        if execution_resolved(order) or order.get('terminal_conflict'):
            return None, 'CANCEL_UNAVAILABLE'
        elapsed = self._controller._cancel_elapsed_seconds(order, mono_time=mono_time, wall_time=wall_time)
        has_prior_throttle = (
            order.get('cancel_throttled_mono_s') is not None
            or order.get('cancel_requested_at') is not None
        )
        if (
            order.get('cancel_status') is None
            and self._controller._is_cancel_risk_blocked(order)
            and has_prior_throttle
        ):
            if elapsed is None or elapsed < CANCEL_RETRY_INTERVAL_SECONDS:
                return None, 'CANCEL_RETRY_COOLDOWN'
        request = self._controller.cancel(
            order, 'USER_CANCEL', retry_risk_refusal=True, wall_time=wall_time, mono_time=mono_time,
        )
        if request is not None:
            return request, 'USER_CANCEL'
        if order.get('cancel_status') in {'SEND_POSSIBLE', 'CALL_RETURNED', 'UNKNOWN'}:
            if (
                order.get('broker_state') != 'ALIVE'
                or order.get('cancel_status') not in {'CALL_RETURNED', 'UNKNOWN'}
            ):
                return None, 'CANCEL_AWAITING_NATIVE_RESULT'
            if elapsed is None:
                if mono_time is not None and order.get('cancel_throttled_mono_s') is None:
                    order['cancel_throttled_mono_s'] = str(float(mono_time))
                elif wall_time is not None and order.get('cancel_requested_at') is None:
                    order['cancel_requested_at'] = str(float(wall_time))
                return None, 'CANCEL_AWAITING_NATIVE_RESULT'
            if elapsed < CANCEL_RETRY_INTERVAL_SECONDS:
                return None, 'CANCEL_AWAITING_NATIVE_RESULT'
            prior_status = order['cancel_status']
            order['prior_cancel_status'] = prior_status
            order['cancel_status'] = None
            retry = self._controller.cancel(
                order, 'USER_CANCEL', retry_risk_refusal=True, wall_time=wall_time, mono_time=mono_time,
            )
            if retry is None:
                order.pop('prior_cancel_status', None)
                order['cancel_status'] = prior_status
                return None, 'CANCEL_AWAITING_NATIVE_RESULT'
            return retry, 'USER_CANCEL'
        return None, 'CANCEL_UNAVAILABLE'

    def _operate(self, state, command, *, defer_cancels=False, broker_positions_by_contract=None):
        action = command['action']
        if action == 'CLOCK_RECOVER':
            if (not state.get('clock_recovery_required') or not state.get('clock_native_reconciled')
                    or command.get('clock_recovery_id') != state.get('clock_recovery_id')
                    or state['clock_health'].get('continuous_samples', 0) < 2):
                raise TraderError('E_DSV_SDK_CLOCK', 'Review the current clock fault and obtain complete native facts')
            if self._sdk_port is not None:
                self._sdk_port.check_clock_recovery(state)
            prior = state.pop('clock_recovery_required')
            state.pop('clock_recovery_id', None)
            state.pop('clock_native_reconciled', None)
            state['running'] = False
            self._journal.event('CLOCK_RECOVERED', {'reason': prior, 'sample': state['time_sample'],
                                                  'entry_authority': 'DISARMED'})
            return [{'reason': 'CLOCK_RECOVERED', 'rule_ids': ['D06', 'I02']}], []
        if action in {'START', 'STOP'}:
            if action == 'START' and state.get('clock_recovery_required'):
                raise TraderError('E_DSV_SDK_CLOCK', 'Recover the clock explicitly before enabling entries')
            if action == 'START' and state.get('owner_fault_code'):
                raise TraderError('E_DSV_SYNC', 'Reconcile the owner fault before enabling entries')
            if action == 'START' and self._sdk_port is not None:
                self._sdk_port.check_start(state)
            state['running'] = action == 'START'
            if action == 'START':
                recovery = state.get('startup_recovery') or {}
                for cid, row in state['symbols'].items():
                    if row['position'] is not None:
                        row['position'].pop('awaiting_start_arm', None)
                        row['position']['activated_in_boot'] = True
                        if cid in recovery:
                            recovery[cid]['locked_by_boot'] = True
                            recovery[cid]['lifecycle_state'] = 'ACTIVE_IN_BOOT'
                    elif isinstance(recovery.get(cid), dict) and recovery[cid].get('status') in {'PROVED', 'UNPROVED'}:
                        recovery[cid]['locked_by_boot'] = True
                        recovery[cid]['lifecycle_state'] = 'ACTIVE_IN_BOOT'
            effects = []
            if action == 'STOP':
                stop_now = self._command_wall_time(state)
                stop_mono = self._command_monotonic_seconds(state)
                for row in state['symbols'].values():
                    if row['position'] is not None:
                        row['position']['entry_stopped'] = True
                        row['position']['preserve_open_on_stop'] = not self._trade['cancel_on_stop']
                        if not defer_cancels and state['synchronized'] and not row['position']['preserve_open_on_stop']:
                            for order in self._controller.child_orders(state, row['position'], 'OPEN'):
                                request = self._controller.cancel(
                                    order, 'USER_STOP', retry_risk_refusal=True,
                                    wall_time=stop_now, mono_time=stop_mono)
                                if request:
                                    effects.append(request)
                for cid, rec in (state.get('startup_recovery') or {}).items():
                    if isinstance(rec, dict) and isinstance(rec.get('authorized_convergence_to_zero'), dict):
                        auth = rec['authorized_convergence_to_zero']
                        auth['status'] = 'CANCELLED'
                        rec['last_disposal'] = dict(auth)
                        rec['authorized_convergence_to_zero'] = None
                        self._journal.event('STARTUP_DISPOSAL_CANCELLED_ON_STOP', {
                            'contract_id': cid,
                            'command_id': auth.get('command_id'),
                            'side': auth.get('side'),
                        })
            return [{'reason': action, 'rule_ids': ['D14']}], effects
        if action == 'CANCEL':
            if not state['synchronized']:
                raise TraderError('E_DSV_SYNC', 'Wait for a synchronized order and position snapshot before cancelling')
            order = state['orders'].get(command['child_order_id'])
            if order is None:
                raise TraderError('E_DSV_NATIVE_ID', 'Manual cancellation requires an owned child')
            now = self._command_wall_time(state)
            mono_now = self._command_monotonic_seconds(state)
            request, reason = self._manual_cancel_order(order, wall_time=now, mono_time=mono_now)
            decision = {'reason': reason, 'child_order_id': command['child_order_id'],
                        'cancel_status': order['cancel_status'],
                        'cancel_effect_id': request['id'] if request else order.get('cancel_effect_id'),
                        'rule_ids': ['I01', 'I02']}
            if request is not None:
                decision['cancel_seq'] = request.get('cancel_seq')
            return [decision], [request] if request else []
        if action == 'CANCEL_MANY':
            if not state['synchronized']:
                raise TraderError('E_DSV_SYNC', 'Wait for a synchronized order and position snapshot before cancelling')
            children = command['child_order_ids']
            if type(children) is not list or len(children) != len(set(children)):
                raise TraderError('E_DSV_COMMAND', 'Batch cancellation requires unique owned child identities')
            if not children:
                return [{'reason': 'NO_OWNED_ORDERS', 'rule_ids': ['I01', 'I02']}], []
            now = self._command_wall_time(state)
            mono_now = self._command_monotonic_seconds(state)
            effects, decisions = [], []
            for child_id in children:
                order = state['orders'].get(identifier(child_id))
                if order is None:
                    raise TraderError('E_DSV_NATIVE_ID', 'Batch cancellation contains an unowned child')
                request, reason = self._manual_cancel_order(order, wall_time=now, mono_time=mono_now)
                if request:
                    effects.append(request)
                decision = {'reason': reason,
                            'child_order_id': child_id, 'cancel_status': order['cancel_status'],
                            'rule_ids': ['I01', 'I02']}
                if request is not None:
                    decision['cancel_effect_id'] = request['id']
                    decision['cancel_seq'] = request.get('cancel_seq')
                decisions.append(decision)
            return decisions, effects
        if action == 'REDUCE':
            row = state['symbols'].get(command['contract_id'])
            position = row['position'] if row else None
            qty = quantity(command['quantity'], positive=True)
            if position is None or qty > position['owned']:
                raise TraderError('E_DSV_OWNERSHIP', 'Manual reduction exceeds the owned position')
            if (command.get('expected_target_id', position.get('target_id', position['id']))
                    != position.get('target_id', position['id'])
                    or command.get('expected_target_revision', position.get('target_revision', 1))
                    != position.get('target_revision', 1)):
                raise TraderError('E_DSV_OWNERSHIP', 'The strategy target changed before the reduction command')
            if row.get('detached_positions') or row.get('native_conflicts'):
                raise TraderError('E_DSV_OWNERSHIP', 'Late fill from another cycle requires ownership review')
            prior_exit = position['exit_target']
            target = position['owned'] - qty
            if prior_exit is not None:
                target = min(target, prior_exit)
            urgent_auto_exit = (
                position.get('calendar_exit') is not None
                or (prior_exit == 0 and position.get('rollback_exit', {}).get('reason') not in {None, 'MANUAL_EXIT'}))
            tighten_target(position, target, new_request=True)
            position.pop('awaiting_start_arm', None)
            position['activated_in_boot'] = True
            recovery = state.get('startup_recovery') or {}
            if isinstance(recovery.get(command['contract_id']), dict):
                recovery[command['contract_id']]['locked_by_boot'] = True
                recovery[command['contract_id']]['lifecycle_state'] = 'ACTIVE_IN_BOOT'
            position['target_reason'] = 'USER_REDUCE'
            if command.get('price_mode') is not None and not (urgent_auto_exit and command['price_mode'] == '排队价'):
                position['manual_close_mode'] = command['price_mode']
                if state.get('time_sample') and state['time_sample'].get('now_utc'):
                    position['manual_close_started_at'] = str(_utc(state['time_sample']['now_utc']).timestamp())
            if target == 0 and not position.get('rollback_exit'):
                position['rollback_exit'] = {'reason': 'MANUAL_EXIT', 'at': None, 'price': None, 'slip': None}
            return [{'reason': 'USER_REDUCE', 'remaining': target, 'rule_ids': ['I01', 'I02']}], []
        if action in {'REDUCE_ALL', 'FLATTEN_STOP'}:
            current = {row['position']['id']: row['position'] for row in state['symbols'].values()
                       if row['position'] is not None
                       and (action == 'FLATTEN_STOP' or row['position']['owned'])}
            unresolved_orders = any(not execution_resolved(order) for order in state['orders'].values())
            conflicts = any(
                row.get('native_conflicts') or row.get('detached_positions')
                for row in state['symbols'].values()
            )
            if not state['synchronized'] and (
                action == 'REDUCE_ALL' or current or unresolved_orders or conflicts
            ):
                raise TraderError('E_DSV_SYNC', 'A complete broker snapshot is required before flattening owned targets')
            requested = command.get('position_ids')
            if type(requested) is not list or len(requested) != len(set(requested)):
                raise TraderError('E_DSV_COMMAND', 'Flattening requires unique current strategy position identities')
            if set(requested) != set(current):
                raise TraderError('E_DSV_OWNERSHIP', 'The current owned target set changed before flattening')
            expected_revisions = command.get('expected_target_revisions')
            if expected_revisions is not None:
                if (type(expected_revisions) is not dict
                        or {pid: int(current[pid].get('target_revision', 1)) for pid in current}
                        != {pid: int(rev) for pid, rev in expected_revisions.items()}):
                    raise TraderError('E_DSV_OWNERSHIP', 'A strategy target revision changed before bulk reduction')
            if not requested:
                if action == 'FLATTEN_STOP':
                    state['running'] = False
                return [{'reason': 'NO_OWNED_TARGETS', 'rule_ids': ['I01', 'I02']}], []
            decisions, effects = [], []
            state['running'] = False if action == 'FLATTEN_STOP' else state['running']
            started_stamp = (str(_utc(state['time_sample']['now_utc']).timestamp())
                             if state.get('time_sample') and state['time_sample'].get('now_utc') else None)
            recovery = state.get('startup_recovery') or {}
            for position_id in requested:
                position = current[position_id]
                position.pop('awaiting_start_arm', None)
                position['activated_in_boot'] = True
                pos_cid = position.get('contract_id')
                if pos_cid and isinstance(recovery.get(pos_cid), dict):
                    recovery[pos_cid]['locked_by_boot'] = True
                    recovery[pos_cid]['lifecycle_state'] = 'ACTIVE_IN_BOOT'
                urgent_auto_exit = (
                    position.get('calendar_exit') is not None
                    or (position['exit_target'] == 0
                        and position.get('rollback_exit', {}).get('reason') not in {None, 'MANUAL_EXIT'}))
                tighten_target(position, 0, new_request=True)
                position['target_reason'] = 'USER_FLATTEN'
                if command.get('price_mode') is not None and not (urgent_auto_exit and command['price_mode'] == '排队价'):
                    position['manual_close_mode'] = command['price_mode']
                    if started_stamp is not None:
                        position['manual_close_started_at'] = started_stamp
                position.setdefault('rollback_exit', {
                    'reason': 'MANUAL_EXIT', 'at': None, 'price': None, 'slip': None})
                flatten_now = self._command_wall_time(state)
                flatten_mono = self._command_monotonic_seconds(state)
                for order in self._controller.child_orders(state, position, 'OPEN'):
                    if request := self._controller.cancel(
                            order, 'TARGET_REDUCED', retry_risk_refusal=True,
                            wall_time=flatten_now, mono_time=flatten_mono):
                        effects.append(request)
                decisions.append({'reason': 'USER_FLATTEN', 'position_id': position_id,
                                  'remaining': 0, 'rule_ids': ['I01', 'I02']})
            return decisions, effects
        if action == 'RECONCILE':
            if not state['synchronized'] or state.get('sync_pending_by_contract'):
                raise TraderError('E_DSV_SYNC', 'Broker reconciliation is still waiting for a complete native frame')
            if any(row.get('ownership_conflict') or row.get('native_conflicts') or row.get('detached_positions')
                   for row in state['symbols'].values()):
                raise TraderError('E_DSV_OWNERSHIP', 'Resolve native position or late-fill conflicts before clearing fault')
            state['owner_fault_code'] = None
            state['owner_fault_detail'] = None
            if 'startup_recovery_refresh_seq' in state:
                state['startup_recovery_refresh_seq'] = int(state.get('startup_recovery_refresh_seq') or 0) + 1
            return [{'reason': 'BROKER_FACTS_RECONCILED', 'sequence': state['sequence'],
                     'rule_ids': ['I01', 'I02']}], []
        if action == 'REFRESH_STARTUP_EVIDENCE':
            if not state['synchronized'] or state.get('sync_pending_by_contract'):
                raise TraderError('E_DSV_SYNC', '刷新启动证据前需要等待柜台快照同步完成。')
            next_seq = int(state.get('startup_recovery_refresh_seq') or 0) + 1
            state['startup_recovery_refresh_seq'] = next_seq
            self._journal.event('STARTUP_EVIDENCE_REFRESH_REQUESTED', {
                'command_id': command['id'],
                'refresh_seq': next_seq,
                'contract_ids': list(command.get('contract_ids') or sorted(state['symbols'])),
            })
            return [{'reason': 'STARTUP_EVIDENCE_REFRESHED', 'refresh_seq': next_seq,
                     'refresh_requested': True, 'rule_ids': ['I01', 'I02']}], []
        if action == 'DISPOSE_STARTUP_PENDING_POSITION':
            if not state['synchronized'] or state.get('sync_pending_by_contract'):
                raise TraderError('E_DSV_SYNC', '处置待核对持仓前需要完整的柜台同步快照。')
            if state.get('clock_recovery_required') or state.get('owner_fault_code'):
                raise TraderError('E_DSV_SYNC', '请先解决当前时钟或执行器异常后再处置待核对持仓。')
            if command.get('operator_confirmed') is not True:
                raise TraderError('E_DSV_COMMAND', '处置待核对持仓需要操作员明确确认。')
            cid = identifier(command.get('contract_id'))
            if cid not in state['symbols']:
                raise TraderError('E_DSV_SCOPE', f'合约 {cid} 不在当前监控配置中。')
            row = state['symbols'][cid]
            if row.get('position') is not None:
                raise TraderError('E_DSV_OWNERSHIP', f'合约 {cid} 已建立策略持仓，请使用策略持仓平仓入口。')
            if row.get('native_conflicts') or row.get('detached_positions'):
                raise TraderError('E_DSV_OWNERSHIP', f'合约 {cid} 存在原生持仓或延迟成交冲突，暂不可处置。')
            recovery = state.get('startup_recovery') or {}
            rec = recovery.get(cid)
            if not isinstance(rec, dict) or rec.get('status') != 'EVIDENCE_PENDING':
                raise TraderError('E_DSV_OWNERSHIP', f'合约 {cid} 当前不处于启动证据待核对状态。')
            mode = command.get('mode')
            side = command.get('side')
            if mode not in {'MANUAL_CLOSE', 'AUTHORIZE_CONVERGENCE'}:
                raise TraderError('E_DSV_COMMAND', '不支持的待核对持仓处置模式。')
            if side not in {'LONG', 'SHORT', 'BOTH'}:
                raise TraderError('E_DSV_COMMAND', '不支持的待核对持仓处置方向。')
            live_pos = (broker_positions_by_contract or {}).get(cid)
            if not isinstance(live_pos, dict) or not live_pos.get('position_known'):
                raise TraderError('E_DSV_SYNC', f'合约 {cid} 实时柜台持仓尚未确认。')
            live_long = quantity(live_pos.get('long_qty'))
            live_short = quantity(live_pos.get('short_qty'))
            expected_long = quantity(command.get('expected_long_qty'))
            expected_short = quantity(command.get('expected_short_qty'))
            if (live_long, live_short) != (expected_long, expected_short):
                raise TraderError('E_DSV_OWNERSHIP', f'合约 {cid} 柜台实时持仓已变化，请刷新后再确认。')
            if side == 'LONG' and live_long <= 0:
                raise TraderError('E_DSV_OWNERSHIP', f'合约 {cid} 当前无多头实仓可处置。')
            if side == 'SHORT' and live_short <= 0:
                raise TraderError('E_DSV_OWNERSHIP', f'合约 {cid} 当前无空头实仓可处置。')
            if side == 'BOTH' and live_long <= 0 and live_short <= 0:
                raise TraderError('E_DSV_OWNERSHIP', f'合约 {cid} 当前无实仓可处置。')
            sync_startup_disposal_state(state, cid, live_pos)
            req_sides = {'LONG', 'SHORT'} if side == 'BOTH' else {side}
            active_sides = (
                disposal_authorized_sides(rec.get('manual_close_request'))
                | disposal_authorized_sides(rec.get('authorized_convergence_to_zero'))
            )
            active_cmd_ids = {
                auth.get('command_id')
                for auth in (rec.get('manual_close_request'), rec.get('authorized_convergence_to_zero'))
                if isinstance(auth, dict) and auth.get('command_id')
            }
            for order in (state.get('orders') or {}).values():
                if not order.get('convergence_order') or order.get('contract_id') != cid or execution_resolved(order):
                    continue
                if order.get('order_source') == 'MANUAL_PENDING_CLOSE' or (
                    order.get('disposal_command_id') in active_cmd_ids
                ):
                    if order.get('convergence_side') in {'LONG', 'SHORT'}:
                        active_sides.add(order['convergence_side'])
            if req_sides & active_sides:
                raise TraderError('E_DSV_OWNERSHIP', f'合约 {cid} 当前方向已有在途的人工处置授权，请等待终结后再提交。')
            if mode == 'AUTHORIZE_CONVERGENCE':
                max_long = live_long if side in {'LONG', 'BOTH'} else 0
                max_short = live_short if side in {'SHORT', 'BOTH'} else 0
                rec['authorized_convergence_to_zero'] = {
                    'command_id': command['id'],
                    'trading_day': state['trading_day'],
                    'mode': mode,
                    'side': side,
                    'expected_long_qty': live_long,
                    'expected_short_qty': live_short,
                    'max_close_long': max_long,
                    'max_close_short': max_short,
                    'filled_long': 0,
                    'filled_short': 0,
                    'remaining_long': max_long,
                    'remaining_short': max_short,
                    'status': 'PENDING',
                }
            else:
                price_mode = command.get('price_mode')
                if price_mode is not None and price_mode not in {'对手价', '排队价', '最新价'}:
                    raise TraderError('E_DSV_COMMAND', '人工平仓使用了不支持的价格模式。')
                raw_qty = command.get('quantity')
                close_qty = None if raw_qty is None else quantity(raw_qty, positive=True)
                if close_qty is not None:
                    if side == 'BOTH':
                        raise TraderError('E_DSV_COMMAND', '指定手数人工平仓仅支持单边方向。')
                    side_avail = live_long if side == 'LONG' else live_short
                    if close_qty > side_avail:
                        raise TraderError('E_DSV_OWNERSHIP', f'平仓手数 {close_qty} 超过柜台实仓 {side_avail} 手。')
                max_long = (
                    (live_long if close_qty is None else min(live_long, close_qty))
                    if side in {'LONG', 'BOTH'} and live_long > 0 else 0
                )
                max_short = (
                    (live_short if close_qty is None else min(live_short, close_qty))
                    if side in {'SHORT', 'BOTH'} and live_short > 0 else 0
                )
                target_long = max(0, live_long - max_long) if max_long > 0 else None
                target_short = max(0, live_short - max_short) if max_short > 0 else None
                rec['manual_close_request'] = {
                    'command_id': command['id'],
                    'trading_day': state['trading_day'],
                    'mode': mode,
                    'side': side,
                    'expected_long_qty': live_long,
                    'expected_short_qty': live_short,
                    'max_close_long': max_long,
                    'max_close_short': max_short,
                    'filled_long': 0,
                    'filled_short': 0,
                    'remaining_long': max_long,
                    'remaining_short': max_short,
                    'target_long': target_long,
                    'target_short': target_short,
                    'price_mode': price_mode,
                    'status': 'PENDING',
                }
            self._journal.event('STARTUP_PENDING_POSITION_DISPOSED', {
                'command_id': command['id'],
                'contract_id': cid,
                'mode': mode,
                'side': side,
                'expected_long_qty': live_long,
                'expected_short_qty': live_short,
                'max_close_long': max_long,
                'max_close_short': max_short,
                'unconfirmed_trade_count': rec.get('unconfirmed_trade_count', 0),
            })
            return [{
                'reason': 'STARTUP_PENDING_POSITION_DISPOSED',
                'contract_id': cid,
                'mode': mode,
                'side': side,
                'rule_ids': ['I01', 'I02'],
            }], []
        if action == 'RESOLVE_CROSS_DAY_ORDERS':
            resolved = self._controller.resolve_cross_day_manual(
                state,
                child_order_ids=command['child_order_ids'],
                expected_order_days=command['expected_order_days'],
                operator_confirmed=command.get('operator_confirmed') is True,
                command_id=command['id'],
                resolution_note=command.get('resolution_note'),
                broker_positions_by_contract=broker_positions_by_contract,
            )
            return [{
                'reason': 'CROSS_DAY_ORDERS_MANUALLY_RESOLVED',
                'child_order_ids': [item['child_order_id'] for item in resolved],
                'resolved_on_day': state['trading_day'],
                'entry_authority': 'DISARMED',
                'rule_ids': ['I01', 'I02'],
            }], []
        if action == 'SAVE_PARAMETERS':
            candidate = self._parameter_save_candidate(state, command)
            if candidate is None:
                return [{'reason': 'PARAMETERS_UNCHANGED', 'rule_ids': ['D14']}], []
            added_contracts = [
                row['code'] for row in candidate.to_record()['settings']['symbols']
                if row['code'] not in state['symbols']
            ]
            for code in added_contracts:
                state['symbols'][code] = _initial_symbol()
                if 'startup_recovery' in state:
                    state['startup_recovery'][code] = {
                        'contract_id': code,
                        'trading_day': state['trading_day'],
                        'status': 'EVIDENCE_PENDING',
                        'lifecycle_state': 'PENDING_RECOVERY',
                        'reason': 'STARTUP_INFERENCE_PENDING',
                        'pending_reasons': ['STARTUP_INFERENCE_PENDING'],
                        'unconfirmed_trade_count': 0,
                        'unconfirmed_trades': [],
                        'evidence_complete': False,
                        'fact_signature': None,
                        'locked_by_boot': False,
                        'last_refresh_seq': int(state.get('startup_recovery_refresh_seq') or 0),
                        'authorized_convergence_to_zero': None,
                        'manual_close_request': None,
                        'recovery_deferred_by_disposal': False,
                    }
            if added_contracts and 'startup_inferred' in state:
                state['startup_inferred'] = False
            next_revision = str(int(state.get('config_revision') or 1) + 1)
            state['config_revision'] = next_revision
            state['profile_hash'] = candidate.content_hash
            event_payload = {
                'profile_hash': candidate.content_hash,
                'config_revision': next_revision,
            }
            if added_contracts:
                event_payload['added_contracts'] = added_contracts
            self._journal.event('DSV_PARAMETERS_SAVED', event_payload)
            sink = getattr(self._diag(), 'evidence_sink', None)
            if sink is not None and hasattr(sink, 'set_configuration_revision'):
                sink.set_configuration_revision(next_revision)
            self._diag().emit(
                'CONFIG_SAVED',
                level=logging.INFO,
                component='CONFIG',
                priority='HIGH',
                log_to_logger=False,
                configuration_revision=next_revision,
                reason='DSV_PARAMETERS_SAVED',
            )
            return [{'reason': 'DSV_PARAMETERS_SAVED', **event_payload, 'rule_ids': ['D14']}], []
        if action == 'REDUCE_DETACHED':
            row = state['symbols'].get(command['contract_id'])
            identity = identifier(command['position_id'])
            qty = quantity(command['quantity'], positive=True)
            if (not state['synchronized'] or row is None or row.get('native_conflicts') or
                    identity not in row.get('detached_positions', [])):
                raise TraderError('E_DSV_OWNERSHIP', 'A reduction review requires a synchronized, identified detached cycle')
            position = state['retired_positions'][identity]
            if qty > position['owned']:
                raise TraderError('E_DSV_OWNERSHIP', 'Reviewed reduction exceeds the original owned cycle')
            target = min(position.get('reviewed_exit_target', position['owned']), position['owned'] - qty)
            position['reviewed_exit_target'] = target
            tighten_target(position, target, new_request=True)
            return [{'reason': 'USER_REDUCE_DETACHED', 'position_id': identity, 'remaining': target,
                     'rule_ids': ['I01', 'I02']}], []
        raise TraderError('E_DSV_COMMAND', 'Unsupported offline command')
