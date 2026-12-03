"""Replay native batches through one account owner and one fact store."""

import copy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import logging
import sqlite3
from threading import get_ident
import time
from uuid import uuid4

from online_trader.configuration.dsv import DsvProfile, MAX_SYMBOLS
from online_trader.contracts.codec import canonical_bytes, content_hash
from online_trader.domain.values import decimal_text, decimal_value, identifier, quantity
from online_trader.dsv_core.business_statistics import reduce_stops
from online_trader.dsv_core.entry_rules import trigger_prices
from online_trader.dsv_core.month_stop import observe_month_stop
from online_trader.dsv_core.transition import continuation_entry, ordinary_entry, price_value, protect
from online_trader.dsv_core.price_rules import scheduled_close_mode
from online_trader.dsv_runtime.controller import ExplicitOrderController, tighten_target
from online_trader.dsv_runtime.execution_planner import SymbolExecution, plan_execution_round
from online_trader.dsv_runtime.order_risk import CANCEL_RETRY_INTERVAL_SECONDS, execution_resolved
from online_trader.dsv_runtime.market_permissions import infer_offline_market_permission
from online_trader.dsv_runtime.order_diagnostics import OrderDiagnosticTracker
from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
from online_trader.dsv_runtime.runner_protection import RunnerProtectionMixin, _initial_symbol, _utc
from online_trader.dsv_runtime.startup_inference import infer_startup_symbol_state
from online_trader.dsv_runtime.target_execution import contract_pending_summary, effective_position_target
from online_trader.dsv_storage.journal import Journal
from online_trader.dsv_storage.workbench_evidence import WorkbenchEvidence
from online_trader.errors import TraderError
from online_trader.gateway.ports import OnlineSimulationPort
from online_trader.runtime.instance import AccountLock
from online_trader.scheduling.clock import ClockSample, NS_PER_SECOND, TIME_SEMANTICS, delta_ns
from online_trader.scheduling.timers import RoundTimers, due_check
from online_trader.strategy.entry import is_night_session

_CLOCK_READS = {'session', 'opening', 'entry_close', 'quote_age', 'cooldown', 'chase', 'submit',
                'close', 'pending', 'protection', 'pending_start', 'price_context', 'stale', 'opening_observation',
                'position_sync'}
_PRICE_FIELDS = ('last', 'open', 'day_high', 'day_low', 'bid1', 'ask1', 'tick_size', 'lower_limit', 'upper_limit')
_FUNDS_FIELDS = ('available', 'margin_per_lot', 'multiplier', 'equity', 'risk_ratio', 'margin',
                 'frozen_margin', 'pending_margin', 'symbol_margin')
_BUCKETS = ('long_today', 'long_historical', 'short_today', 'short_historical')
_CLOSE_FROZEN_FIELDS = tuple(f'{side}_frozen_{field}' for side in ('long', 'short')
                             for field in ('qty', 'today', 'historical'))

def _validate_close_evidence(market: dict) -> None:
    if 'position_known' in market and type(market['position_known']) is not bool:
        raise TraderError('E_DSV_ROUND', 'Position availability must be an explicit boolean')
    for field in _CLOSE_FROZEN_FIELDS:
        if field in market:
            quantity(market[field])
    orders = market.get('active_close_order_qty', {})
    if not isinstance(orders, dict):
        raise TraderError('E_DSV_ROUND', 'Active close evidence must identify native orders')
    for native_id, remaining_qty in orders.items():
        if not isinstance(native_id, str) or not native_id:
            raise TraderError('E_DSV_ROUND', 'Active close evidence requires a native order ID')
        quantity(remaining_qty)

def _day(value):
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except (TypeError, ValueError):
        pass
    raise TraderError('E_DSV_SCOPE', 'Expected a canonical cabinet trading day')

def initial_state(trading_day, contracts):
    return {'running': False, 'sequence': 0, 'monotonic_ms': None, 'session_id': None,
            'trading_day': trading_day, 'synchronized': True, 'owner_fault_code': None,
            'symbols': {key: _initial_symbol() for key in contracts}, 'orders': {}, 'retired_positions': {}}

