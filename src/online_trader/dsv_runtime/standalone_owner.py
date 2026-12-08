"""Construct the explicit DSV owner inside one Standalone Runtime boot.

This factory deliberately does not expose a pipe, start entries or select a
desktop route.  The Standalone lifecycle owns those decisions.  It only binds
an already synchronized SDK connection to the current temporary Journal.
"""

import copy
from concurrent.futures import Future
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
import inspect
import logging
from threading import Event
import time

from online_trader.configuration.dsv import DsvProfile
from online_trader.contracts.codec import content_hash, payload_hash
from online_trader.contracts.context import ContextRegistry
from online_trader.contracts.validation import validate_message
from online_trader.domain.values import identifier, sequence
from online_trader.dsv_runtime.month_stop_history import restore_month_stop_history
from online_trader.dsv_runtime.order_risk import execution_resolved
from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_runtime.standalone_commands import translate_workbench_command
from online_trader.dsv_runtime.standalone_projection import (
    projection_batch, workbench_positions, workbench_view,
)
from online_trader.errors import TraderError
from online_trader.runtime.maintenance_policy import evaluate_responsibility
from online_trader.runtime.startup_metadata import SDK_VERSION

_LOGGER = logging.getLogger(__name__)


def _utc_now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _parameters_saved(receipt):
    return any(item.get('reason') == 'DSV_PARAMETERS_SAVED' for item in receipt.get('decisions', ()))


def _classify_cancel_outcome(decision: dict, effect: dict | None, order: dict | None) -> tuple[str, str | None]:
    reason = decision.get('reason')
    if reason == 'USER_CANCEL' and effect is not None:
        effect_id = effect.get('id')
        cancel_seq = effect.get('cancel_seq')
        dispatch = (order or {}).get('last_cancel_dispatch')
        matched = (
            isinstance(dispatch, dict)
            and dispatch.get('effect_id') == effect_id
            and (cancel_seq is None or dispatch.get('cancel_seq') == cancel_seq)
        )
        if matched:
            result = dispatch.get('result')
            error_code = dispatch.get('error_code')
            detail = dispatch.get('detail')
        else:
            rejection = (order or {}).get('local_cancel_rejection')
            if (
                isinstance(rejection, dict)
                and rejection.get('effect_id') == effect_id
                and (cancel_seq is None or rejection.get('cancel_seq') in {None, cancel_seq})
            ):
                result = 'DEFINITELY_NOT_SENT'
                error_code = rejection.get('error_code')
                detail = (rejection.get('exception') or {}).get('message')
            else:
                status = (order or {}).get('cancel_status')
                result = status if status in {'CALL_RETURNED', 'UNKNOWN'} else 'UNKNOWN'
                error_code = None
                detail = None
        if result == 'CALL_RETURNED':
            return 'SUBMITTED', None
        if result == 'UNKNOWN':
            return 'UNKNOWN', None
        if error_code == 'E_DSV_MARKET_PHASE':
            return 'MARKET_PHASE', detail
        if error_code == 'E_DSV_SDK_CANCEL_RISK':
            return 'RISK_REFUSED', detail
        if error_code == 'E_DSV_SDK_SCOPE' and (
            (order is not None and execution_resolved(order))
            or (
                isinstance(detail, str)
                and ('already terminal' in detail.lower() or 'already absent' in detail.lower())
            )
        ):
            return 'ALREADY_TERMINAL', None
        return 'NOT_SENT', detail or error_code
    if reason == 'USER_CANCEL' and effect is None:
        if (order or {}).get('cancel_status') in {'SEND_POSSIBLE', 'UNKNOWN'}:
            return 'UNKNOWN', None
        if order is not None and execution_resolved(order):
            return 'ALREADY_TERMINAL', None
        return 'UNKNOWN', None
    if reason == 'CANCEL_AWAITING_NATIVE_RESULT':
        return 'IN_FLIGHT', None
    if reason == 'CANCEL_RETRY_COOLDOWN':
        return 'COOLDOWN', None
    if order is not None and execution_resolved(order):
        return 'ALREADY_TERMINAL', None
    return 'UNAVAILABLE', None


def _summarize_cancel_command_reason(decisions, effects, state: dict) -> str:
    items = [item for item in decisions if isinstance(item, dict)]
    if not items or all(item.get('reason') == 'NO_OWNED_ORDERS' for item in items):
        return '当前没有可撤销的活动委托。'
    effects_by_id = {
        eff['id']: eff for eff in (effects or ())
        if isinstance(eff, dict) and eff.get('kind') == 'CANCEL' and eff.get('id')
    }
    effects_by_child = {
        eff['child_order_id']: eff for eff in (effects or ())
        if isinstance(eff, dict) and eff.get('kind') == 'CANCEL' and eff.get('child_order_id')
    }
    orders = state.get('orders') or {}
    outcomes: list[tuple[str, str | None]] = []
    for item in items:
        if item.get('reason') == 'NO_OWNED_ORDERS':
            continue
        cid = item.get('child_order_id')
        eff_id = item.get('cancel_effect_id')
        effect = effects_by_id.get(eff_id) if eff_id else effects_by_child.get(cid)
        order = orders.get(cid) if cid else None
        outcomes.append(_classify_cancel_outcome(item, effect, order))
    if not outcomes:
        return '当前没有可撤销的活动委托。'
    if len(outcomes) == 1:
        cat, detail = outcomes[0]
        if cat == 'SUBMITTED':
            return '撤单请求已提交，等待柜台回报。'
        if cat == 'UNKNOWN':
            return '撤单请求结果未知，待柜台核对。'
        if cat == 'MARKET_PHASE':
            return '撤单未发送：当前交易阶段不允许撤单。'
        if cat == 'RISK_REFUSED':
            return f'撤单未发送：柜台/SDK风控拒绝（{detail}）。' if detail else '撤单未发送：柜台/SDK风控拒绝。'
        if cat == 'ALREADY_TERMINAL':
            return '委托已结束，无需撤单。'
        if cat == 'IN_FLIGHT':
            return '已有撤单请求在途，正等待原撤单回报。'
        if cat == 'COOLDOWN':
            return '撤单发送间隔未满，请稍后再试。'
        if cat == 'NOT_SENT':
            return f'撤单未发送：{detail}。' if detail else '撤单未发送：前置校验未通过。'
        return '当前委托状态不支持撤单。'

    counts: dict[str, int] = {}
    for cat, _detail in outcomes:
        counts[cat] = counts.get(cat, 0) + 1
    total = len(outcomes)
    if len(counts) == 1:
        cat = next(iter(counts))
        if cat == 'SUBMITTED':
            return f'撤单请求已提交（共 {total} 笔），等待柜台回报。'
        if cat == 'UNKNOWN':
            return f'撤单结果待核对（共 {total} 笔）。'
        if cat == 'MARKET_PHASE':
            return f'撤单未发送：当前交易阶段不允许撤单（共 {total} 笔）。'
        if cat == 'RISK_REFUSED':
            return f'撤单未发送：柜台/SDK风控拒绝（共 {total} 笔）。'
        if cat == 'ALREADY_TERMINAL':
            return f'所选 {total} 笔委托均已结束，无需撤单。'
        if cat == 'IN_FLIGHT':
            return f'所选 {total} 笔委托已有撤单请求在途，正等待原撤单回报。'
        if cat == 'COOLDOWN':
            return f'所选 {total} 笔委托撤单间隔未满，请稍后再试。'
        if cat == 'NOT_SENT':
            return f'撤单未发送：前置校验未通过（共 {total} 笔）。'
        return f'所选 {total} 笔委托当前均不可撤单。'

    parts: list[str] = []
    if counts.get('SUBMITTED'):
        parts.append(f'已提交 {counts["SUBMITTED"]} 笔')
    if counts.get('UNKNOWN'):
        parts.append(f'结果待核对 {counts["UNKNOWN"]} 笔')
    if counts.get('IN_FLIGHT'):
        parts.append(f'已在途 {counts["IN_FLIGHT"]} 笔')
    if counts.get('COOLDOWN'):
        parts.append(f'间隔未满 {counts["COOLDOWN"]} 笔')
    if counts.get('ALREADY_TERMINAL'):
        parts.append(f'已结束无需撤单 {counts["ALREADY_TERMINAL"]} 笔')
    failed_sub: list[str] = []
    if counts.get('MARKET_PHASE'):
        failed_sub.append(f'交易阶段不允许 {counts["MARKET_PHASE"]} 笔')
    if counts.get('RISK_REFUSED'):
        failed_sub.append(f'风控拒绝 {counts["RISK_REFUSED"]} 笔')
    if counts.get('NOT_SENT'):
        failed_sub.append(f'校验未通过 {counts["NOT_SENT"]} 笔')
    if counts.get('UNAVAILABLE'):
        failed_sub.append(f'不可撤单 {counts["UNAVAILABLE"]} 笔')
    failed_total = sum(counts.get(k, 0) for k in ('MARKET_PHASE', 'RISK_REFUSED', 'NOT_SENT', 'UNAVAILABLE'))
    if failed_total:
        parts.append(f'未发送 {failed_total} 笔（{"、".join(failed_sub)}）')
    return '批量撤单结果：' + '，'.join(parts) + '。'