class DsvSession(RunnerProtectionMixin):
    """Public synchronous offline runtime. Pass complete scoped snapshots and ordered native changes."""

    def __init__(self, database, *, account_key, provider, trading_day, profile, port, _execution_lock=None,
                 _owner_binding=None, algo_supervisor=None):
        identifier(account_key)
        offline = account_key.startswith('DEV:') and provider == 'OFFLINE' and not isinstance(port, OnlineSimulationPort)
        if not offline:
            from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
            standalone = isinstance(_owner_binding, StandaloneOwnerBinding)
            if standalone:
                _owner_binding.validate()
                if (_owner_binding.account_key, _owner_binding.provider) != (account_key, provider):
                    raise TraderError('E_DSV_SCOPE', 'Standalone binding differs from the DSV session scope')
            if (type(port) is not DsvSdkAdapter
                    or not port.matches_online_scope(account_key, provider,
                                                     owner_mode='STANDALONE' if standalone else 'REPLACEMENT')
                    or standalone and _execution_lock is not _owner_binding.account_lock
                    or not standalone and (type(_execution_lock) is not AccountLock
                                            or not _execution_lock.matches(account_key))):
                raise TraderError('E_DSV_SCOPE', 'The SDK session requires its explicitly bound account, adapter and owner lock')
        if not isinstance(profile, DsvProfile):
            raise TraderError('E_DSV_SCOPE', 'Expected a normalized DSV business profile')
        _day(trading_day)
        self._owner = get_ident()
        self._closed = False
        self._failed = False
        self._busy = False
        self._database = database
        self._workbench_reader = None
        self.runtime_identity = None
        self.round_timing = {}
        self._lock = _execution_lock if _execution_lock is not None else AccountLock(account_key)
        self._owns_lock = _execution_lock is None
        self._sdk_port = port if not offline else None
        self._scope = {'account_key': account_key, 'provider': provider, 'trading_day': trading_day,
                       'configuration_id': profile.content_hash}
        self._owner_binding = _owner_binding
        self._standalone_convergence = isinstance(_owner_binding, StandaloneOwnerBinding)
        if isinstance(_owner_binding, StandaloneOwnerBinding):
            self._scope.update(owner_mode='STANDALONE', runtime_boot_id=_owner_binding.boot_id)
        settings = profile.to_record()['settings']
        self._profile = profile
        self._trade = settings['trade']
        self._symbols = {item['code']: item for item in settings['symbols']}
        initial = initial_state(trading_day, self._symbols)
        try:
            self._journal = Journal(database, self._scope, initial)
            self._state = self._journal.load()
            self._state_digest = None
            if not offline:
                self._bind_online_owner()
            self._state.setdefault('trading_day', trading_day)
            self._state.setdefault('synchronized', True)
            self._state.setdefault('owner_fault_code', None)
            self._state.setdefault('owner_fault_detail', None)
            self._state.setdefault('retired_positions', {})
            if self._standalone_convergence:
                self._state.setdefault('startup_inferred', False)
                self._state.setdefault('startup_inference', {})
                self._state.setdefault('convergence_cancels', {})
                self._state.setdefault('convergence_status', {})
            for row in self._state['symbols'].values():
                position = row['position']
                if position is not None and 'fills' not in position:
                    position.update(open_day=trading_day, legacy_owned=position['owned'], fills=[])
            self._algo_supervisor = algo_supervisor
            self._controller = ExplicitOrderController(
                self._scope, self._journal, port, algo_supervisor=algo_supervisor,
            )
            self._diagnostics = OrderDiagnosticTracker(
                account_key=account_key,
                boot_id=_owner_binding.boot_id if isinstance(_owner_binding, StandaloneOwnerBinding) else None,
            )
        except BaseException:
            if hasattr(self, '_journal'):
                self._journal.close()
            if self._owns_lock:
                self._lock.close()
            raise

    def _bind_online_owner(self):
        grant = self._sdk_port.grant
        if isinstance(self._owner_binding, StandaloneOwnerBinding):
            binding = {'runtime_boot_id': self._owner_binding.boot_id,
                       'grant_id': grant.value['grant_id'], 'grant_hash': grant.content_hash}
            with self._journal.transaction():
                self._journal.event('RUNTIME_BOOT_BOUND', binding)
            return
        binding = {'grant_id': grant.value['grant_id'], 'grant_hash': grant.content_hash}
        with self._journal.transaction():
            existing = self._journal.sdk_scope_grant()
            if existing is None:
                self._journal.event('SDK_SCOPE_BOUND', binding)
            elif existing != binding:
                raise TraderError('E_DSV_SDK_SCOPE', 'Replacement facts already bind a different finite grant')

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.close()

    def _check_owner(self):
        if self._closed or self._owner != get_ident():
            raise TraderError('E_DSV_OWNER', 'The same session owner must drive the fact writer and effects')
        if self._failed:
            raise TraderError('E_DSV_STORE', 'Reopen and reconcile prepared effects after a storage failure')

    def close(self):
        if self._closed:
            return
        if self._owner != get_ident() or self._busy:
            raise TraderError('E_DSV_OWNER', 'The session must close on its owning thread')
        try:
            if self._workbench_reader is not None:
                self._workbench_reader.close()
            self._journal.close()
        finally:
            if self._owns_lock:
                self._lock.close()
            self._closed = True

    def snapshot(self):
        self._check_owner()
        state = copy.deepcopy(self._state)
        state['scope'] = dict(self._scope)
        if identity := getattr(self, 'runtime_identity', None):
            state['runtime_identity'] = identity | {'feed_epoch': state['session_id']}
        for contract, row in state['symbols'].items():
            position = row['position']
            if position is not None:
                position.update(self._controller.position_buckets(state, position, contract))
                row['target_execution'] = self._controller.target_projection(state, row)
            else:
                row['target_execution'] = None
            if detached := row.get('detached_positions'):
                row['detached_owned'] = sum(state['retired_positions'][key]['owned'] for key in detached)
                row['detached_cycles'] = []
                for key in detached:
                    cycle = state['retired_positions'][key]
                    row['detached_cycles'].append({
                        'position_id': key, 'direction': cycle['direction'], 'owned': cycle['owned'],
                        'reviewed_exit_target': cycle.get('reviewed_exit_target'),
                        **self._controller.position_buckets(state, cycle, contract)})
        state.pop('retired_positions', None)
        return state

    def workbench_evidence(self):
        self._check_owner()
        if self._workbench_reader is None:
            self._workbench_reader = WorkbenchEvidence(self._database)
        result = self._workbench_reader.request()
        activity = [dict(row) for row in result['activity']]
        fills = [dict(row) for row in result['fills']]
        for row in activity + fills:
            if order := self._state['orders'].get(row.get('child_order_id')):
                row['contract_id'] = order['contract_id']
                row['direction'] = order['direction']
                row['native_offset'] = order['native_offset']
            if row.get('reason') == 'EXPIRY_ENTRY_BLOCK':
                row['min_days_to_expiry'] = self._trade['min_days_to_expiry']
        return {'history_status': result['history_status'], 'activity': activity, 'fills': fills}

    def record_maintenance_event(self, kind, payload):
        """Record a non-order maintenance lifecycle event in the current boot Journal."""
        self._check_owner()
        try:
            with self._journal.transaction():
                self._journal.event(kind, payload)
        except sqlite3.Error as error:
            self._failed = True
            raise TraderError('E_DSV_STORE', 'Maintenance lifecycle journal write failed') from error

    def command_receipt(self, command_id):
        self._check_owner()
        return self._journal.command_receipt(identifier(command_id))

    def record_runtime_command_receipt(self, command, receipt):
        """Persist the current-boot Runtime correlation after DSV commit."""
        self._check_owner()
        identity = identifier(command['command_id'])
        if receipt.get('command_id') != identity or receipt.get('payload_hash') is None:
            raise TraderError('E_DSV_COMMAND', 'Runtime receipt differs from its original command')
        digest = receipt['payload_hash']
        bundle = {'command': command, 'receipt': receipt}
        try:
            with self._journal.transaction():
                prior = self._journal.runtime_command_receipt(identity, digest)
                if prior is not None:
                    if prior != bundle:
                        raise TraderError('E_DSV_DUPLICATE_CONFLICT', 'Runtime receipt identity changed content')
                    return prior
                self._journal.event('RUNTIME_COMMAND_RECEIPT', bundle)
                self._journal.record_receipt('RUNTIME_COMMAND', identity, digest, bundle)
            return bundle
        except sqlite3.Error as error:
            self._failed = True
            raise TraderError('E_DSV_STORE', 'Runtime command receipt could not be committed') from error

    def runtime_command_receipt(self, command_id):
        self._check_owner()
        return self._journal.runtime_command_receipt(identifier(command_id))

    def verify_scope(self, expected):
        self._check_owner()
        if expected is not None and expected != self._scope:
            raise TraderError('E_DSV_SCOPE', 'The offline owner account or profile changed')

    def verify_day(self, expected):
        self._check_owner()
        if expected is not None and expected != self._state['trading_day']:
            raise TraderError('E_DSV_SCOPE', 'The observed cabinet trading day changed')

    def disconnect(self, reason='FEED_DISCONNECTED', *, disarm=False, fault_code=None, fault_detail=None):
        """Keep the last committed owner state; require a fresh complete round before effects."""
        self._check_owner()
        if self._busy:
            raise TraderError('E_DSV_OWNER', 'Do not reenter the account owner from the order port')
        state = copy.deepcopy(self._state)
        self._mark_unsynchronized(state)
        if disarm:
            state['running'] = False
            for row in state['symbols'].values():
                if position := row['position']:
                    position.update(entry_stopped=True, preserve_open_on_stop=False)
        if fault_code is not None:
            state['owner_fault_code'] = fault_code
            if fault_detail is not None:
                state['owner_fault_detail'] = str(fault_detail)[:240]
        try:
            with self._journal.transaction():
                event_payload = {'reason': reason}
                if disarm:
                    event_payload['entry_authority'] = 'DISARMED'
                if fault_code is not None:
                    event_payload['fault_code'] = fault_code
                if fault_detail is not None:
                    event_payload['fault_detail'] = str(fault_detail)[:240]
                self._journal.event('DISCONNECTED', event_payload)
                self._journal.save(state)
        except sqlite3.Error as error:
            self._failed = True
            raise TraderError('E_DSV_STORE', 'Connection loss could not be recorded; owner requires restart') from error
        self._state = state
        self._state_digest = None
        self._reset_algo_velocity_baselines()
        self._pause_algo_plan_clocks()
        return {'synchronized': False, 'running': state['running'],
                'owner_fault_code': state.get('owner_fault_code'),
                'owner_fault_detail': state.get('owner_fault_detail')}

    def _reset_algo_velocity_baselines(self, contract_id=None):
        supervisor = getattr(self, '_algo_supervisor', None)
        if supervisor is not None and hasattr(supervisor, 'reset_velocity_baselines'):
            supervisor.reset_velocity_baselines(contract_id)

    def _pause_algo_plan_clocks(self):
        supervisor = getattr(self, '_algo_supervisor', None)
        if supervisor is not None and hasattr(supervisor, 'pause_all_plan_clocks'):
            supervisor.pause_all_plan_clocks()

    def set_owner_fault_detail(self, fault_detail):
        """Record human-readable persistent fault detail without resetting sync barrier."""
        self._check_owner()
        text = None if fault_detail is None else str(fault_detail)[:240]
        if self._state.get('owner_fault_detail') == text:
            return
        state = copy.deepcopy(self._state)
        state['owner_fault_detail'] = text
        try:
            with self._journal.transaction():
                self._journal.save(state)
        except sqlite3.Error:
            return
        self._state = state
        self._state_digest = None

    def disable_entries_on_restart(self):
        self._check_owner()
        self.command({'id': 'sdk-startup-stop-' + uuid4().hex, 'action': 'STOP'})

    def clear_scope_expired_for_rollover(self, *, trading_days, calendar_hash, not_after_utc):
        """Enforce expired-scope disarm semantics and clear scope_expired_at on Standalone rollover."""
        self._check_owner()
        if self._busy:
            raise TraderError('E_DSV_OWNER', 'Do not reenter the account owner from the order port')
        state = copy.deepcopy(self._state)
        prior = state.pop('scope_expired_at', None)
        was_running = bool(state.get('running'))
        state['running'] = False
        positions_updated = False
        for row in state['symbols'].values():
            if position := row['position']:
                if not position.get('entry_stopped') or position.get('preserve_open_on_stop'):
                    position.update(entry_stopped=True, preserve_open_on_stop=False)
                    positions_updated = True
        if prior is None and not was_running and not positions_updated:
            return False
        try:
            with self._journal.transaction():
                self._journal.event('OPENING_SCOPE_EXTENDED', {
                    'previous_scope_expired_at': prior,
                    'previous_running': was_running,
                    'trading_days': list(trading_days),
                    'calendar_hash': calendar_hash,
                    'not_after_utc': not_after_utc,
                    'entry_authority': 'DISARMED',
                })
                self._journal.save(state)
        except sqlite3.Error as error:
            self._failed = True
            raise TraderError('E_DSV_STORE', 'Extended scope could not be recorded; owner requires restart') from error
        self._state = state
        self._state_digest = None
        return True

    def disable_entries_for_clock(self):
        self._check_owner()

        def pause(state, command):
            decisions, effects = self._operate(state, command, defer_cancels=True)
            self._journal.event('CLOCK_ENTRIES_PAUSED', {
                'trading_day': state['trading_day'], 'cancel_on_stop': self._trade['cancel_on_stop']})
            return decisions, effects

        return self._run('COMMAND', {'id': 'sdk-clock-stop-' + uuid4().hex, 'action': 'STOP'}, pause)

    def clock_resume_native_safe(self, state, markets):
        if any(not execution_resolved(order) or order.get('terminal_conflict') for order in state['orders'].values()):
            return False
        for code, row in state['symbols'].items():
            market = markets[code]
            if row.get('native_conflicts') or row.get('detached_positions') or market['external_orders']:
                return False
            if row['position'] is not None:
                if not self._controller.proves_position(state, row['position'], market):
                    return False
            elif market['long_qty'] or market['short_qty']:
                return False
        return True

    def resume_entries_for_clock(self):
        self._check_owner()

        def resume(state, command):
            decisions, effects = self._operate(state, command)
            self._journal.event('CLOCK_ENTRIES_RESUMED', {'trading_day': state['trading_day'],
                                                          'sample': state['time_sample']})
            return decisions, effects

        return self._run('COMMAND', {'id': 'sdk-clock-resume-' + uuid4().hex, 'action': 'START'}, resume)

    @staticmethod
    def _mark_unsynchronized(state):
        state['synchronized'] = False
        if 'clock_native_reconciled' in state:
            state['clock_native_reconciled'] = False
        for order in state['orders'].values():
            order.pop('local_order_id', None)
        for row in state['symbols'].values():
            row.update(tick=None, tick_session=None)
            row.pop('quote_clock', None)
            if 'quote_observation' in row:
                row['quote_observation'] = None

    def prepare_shutdown(self):
        """Report unresolved child identities and activated owned lots without issuing commands."""
        self._check_owner()
        orders = [order['child_order_id'] for order in self._state['orders'].values() if not execution_resolved(order)]
        conv_cancels = [
            str(nid) for nid, rec in (self._state.get('convergence_cancels') or {}).items()
            if isinstance(rec, dict) and rec.get('cancel_status') in {'SEND_POSSIBLE', 'CALL_RETURNED', 'UNKNOWN'}
        ]
        conflicts = [
            code for code, row in self._state['symbols'].items()
            if row.get('native_conflicts') or row.get('detached_positions') or row.get('ownership_conflict')
        ]
        positions = {}
        preview_only = []
        for key, row in self._state['symbols'].items():
            pos = row.get('position')
            if pos is None:
                continue
            if pos.get('awaiting_start_arm') and not pos.get('activated_in_boot') and not pos.get('children'):
                preview_only.append(key)
                continue
            if pos.get('owned'):
                positions[key] = pos['owned']
        for contract, row in self._state['symbols'].items():
            if detached := row.get('detached_positions'):
                positions[contract] = positions.get(contract, 0) + sum(
                    self._state['retired_positions'][key]['owned'] for key in detached)
        synchronized = bool(self._state.get('synchronized', False))
        result = {
            'ready': not orders and not conv_cancels and not positions and not conflicts,
            'unresolved_children': orders,
            'owned_lots': positions,
        }
        if preview_only:
            result['preview_only_contracts'] = sorted(preview_only)
        if conv_cancels:
            result['unresolved_convergence_cancels'] = sorted(conv_cancels)
        if conflicts:
            result['allocation_conflicts'] = conflicts
        result['synchronized'] = synchronized
        return result

    def active_timers(self):
        """Snapshot local due checks; already-due checks wait for the next owner round."""
        state = self._state
        paired = state.get('time_sample')
        if paired is None:
            return ()
        last = ClockSample.from_paired_record(paired)
        result = []
        for row in state['symbols'].values():
            position = row['position']
            if position is None:
                continue
            for kind, timer in position.get('timers', {}).items():
                if (kind in {'entry_confirm', 'passive_wait', 'price_context'} and position['entry_stopped']
                        or kind == 'close_refresh' and position.get('close_native_checks', 0)
                        or kind == 'close_span' or timer['phase'] != 'ACTIVE'
                        or timer['clock_epoch'] != last.clock_epoch):
                    continue
                if not due_check(timer, last, position['id']):
                    result.append(timer)
        return tuple(result)

    def apply_round(self, frame):
        self._check_owner()
        try:
            self._validate_frame(frame)
            return self._run('ROUND', frame, self._evaluate)
        except (KeyError, TypeError, AttributeError) as error:
            raise TraderError('E_DSV_ROUND', 'Malformed offline round or native fact') from error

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

    def _run(self, kind, source, apply):
        if self._busy:
            raise TraderError('E_DSV_OWNER', 'Do not reenter the account owner from the order port')
        self._busy = True
        try:
            return self._commit(kind, source, apply)
        finally:
            self._busy = False

    def _commit(self, kind, source, apply):
        identity = identifier(source['id'])
        digest = content_hash(source)
        state = copy.deepcopy(self._state)
        started = time.monotonic_ns()
        try:
            with self._journal.transaction():
                prior = self._journal.receipt(kind, identity, digest)
                if prior is not None:
                    return prior
                cached_digest = getattr(self, '_state_digest', None)
                before = cached_digest if cached_digest is not None else content_hash(state)
                timing = None
                if kind == 'ROUND' and source.get('time_semantics_version') == TIME_SEMANTICS:
                    timing = RoundTimers(ClockSample.from_paired_record(source['time_sample']), identity,
                                         source['clock_health'].get('utc_error_ns'))
                    self._journal.activate_time_schema({'mode': 'FIRST_PAIRED_ROUND', 'round_id': identity})
                elif kind == 'ROUND' and state.get('time_semantics_version') == TIME_SEMANTICS:
                    raise TraderError('E_DSV_TIME_VERSION', 'A paired-clock owner cannot apply an unversioned round')
                decisions, effects = apply(state, source, timing=timing) if timing else apply(state, source)
                checkpoint = canonical_bytes(state)
                after = sha256(checkpoint).hexdigest()
                receipt = {'type': kind, 'input_id': identity, 'configuration_id': self._scope['configuration_id'],
                           'state_before_digest': before, 'state_after_digest': after,
                           'decisions': decisions, 'effects': effects}
                if kind == 'ROUND':
                    receipt['evaluated_at'] = source['wall_time']
                    if 'trading_day' in source:
                        receipt['trading_day'] = state['trading_day']
                    if timing:
                        receipt['time_semantics_version'] = TIME_SEMANTICS
                        if timing.events:
                            receipt['time_events'] = timing.events
                self._journal.event(kind, {'input': source, 'receipt': receipt})
                self._journal.save_checkpoint(checkpoint)
                self._journal.record_receipt(kind, identity, digest, receipt)
        except sqlite3.Error as error:
            self._failed = True
            raise TraderError('E_DSV_STORE', 'Required round or command transaction failed before dispatch') from error
        committed = time.monotonic_ns()
        self._state = state
        self._state_digest = after if not effects else None
        try:
            self._controller.dispatch(state, effects)
        except BaseException:
            self._failed = True
            raise
        self.round_timing = {'transaction_ns': str(committed - started),
                             'dispatch_ns': str(time.monotonic_ns() - committed)}
        return receipt

    def _validate_frame(self, frame):
        identifier(frame['session_id'])
        quantity(frame['sequence'], positive=True)
        _utc(frame['wall_time'])
        if 'time_semantics_version' in frame:
            if frame['time_semantics_version'] != TIME_SEMANTICS:
                raise TraderError('E_DSV_TIME_VERSION', 'Unknown time semantics cannot drive the owner')
            sample = ClockSample.from_paired_record(frame['time_sample'])
            if (frame.get('market_clock') or sample.now_utc != frame['decision_utc']
                    or sample.now_utc != frame['wall_time'] or sample.now_utc != frame['authorization_time']
                    or str(sample.monotonic // 1_000_000) != str(frame['monotonic_ms'])
                    or type(frame['clock_health']) is not dict):
                raise TraderError('E_DSV_TIME_VERSION', 'Inconsistent paired decision clock')
        if 'trading_day' in frame:
            _day(frame['trading_day'])
        if 'trading_days' in frame:
            days = frame['trading_days']
            if (type(days) is not list or len(days) > 512 or
                    any(_day(day) != day for day in days) or sorted(set(days)) != days):
                raise TraderError('E_DSV_SCOPE', 'Expected an ordered complete trading-day calendar')
        if 'synchronized' in frame and type(frame['synchronized']) is not bool:
            raise TraderError('E_DSV_ROUND', 'Synchronization status must be explicit')
        if 'sync_orders' in frame and (type(frame['sync_orders']) is not list or
                                       len(set(frame['sync_orders'])) != len(frame['sync_orders'])):
            raise TraderError('E_DSV_ROUND', 'Expected an ordered unique list of synchronized child IDs')
        if ('broker_order_snapshot_complete' in frame
                and type(frame['broker_order_snapshot_complete']) is not bool):
            raise TraderError('E_DSV_ROUND', 'Broker snapshot completeness must be explicit')
        if 'absent_orders' in frame:
            absent = frame['absent_orders']
            if type(absent) is not list or len(set(absent)) != len(absent):
                raise TraderError('E_DSV_ROUND', 'Expected an ordered unique list of negative-reconciled child IDs')
            for child_id in absent:
                identifier(child_id)
            if absent and not (frame.get('synchronized') is True
                               and frame.get('broker_order_snapshot_complete') is True):
                raise TraderError('E_DSV_ROUND', 'Negative reconciliation requires a complete broker order snapshot')
        if 'sync_required_orders' in frame:
            sync_req = frame['sync_required_orders']
            if type(sync_req) is not list or len(set(sync_req)) != len(sync_req):
                raise TraderError('E_DSV_ROUND', 'Expected an ordered unique list of contract-isolated child IDs')
            for child_id in sync_req:
                identifier(child_id)
        if 'broker_present_orders' in frame:
            present = frame['broker_present_orders']
            if type(present) is not list:
                raise TraderError('E_DSV_ROUND', 'Expected an ordered list of broker presence observations')
            seen_present = set()
            valid_sources = {'PROBE_ORDER', 'PROBE_TRADE', 'MAIN_ORDER', 'MAIN_TRADE'}
            for item in present:
                if type(item) is not dict:
                    raise TraderError('E_DSV_ROUND', 'Broker presence observation must be an object')
                cid = identifier(item.get('child_order_id'))
                if cid in seen_present:
                    raise TraderError('E_DSV_ROUND', 'Duplicate child in broker presence observations')
                seen_present.add(cid)
                native_id = item.get('native_order_id')
                if not isinstance(native_id, str) or not native_id.strip():
                    raise TraderError('E_DSV_ROUND', 'Broker presence observation requires native_order_id')
                if item.get('source') not in valid_sources:
                    raise TraderError('E_DSV_ROUND', 'Broker presence observation has an invalid source')
                if item.get('trading_day') is not None:
                    _day(item['trading_day'])
        mono = frame['monotonic_ms']
        if type(mono) not in (str, int) or not str(mono).isascii() or not str(mono).isdecimal() or len(str(mono)) > 19:
            raise TraderError('E_DSV_ROUND', 'A round needs explicit nonnegative monotonic milliseconds')
        if type(frame['market']) is not list or type(frame['native']) is not list:
            raise TraderError('E_DSV_ROUND', 'Expected ordered market and native lists')
        if len({row['contract_id'] for row in frame['market']}) != len(frame['market']):
            raise TraderError('E_DSV_ROUND', 'A round supplies one snapshot per configured contract')
        if {row['contract_id'] for row in frame['market']} != set(self._symbols):
            raise TraderError('E_DSV_SCOPE', 'A round must supply the configured contracts in this account')
        for market in frame['market']:
            _validate_close_evidence(market)
            for key in ('long_qty', 'short_qty'):
                quantity(market[key])
            if any(key in market for key in _BUCKETS):
                for key in _BUCKETS:
                    quantity(market[key])
                if any(market[f'{side}_today'] + market[f'{side}_historical'] != market[f'{side}_qty']
                       for side in ('long', 'short')):
                    raise TraderError('E_DSV_OWNERSHIP', 'Native position totals disagree with today and historical buckets')
            if quantity(market.get('min_order_qty', 1), positive=True) > quantity(
                    market.get('max_order_qty', 2_147_483_647), positive=True):
                raise TraderError('E_DSV_ROUND', 'Instrument order quantity bounds are inverted')
            for key in ('open_min_order_qty', 'open_max_order_qty'):
                if market.get(key) is not None:
                    quantity(market[key], positive=True)
            for key in ('open_limit', 'today_open_volume'):
                if market.get(key) is not None:
                    quantity(market[key])
            if market.get('margin_per_lot_source') is not None and type(market['margin_per_lot_source']) is not str:
                raise TraderError('E_DSV_ROUND', 'Margin source must be a string label')
            if _utc(market['session_open']) >= _utc(market['session_close']):
                raise TraderError('E_DSV_ROUND', 'Invalid start and end of session')
            for key in ('entry_close', 'liquidation_at'):
                if market.get(key) is not None:
                    _utc(market[key])
            if type(market['opening_session']) is not bool or type(market['ticks']) is not list:
                raise TraderError('E_DSV_ROUND', 'Describe the opening session and ordered quote rows explicitly')
            if market.get('night_boundary') is not None:
                _utc(market['night_boundary'])
            for name, reading in market.get('wall_reads', {}).items():
                if name not in _CLOCK_READS:
                    raise TraderError('E_DSV_ROUND', 'Unrecognized rule-specific wall-clock reading')
                _utc(reading)
            for key in _FUNDS_FIELDS:
                if market.get(key) is not None:
                    decimal_value(market[key])
            if market.get('morning_open_price') not in (None, 'NaN'):
                decimal_value(market['morning_open_price'])
            if market.get('days_to_expiry') is not None:
                try:
                    expiry = int(market['days_to_expiry'])
                    if str(expiry) != str(market['days_to_expiry']):
                        raise ValueError()
                except (TypeError, ValueError) as error:
                    raise TraderError('E_DSV_ROUND', 'Expected signed natural days to expiry') from error
            if type(market.get('external_orders', False)) is not bool:
                raise TraderError('E_DSV_ROUND', 'External order presence must be explicit when supplied')
            for tick in market['ticks']:
                _utc(tick['native_time'])
                if tick['candle_id'] is not None and type(tick['candle_id']) is not str:
                    raise TraderError('E_DSV_ROUND', 'Expected the opaque minute-bar identity')
                if 'native_quote_stamp' in tick and (type(tick['native_quote_stamp']) is not str or not tick['native_quote_stamp']):
                    raise TraderError('E_DSV_ROUND', 'Expected the original SDK quote timestamp')
                for key in _PRICE_FIELDS:
                    if tick.get(key) not in (None, 'NaN'):
                        decimal_value(tick[key])
        for fact in frame['native']:
            if fact['kind'] not in {'ORDER', 'TRADE', 'LOCAL_ORDER'}:
                raise TraderError('E_DSV_ROUND', 'Unsupported native fact kind')
            if fact['kind'] == 'LOCAL_ORDER':
                from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
                port = self._controller.port
                if type(port) is not DsvSdkAdapter or not port.enabled:
                    raise TraderError('E_DSV_NATIVE_FACT', 'Local SDK orders require the active SDK owner')
            if fact['kind'] == 'TRADE':
                decimal_value(fact['price'], positive=True)
            if 'source_time_ns' in fact:
                stamp = fact['source_time_ns']
                if (type(stamp) is not str or not stamp.isascii() or not stamp.isdecimal() or len(stamp) > 19
                        or stamp.startswith('0') or int(stamp) > 9_223_372_036_854_775_807):
                    raise TraderError('E_DSV_NATIVE_FACT', 'Expected a positive canonical nanosecond timestamp')
            for key in ('trading_day', 'fill_day'):
                if key in fact:
                    _day(fact[key])
            if any(key in fact and fact[key] != self._scope[key] for key in ('account_key', 'provider')):
                raise TraderError('E_DSV_SCOPE', 'Native facts must match the account, provider and cabinet day')
        if 'unconfigured_markets' in frame:
            unconf = frame['unconfigured_markets']
            if type(unconf) is not list:
                raise TraderError('E_DSV_ROUND', 'Unconfigured markets must be an ordered list')
            seen_unconf = set()
            for market in unconf:
                _validate_close_evidence(market)
                cid = market.get('contract_id')
                if not cid or cid in self._symbols or cid in seen_unconf:
                    raise TraderError('E_DSV_SCOPE', 'Unconfigured market must uniquely identify an unconfigured contract')
                seen_unconf.add(cid)
                for key in ('long_qty', 'short_qty'):
                    quantity(market[key])
                if any(key in market for key in _BUCKETS):
                    for key in _BUCKETS:
                        quantity(market[key])
                for tick in market.get('ticks', ()):
                    _utc(tick['native_time'])
                    for key in _PRICE_FIELDS:
                        if tick.get(key) not in (None, 'NaN'):
                            decimal_value(tick[key])
        if 'non_strategy_orders' in frame:
            ext_orders = frame['non_strategy_orders']
            if type(ext_orders) is not list:
                raise TraderError('E_DSV_ROUND', 'Non-strategy orders must be a list')
            for ext in ext_orders:
                if not ext.get('native_order_id') or not ext.get('contract_id'):
                    raise TraderError('E_DSV_ROUND', 'Non-strategy order requires native_order_id and contract_id')
                if ext.get('direction') not in {'BUY', 'SELL'}:
                    raise TraderError('E_DSV_ROUND', 'Non-strategy order direction must be BUY or SELL')
                quantity(ext.get('volume_left'), positive=True)
                if ext.get('trading_day') is not None:
                    _day(ext['trading_day'])

    def _evaluate(self, state, frame, *, timing=None):
        mono = str(frame['monotonic_ms'])
        day = frame.get('trading_day', state['trading_day'])
        if 'trading_days' in frame and day not in frame['trading_days']:
            raise TraderError('E_DSV_SCOPE', 'Trading-day calendar must include the observed cabinet day')
        if frame['sequence'] != state['sequence'] + 1:
            raise TraderError('E_DSV_ROUND_SEQUENCE', 'Expected the next wait_update round')
        if (timing is None and day == state['trading_day'] and state['session_id'] == frame['session_id']
                and state['monotonic_ms'] is not None
                and int(mono) < int(state['monotonic_ms'])):
            raise TraderError('E_DSV_ROUND_SEQUENCE', 'Monotonic clock moved backward inside one session')
        old_day = state['trading_day']
        if day < old_day:
            raise TraderError('E_DSV_SCOPE', 'Observed cabinet day cannot move backward')
        if day != old_day and frame.get('synchronized') is not True:
            raise TraderError('E_DSV_SCOPE', 'Day rollover requires an explicit cabinet-day snapshot')
        # Source monthly observation precedes per-symbol trading-day reset.
        # Evaluate saved loss/day first, so the last round's loss is not lost.
        for contract, spec in self._symbols.items():
            row = state['symbols'][contract]
            stops = observe_month_stop(
                old_day, loss=row['net_loss'], stop_offset=spec['stop_offset'], trade=self._trade,
                history=row.get('stop_days', []), month_stop=row.get('month_stop'),
                day_stopped=row['day_stop'], day_stopped_reason=row.get('day_stop_reason'),
                calendar=frame.get('trading_days', []))
            row.update(stop_days=stops['stop_days'], month_stop=stops['month_stop'],
                       day_stop=stops['day_stopped'], day_stop_reason=stops['day_stopped_reason'])
        if day != old_day:
            self._roll_day(state, day)
            self._reset_algo_velocity_baselines()
            if self._sdk_port is not None:
                state['running'] = False
        if state['session_id'] is not None and frame['session_id'] != state['session_id']:
            self._reset_algo_velocity_baselines()
        needs_sync = not state['synchronized']
        pending_map = state.get('sync_pending_by_contract') or {}
        has_sync_isolation = bool(pending_map)
        sync_required = {
            child
            for child in frame.get('sync_required_orders', ())
            if child in state['orders'] and not execution_resolved(state['orders'][child])
        }
        pending = (
            {child for child, order in state['orders'].items() if not execution_resolved(order)}
            if needs_sync else {
                child
                for children in pending_map.values()
                for child in children
                if child in state['orders'] and not execution_resolved(state['orders'][child])
            } | sync_required
        )
        self._controller.accept_native(state, frame['native'])
        if frame.get('broker_present_orders'):
            self._controller.record_broker_presence(state, frame['broker_present_orders'], frame=frame)
        if frame.get('absent_orders'):
            native_seen = {fact['child_order_id'] for fact in frame['native']}
            present_seen = {item['child_order_id'] for item in frame.get('broker_present_orders', ())}
            for child_id in frame['absent_orders']:
                if child_id in native_seen or child_id in present_seen:
                    raise TraderError('E_DSV_NATIVE_FACT', 'Negative reconciliation contradicts native facts in this round')
                self._controller.confirm_absent(state, child_id, frame=frame)
        if frame.get('synchronized') is False:
            self._mark_unsynchronized(state)
            self._reset_algo_velocity_baselines()
        if (needs_sync or has_sync_isolation or sync_required) and frame.get('synchronized') is True:
            self._synchronize(state, frame, pending)
            if needs_sync:
                self._reset_algo_velocity_baselines()
            else:
                isolated_contracts = set(pending_map) | {
                    state['orders'][cid]['contract_id'] for cid in sync_required if cid in state['orders']
                }
                for cid in isolated_contracts:
                    self._reset_algo_velocity_baselines(cid)
        if getattr(self, '_standalone_convergence', False) and state['synchronized']:
            if not state.get('startup_inferred'):
                self._infer_startup_targets(state, frame, day)
            elif not state['running']:
                self._sync_disarmed_inferred_positions(state, frame)
        state.update(sequence=frame['sequence'], monotonic_ms=mono, session_id=frame['session_id'])
        self._last_round_wall_time = _utc(frame['wall_time']).timestamp()
        if timing:
            self._observe_clock(state, frame, timing)
            if state.get('clock_recovery_required'):
                timing.utc_error_ns = None
                state['clock_native_reconciled'] = self._clock_facts_reconciled(state, frame)
                if (state['clock_recovery_required'] == 'OWNER_SCHEDULING_GAP'
                        and state['clock_native_reconciled']
                        and frame['clock_health'].get('continuous_samples', 0) >= 2):
                    prior = state.pop('clock_recovery_required', None)
                    state.pop('clock_recovery_id', None)
                    state.pop('clock_native_reconciled', None)
                    state['running'] = False
                    timing.events.append({'result': 'CLOCK_GAP_RECOVERED', 'reason': prior,
                                          'sample': state['time_sample'], 'entry_authority': 'DISARMED'})
        if self._sdk_port is not None:
            authorization_time = _utc(frame.get('authorization_time', frame['wall_time']))
            if (timing and not state.get('clock_recovery_required') and not state.get('scope_expired_at')
                    and self._sdk_port.expired(authorization_time)):
                state['scope_expired_at'] = timing.sample.now_utc
                timing.events.append({'result': 'OPENING_SCOPE_EXPIRED', 'handled_utc': timing.sample.now_utc})
            if (state.get('scope_expired_at') or not state.get('clock_recovery_required')
                    and self._sdk_port._protection_clock_ready()
                    and not self._sdk_port.in_grant_window(day, authorization_time)):
                state['running'] = False
                for row in state['symbols'].values():
                    if position := row['position']:
                        position.update(entry_stopped=True, preserve_open_on_stop=False)
        market_rows = {market['contract_id']: market for market in frame['market']}
        observed_configured = {}
        ext_orders = frame.get('non_strategy_orders', ())
        external_by_contract = {}
        for order in ext_orders:
            external_by_contract.setdefault(order['contract_id'], []).append(order)
        decisions, execution_work = [], []
        for contract, spec in self._symbols.items():
            row = state['symbols'][contract]
            market = market_rows[contract]
            if timing:
                row['quote_observation'] = market.get('quote_observation')
                row['calendar_reason'] = market.get('calendar_reason')
                row['market_session_active'] = market.get('market_session_active')
            if not state['synchronized']:
                self._diag().observe_block(
                    ('session_gate', contract), active=True, contract_id=contract,
                    reason='AWAITING_NATIVE_SYNC', detail='NOT_SYNCHRONIZED')
                decisions.append({'contract_id': contract, 'decision_id': f"{frame['id']}:{contract}:0",
                                  'reason': 'AWAITING_NATIVE_SYNC', 'rule_ids': ['I01', 'I02']})
                continue
            sync_isolated = bool((state.get('sync_pending_by_contract') or {}).get(contract))
            if sync_isolated:
                self._diag().observe_block(
                    ('sync_isolation_gate', contract), active=True, contract_id=contract,
                    reason='AWAITING_NATIVE_SYNC', detail='SYNCHRONIZE_PENDING_CHILDREN_MISSING')
            else:
                self._diag().observe_block(('sync_isolation_gate', contract), active=False, contract_id=contract)
            symbol_frame = frame
            if frame.get('market_clock') and market['ticks']:
                symbol_frame = frame | {'wall_time': market['ticks'][-1]['native_time']}
            self._observe_market(row, market, symbol_frame)
            tick = row['tick'] if row['tick_session'] == frame['session_id'] else None
            if (timing or frame.get('market_clock')) and not market['ticks']:
                tick = None
            if (tick is not None and market.get('native_coverage') is True and
                    not _utc(market['session_open']) <= _utc(tick['native_time']) < _utc(market['session_close'])):
                tick = None
            observed = market | {'tick': tick, 'external_order_reservations': external_by_contract.get(contract, ())}
            if timing:
                self._identify_legacy_timers(row, contract, timing)
                timing.recover(row, contract)
                if position := row['position']:
                    timing.recover(position, position['id'])
                clock_fault = state.get('clock_recovery_required')
                observed['calendar_clock_unverified'] = clock_fault not in (
                    None, 'OWNER_SCHEDULING_GAP')
            perm = infer_offline_market_permission(
                observed,
                symbol_frame['wall_time'],
                clock_unverified=bool(
                    observed.get('calendar_clock_unverified') or state.get('clock_recovery_required')),
            )
            observed['market_permission'] = perm
            row['market_permission'] = perm
            if frame.get('market_clock') and tick is not None:
                native_time = _utc(tick['native_time'])
                silence_ms = int(frame['monotonic_ms']) - int(row['quote_clock']['anchor']['mono'])
                quote_age = max(silence_ms / 1000, (_utc(frame['wall_time']) - native_time).total_seconds())
                observed['quote_age_seconds'] = quote_age
            quote_fresh_for_open, quote_fresh_reason = self._quote_fresh_for_open(
                observed, tick, timing=timing)
            observed['quote_fresh_for_open'] = quote_fresh_for_open
            observed['quote_fresh_reason'] = quote_fresh_reason
            feed_entry_blocked = bool(frame.get('feed_entry_blocked', False))
            if feed_entry_blocked:
                observed['feed_entry_blocked'] = True
                if frame.get('feed_health_status') is not None:
                    observed['feed_health_status'] = frame['feed_health_status']
            if timing:
                in_sess = self._in_session(frame, observed)
                clock_fault = state.get('clock_recovery_required')
                manual_exit = bool(position and position.get('manual_close_mode') is not None)
                observed['allow_new_entry'] = (
                    not clock_fault and not feed_entry_blocked and in_sess and perm['can_open'] and quote_fresh_for_open
                )
                observed['allow_protective_exit'] = in_sess and perm['can_close'] and (
                    not clock_fault or clock_fault == 'OWNER_SCHEDULING_GAP' or manual_exit)
                clock_only_unknown = (
                    perm.get('status_source') == 'CLOCK_UNVERIFIED'
                    and perm.get('live_trading_status') not in {'NOTRADING', 'AUCTIONMATCH'}
                )
                observed['allow_cancel'] = perm['can_cancel'] or clock_only_unknown
                observed['allow_new_order'] = observed['allow_new_entry'] or (
                    bool(position and position['exit_target'] is not None and position['owned'] > position['exit_target'])
                    and observed['allow_protective_exit'])
            else:
                observed['allow_cancel'] = perm['can_cancel']
                if 'allow_new_entry' not in observed:
                    observed['allow_new_entry'] = perm['can_open'] and quote_fresh_for_open and not feed_entry_blocked
                else:
                    observed['allow_new_entry'] = (
                        bool(observed['allow_new_entry']) and quote_fresh_for_open and not feed_entry_blocked
                    )
                if 'allow_protective_exit' not in observed:
                    observed['allow_protective_exit'] = perm['can_close']
                if 'allow_new_order' not in observed:
                    observed['allow_new_order'] = observed['allow_new_entry'] or observed['allow_protective_exit']
            values = self._evaluate_symbol(state, row, observed, symbol_frame, spec, timing=timing)
            self._update_stops(row, contract, day, spec, frame.get('trading_days', []))
            self._record_evaluation_diagnostics(row, observed, values, timing=timing)
            observed_configured[contract] = observed
            frozen_plan_b = bool(row['position'] is not None and row['position'].get('awaiting_start_arm')
                                 and not state['running'])
            if timing:
                if not frozen_plan_b:
                    execution_work.append(self._timed_symbol_execution(state, row, observed, timing, values))
            decisions.extend({'contract_id': contract, 'decision_id': f"{frame['id']}:{contract}:{i}",
                              **value} for i, value in enumerate(values))
            if timing or frozen_plan_b:
                continue
            continuous = self._in_session(symbol_frame, observed) and perm['continuous_matching']
            position = row['position']
            self._diag().observe_block(
                ('exit_session_gate', contract), active=bool(not continuous and position and position['owned']),
                contract_id=contract, reason=perm.get('wait_reason') or 'OUTSIDE_SESSION',
                detail='POSITION_WAITING_FOR_MARKET',
            )
            gap = position and position.get('gap_exit')
            gap_blocked = bool(gap and (tick is None or not self._fresh_after_gap(observed, gap)))
            self._diag().observe_block(
                ('gap_gate', contract), active=gap_blocked, contract_id=contract,
                position_id=position['id'] if position else None,
                reason='GAP_WAIT_FRESH_TICK', detail='STALE_AFTER_GAP',
            )
            now = _utc(observed.get('wall_reads', {}).get('pending', symbol_frame['wall_time'])).timestamp()
            execution_work.append(SymbolExecution(
                row, observed, now, int(mono) / 1000.0, allow_pricing=continuous and not gap_blocked,
            ))
        converge = None
        if getattr(self, '_standalone_convergence', False) and state['synchronized']:
            unconfigured_observed = []
            for um in frame.get('unconfigured_markets', ()):
                um_perm = infer_offline_market_permission(
                    um, frame['wall_time'], clock_unverified=bool(state.get('clock_recovery_required')))
                uticks = um.get('ticks') or ()
                utick = uticks[-1] if (uticks and um_perm['continuous_matching']) else None
                unconfigured_observed.append(um | {'tick': utick, 'market_permission': um_perm})
            def converge():
                conv_mono_s = int(mono) / 1000.0
                conv_wall_s = _utc(frame['wall_time']).timestamp()
                if state['running']:
                    effects, statuses, events = self._controller.plan_convergence(
                        state, observed_configured, unconfigured_observed, ext_orders,
                        conv_wall_s, wall_iso=frame['wall_time'], mono_time=conv_mono_s,
                    )
                    state['convergence_status'] = statuses
                    self._emit_convergence_diagnostics(statuses, events)
                    return effects
                effects = self._controller.reconcile_stopped_convergence(
                    state, observed_configured, unconfigured_observed, ext_orders,
                    wall_time=conv_wall_s, wall_iso=frame['wall_time'], mono_time=conv_mono_s,
                )
                state['convergence_status'] = self._compute_convergence_preview(
                    state, observed_configured, unconfigured_observed, ext_orders,
                    wall_iso=frame['wall_time'], clock_unverified=bool(state.get('clock_recovery_required')),
                )
                return effects
        effects = plan_execution_round(self._controller, state, execution_work, converge=converge)
        return decisions, effects

    def _infer_startup_targets(self, state, frame, day):
        market_rows = {m['contract_id']: m for m in frame['market']}
        all_facts = frame.get('startup_account_facts') or {}
        inferred = {}
        for contract, spec in sorted(self._symbols.items()):
            row = state['symbols'][contract]
            market = market_rows[contract]
            facts = all_facts.get(contract) or {}
            res = infer_startup_symbol_state(
                contract_id=contract,
                spec=spec,
                trade_settings=self._trade,
                trading_day=day,
                market=market,
                today_trades=facts.get('today_trades'),
                minute_bars=facts.get('minute_bars'),
                has_prior_day_force_close=bool(facts.get('has_prior_day_force_close', True)),
                session_windows=facts.get('session_windows'),
            )
            inferred[contract] = {k: v for k, v in res.items() if k != 'proved_position'} | {
                'has_proved_position': res['proved_position'] is not None,
            }
            row['target_count'] = max(int(row.get('target_count') or 0), int(res['target_count']))
            if Decimal(res['net_loss']) > Decimal(row.get('net_loss') or '0'):
                row['net_loss'] = res['net_loss']
            row['stop_streak'] = max(int(row.get('stop_streak') or 0), int(res['stop_streak']))
            if res['day_stop'] and not row.get('day_stop'):
                row['day_stop'] = True
                row['day_stop_reason'] = res['day_stop_reason']
            if res['last_signal_bar'] is not None and row.get('last_signal_bar') is None:
                row['last_signal_bar'] = res['last_signal_bar']
            if res.get('night_had_open_fill'):
                row['night_had_open_fill'] = True
            proved = res.get('proved_position')
            if proved is not None and row['position'] is None:
                qty = int(proved['quantity'])
                pos_id = f'planb-{uuid4().hex[:12]}'
                position = {
                    'id': pos_id,
                    'target_id': f'target-{uuid4().hex[:12]}',
                    'target_revision': 1,
                    'target_reason': 'STARTUP_PLAN_B_PROVED',
                    'target_fact_sequence': frame['sequence'],
                    'contract_id': contract,
                    'direction': proved['direction'],
                    'quantity': qty,
                    'owned': qty,
                    'entry_filled': qty,
                    'legacy_owned': qty,
                    'entry_notional': decimal_text(Decimal(proved['entry_avg']) * qty),
                    'theory': proved['theory'],
                    'cap': proved['theory'],
                    'stop': proved['stop'],
                    'profit': proved['profit'],
                    'mode': 'ACTIVE',
                    'order_ms': proved['entry_ms'],
                    'submitted_at': proved['entry_at'],
                    'context_at': proved['entry_at'],
                    'children': [],
                    'entry_stopped': True,
                    'preserve_open_on_stop': False,
                    'entry_slip_checked': True,
                    'inferred_from_startup': True,
                    'awaiting_start_arm': True,
                    'peak': proved['peak'],
                    'protected': bool(proved['protected']),
                    'half_stage': int(proved['half_stage']),
                    'exit_target': None,
                    'open_day': day,
                    'fills': [],
                    'entry_kind': 'STARTUP_PLAN_B_PROVED',
                    'multiplier': market.get('multiplier'),
                }
                if self._sdk_port is not None and market.get('multiplier') is not None:
                    position['sdk_multiplier'] = market['multiplier']
                row['position'] = position
            self._diag().emit(
                'STARTUP_TARGET_INFERENCE',
                contract_id=contract,
                trading_day=day,
                actual_long=res['actual_long'],
                actual_short=res['actual_short'],
                target_long=res['target_long'],
                target_short=res['target_short'],
                target_count=res['target_count'],
                day_stop=res['day_stop'],
                reason=res['reason'],
            )
        state['startup_inference'] = inferred
        state['startup_inferred'] = True

    def _sync_disarmed_inferred_positions(self, state, frame):
        market_rows = {m['contract_id']: m for m in frame['market']}
        inferred = state.setdefault('startup_inference', {})
        for contract, row in state['symbols'].items():
            pos = row.get('position')
            if pos is None or not pos.get('awaiting_start_arm') or pos.get('children'):
                continue
            market = market_rows.get(contract) or {}
            own_key = 'long_qty' if pos['direction'] == 'LONG' else 'short_qty'
            actual_own = int(market.get(own_key) or 0)
            if actual_own <= 0:
                row['position'] = None
                row.pop('ownership_conflict', None)
                if contract in inferred:
                    inferred[contract] = dict(inferred[contract], target_long=0, target_short=0, has_proved_position=False)
                continue
            if actual_own < pos['owned']:
                avg_px = Decimal(pos['entry_notional']) / Decimal(pos['entry_filled']) if pos.get('entry_filled') else Decimal(pos['theory'])
                pos.update(
                    owned=actual_own,
                    legacy_owned=actual_own,
                    quantity=actual_own,
                    entry_filled=actual_own,
                    entry_notional=decimal_text(avg_px * actual_own),
                )
                row.pop('ownership_conflict', None)
            # Read-only incremental protection review during DISARMED wait so that
            # price moves before ARM update peak/protected/half_stage/exit status
            # without emitting any order or cancel effects.
            ticks = market.get('ticks') or ()
            tick = market.get('tick') or (ticks[-1] if ticks else None)
            spec = self._symbols.get(contract)
            if tick is not None and spec is not None and price_value(tick.get('last')) is not None:
                sim_pos = {
                    'direction': pos['direction'],
                    'theory': pos['theory'],
                    'stop': pos['stop'],
                    'profit': pos['profit'],
                    'owned': pos['owned'],
                    'peak': pos.get('peak', '0'),
                    'protected': bool(pos.get('protected', False)),
                    'half_stage': int(pos.get('half_stage', 0)),
                    'exit_target': None,
                }
                sim_pos, events = protect(sim_pos, tick, self._trade, spec)
                pos['peak'] = sim_pos['peak']
                pos['protected'] = bool(sim_pos['protected'])
                pos['half_stage'] = int(sim_pos['half_stage'])
                exited = False
                for ev in events:
                    if ev.get('remaining') == 0:
                        row['position'] = None
                        row.pop('ownership_conflict', None)
                        reason = ev.get('reason')
                        if (
                            (reason == 'TAKE_PROFIT' and bool(self._trade.get('stop_day_on_profit', True)))
                            or (reason == 'TRAILING_STOP' and bool(self._trade.get('stop_day_on_trailing')))
                            or (reason == 'PROTECTED_FLOOR' and bool(self._trade.get('protect_stop_day')))
                        ):
                            row['day_stop'] = True
                            row['day_stop_reason'] = reason
                        if contract in inferred:
                            inferred[contract] = dict(
                                inferred[contract],
                                target_long=0,
                                target_short=0,
                                has_proved_position=False,
                                reason='PROVED_SHOULD_HAVE_EXITED',
                            )
                        exited = True
                        break
                    if 'remaining' in ev and int(ev['remaining']) < pos['owned']:
                        new_qty = max(0, int(ev['remaining']))
                        if new_qty == 0:
                            row['position'] = None
                            exited = True
                            break
                        avg_px = Decimal(pos['entry_notional']) / Decimal(pos['entry_filled']) if pos.get('entry_filled') else Decimal(pos['theory'])
                        pos.update(
                            owned=new_qty,
                            legacy_owned=new_qty,
                            quantity=new_qty,
                            entry_filled=new_qty,
                            entry_notional=decimal_text(avg_px * new_qty),
                        )
                if not exited and contract in inferred:
                    t_long = pos['owned'] if pos['direction'] == 'LONG' else 0
                    t_short = pos['owned'] if pos['direction'] == 'SHORT' else 0
                    inferred[contract] = dict(
                        inferred[contract],
                        target_long=t_long,
                        target_short=t_short,
                        has_proved_position=True,
                    )

    @staticmethod
    def _compute_convergence_preview(state, configured_markets, unconfigured_markets, non_strategy_orders,
                                     *, wall_iso=None, clock_unverified=False):
        ext_contracts = {o['contract_id'] for o in (non_strategy_orders or ())}
        all_orders = list((state.get('orders') or {}).values())
        preview = {}
        for cid in sorted(configured_markets):
            m = configured_markets[cid]
            perm = m.get('market_permission') or infer_offline_market_permission(
                m, wall_iso, clock_unverified=clock_unverified)
            pos = state['symbols'][cid]['position']
            pos_orders = (
                [state['orders'][oid] for oid in pos.get('children', ()) if oid in state.get('orders', {})]
                if pos is not None else ()
            )
            t_long, t_short = effective_position_target(pos, orders=pos_orders)
            a_long = int(m.get('long_qty') or 0)
            a_short = int(m.get('short_qty') or 0)
            ex_long = max(0, a_long - t_long)
            ex_short = max(0, a_short - t_short)
            def_long = max(0, t_long - a_long)
            def_short = max(0, t_short - a_short)
            pending = contract_pending_summary(all_orders, cid)
            has_ext = cid in ext_contracts
            if m.get('position_known') is False:
                st_name = 'DEFERRED_FACTS_INCOMPLETE'
                st_wait = 'POSITION_FACTS_UNAVAILABLE'
            elif ex_long or ex_short or has_ext:
                st_name = 'PREVIEW_NEEDS_CONVERGENCE'
                st_wait = perm.get('wait_reason')
            elif def_long or def_short or pending['open_long'] or pending['open_short']:
                st_name = 'OPENING' if pending['open_long'] or pending['open_short'] else 'PREVIEW_NEEDS_CONVERGENCE'
                st_wait = perm.get('wait_reason')
            elif pending['close_long'] or pending['close_short']:
                st_name = 'CONVERGING_FILL_PENDING'
                st_wait = None
            else:
                st_name = 'ALIGNED'
                st_wait = None
            preview[cid] = {
                'configured': True,
                'status': st_name,
                'wait_reason': st_wait,
                'failure_count': 0,
                'actual_long': a_long,
                'actual_short': a_short,
                'target_long': t_long,
                'target_short': t_short,
                'excess_long': ex_long,
                'excess_short': ex_short,
                'deficit_long': def_long,
                'deficit_short': def_short,
                'pending_open_long': pending['open_long'],
                'pending_open_short': pending['open_short'],
                'pending_close_long': pending['close_long'],
                'pending_close_short': pending['close_short'],
                'market_phase': perm.get('market_phase'),
                'evidence_state': perm.get('evidence_state'),
                'status_source': perm.get('status_source'),
                'continuous_matching': bool(perm.get('continuous_matching')),
                'can_open': bool(perm.get('can_open')),
                'can_close': bool(perm.get('can_close')),
                'can_cancel': bool(perm.get('can_cancel')),
            }
        for m in sorted(unconfigured_markets, key=lambda item: item['contract_id']):
            cid = m['contract_id']
            perm = m.get('market_permission') or infer_offline_market_permission(
                m, wall_iso, clock_unverified=clock_unverified)
            a_long = int(m.get('long_qty') or 0)
            a_short = int(m.get('short_qty') or 0)
            pending = contract_pending_summary(all_orders, cid)
            has_ext = cid in ext_contracts
            if m.get('position_known') is False:
                st_name = 'DEFERRED_FACTS_INCOMPLETE'
                st_wait = 'POSITION_FACTS_UNAVAILABLE'
            elif a_long or a_short or has_ext:
                st_name = 'PREVIEW_NEEDS_CONVERGENCE'
                st_wait = perm.get('wait_reason')
            elif pending['total_pending']:
                st_name = 'CONVERGING_FILL_PENDING'
                st_wait = None
            else:
                st_name = 'ALIGNED'
                st_wait = None
            preview[cid] = {
                'configured': False,
                'status': st_name,
                'wait_reason': st_wait,
                'failure_count': 0,
                'actual_long': a_long,
                'actual_short': a_short,
                'target_long': 0,
                'target_short': 0,
                'excess_long': a_long,
                'excess_short': a_short,
                'deficit_long': 0,
                'deficit_short': 0,
                'pending_open_long': pending['open_long'],
                'pending_open_short': pending['open_short'],
                'pending_close_long': pending['close_long'],
                'pending_close_short': pending['close_short'],
                'market_phase': perm.get('market_phase'),
                'evidence_state': perm.get('evidence_state'),
                'status_source': perm.get('status_source'),
                'continuous_matching': bool(perm.get('continuous_matching')),
                'can_open': bool(perm.get('can_open')),
                'can_close': bool(perm.get('can_close')),
                'can_cancel': bool(perm.get('can_cancel')),
            }
        return preview

    def _emit_convergence_diagnostics(self, statuses, events):
        diag = self._diag()
        deferred_active = set()
        for ev in events:
            if ev['event'] == 'CONVERGENCE_ACTION':
                payload = {k: v for k, v in ev.items() if k != 'event'}
                diag.emit('CONVERGENCE_ACTION', **payload)
            elif ev['event'] == 'CONVERGENCE_DEFERRED':
                key = ('convergence_defer', ev['contract_id'], ev.get('side', 'ALL'))
                deferred_active.add(key)
                diag.observe_block(
                    key,
                    active=True,
                    contract_id=ev['contract_id'],
                    side=ev.get('side'),
                    reason=ev['reason'],
                    excess_long=ev.get('excess_long'),
                    excess_short=ev.get('excess_short'),
                    excess_qty=ev.get('excess_qty'),
                    needed_qty=ev.get('needed'),
                    reserved_qty=ev.get('reserved_qty'),
                )
        for cid, st in statuses.items():
            if not str(st.get('status', '')).startswith('DEFERRED_') and st.get('status') != 'CANCELLING_NON_STRATEGY_ORDERS':
                for side in ('ALL', 'LONG', 'SHORT'):
                    key = ('convergence_defer', cid, side)
                    if key not in deferred_active:
                        diag.observe_block(key, active=False, contract_id=cid)

    def _observe_clock(self, state, frame, timing):
        state.update(time_semantics_version=TIME_SEMANTICS, time_sample=frame['time_sample'],
                     clock_health=frame['clock_health'], sdk_activity=frame.get('sdk_activity'))
        reason = frame['clock_health'].get('reason')
        if not reason:
            return
        if not state.get('clock_recovery_required') or state['clock_recovery_required'] == 'OWNER_SCHEDULING_GAP':
            state['clock_recovery_required'] = reason
            state['clock_recovery_id'] = frame['id']
        self._reset_algo_velocity_baselines()
        state['running'] = False
        if reason == 'MONOTONIC_DISCONTINUITY':
            for row in state['symbols'].values():
                for responsibility in (row, row['position']):
                    if responsibility:
                        for timer in responsibility.get('timers', {}).values():
                            if timer['phase'] == 'ACTIVE':
                                timer['phase'] = 'RECOVERY_UNCERTAIN'
        timing.events.append({'result': reason, 'sample': frame['time_sample'], **frame['clock_health']})

    def _clock_facts_reconciled(self, state, frame):
        claimed = set(frame.get('sync_orders', []))
        return (state['synchronized'] and all(child in claimed and order['send_state'] == 'NATIVE_SEEN'
                    and not order.get('terminal_conflict') and order['reported_fill_qty'] == order['filled_qty']
                    for child, order in state['orders'].items() if not execution_resolved(order))
                and all(not row.get('native_conflicts') and not row.get('detached_positions')
                        and (row['position'] is None or self._controller.proves_position(
                            state, row['position'], market,
                            for_effect='REDUCE' if market.get('standalone_external_model') else None))
                        for market in frame['market'] if (row := state['symbols'][market['contract_id']]) is not None))

    def _diag(self):
        tracker = getattr(self, '_diagnostics', None)
        if tracker is None:
            scope = getattr(self, '_scope', {}) or {}
            tracker = OrderDiagnosticTracker(
                account_key=scope.get('account_key'),
                boot_id=scope.get('runtime_boot_id'),
            )
            self._diagnostics = tracker
        return tracker

    def _record_evaluation_diagnostics(self, row, market, values, *, timing=None):
        contract = market['contract_id']
        position = row.get('position')
        position_id = None if position is None else position.get('id')
        blocking_reasons = {
            'LATE_FILL_OWNERSHIP_REVIEW', 'UNRESOLVED_PRIOR_CHILD', 'USER_STOPPED',
            'FEED_HEALTH_BLOCK', 'OUTSIDE_SESSION', 'MARKET_HALTED', 'QUOTE_UNAVAILABLE', 'QUOTE_AGE',
            'CONVERGENCE_FLATTEN_PENDING', 'E_FOREIGN_ACTIVE_ORDER', 'EXTERNAL_POSITION_PRESENT',
            'UNOWNED_POSITION',
            'MINUTE_BAR_UNAVAILABLE', 'MORNING_OPEN_PRICE_UNAVAILABLE', 'MORNING_OPEN_GAP_BLOCK',
            'INSUFFICIENT_MARGIN', 'FUNDS_UNAVAILABLE', 'ORDER_QUANTITY_UNSUPPORTED', 'OPEN_LIMIT_EXCEEDED',
            'POSITION_WAITING_FOR_MARKET', 'DATA_GAP_EXIT_PENDING',
            'DATA_GAP_EXIT', 'GEOMETRY_BLOCK',
        }
        chosen = None
        for value in values:
            reason = value.get('reason')
            if not reason:
                continue
            if reason in blocking_reasons or reason.startswith('SCOPE_'):
                chosen = value
                break
        if chosen is not None:
            detail = None
            if chosen['reason'] == 'QUOTE_AGE':
                obs = market.get('quote_observation') or {}
                detail = f"age_quality={obs.get('age_quality')},obs_reason={obs.get('reason')}"
            elif chosen['reason'] == 'QUOTE_UNAVAILABLE':
                obs = market.get('quote_observation') or {}
                detail = market.get('calendar_reason') or obs.get('reason') or 'NO_TICK'
            elif chosen['reason'] in {'INSUFFICIENT_MARGIN', 'FUNDS_UNAVAILABLE'}:
                source = market.get('margin_per_lot_source') or (
                    'QUOTE_INTERNAL' if price_value(market.get('margin_per_lot')) is not None else 'ESTIMATED_15PCT'
                )
                detail = (
                    f"available={market.get('available')},margin_per_lot={market.get('margin_per_lot')},"
                    f"margin_source={source},multiplier={market.get('multiplier')}"
                )
            elif chosen['reason'] == 'OPEN_LIMIT_EXCEEDED':
                detail = f"today_open_volume={market.get('today_open_volume', 0)},open_limit={market.get('open_limit')}"
            elif chosen['reason'] == 'ORDER_QUANTITY_UNSUPPORTED':
                detail = (
                    f"min={market.get('min_order_qty', 1)},max={market.get('max_order_qty')},"
                    f"open_min={market.get('open_min_order_qty')},open_max={market.get('open_max_order_qty')}"
                )
            self._diag().observe_block(
                ('session_gate', contract), active=True, contract_id=contract,
                position_id=position_id, reason=chosen['reason'], detail=detail)
        else:
            self._diag().observe_block(
                ('session_gate', contract), active=False, contract_id=contract,
                position_id=position_id)
        primary = next((v for v in values if v.get('reason')), None)
        if primary is not None:
            reason = primary['reason']
            tick = market.get('tick') or {}
            candle_id = tick.get('candle_id')
            target = primary.get('target') or {}
            direction = primary.get('direction') or target.get('direction') or (
                None if position is None else position.get('direction'))
            high, low = tick.get('day_high'), tick.get('day_low')
            lines = {}
            if high is not None and low is not None and contract in self._symbols:
                try:
                    lines = trigger_prices(Decimal(str(high)), Decimal(str(low)),
                                           Decimal(str(self._symbols[contract]['open_offset'])))
                except (ArithmeticError, ValueError, TypeError):
                    lines = {}
            high_priority_reasons = {
                'NORMAL_ENTRY', 'CONTINUATION_ENTRY', 'DAY_STOP', 'DAILY_TARGET_LIMIT',
                'FIRST_MINUTE_JUMP_DAY_STOP', 'ENTRY_CONFIRM_TIMEOUT', 'ADVERSE_SLIPPAGE',
                'DATA_GAP_EXIT', 'STOP_LOSS', 'TAKE_PROFIT', 'TRAILING_STOP',
                'PROTECTED_FLOOR', 'SCHEDULED_CLOSE',
            }
            spec = self._symbols.get(contract) or {}
            self._diag().emit_transition(
                ('strategy_decision', contract),
                (reason, direction, candle_id, bool(row.get('day_stop')), target.get('quantity')),
                'STRATEGY_DECISION_CHANGED',
                level=logging.INFO,
                component='STRATEGY',
                priority='HIGH' if reason in high_priority_reasons else 'NORMAL',
                contract_id=contract,
                position_id=position_id,
                reason=reason,
                direction=direction,
                candle_id=candle_id,
                last_price=tick.get('last'),
                day_high=high,
                day_low=low,
                long_trigger=str(lines['LONG']) if 'LONG' in lines else None,
                short_trigger=str(lines['SHORT']) if 'SHORT' in lines else None,
                open_offset=spec.get('open_offset'),
                stop_offset=spec.get('stop_offset'),
                profit_offset=spec.get('profit_offset'),
                quantity=target.get('quantity'),
                theory=target.get('theory') or (None if position is None else position.get('theory')),
                cap=target.get('cap') or (None if position is None else position.get('cap')),
                day_stop=bool(row.get('day_stop')),
                target_count=row.get('target_count'),
            )

    def _synchronize(self, state, frame, pending):
        seen = {fact['child_order_id'] for fact in frame['native'] if fact['kind'] == 'ORDER'}
        claimed = set(frame.get('sync_orders', []))
        if not claimed <= seen:
            raise TraderError('E_DSV_SYNC', 'Synchronization lists an order without an original snapshot in this round')
        missing = sorted(child for child in pending if child not in claimed and not execution_resolved(state['orders'][child]))
        missing_by_contract = {}
        for child in missing:
            missing_by_contract.setdefault(state['orders'][child]['contract_id'], []).append(child)
        prior_contracts = set(state.get('sync_pending_by_contract') or {})
        if missing_by_contract:
            state['sync_pending_by_contract'] = missing_by_contract
        else:
            state.pop('sync_pending_by_contract', None)
        for contract in sorted(prior_contracts | set(missing_by_contract)):
            c_missing = missing_by_contract.get(contract)
            if c_missing:
                unknown_c = [child for child in c_missing if state['orders'][child]['send_state'] == 'UNKNOWN']
                self._diag().observe_block(
                    ('synchronize_orders', contract),
                    active=True,
                    contract_id=contract,
                    reason='SYNCHRONIZE_PENDING_CHILDREN_MISSING',
                    detail=f'missing={",".join(c_missing)};unknown={",".join(unknown_c)}',
                )
            else:
                self._diag().observe_block(('synchronize_orders', contract), active=False, contract_id=contract)
        if missing:
            unknown_missing = [child for child in missing if state['orders'][child]['send_state'] == 'UNKNOWN']
            self._diag().observe_block(
                ('synchronize', 'ACCOUNT'),
                active=True,
                reason='SYNCHRONIZE_PENDING_CHILDREN_MISSING',
                detail=f'missing={",".join(missing)};unknown={",".join(unknown_missing)}',
            )
            if (
                not getattr(self, '_standalone_convergence', False)
                and state['symbols']
                and all(contract in missing_by_contract for contract in state['symbols'])
            ):
                state['synchronized'] = False
                return
        else:
            self._diag().observe_block(('synchronize', 'ACCOUNT'), active=False)
        for market in frame['market']:
            row = state['symbols'][market['contract_id']]
            position = row['position']
            if market['contract_id'] in missing_by_contract or row.get('detached_positions') or row.get('native_conflicts'):
                continue
            if market.get('standalone_external_model'):
                if position is not None and not self._controller.proves_position(
                        state, position, market, for_effect='REDUCE'):
                    row['ownership_conflict'] = 'POSITION_UNDERCOVERED'
                else:
                    row.pop('ownership_conflict', None)
                continue
            if position is not None and not self._controller.proves_position(state, position, market):
                proof_reason = self._controller._position_proof_reason(state, position, market)
                self._diag().observe_block(
                    ('synchronize_position', market['contract_id']),
                    active=True,
                    contract_id=market['contract_id'],
                    position_id=position['id'],
                    reason='SYNCHRONIZE_POSITION_MISMATCH',
                    detail=proof_reason,
                    dedupe_signature=('SYNCHRONIZE_POSITION_MISMATCH', (proof_reason or '').split('(', 1)[0]),
                )
                return
            self._diag().observe_block(('synchronize_position', market['contract_id']), active=False,
                                       contract_id=market['contract_id'])
        state['synchronized'] = True

    def _quote_fresh_for_open(self, market, tick, *, timing=None):
        """Evaluate whether a contract's quote is fresh enough to submit new OPEN orders.

        Separates timestamp integrity (``age_quality``) from actual freshness
        against ``max_quote_age_seconds`` (both source-time age and monotonic
        feed silence), while leaving protective exit and cancel gates untouched.
        """
        if tick is None:
            return False, 'QUOTE_UNAVAILABLE'
        quote_obs = market.get('quote_observation') or {}
        quality = quote_obs.get('age_quality')
        obs_reason = quote_obs.get('reason')
        if quality in {'SOURCE_ANOMALY', 'UNKNOWN'}:
            return False, obs_reason or quality
        if quality == 'CLOCK_UNVERIFIED' and obs_reason != 'QUOTE_LEADS_LOCAL_UTC':
            return False, obs_reason or 'CLOCK_UNVERIFIED'

        age_limit_sec = Decimal(str(self._trade.get('max_quote_age_seconds', 0)))
        if age_limit_sec > 0:
            age_limit_ns = age_limit_sec * NS_PER_SECOND
            if timing is not None:
                source = _utc(tick['native_time']).replace(microsecond=0)
                elapsed_ns = delta_ns(timing.sample.utc, source)
                if elapsed_ns > age_limit_ns:
                    return False, 'QUOTE_AGE'
                silence_raw = quote_obs.get('silence_ns')
                if silence_raw is not None and int(silence_raw) > age_limit_ns:
                    return False, 'QUOTE_AGE'
            else:
                if 'quote_age_seconds' in market and Decimal(str(market['quote_age_seconds'])) > age_limit_sec:
                    return False, 'QUOTE_AGE'
                source_age_raw = quote_obs.get('source_age_raw_ns')
                if source_age_raw is not None and int(source_age_raw) > age_limit_ns:
                    return False, 'QUOTE_AGE'
                silence_raw = quote_obs.get('silence_ns')
                if silence_raw is not None and int(silence_raw) > age_limit_ns:
                    return False, 'QUOTE_AGE'
        return True, None

    @staticmethod
    def _in_session(frame, market):
        if market.get('market_session_active') is False:
            return False
        now = _utc(market.get('wall_reads', {}).get('session', frame['wall_time']))
        return _utc(market['session_open']) <= now < _utc(market['session_close'])

    def _evaluate_symbol(self, state, row, market, frame, spec, *, timing=None):
        position, tick = row['position'], market['tick']
        if row.get('detached_positions') or row.get('native_conflicts'):
            if not row.get('native_conflicts') and position and 'close_request_at' in position:
                self._synchronize_protection_exit(state, position, market, frame, spec, timing=timing)
            return [{'reason': 'LATE_FILL_OWNERSHIP_REVIEW', 'rule_ids': ['I01', 'I02']}]
        if position is not None:
            if position.get('awaiting_start_arm') and not state['running']:
                return [{'reason': 'STARTUP_PROVED_AWAITING_START', 'rule_ids': ['D14']}]
            pos_trade, pos_spec = self._trade, spec
            if (timing and tick is not None and position['owned'] and (row.get('last_stop') or {}).get('until') is not None
                    and (position.get('rollback_exit') or {}).get('reason') == 'STOP_LOSS'
                    and self._in_session(frame, market)
                    and self._controller.proves_position(state, position, market)):
                # Recheck the stop while the original exit is still working, even on a cached quote.
                # Only the cooldown is renewed. The exit target and its synchronization timer are separate.
                _, triggers = protect(position | {'exit_target': None}, tick, pos_trade, pos_spec)
                if any(trigger['reason'] == 'STOP_LOSS' for trigger in triggers):
                    self._record_stop_cooldown(row, position, market, frame, timing)
            if 'close_request_at' in position:
                wait = self._synchronize_protection_exit(
                    state, position, market, frame, pos_spec, timing=timing, trade=pos_trade)
                if wait is not None:
                    return [wait]
            return self._maintain_position(
                row, position, market, frame, pos_spec,
                timing=timing, trade=pos_trade, trading_day=state['trading_day'],
            )
        if any(order['contract_id'] == market['contract_id'] and not execution_resolved(order)
               and not order.get('convergence_order') for order in state['orders'].values()):
            return [{'reason': 'UNRESOLVED_PRIOR_CHILD', 'rule_ids': ['I02']}]
        if not state['running']:
            return [{'reason': 'USER_STOPPED', 'rule_ids': ['D14']}]
        if market.get('standalone_external_model'):
            has_conv_pending = any(
                o.get('convergence_order') and o['contract_id'] == market['contract_id'] and not execution_resolved(o)
                for o in state['orders'].values()
            )
            if market.get('external_active_orders') or market['long_qty'] or market['short_qty'] or has_conv_pending:
                return [{'reason': 'CONVERGENCE_FLATTEN_PENDING', 'rule_ids': ['I01', 'I02']}]
        perm = market.get('market_permission') or {}
        if tick is None:
            phase = perm.get('market_phase')
            if phase in {'AUCTION_ORDERING', 'AUCTION_MATCH'} and not self._trade.get('participate_auction', False):
                return [{'reason': 'AUCTION_DISABLED', 'rule_ids': ['D06']}]
            if phase == 'HALTED':
                return [{'reason': 'MARKET_HALTED', 'rule_ids': ['D06']}]
            if phase in {'PRE_OPEN', 'INTRADAY_BREAK', 'CLOSED'}:
                return [{'reason': 'OUTSIDE_SESSION', 'rule_ids': ['D06']}]
            return [{'reason': 'QUOTE_UNAVAILABLE', 'rule_ids': ['D01']}]
        if perm and not perm.get('can_open', True):
            phase = perm.get('market_phase')
            if phase in {'AUCTION_ORDERING', 'AUCTION_MATCH'} and not self._trade.get('participate_auction', False):
                return [{'reason': 'AUCTION_DISABLED', 'rule_ids': ['D06']}]
            if phase == 'HALTED':
                return [{'reason': 'MARKET_HALTED', 'rule_ids': ['D06']}]
            if phase in {'PRE_OPEN', 'INTRADAY_BREAK', 'CLOSED'}:
                return [{'reason': 'OUTSIDE_SESSION', 'rule_ids': ['D06']}]
        if timing:
            if not self._in_session(frame, market):
                return [{'reason': 'OUTSIDE_SESSION', 'rule_ids': ['D06']}]
            age_limit = Decimal(self._trade['max_quote_age_seconds']) * NS_PER_SECOND
            source = _utc(tick['native_time']).replace(microsecond=0)
            if (age_limit > 0 and delta_ns(timing.sample.utc, source) > age_limit) or (
                    market.get('quote_fresh_for_open') is False and market.get('quote_fresh_reason') == 'QUOTE_AGE'):
                return [{'reason': 'QUOTE_AGE', 'rule_ids': ['D01']}]
            throttle = timing.elapsed(row, 'entry_throttle')
            cooldown = timing.elapsed(row, 'stop_cooldown')
            stop = row.get('last_stop') or {}
            stop_timer = timing.get(row, 'stop_cooldown')
            market.update(entry_throttle_active=throttle is not None and throttle < NS_PER_SECOND,
                          stop_cooldown_active=(stop.get('until') is not None and (
                              cooldown < int(stop_timer['duration_ns']) if cooldown is not None else True)))
        if frame.get('feed_entry_blocked'):
            return [{'reason': 'FEED_HEALTH_BLOCK', 'rule_ids': ['D01', 'I02']}]
        if market.get('standalone_external_model'):
            has_conv_pending = any(
                o.get('convergence_order') and o['contract_id'] == market['contract_id'] and not execution_resolved(o)
                for o in state['orders'].values()
            )
            if market.get('external_active_orders') or market['long_qty'] or market['short_qty'] or has_conv_pending:
                return [{'reason': 'CONVERGENCE_FLATTEN_PENDING', 'rule_ids': ['I01', 'I02']}]
        elif market['long_qty'] or market['short_qty'] or market.get('external_orders'):
            return [{'reason': 'UNOWNED_POSITION', 'rule_ids': ['I01', 'I02']}]
        if 'quote_age_seconds' in market:
            age_limit = float(self._trade['max_quote_age_seconds'])
            if age_limit > 0 and market['quote_age_seconds'] > age_limit:
                return [{'reason': 'QUOTE_AGE', 'rule_ids': ['D01']}]
        if self._sdk_port is not None:
            reason = self._sdk_port.opening_limit(state, market, spec,
                                                  _utc(frame.get('authorization_time', frame['wall_time'])))
            if reason:
                return [{'reason': reason, 'rule_ids': ['I02']}]
        rows = tuple(state['symbols'].values())
        active = sum(not candidate['day_stop'] for candidate in rows)
        # Source counts established strategy directions, independent of requested quantity.
        opened = sum(bool(candidate['position'] and candidate['position']['owned']) for candidate in rows)
        sizes = {'active_symbols': max(1, active), 'open_symbols': opened}
        decision = continuation_entry(row, frame, market, spec, self._trade, **sizes)
        if decision is not None:
            row['continuation_attempted'] = True
            rules = ['D05', 'D07']
        else:
            if tick['candle_id'] is None:
                return [{'reason': 'MINUTE_BAR_UNAVAILABLE', 'rule_ids': ['D03']}]
            allow_algo_split = False
            if self._algo_supervisor is not None and self._algo_supervisor.active:
                resolved_algo = self._algo_supervisor.config.resolve_for_contract(market['contract_id'])
                allow_algo_split = bool(
                    resolved_algo.enabled
                    and (resolved_algo.algorithm == 'TWAP' or resolved_algo.max_child_qty is not None)
                )
            decision = ordinary_entry(
                row, frame, market, spec, self._trade, allow_algo_split=allow_algo_split, **sizes,
            )
            rules = ['D01', 'D02', 'D04', 'D05', 'D06']
        if 'expiry_days_checked' in decision:
            row['expiry_days_checked'] = decision['expiry_days_checked']
        if 'consume' in decision:
            row['last_signal_bar'] = decision['consume']
        if decision.get('day_stop'):
            row['day_stop'] = True
            if decision.get('day_stop_reason'):
                row['day_stop_reason'] = decision['day_stop_reason']
                rules.append('D03')
        elif decision['reason'] == 'HYSTERESIS_NOT_READY':
            rules.append('D03')
        if 'target' in decision:
            goal = decision['target']
            row.update(last_order_ms=goal['order_ms'], last_order_direction=goal['direction'])
            row['target_count'] += 1
            if self._sdk_port is not None:
                state['sdk_scope_targets'] = state.get('sdk_scope_targets', 0) + 1
            position_id = 'position-' + uuid4().hex
            row['position'] = goal | {'id': position_id, 'target_id': 'target-' + uuid4().hex,
                                      'target_revision': 1, 'target_reason': decision['reason'],
                                      'target_fact_sequence': frame['sequence'],
                                      'owned': 0, 'entry_filled': 0,
                                      'entry_notional': '0', 'children': [], 'entry_stopped': False,
                                      'peak': '0', 'protected': False, 'half_stage': 0, 'exit_target': None,
                                      'open_day': state['trading_day'], 'fills': [],
                                      'entry_kind': decision['reason'], 'contract_id': market['contract_id'],
                                      'multiplier': market.get('multiplier')}
            if self._sdk_port is not None:
                row['position']['sdk_multiplier'] = market['multiplier']
            if timing:
                position = row['position']
                timing.arm(row, 'entry_throttle', market['contract_id'], 1)
                timing.arm(position, 'entry_confirm', position['id'], self._trade['entry_confirm_timeout'], strict=True)
                if position['mode'] == 'PASSIVE':
                    timing.arm(position, 'passive_wait', position['id'], self._trade.get('passive_wait_seconds', '3'))
                if position['mode'] != 'ACTIVE':
                    timing.arm(position, 'price_context', position['id'], 90, strict=True)
        decisions = []
        if decision.pop('geometry_block', False):
            decisions.append({'reason': 'GEOMETRY_BLOCK', 'rule_ids': ['D02']})
        decisions.append(decision | {'rule_ids': rules})
        return decisions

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
                for row in state['symbols'].values():
                    if row['position'] is not None:
                        row['position'].pop('awaiting_start_arm', None)
                        row['position']['activated_in_boot'] = True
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
            for position_id in requested:
                position = current[position_id]
                position.pop('awaiting_start_arm', None)
                position['activated_in_boot'] = True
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
            return [{'reason': 'BROKER_FACTS_RECONCILED', 'sequence': state['sequence'],
                     'rule_ids': ['I01', 'I02']}], []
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