class StandaloneDsvOwner:
    """One-thread facade consumed by the existing Standalone lifecycle."""

    def __init__(self, session, adapter, connection, profile, binding, configuration_revision):
        self.session, self.adapter, self.connection = session, adapter, connection
        self.profile, self.binding = profile, binding
        seeder = getattr(session, 'seed_config_revision', None)
        if callable(seeder):
            seeder(str(configuration_revision))
        elif hasattr(session, '_state') and isinstance(session._state, dict):
            session._state.setdefault('config_revision', str(configuration_revision))
        # Persist hook: receives the validated candidate before it is applied and
        # returns a token that ``on_parameters_restore`` uses to undo the write.
        self.on_parameters_saved = None
        self.on_parameters_restore = None
        self.on_parameters_marker_write = None
        self.on_parameters_marker_clear = None
        self.closed = False
        self.runtime_protocol = 'DSV_TARGET/1'
        self.kernel_epoch = 1
        self.contexts = ContextRegistry(self.boot_id, self.account_key)
        self.control = self
        self._pending = []
        self._pending_hot_add = None
        self._command_receipts = {}
        self.metrics = {}
        self._latest_account_snapshot = None
        self._last_non_trading_account_capture = None
        self._account_capture_seq: int = 0
        self._latest_decisions = {}
        self.run_directory = None
        self._projection_seq = 1
        self._authority_generation = 0
        self._track_commit_views = True
        self.publication_status = None
        self.stop_event = Event()
        self._shutdown_after_flatten = False
        self.strategy_intent = 'STOPPED'
        self.has_start_pending = False
        self.maintenance = None
        self.maintenance_completion = None
        self._maintenance_verified_step = False
        self.config_apply_pending = False
        self.config_recovery_notice = None
        self._history_sync_requested = False
        step_fn = getattr(adapter, 'step', None)
        self._adapter_accepts_force_full_round = (
            callable(step_fn) and 'force_full_round' in inspect.signature(step_fn).parameters
        )
        self._commit_views = [self.snapshot()]

    def set_stream_tracking(self, enabled):
        self._track_commit_views = bool(enabled)
        if not self._track_commit_views:
            self._commit_views.clear()

    @property
    def configuration_revision(self) -> str:
        """Read-only view of DsvSession's single authoritative config_revision."""
        rev = getattr(self.session, 'config_revision', None)
        if rev is not None:
            return str(rev)
        state = getattr(self.session, '_state', None)
        if isinstance(state, dict) and state.get('config_revision') is not None:
            return str(state['config_revision'])
        return '1'

    @configuration_revision.setter
    def configuration_revision(self, value: str) -> None:
        if hasattr(self.session, '_state') and isinstance(self.session._state, dict):
            self.session._state['config_revision'] = str(value)

    @property
    def authority_generation(self):
        return self._authority_generation

    @property
    def revisions(self):
        revision = str(self.durable_sequence())
        return {'state_revision': revision, 'risk_revision': revision,
                'config_revision': self.configuration_revision,
                'authority_revision': revision}

    @property
    def boot_id(self):
        return self.binding.boot_id

    @property
    def account_key(self):
        return self.binding.account_key

    def _check_owner(self):
        self.session._check_owner()

    def durable_sequence(self) -> int:
        """Return the current Journal durable sequence without copying state."""
        self._check_owner()
        return max(1, int(self.session._state.get('sequence') or 0))

    def projection_sequence(self) -> int:
        """Return the current Workbench projection sequence without copying state."""
        self._check_owner()
        return max(1, int(self._projection_seq or self.session._state.get('sequence') or 0))

    def health_summary(self) -> dict:
        """Return immutable scalar health/authority fields without deep-copying session state."""
        self._check_owner()
        raw = self.session._state
        symbols = raw.get('symbols') or {}
        sync_pending_map = raw.get('sync_pending_by_contract') or {}
        all_contracts_isolated = bool(symbols) and all(
            contract in sync_pending_map for contract in symbols
        )
        synchronized = bool(raw.get('synchronized'))
        fault_code = raw.get('owner_fault_code')
        ready = (
            synchronized
            and not all_contracts_isolated
            and not bool(raw.get('clock_recovery_required'))
            and not fault_code
        )
        return {
            'synchronized': synchronized,
            'running': bool(raw.get('running')),
            'owner_fault_code': fault_code,
            'storage_failed': bool(getattr(self.session, '_failed', False)),
            'trading_day': raw.get('trading_day'),
            'sequence': max(1, int(raw.get('sequence') or 0)),
            'projection_seq': self._projection_seq,
            'kernel_state': 'READY' if ready else 'RECONCILING',
        }

    def set_initial_start_pending(self, pending):
        self.has_start_pending = bool(pending)

    def responsibility_summary(self, *, snapshot=None, ignore_maintenance=False):
        state = self.snapshot() if snapshot is None else snapshot
        return evaluate_responsibility(
            state,
            strategy_intent=self.strategy_intent,
            has_start_pending=self.has_start_pending,
            maintenance=None if ignore_maintenance else self.maintenance,
            pending_commands=bool(self._pending),
        )

    def snapshot(self):
        state = self.session.snapshot()
        state['projection_seq'] = self._projection_seq
        state['storage_failed'] = bool(getattr(self.session, '_failed', False))
        state['retired_positions'] = copy.deepcopy(self.session._state.get('retired_positions', {}))
        if self._latest_account_snapshot is not None:
            state['account_snapshot'] = copy.deepcopy(self._latest_account_snapshot)
        state['latest_decisions'] = copy.deepcopy(self._latest_decisions)
        if self.run_directory is not None:
            state['run_directory'] = self.run_directory
        state['runtime_commands'] = [copy.deepcopy(value)
                                     for value in list(self._command_receipts.values())[-64:]]
        state['strategy_intent'] = self.strategy_intent
        state['has_start_pending'] = self.has_start_pending
        state['maintenance'] = copy.deepcopy(self.maintenance)
        if self.maintenance_completion is not None:
            state['maintenance_completion'] = copy.deepcopy(self.maintenance_completion)
        if self.config_recovery_notice is not None:
            state['config_recovery_notice'] = copy.deepcopy(self.config_recovery_notice)
        algo_supervisor = getattr(self.session, '_algo_supervisor', None)
        if algo_supervisor is not None:
            state['algorithm_execution'] = algo_supervisor.status_summary()
        market_feed_manager = getattr(self.adapter, '_market_feed_manager', None)
        if market_feed_manager is not None:
            try:
                state['market_feed'] = market_feed_manager.projection_summary()
            except Exception as error:
                _LOGGER.warning('Auxiliary market feed summary failed: %s', error)
                state['market_feed'] = None
        state['responsibility_summary'] = evaluate_responsibility(
            state,
            strategy_intent=self.strategy_intent,
            has_start_pending=self.has_start_pending,
            maintenance=self.maintenance,
            pending_commands=bool(self._pending),
        )
        return state

    def projection(self):
        return projection_batch(self.snapshot())

    def workbench(self):
        return workbench_view(self.snapshot(), profile=self.profile, adapter=self.adapter,
                              configuration_revision=self.configuration_revision)

    def _capture_projection_inputs(self, snapshot, profile_record):
        adapter = self.adapter
        capture = getattr(adapter, 'projection_market_snapshot', None)
        if callable(capture):
            contracts = [item['code'] for item in profile_record['settings']['symbols']]
            return capture(contracts, snapshot.get('trading_day'), snapshot.get('symbols'))
        from online_trader.dsv_runtime.standalone_projection import _schedule_display
        contracts = [item['code'] for item in profile_record['settings']['symbols']]
        dispatch_copy = {}
        details_copy = {}
        detail_reader = getattr(adapter, 'display_market_details', None)
        for contract in contracts:
            market = getattr(adapter, 'dispatch_market', {}).get(contract) or {}
            mtick = (market.get('ticks') or [None])[-1]
            dispatch_copy[contract] = {
                key: market.get(key)
                for key in ('long_qty', 'short_qty', 'margin_per_lot', 'multiplier', 'market_session_active', 'market_permission')
            }
            if mtick is not None and mtick.get('last') is not None:
                dispatch_copy[contract]['last_price'] = mtick.get('last')
            if callable(detail_reader):
                sym = (snapshot.get('symbols') or {}).get(contract) or {}
                tick = sym.get('tick') or {}
                quote_obs = sym.get('quote_observation') or {}
                fresh = bool(tick and quote_obs.get('age_quality') == 'VALID'
                             and sym.get('market_session_active') is not False)
                details = detail_reader(contract, snapshot.get('trading_day'), fresh=fresh)
                if details:
                    details_copy[contract] = details
        unconfigured_dispatch = {}
        configured_set = set(contracts)
        for contract, market in (getattr(adapter, 'dispatch_market', {}) or {}).items():
            if contract in configured_set:
                continue
            utick = (market.get('ticks') or [None])[-1]
            unconfigured_dispatch[contract] = {
                'long_qty': market.get('long_qty', 0),
                'short_qty': market.get('short_qty', 0),
                'long_today': market.get('long_today', 0),
                'long_historical': market.get('long_historical', 0),
                'short_today': market.get('short_today', 0),
                'short_historical': market.get('short_historical', 0),
                'market_session_active': market.get('market_session_active', False),
                'market_permission': market.get('market_permission'),
                'last_price': None if utick is None else utick.get('last'),
                'calendar_reason': market.get('calendar_reason'),
            }
        bar_reader = getattr(adapter, 'minute_chart_bars', None)
        minute_bars = bar_reader() if callable(bar_reader) else {}
        return {
            'profile_hash': self.profile.content_hash,
            'calendar_hash': adapter.grant.value['calendar_hash'],
            'broker_connected': bool(adapter.connection and adapter.connection.broker_connected),
            'adapter_synchronized': bool(adapter.synchronized),
            'clock_health': copy.deepcopy(getattr(adapter, '_health', None)),
            'market_health': copy.deepcopy(getattr(adapter, 'market_health', None)),
            'schedule_display': _schedule_display(adapter, snapshot.get('trading_day'), contracts),
            'dispatch_market': dispatch_copy,
            'unconfigured_dispatch_market': unconfigured_dispatch,
            'market_details': details_copy,
            'minute_bars': minute_bars,
        }

    def prepare_workbench_publication(self):
        snapshot = self.snapshot()
        profile_record = copy.deepcopy(self.profile.to_record())
        configuration_revision = self.configuration_revision
        projection_inputs = self._capture_projection_inputs(snapshot, profile_record)

        def complete():
            base = projection_batch(snapshot)
            view = workbench_view(
                snapshot,
                profile=profile_record,
                configuration_revision=configuration_revision,
                projection_inputs=projection_inputs,
                base_projection=base,
                embed_status_projection=False,
            )
            return base, view
        return complete

    def positions(self, after=None):
        return workbench_positions(self.snapshot(), after)

    def consume_history_sync_request(self):
        """Return True once when a workbench reconciliation requested immediate history capture."""
        requested = self._history_sync_requested
        self._history_sync_requested = False
        return requested

    def native_account_snapshot(self):
        """Read one complete broker observation from this owner's SDK connection.

        This value is publication/cache input only.  Target accounting continues
        to consume the ordered facts processed by ``step``.
        """
        self._check_owner()
        if (not self.connection.broker_connected or self.connection.read_only
                or not self.connection.complete()):
            return None
        snapshot = self.connection.snapshot()
        if (snapshot.get('account_key') != self.account_key or not snapshot.get('complete')
                or snapshot.get('trading_day') is None
                or not isinstance(snapshot.get('funds'), dict)
                or snapshot['funds'].get('balance') is None):
            return None
        self._latest_account_snapshot = copy.deepcopy({
            key: snapshot[key] for key in ('trading_day', 'source_epoch', 'funds')
        })
        self._account_capture_seq += 1
        self._last_non_trading_account_capture = (
            snapshot,
            time.monotonic(),
            self.account_key,
            snapshot.get('source_epoch'),
            self._account_capture_seq,
        )
        return snapshot

    def last_account_capture_seq(self) -> int | None:
        """Return the monotonic capture sequence of the most recent account snapshot."""
        self._check_owner()
        cached = self._last_non_trading_account_capture
        if cached is not None:
            return cached[4]
        return self._account_capture_seq or None

    def reusable_account_snapshot(self, *, max_age_seconds: float = 5.0):
        """Return a recent non-trading broker account snapshot when identity, epoch, and age match."""
        self._check_owner()
        if (not self.connection.broker_connected or self.connection.read_only
                or not self.connection.complete()):
            return None
        cached = self._last_non_trading_account_capture
        if cached is not None:
            snapshot, captured_at, cached_account, cached_epoch, _capture_seq = cached
            current_epoch = getattr(self.connection, 'source_epoch', None)
            if (
                cached_account == self.account_key
                and (current_epoch is None or cached_epoch == current_epoch)
                and (time.monotonic() - captured_at) <= max_age_seconds
            ):
                return snapshot
        return self.native_account_snapshot()

    def command(self, body):
        command = translate_workbench_command(
            body, self.session.snapshot(), runtime_boot_id=self.boot_id,
            configuration_revision=self.configuration_revision)
        if self.maintenance is not None and command['action'] in {'START', 'SAVE_PARAMETERS', 'MANUAL_OPEN'}:
            raise TraderError('E_NOT_READY', '维护停机进行中，已禁止启动或修改生效配置')
        if command['action'] == 'SAFE_STOP_FOR_MAINTENANCE':
            summary = self.responsibility_summary()
            prep = self.session.prepare_shutdown()
            if not summary['maintenance_allowed'] or not prep['ready']:
                blockers = ','.join(summary['blockers']) or 'RESPONSIBILITY_ACTIVE'
                raise TraderError(
                    'E_NOT_READY',
                    f'当前存在未结交易责任或异常，无法执行无平仓维护停机（{blockers}）',
                )
            self.session.record_maintenance_event('MAINTENANCE_STOP_REQUESTED', {
                'command_id': command['id'],
                'reason': command['reason'],
                'boot_id': self.boot_id,
                'account_key': self.account_key,
                'responsibility': summary,
            })
            self.maintenance = {
                'command_id': command['id'],
                'reason': command['reason'],
                'state': 'VERIFYING',
            }
            self.strategy_intent = 'STOPPED'
            self.has_start_pending = False
            self._maintenance_verified_step = False
            self._authority_generation += 1
            self._projection_seq += 1
            if self._track_commit_views:
                self._commit_views.append(self.snapshot())
            self._update_stop_ready()
            return {
                'type': 'COMMAND',
                'input_id': command['id'],
                'state_after_digest': content_hash(summary),
                'decisions': [{'reason': 'MAINTENANCE_STOP_REQUESTED', 'rule_ids': ['M01']}],
                'effects': [],
            }
        if command['action'] == 'SAVE_PARAMETERS':
            receipt = self._save_parameters(command)
        else:
            receipt = self.adapter.command(self.session, command)
        if command['action'] in {'RECONCILE', 'REFRESH_STARTUP_EVIDENCE'}:
            self._history_sync_requested = True
        if command['action'] == 'START':
            self.strategy_intent = 'RUNNING'
            self.has_start_pending = False
            self.config_recovery_notice = None
        elif command['action'] in {'STOP', 'FLATTEN_STOP'}:
            self.strategy_intent = 'STOPPED'
            self.has_start_pending = False
        if command['action'] in {'START', 'STOP', 'FLATTEN_STOP'}:
            self._authority_generation += 1
        if command['action'] == 'FLATTEN_STOP':
            self._shutdown_after_flatten = True
        if command['action'] == 'SAVE_PARAMETERS' and _parameters_saved(receipt):
            self.profile = DsvProfile.from_record(command['profile'])
        self._projection_seq += 1
        if self._track_commit_views:
            self._commit_views.append(self.snapshot())
        self._update_stop_ready()
        return receipt

    def _run_adapter_save(self, command, prepared=None):
        if prepared is None:
            return self.adapter.command(self.session, command)
        return self.adapter.command(self.session, command, prepared_contracts=prepared)

    def _persist_and_apply_parameters(self, command, candidate, prepared):
        if candidate is None or not callable(self.on_parameters_saved):
            return self._run_adapter_save(command, prepared)
        if callable(self.on_parameters_marker_write):
            self.on_parameters_marker_write(
                old_hash=self.profile.content_hash,
                new_hash=candidate.content_hash,
                apply_id=command.get('id'),
            )
        restore_token = self.on_parameters_saved(candidate)
        try:
            receipt = self._run_adapter_save(command, prepared)
        except BaseException as error:
            if self.session._state.get('profile_hash') == candidate.content_hash:
                raise TraderError(
                    'E_DSV_OWNER',
                    '参数已提交执行账本但未能完整应用；Runtime 停止以免参数事实分裂。') from error
            self._restore_parameters(restore_token)
            self._clear_parameters_marker(strict=False)
            raise
        if not _parameters_saved(receipt):
            self._restore_parameters(restore_token)
            self._clear_parameters_marker(strict=False)
            return receipt
        self._clear_parameters_marker(strict=True)
        return receipt

    def _save_parameters(self, command):
        """Persist the user configuration first, then apply it in this owner turn.

        A validation or file failure leaves the active profile, configuration
        revision, ledger and trading engine unchanged.  If newly added contracts
        need SDK quote metadata that has not arrived yet, defer preparation into
        a bounded P3 background state machine instead of blocking the Owner loop.
        """
        if self._pending_hot_add is not None:
            raise TraderError('E_NOT_READY', '上一条新增合约参数仍在准备行情资料，请稍候完成后再保存。')
        candidate = self.session.check_parameter_save(command)
        prepared = None
        if candidate is not None and command.get('added_contracts'):
            probe_fn = getattr(self.adapter, 'probe_added_contract_quotes', None)
            finalize_fn = getattr(self.adapter, 'finalize_prepared_added_contracts', None)
            if callable(probe_fn) and callable(finalize_fn):
                status, quotes, multipliers, schedules = probe_fn(command['added_contracts'])
                if status == 'PENDING':
                    self._pending_hot_add = {
                        'command': copy.deepcopy(command),
                        'candidate': candidate,
                        'added_contracts': tuple(command['added_contracts']),
                        'quotes': quotes,
                        'deadline_mono': time.monotonic() + 8.0,
                        'command_body': None,
                        'payload_hash': None,
                    }
                    return {
                        'type': 'COMMAND',
                        'input_id': command['id'],
                        'state_after_digest': content_hash({'pending_hot_add': list(command['added_contracts'])}),
                        'decisions': [{
                            'reason': 'HOT_ADD_METADATA_PENDING',
                            'added_contracts': list(command['added_contracts']),
                            'rule_ids': ['D14'],
                        }],
                        'effects': [],
                    }
                prepared = finalize_fn(
                    self.session, command['added_contracts'], candidate, quotes, multipliers, schedules,
                )
            elif callable(getattr(self.adapter, 'prepare_added_contracts', None)):
                prepared = self.adapter.prepare_added_contracts(
                    self.session, command['added_contracts'], candidate,
                )
        return self._persist_and_apply_parameters(command, candidate, prepared)

    def advance_pending_control_tasks(self, *, budget_ms: float = 15.0) -> bool:
        """Advance low-priority (P3) control-plane tasks without blocking P0 risk protection."""
        self._check_owner()
        job = self._pending_hot_add
        if job is None:
            return False
        started_ns = time.monotonic_ns()
        probe_fn = getattr(self.adapter, 'probe_added_contract_quotes', None)
        finalize_fn = getattr(self.adapter, 'finalize_prepared_added_contracts', None)
        if not callable(probe_fn) or not callable(finalize_fn):
            self._finish_pending_hot_add(job, status='FAILED', error_code='E_NOT_READY',
                                         reason='当前适配器不支持异步新增合约准备。')
            return True
        try:
            status, quotes, multipliers, schedules = probe_fn(
                job['added_contracts'], existing_quotes=job['quotes'],
            )
            job['quotes'] = quotes
            if status == 'PENDING':
                if time.monotonic() >= job['deadline_mono']:
                    self._finish_pending_hot_add(
                        job,
                        status='FAILED',
                        error_code='E_STARTUP_METADATA',
                        reason='新增合约行情资料在 8 秒内未就绪，参数未生效，请检查行情连接后重试。',
                    )
                    return True
                return False
            prepared = finalize_fn(
                self.session,
                job['added_contracts'],
                job['candidate'],
                quotes,
                multipliers,
                schedules,
            )
            receipt = self._persist_and_apply_parameters(job['command'], job['candidate'], prepared)
            if _parameters_saved(receipt):
                self.profile = DsvProfile.from_record(job['command']['profile'])
                self._finish_pending_hot_add(
                    job,
                    status='SUCCEEDED',
                    error_code='NONE',
                    reason='新合约参数已保存并生效，已开始同步行情。',
                    evidence_id=str(receipt.get('state_after_digest') or '')[:32],
                )
            else:
                self._finish_pending_hot_add(
                    job,
                    status='SUCCEEDED',
                    error_code='NONE',
                    reason='参数未发生变化。',
                    evidence_id=str(receipt.get('state_after_digest') or '')[:32],
                )
            return True
        except TraderError as error:
            if error.code in {'E_DSV_STORE', 'E_DSV_OWNER', 'E_DSV_SDK_OWNER'}:
                self._pending_hot_add = None
                raise
            self._finish_pending_hot_add(
                job,
                status='FAILED',
                error_code=error.code,
                reason=str(error),
            )
            return True
        finally:
            elapsed_ms = (time.monotonic_ns() - started_ns) / 1_000_000
            self.metrics['p3_control_duration_ms'] = round(elapsed_ms, 3)

    def _finish_pending_hot_add(
        self,
        job: dict,
        *,
        status: str,
        error_code: str,
        reason: str,
        evidence_id: str | None = None,
    ) -> None:
        self._pending_hot_add = None
        self._projection_seq += 1
        if self._track_commit_views:
            self._commit_views.append(self.snapshot())
        command_body = job.get('command_body')
        digest = job.get('payload_hash')
        if command_body is None or digest is None:
            return
        state = self.snapshot()
        seq = str(max(1, int(state.get('projection_seq') or state.get('sequence') or 0)))
        command_id = command_body['command_id']
        result = {
            'command_id': command_id,
            'payload_hash': digest,
            'status': status,
            'receipt_revision': '2',
            'tx_id': 'target-' + content_hash(command_id)[:40],
            'event_seq': seq,
            'durable_seq': seq,
            'state_revision': seq,
            'error_code': error_code,
            'reason': reason,
            'evidence_ids': [evidence_id or content_hash(reason)[:32]],
        }
        self.session.record_runtime_command_receipt(command_body, result, allow_progress=True)
        self._command_receipts[command_id] = copy.deepcopy(result)

    def _clear_parameters_marker(self, *, strict=True):
        if not callable(self.on_parameters_marker_clear):
            return
        try:
            self.on_parameters_marker_clear()
        except Exception as error:
            if strict:
                self.session._failed = True
                raise TraderError(
                    'E_DSV_OWNER',
                    '参数已生效，但清理待应用标记失败；下次启动需核对配置一致性。',
                ) from error

    def _restore_parameters(self, token):
        if not callable(self.on_parameters_restore):
            return
        try:
            self.on_parameters_restore(token)
        except Exception as error:
            raise TraderError(
                'E_DSV_OWNER',
                '参数未生效，但本地参数文件未能恢复；Runtime 停止以免下次启动使用未生效的参数。') from error

    def start_confirmed(self):
        """Enable entries after the desktop request and first complete frame."""
        if self.maintenance is not None:
            raise TraderError('E_NOT_READY', '维护停机进行中，已禁止自动启动策略')
        if self.config_apply_pending:
            raise TraderError('E_NOT_READY', '上次参数保存曾中断，已禁止自动启动策略，请核对参数后手动启动')
        receipt = self.adapter.command(self.session, {
            'id': 'standalone-confirmed-start-' + self.boot_id,
            'action': 'START',
        })
        self.strategy_intent = 'RUNNING'
        self.has_start_pending = False
        self._authority_generation += 1
        self._projection_seq += 1
        self._commit_views.append(self.snapshot())
        return receipt

    def receipt(self, command_id):
        return self.session.command_receipt(command_id)

    def step(self, *, trading_day, complete):
        verifying = self.maintenance is not None
        if verifying and self._adapter_accepts_force_full_round:
            receipt = self.adapter.step(
                self.session, trading_day=trading_day, complete=complete, force_full_round=True,
            )
        else:
            receipt = self.adapter.step(self.session, trading_day=trading_day, complete=complete)
        if (
            self.strategy_intent == 'RUNNING'
            and not bool(self.session._state.get('running'))
            and not bool(getattr(self.adapter, 'clock_resume_pending', False))
        ):
            self.strategy_intent = 'STOPPED'
        if self.maintenance is not None and receipt is not None and receipt.get('type') != 'DISCONNECTED':
            self._maintenance_verified_step = True
        if receipt is not None:
            configured_contracts = getattr(self.adapter, 'contracts', None)
            if not configured_contracts:
                configured_contracts = {
                    row['code']
                    for row in self.profile.to_record().get('settings', {}).get('symbols', ())
                    if 'code' in row
                }
            grouped = {}
            for decision in receipt.get('decisions', ()):
                contract = decision.get('contract_id')
                if contract in configured_contracts:
                    grouped.setdefault(contract, []).append(copy.deepcopy(decision))
            for contract, decisions in grouped.items():
                self._latest_decisions[contract] = {
                    'decision_time_utc': receipt.get('evaluated_at'),
                    'decisions': decisions,
                }
            self._projection_seq += 1
            if self._track_commit_views:
                self._commit_views.append(self.snapshot())
        self._update_stop_ready()
        return receipt

    def disconnect_for_error(self, reason, *, disarm=False, fault_code=None):
        self._last_non_trading_account_capture = None
        receipt = self.session.disconnect(reason, disarm=disarm, fault_code=fault_code)
        if disarm:
            self._authority_generation += 1
            self.strategy_intent = 'STOPPED'
            self.has_start_pending = False
        self._projection_seq += 1
        if self._track_commit_views:
            self._commit_views.append(self.snapshot())
        self._update_stop_ready()
        return receipt

    def set_owner_fault_detail(self, detail):
        setter = getattr(self.session, 'set_owner_fault_detail', None)
        if callable(setter):
            setter(detail)
        self._projection_seq += 1

    def pump_fault_hold(self, *, trading_day, complete):
        pumper = getattr(self.adapter, 'poll_fault_hold', None)
        if callable(pumper):
            pumper(self.session, trading_day=trading_day, complete=complete)
        self._projection_seq += 1
        self._update_stop_ready()

    def poll(self):
        self._update_stop_ready()
        return 0

    def _update_stop_ready(self):
        if self._shutdown_after_flatten and self.session.prepare_shutdown()['ready']:
            self.stop_event.set()
            return
        if self.maintenance is not None and self.maintenance.get('state') == 'VERIFYING':
            if not self._maintenance_verified_step:
                return
            summary = self.responsibility_summary(ignore_maintenance=True)
            prep = self.session.prepare_shutdown()
            if summary['maintenance_allowed'] and prep['ready']:
                completed = {
                    'command_id': self.maintenance['command_id'],
                    'reason': self.maintenance['reason'],
                    'state': 'COMPLETED',
                }
                self.maintenance = completed
                self.maintenance_completion = {
                    'schema_version': 'DSV_MAINTENANCE_COMPLETION/1',
                    'runtime_boot_id': self.boot_id,
                    'account_key': self.account_key,
                    'command_id': completed['command_id'],
                    'reason': completed['reason'],
                    'state': 'COMPLETED',
                    'responsibility': summary,
                    'completed_at_utc': _utc_now(),
                }
                try:
                    self.session.record_maintenance_event('MAINTENANCE_STOP_COMPLETED', self.maintenance_completion)
                except Exception as error:
                    _LOGGER.warning(
                        'Failed to persist MAINTENANCE_STOP_COMPLETED for command %s: %s: %s',
                        completed['command_id'],
                        type(error).__name__,
                        str(error)[:240],
                    )
                self.stop_event.set()
            else:
                aborted = {
                    'schema_version': 'DSV_MAINTENANCE_COMPLETION/1',
                    'runtime_boot_id': self.boot_id,
                    'account_key': self.account_key,
                    'command_id': self.maintenance['command_id'],
                    'reason': self.maintenance['reason'],
                    'state': 'ABORTED',
                    'responsibility': summary,
                    'completed_at_utc': _utc_now(),
                }
                self.maintenance = None
                self.maintenance_completion = aborted
                try:
                    self.session.record_maintenance_event('MAINTENANCE_STOP_ABORTED', aborted)
                except Exception as error:
                    _LOGGER.warning(
                        'Failed to persist MAINTENANCE_STOP_ABORTED for command %s: %s: %s',
                        aborted['command_id'],
                        type(error).__name__,
                        str(error)[:240],
                    )
                self._projection_seq += 1
                if self._track_commit_views:
                    self._commit_views.append(self.snapshot())

    def take_committed_views(self):
        views, self._commit_views = self._commit_views, []
        return False, views

    def _make_snapshot(self):
        state = self.snapshot()
        revision = str(max(1, int(state.get('projection_seq') or state.get('sequence') or 0)))
        fault_code = state.get('owner_fault_code')
        return {'account_key': self.account_key, 'kernel_boot_id': self.boot_id,
                'kernel_epoch': str(self.kernel_epoch), 'durable_seq': revision,
                'armed': state['running'],
                'recovery_required': (
                    not state['synchronized']
                    or bool(state.get('sync_pending_by_contract'))
                    or bool(fault_code)
                ),
                'storage_failed': bool(state.get('storage_failed', False)), 'pending_transactions': 0,
                'revisions': self.revisions, 'errors': [fault_code] if fault_code else [], 'cycles': []}

    @staticmethod
    def _ready(value):
        future = Future()
        future.set_result(value)
        return future

    def execute_command(self, message, peer_id, *, operator_actor=None):
        validate_message(message)
        if (message['type'] != 'OperatorCommand' or message['account_key'] != self.account_key
                or message['kernel_boot_id'] != self.boot_id):
            raise TraderError('E_SCOPE', 'Command account or Runtime boot differs from the target owner')
        body = copy.deepcopy(message['body'])
        digest = payload_hash(message)
        if digest != body['payload_hash']:
            raise TraderError('E_SCHEMA', 'Command payload hash differs')
        command_id = identifier(body['command_id'])
        prior = self._command_receipts.get(command_id)
        if prior is None:
            stored = self.session.runtime_command_receipt(command_id)
            prior = None if stored is None else stored['receipt']
        if prior is not None:
            if prior['payload_hash'] != digest:
                raise TraderError('E_DUPLICATE_CONFLICT', 'Command identity changed content')
            return self._ready(copy.deepcopy(prior))
        # Close the Tx1-Tx2 crash window: if the domain COMMAND already committed before a
        # RUNTIME_COMMAND receipt was recorded, recover a deterministic COMMITTED receipt
        # instead of re-executing the domain command.
        prior_domain = self.session.command_receipt(command_id)
        if isinstance(prior_domain, dict):
            state = self.snapshot()
            seq = str(max(1, int(state.get('projection_seq') or state.get('sequence') or 0)))
            recovered_body = {key: body[key] for key in ('command_id', 'operation', 'scope', 'parameters')}
            recovered_body['binding'] = {
                'account_key': self.account_key,
                'kernel_boot_id': self.boot_id,
                'config_revision': self.configuration_revision,
            }
            recovered = {
                'command_id': command_id,
                'payload_hash': digest,
                'status': 'COMMITTED',
                'receipt_revision': '1',
                'tx_id': 'target-' + content_hash(command_id)[:40],
                'event_seq': seq,
                'durable_seq': seq,
                'state_revision': seq,
                'error_code': 'NONE',
                'reason': '领域命令已提交，正在补全运行回执（不重复执行）。',
                'evidence_ids': [str(prior_domain.get('state_after_digest') or '')[:32]],
            }
            self.session.record_runtime_command_receipt(recovered_body, recovered)
            self._command_receipts[command_id] = copy.deepcopy(recovered)
            return self._ready(copy.deepcopy(recovered))
        scope = body['scope']
        ids, kind = scope['scope_ids'], scope['scope_type']
        scope_id = self.account_key if kind in {'ACCOUNT', 'OWNED_ORDERS'} else (
            ids[0] if len(ids) == 1 else content_hash(scope))
        self.contexts.validate(
            body['context_id'], peer_id, 'OPERATOR_COMMAND', body['operation'], scope_id,
            kernel_boot_id=self.boot_id, account_key=self.account_key,
            revisions=body['expected_revisions'], kernel_epoch=body['kernel_epoch'])
        command_body = {key: body[key] for key in ('command_id', 'operation', 'scope', 'parameters')}
        command_body['binding'] = {'account_key': self.account_key, 'kernel_boot_id': self.boot_id,
                                   'config_revision': self.configuration_revision}
        dsv_receipt = self.command(command_body)
        state = self.snapshot()
        seq = str(max(1, int(state.get('projection_seq') or state.get('sequence') or 0)))
        decisions = dsv_receipt.get('decisions', ())
        added_contracts = any(
            item.get('reason') == 'DSV_PARAMETERS_SAVED' and item.get('added_contracts')
            for item in decisions
        )
        hot_add_pending = any(
            item.get('reason') == 'HOT_ADD_METADATA_PENDING'
            for item in decisions
        )
        receipt_status = 'SUCCEEDED'
        receipt_error = 'NONE'
        if body['operation'] == 'SAVE_DSV_PARAMETERS' and hot_add_pending:
            receipt_status = 'COMMITTED'
            receipt_reason = '已受理新增合约参数，正在后台等待合约资料就绪（不影响风控保护）。'
            if self._pending_hot_add is not None:
                self._pending_hot_add['command_body'] = copy.deepcopy(command_body)
                self._pending_hot_add['payload_hash'] = digest
        elif body['operation'] == 'SAVE_DSV_PARAMETERS' and added_contracts:
            receipt_reason = '新合约参数已保存并生效，已开始同步行情。'
        elif body['operation'] == 'SAVE_DSV_PARAMETERS':
            receipt_reason = '参数已保存并生效，下一笔新鲜行情使用新参数。'
        elif body['operation'] in {'CANCEL_SELECTED', 'CANCEL_OWNED'}:
            receipt_reason = _summarize_cancel_command_reason(
                decisions, dsv_receipt.get('effects', ()), state)
        elif body['operation'] == 'REQUEST_RECONCILIATION':
            decision_reasons = {item.get('reason') for item in decisions if isinstance(item, dict)}
            if 'CLOCK_RECOVERED' in decision_reasons:
                receipt_reason = '时钟异常核对已完成（策略保持停开，请核对行情与持仓后再决定是否启动）。'
            elif 'STARTUP_EVIDENCE_REFRESHED' in decision_reasons:
                recovery = state.get('startup_recovery') or {}
                symbols = state.get('symbols') or {}
                pending = [code for code in sorted(symbols)
                           if recovery.get(code, {}).get('status') not in {'PROVED', 'UNPROVED'}]
                unproved = [code for code in sorted(symbols) if recovery.get(code, {}).get('status') == 'UNPROVED']
                if not state.get('synchronized') or not symbols:
                    receipt_status = 'COMMITTED'
                    receipt_reason = '刷新请求已受理，正在等待柜台快照同步。'
                elif pending:
                    receipt_status = 'COMMITTED'
                    receipt_reason = '刷新请求已受理，仍待核对的合约为 ' + '、'.join(pending)
                elif unproved:
                    receipt_reason = '已核对，以下合约的非人工仓未能证明策略目标：' + '、'.join(unproved)
                else:
                    receipt_reason = '已核对，当前配置合约的启动证据均已就绪。'
            else:
                receipt_reason = '柜台事实核对完成。'
        elif 'INVENTORY_CLOSE_ACCEPTED' in {item.get('reason') for item in decisions}:
            receipt_status = 'COMMITTED'
            receipt_reason = '已受理限量平仓，等待执行与柜台成交回报'
        elif body['operation'] == 'MANUAL_OPEN':
            child_id = next((item['child_order_id'] for item in decisions if 'child_order_id' in item), None)
            order = (state.get('orders') or {}).get(child_id, {})
            result_state = order.get('send_state')
            receipt_status = 'COMMITTED'
            if result_state == 'DEFINITELY_NOT_SENT':
                receipt_status = 'FAILED'
                receipt_error = 'E_NOT_READY'
                rejection = order.get('local_send_rejection') or {}
                receipt_reason = f"人工开仓未发送（{rejection.get('rejection_reason') or rejection.get('error_code')}）"
            elif result_state in {'SEND_POSSIBLE', 'UNKNOWN'}:
                receipt_reason = '人工开仓发送结果待核对，已保留委托占量'
            else:
                receipt_reason = '人工委托已提交，成交数量以柜台回报为准'
        else:
            receipt_reason = 'Target execution command committed'
        result = {'command_id': command_id, 'payload_hash': digest, 'status': receipt_status,
                  'receipt_revision': '1', 'tx_id': 'target-' + content_hash(command_id)[:40],
                  'event_seq': seq, 'durable_seq': seq, 'state_revision': seq,
                  'error_code': receipt_error,
                  'reason': receipt_reason,
                  'evidence_ids': [dsv_receipt['state_after_digest'][:32]]}
        self.session.record_runtime_command_receipt(command_body, result)
        self._command_receipts[command_id] = copy.deepcopy(result)
        while len(self._command_receipts) > 256:
            self._command_receipts.pop(next(iter(self._command_receipts)))
        return self._ready(result)

    def get_status(self, command_id, digest):
        result = self._command_receipts.get(identifier(command_id))
        if result is None:
            stored = self.session.runtime_command_receipt(command_id)
            result = None if stored is None else stored['receipt']
        if result is None or result['payload_hash'] != digest:
            raise TraderError('E_OWNERSHIP', 'Command record is unavailable')
        return self._ready(copy.deepcopy(result))

    def pump_auxiliary_market_feed(self):
        pump = getattr(self.adapter, 'pump_auxiliary_market_feed', None)
        if callable(pump):
            return pump()
        return 0

    def close(self):
        if self.closed:
            return
        market_feed_manager = getattr(self.adapter, '_market_feed_manager', None)
        adapter_close = getattr(self.adapter, 'close', None)
        try:
            try:
                if callable(adapter_close):
                    try:
                        adapter_close(timeout_seconds=1.0)
                    except Exception as error:
                        _LOGGER.warning('SDK adapter close failed: %s', error)
                self.contexts.revoke_all(reason='RUNTIME_OWNER_CLOSED')
                self.session.close()
            finally:
                self.connection.close()
                self.closed = True
        finally:
            if market_feed_manager is not None:
                try:
                    market_feed_manager.close(timeout_seconds=1.0)
                except Exception as error:
                    _LOGGER.warning('Auxiliary market feed close failed: %s', error)

    def query_workbench_receipt(self, command_id: str, *, allowed_operations: frozenset[str] | None = None) -> dict:
        """Query an in-process command receipt from Owner's own Journal without external SQLite readers."""
        cid = identifier(command_id)
        stored = self.session.runtime_command_receipt(cid)
        if stored is not None:
            command, receipt = stored['command'], stored['receipt']
            operation = command.get('operation')
            if (
                (allowed_operations is not None and operation not in allowed_operations)
                or command.get('command_id') != cid
                or receipt.get('command_id') != cid
            ):
                raise TraderError('E_AUTH', 'The command belongs to a different Runtime authority')
            return copy.deepcopy(receipt) | {'operation': operation, 'account_key': self.account_key}
        domain_receipt = self.session.command_receipt(cid)
        if isinstance(domain_receipt, dict):
            domain_op = domain_receipt.get('operation')
            if allowed_operations is not None and domain_op not in allowed_operations:
                raise TraderError('E_AUTH', 'The command belongs to a different Runtime authority')
            digest = content_hash(cid)
            return {
                'command_id': cid,
                'payload_hash': digest,
                'status': 'COMMITTED',
                'receipt_revision': '1',
                'tx_id': 'target-' + digest[:40],
                'event_seq': '1',
                'durable_seq': '1',
                'state_revision': '1',
                'error_code': 'NONE',
                'reason': '领域命令已提交，正在等待运行回执同步。',
                'evidence_ids': [str(domain_receipt.get('state_after_digest') or '')[:32]],
                'operation': domain_op,
                'account_key': self.account_key,
            }
        raise TraderError('E_OWNERSHIP', 'No committed receipt is currently visible for this command ID')

    def preview_workbench_config(self, body: dict) -> dict:
        """Validate a Workbench DsvProfile draft against Owner's live in-memory boot & config revision."""
        if not isinstance(body, dict) or body.keys() != {'profile', 'binding'} or type(body['binding']) is not dict:
            raise TraderError('E_SCHEMA', 'Provide a profile and its Runtime binding')
        binding = body['binding']
        if binding.keys() != {'account_key', 'kernel_boot_id', 'config_revision'}:
            raise TraderError('E_SCHEMA', 'The configuration preview binding is invalid')
        if binding['account_key'] != self.account_key:
            raise TraderError('E_SCOPE', 'The configuration draft belongs to another account')
        identifier(binding['kernel_boot_id'])
        sequence(binding['config_revision'], positive=True)
        if binding['kernel_boot_id'] != self.boot_id or binding['config_revision'] != self.configuration_revision:
            raise TraderError('E_CONFIG_EDIT', 'The target-execution configuration changed before preview')
        profile = DsvProfile.from_record(body['profile'])
        return {
            'status': 'VALID',
            'account_key': self.account_key,
            'kernel_boot_id': self.boot_id,
            'config_revision': self.configuration_revision,
            'profile_hash': profile.content_hash,
            'profile': profile.to_record(),
        }

    def submit_workbench_command(
        self,
        body: dict,
        *,
        allowed_operations: frozenset[str],
        peer_id: str = 'workbench-direct',
        operator_actor: str = 'workbench-user',
    ) -> Future:
        """Validate and execute a direct Workbench command on Owner using the single execute_command path."""
        cmd_fields = {'command_id', 'operation', 'scope', 'parameters'}
        command_id = identifier(body.get('command_id')) if isinstance(body, dict) else None
        requested_op = body.get('operation') if isinstance(body, dict) else None
        if type(requested_op) is str and requested_op not in allowed_operations:
            raise TraderError('E_AUTH', 'This command channel does not hold the requested capability')
        if (
            not isinstance(body, dict)
            or body.keys() != cmd_fields | {'binding'}
            or type(body['operation']) is not str
            or type(body['scope']) is not dict
            or type(body['parameters']) is not dict
            or type(body['binding']) is not dict
        ):
            raise TraderError('E_SCHEMA', 'Provide the command and its Runtime binding')
        binding = body['binding']
        if binding.keys() != {'account_key', 'kernel_boot_id', 'config_revision'}:
            raise TraderError('E_SCHEMA', 'The command draft has an invalid account and configuration binding')
        if binding['account_key'] != self.account_key:
            raise TraderError('E_SCOPE', 'The command draft belongs to another account')
        identifier(binding['kernel_boot_id'])
        sequence(binding['config_revision'], positive=True)
        if binding['kernel_boot_id'] != self.boot_id:
            raise TraderError('E_BOOT_MISMATCH', 'Command boot ID differs from the active Runtime')
        # Check idempotency / duplicate-content conflict before executing.
        stored = self.session.runtime_command_receipt(command_id)
        if stored is not None:
            prior_cmd, prior_receipt = stored['command'], stored['receipt']
            if {k: prior_cmd.get(k) for k in cmd_fields} != {k: body[k] for k in cmd_fields}:
                raise TraderError('E_DUPLICATE_CONFLICT', 'The command ID has different business content')
            return self._ready(copy.deepcopy(prior_receipt) | {
                'operation': prior_cmd['operation'],
                'account_key': self.account_key,
            })
        scope = body['scope']
        ids = scope.get('scope_ids')
        kind = scope.get('scope_type')
        scope_id = self.account_key if kind in {'ACCOUNT', 'OWNED_ORDERS'} else (
            ids[0] if isinstance(ids, list) and len(ids) == 1 else content_hash(scope)
        )
        boundary = str(max(1, int(self.projection_sequence())))
        context = self.contexts.issue(
            peer_id,
            'OPERATOR_COMMAND',
            body['operation'],
            scope_id,
            kernel_epoch=str(self.kernel_epoch),
            revisions=self.revisions,
            issued_event_seq=boundary,
        )
        if context['related_revisions']['config_revision'] != binding['config_revision']:
            raise TraderError('E_REVISION_CONFLICT', 'The draft was prepared for a different strategy configuration')
        wire_parameters = dict(body['parameters'])
        if body['operation'] == 'MANUAL_CLOSE' and 'expected_target_revision' in wire_parameters:
            target_rev = wire_parameters.pop('expected_target_revision')
            if wire_parameters.get('external_takeover_id') is None and target_rev is not None:
                wire_parameters['external_takeover_id'] = f'target-rev-{target_rev}'
        elif body['operation'] == 'MANUAL_CLOSE_ALL' and 'expected_target_revisions' in wire_parameters:
            rev_map = wire_parameters.pop('expected_target_revisions')
            positions = wire_parameters.get('positions')
            if isinstance(rev_map, dict) and isinstance(positions, dict):
                wire_parameters['positions'] = {
                    (f'{pid}:rev:{rev_map[pid]}' if pid in rev_map and ':rev:' not in str(pid) else pid): qty
                    for pid, qty in positions.items()
                }
        msg_body = {
            'command_id': command_id,
            'context_id': context['context_id'],
            'kernel_epoch': context['kernel_epoch'],
            'expected_revisions': context['related_revisions'],
            'operation': body['operation'],
            'scope': scope,
            'parameters': wire_parameters,
            'payload_hash': '0' * 64,
        }
        message = {
            'protocol_version': '1.0',
            'type': 'OperatorCommand',
            'message_id': 'direct-' + command_id,
            'connection_id': peer_id,
            'correlation_id': None,
            'sent_at_utc': _utc_now(),
            'kernel_boot_id': self.boot_id,
            'account_key': self.account_key,
            'body': msg_body,
        }
        msg_body['payload_hash'] = payload_hash(message)
        result_future = self.execute_command(message, peer_id, operator_actor=operator_actor)
        wrapped = Future()

        def _attach(fut: Future) -> None:
            try:
                receipt = fut.result()
                wrapped.set_result(receipt | {'operation': body['operation'], 'account_key': self.account_key})
            except BaseException as exc:
                wrapped.set_exception(exc)

        result_future.add_done_callback(_attach)
        return wrapped

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def create_standalone_owner(database, *, binding, connection, profile, calendar, clock,
                            configuration_revision, algo_supervisor=None, market_feed_manager=None,
                            history_path=None):
    binding.validate()
    grant = getattr(connection, 'grant', None)
    schema = None if grant is None else grant.value.get('schema_version')
    standalone_scope = schema in {'KQ_DSV_DESKTOP/1', 'SIMNOW_DSV_DESKTOP/1'} or (
        schema == 'SIMNOW_DSV_SIM/1'
        and str(grant.value.get('authorization_reference', '')).startswith('AUTO:'))
    if (grant is None or grant.replacement
            or not standalone_scope
            or (grant.account_key, grant.provider) != (binding.account_key, binding.provider)
            or not connection.broker_connected or connection.read_only or not connection.complete()):
        raise TraderError('E_DSV_SDK_SYNC', 'Standalone DSV owner requires a complete bound broker baseline')
    try:
        installed = version('tqsdk')
    except PackageNotFoundError:
        installed = None
    if installed != SDK_VERSION:
        raise TraderError('E_DEPENDENCY', 'The standalone DSV owner requires the pinned SDK')
    adapter = DsvSdkAdapter(
        connection.api, connection.account, account_key=binding.account_key,
        profile=profile, calendar=calendar, sdk_version=installed,
        _connection=connection, clock=clock,
        market_feed_manager=market_feed_manager)
    session = DsvSession(
        database, profile=profile, port=adapter, _execution_lock=binding.account_lock,
        _owner_binding=binding, account_key=binding.account_key, provider=binding.provider,
        trading_day=grant.value['trading_day'], algo_supervisor=algo_supervisor)
    # Best-effort restore of month-stop day history from the settlement cache (read-only, never blocks).
    restore_month_stop_history(
        session, history_path=history_path, account_key=binding.account_key,
        trading_day=grant.value['trading_day'])
    # A complete broker baseline is still processed through the first native
    # frame.  Construction never grants entry authority.
    session.disconnect('STANDALONE_OWNER_CREATED_DISARMED')
    return StandaloneDsvOwner(session, adapter, connection, profile, binding,
                              configuration_revision)
