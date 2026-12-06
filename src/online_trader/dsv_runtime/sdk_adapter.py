"""Bridge the explicit DSV owner to an already constructed TqSdk-shaped API."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, localcontext
from hashlib import blake2b, sha256
import logging
from threading import Event, Lock, Thread, current_thread, get_ident
import time
from uuid import uuid4

from online_trader.configuration.dsv import DsvProfile
from online_trader.configuration.rollover import expiry_date
from online_trader.contracts.codec import canonical_bytes, content_hash
from online_trader.domain.values import decimal_text, decimal_value, identifier, quantity
from online_trader.dsv_core.transition import _lots, _open_quantity_issue, price_value
from online_trader.dsv_runtime.target_execution import occupied_contracts
from online_trader.dsv_runtime.controller import CancelNotAttempted, SendNotAttempted, legal_price
from online_trader.dsv_runtime.controller_convergence import active_startup_disposals
from online_trader.dsv_runtime.order_risk import execution_resolved, order_risk
from online_trader.dsv_runtime.market_health import evaluate_market_health
from online_trader.dsv_runtime.manual_inventory import classify_manual_inventory
from online_trader.dsv_runtime.market_permissions import (
    classify_market_phase_rejection,
    evaluate_market_permissions,
    normalize_trading_status,
)
from online_trader.dsv_runtime.order_diagnostics import OrderDiagnosticTracker, classify_broker_rejection
from online_trader.dsv_runtime.sdk_calendar_refresh import (
    maybe_refresh_standalone_calendar as _maybe_refresh_standalone_calendar_impl,
    needs_standalone_calendar_refresh as _needs_standalone_calendar_refresh_impl,
    record_calendar_refresh_failure as _record_calendar_refresh_failure_impl,
    resolve_calendar_trading_day as _resolve_calendar_trading_day_impl,
)
from online_trader.dsv_runtime.sdk_market_snapshot import (
    build_market as _build_market_impl,
    display_market_details as _display_market_details_impl,
    minute_chart_bars as _minute_chart_bars_impl,
    minute_chart_raw_snapshot as _minute_chart_raw_snapshot_impl,
    observe_auxiliary_market_feed as _observe_auxiliary_market_feed_impl,
    observe_quote as _observe_quote_impl,
    projection_market_snapshot as _projection_market_snapshot_impl,
    pump_auxiliary_market_feed as _pump_auxiliary_market_feed_impl,
    safe_market_feed_summary as _safe_market_feed_summary_impl,
    today_open_volume as _today_open_volume_impl,
)
from online_trader.dsv_runtime.sdk_reconciliation import SdkReconciliationMixin
from online_trader.dsv_storage.manual_origins import ManualOrderOrigins
from online_trader.dsv_runtime.sdk_native_facts import (
    BEIJING as _BEIJING,
    CLOSE_FROZEN_FIELDS as _CLOSE_FROZEN,
    POSITION_FIELDS as _POSITION,
    PRICE_FIELDS as _PRICE_FIELDS,
    ZERO_POSITION_FIELDS as _ZERO_POSITION_FIELDS,
    build_fact_header as _build_fact_header,
    build_tick as _build_tick,
    check_legacy_orders as _check_legacy_orders_impl,
    close_freezes as _close_freezes,
    collect_foreign_orders as _collect_foreign_orders_impl,
    collect_order_facts as _collect_order_facts_impl,
    collect_trade_facts as _collect_trade_facts_impl,
    contract_code as _contract_code,
    explicit_broker_trading_day as _explicit_broker_trading_day,
    extract_raw_bar_rows as _extract_raw_bar_rows_impl,
    first_session_bar_open as _first_session_bar_open_impl,
    format_amount as _amount,
    is_morning_opening_session as _is_morning_opening_session_impl,
    morning_open_price as _morning_open_price_impl,
    normalize_position_entry as _normalize_position_entry,
    phase_query as _phase_query,
    position_raw_signature as _position_raw_signature,
    quote_time as _quote_time_impl,
    session_phase_query as _session_phase_query,
)
from online_trader.dsv_runtime.sdk_subscriptions import (
    extend_grant_for_contracts as _extend_grant_for_contracts_impl,
    finalize_prepared_added_contracts as _finalize_prepared_added_contracts_impl,
    merge_added_calendar as _merge_added_calendar_impl,
    prepare_added_contracts as _prepare_added_contracts_impl,
    probe_added_contract_quotes as _probe_added_contract_quotes_impl,
    read_added_contract_quotes as _read_added_contract_quotes_impl,
    validate_added_quote as _validate_added_quote_impl,
)
from online_trader.errors import TraderError, exception_record
from online_trader.gateway.dsv_facts import native_integer, utc
from online_trader.gateway.native_days import (
    ATTRIBUTION_CONFIRMED_OTHER_DAY,
    ATTRIBUTION_CONFIRMED_TODAY,
    classify_trading_day_attribution,
    native_day,
)
from online_trader.gateway.tqkq import number
from online_trader.online_scope import DsvSimulationGrant
from online_trader.runtime.startup_metadata import SDK_VERSION, _calendar_dates, _get, _periods, _utc
from online_trader.scheduling.calendar import TradingCalendar
from online_trader.scheduling.clock import (
    ClockContinuity, ClockSample, NS_PER_SECOND, SystemClock, TIME_SEMANTICS, quote_age_quality, quote_timestamp, sdk_deadline,
    delta_ns, source_age_ns, source_fraction_tail, utc_text,
)
from online_trader.scheduling.timers import poll_slice
from online_trader.strategy.entry import is_night_session


class DsvSdkAdapter(SdkReconciliationMixin):
    """Read SDK final objects once per wait_update and send only committed child effects.

    Account authentication and synchronization proof belong to the caller.
    The replacement session currently only binds an OFFLINE account.
    """

    _LOCAL_ORDER_STALE_SECONDS = 20.0
    _LOCAL_ORDER_PROBE_COOLDOWN_SECONDS = 30.0
    _LOCAL_ORDER_PROBE_TIMEOUT_SECONDS = 25.0

    def __init__(self, api, account, *, account_key, profile, calendar, sdk_version, clock=None, _connection=None,
                 _legacy_native_orders=None, continuity=None, reference=None, owner_mode='REPLACEMENT',
                 market_feed_manager=None, broker_snapshot_probe=None, trading_day_resolver=None):
        if sdk_version != SDK_VERSION or not isinstance(profile, DsvProfile) or not isinstance(calendar, TradingCalendar):
            raise TraderError('E_DSV_SDK_SCOPE', 'Expected the pinned SDK, normalized profile and explicit calendar')
        identifier(account_key)
        grant = None if _connection is None else getattr(_connection, 'grant', None)
        standalone = owner_mode == 'STANDALONE'
        standalone_schema = None if grant is None else grant.value.get('schema_version')
        standalone_scope = standalone_schema in {'KQ_DSV_DESKTOP/1', 'SIMNOW_DSV_DESKTOP/1'} or (
            standalone_schema == 'SIMNOW_DSV_SIM/1'
            and str(grant.value.get('authorization_reference', '')).startswith('AUTO:'))
        if owner_mode not in {'REPLACEMENT', 'STANDALONE'}:
            raise TraderError('E_DSV_SDK_SCOPE', 'Expected an explicit DSV owner mode')
        if account is None or (_connection is None and not account_key.startswith('DEV:')) or (
                _connection is not None and (type(grant) is not DsvSimulationGrant
                or (grant.replacement == standalone)
                or standalone and not standalone_scope
                or grant.account_key != account_key or _connection.api is not api or _connection.account is not account
                or not _connection.broker_connected or _connection.read_only)):
            raise TraderError('E_DSV_SDK_SCOPE', 'Expected an explicitly bound SDK account and connection')
        self.api, self.account, self.account_key = api, account, account_key
        self.grant, self.connection = grant, _connection
        self.owner_mode = owner_mode
        self.provider = 'OFFLINE' if grant is None else grant.provider
        self.manual_origins = ManualOrderOrigins(account_key, self.provider) if standalone else None
        self.profile, self.calendar = profile, calendar
        self._initial_configuration_id = profile.content_hash
        self.contracts = tuple(row['code'] for row in profile.to_record()['settings']['symbols'])
        calendar_record = calendar.to_record()
        self.periods = {row['contract_id']: row['sessions'] for row in calendar_record['contracts']}
        if not calendar_record['complete'] or any(not self.periods.get(code) for code in self.contracts):
            raise TraderError('E_DSV_SDK_SCOPE', 'The calendar must cover every selected contract')
        day_sets = [{period['trading_day'] for period in self.periods[code]} for code in self.contracts]
        self.trading_days = sorted(set.intersection(*day_sets)) if day_sets else []
        self.clock = clock if clock is not None else SystemClock()
        self._clock_epoch = uuid4().hex
        self._continuity = continuity if continuity is not None else ClockContinuity()
        self._reference = reference
        self._health = None
        self.market_health = None
        self._market_feed_manager = market_feed_manager
        self._sdk_activity = 0
        self._last_pump_ns = None
        self.metrics = {}
        self.owner = get_ident()
        self.session = None
        self.epoch = uuid4().hex
        self.enabled = False
        self.synchronized = False
        self.flat_confirmed = False
        self.dispatch_market = {}
        self.quote_observations = {}
        self._clock_resume_day = None
        self._seen_effects = set()
        self._local_returns = set()
        self._foreign_trades = None
        self._legacy_native_orders = _legacy_native_orders or {}
        self._native_fact_cache = {}
        self._verified_order_facts = {}
        self._verified_trade_facts = {}
        self._unknown_snapshots = {}
        self._broker_snapshot_probe = broker_snapshot_probe
        self._trading_day_resolver = trading_day_resolver
        self._position_mapping_unsupported = False
        self._position_entry_cache = {}
        self._current_position_snapshot = None
        self._position_snapshot_gen = 0
        self._local_order_first_seen = {}
        self._local_probe_lock = Lock()
        self._probe_state = 'IDLE'
        self._probe_task = None
        self._local_probe_generation = 0
        self._local_probe_last_started_ns = None
        self._last_reconcile_outcome = None
        self._broker_presence = {}
        self._idle_wait_seconds = 0.1
        self._last_committed_round_mono_ns = None
        self._last_committed_ref_status = None
        self._last_idle_signature = None
        self._diagnostics = OrderDiagnosticTracker(account_key=account_key)
        self.quotes = {code: api.get_quote(code) for code in self.contracts}
        self._symbol_specs_map = {
            row['code']: dict(row) for row in profile.to_record()['settings']['symbols']
        }
        self._minute_serial_lengths = {code: self._kline_data_length(code) for code in self.contracts}
        self.minutes = {
            code: api.get_kline_serial(code, 60, data_length=self._minute_serial_lengths[code])
            for code in self.contracts
        }
        self._minute_chart_sample_at = None
        self._minute_chart_cache = {}
        self._minute_chart_raw_cache = {}
        self._minute_chart_signature = {}
        self._schedule_display_cache = {}
        self._unconfigured_calendars = {}
        self._unconfigured_calendar_failed_at = {}
        self._trading_status_supported = None
        self._trading_status_objs = {}
        self._trading_status_failed = set()
        self._broker_phase_overrides = {}
        self._last_calendar_refresh_attempt_mono = None
        self._last_calendar_refresh_diag = None

    def matches_online_scope(self, account, provider, *, owner_mode='REPLACEMENT'):
        return (self.grant is not None and self.owner_mode == owner_mode
                and (account, provider) == (self.account_key, self.provider))

    def check_start(self, state):
        sample = self._clock_sample()
        if not self._entry_clock_ready():
            raise TraderError('E_DSV_SDK_CLOCK', 'Application UTC calibration is unavailable for opening')
        if (not self.synchronized or not state['synchronized'] or state.get('scope_expired_at')
                or not self.grant.in_window(sample.utc)):
            raise TraderError('E_DSV_SDK_SYNC', 'Start needs a current synchronized account within the reviewed window')
        pending = state.get('sync_pending_by_contract') or {}
        if pending and all(contract in pending for contract in self.contracts):
            raise TraderError('E_DSV_SDK_SYNC', 'Start requires a configured contract with reconciled orders')
        if not self.grant.permits_day(state['trading_day']):
            raise TraderError('E_DSV_SDK_SCOPE', 'Start needs the authorized cabinet day')
        if state.get('clock_recovery_required') or self._continuity.compare(sample)['reason']:
            raise TraderError('E_DSV_SDK_CLOCK', 'Review and recover the clock before enabling entries')

    def check_clock_recovery(self, state):
        sample = self._clock_sample()
        windows = [self.calendar.query(code, sample.now_utc) for code in self.contracts]
        if (not self.synchronized or not self.grant.permits_day(state['trading_day'])
                or self._continuity.compare(sample)['reason']
                or any(not window['complete'] or window['is_trading'] and window['trading_day'] != state['trading_day']
                       for window in windows)):
            raise TraderError('E_DSV_SDK_CLOCK', 'Clock recovery needs a consistent bound account, day and calendar')

    def _clock_sample(self):
        if hasattr(self.clock, 'capture'):
            return self.clock.capture()
        # Keep the existing offline harness callable (aware UTC, milliseconds).
        now, mono = self.clock()
        if type(mono) is not int:
            raise TraderError('E_DSV_SDK_CLOCK', 'Expected integer monotonic milliseconds')
        return ClockSample(utc_text(now), str(mono * 1_000_000), getattr(self, '_clock_epoch', None))

    def opening_window(self, day, now):
        return self._entry_clock_ready() and self.in_grant_window(day, now)

    def in_grant_window(self, day, now):
        return self.grant.permits_day(day) and self.grant.in_window(now)

    def _entry_clock_ready(self):
        ready = getattr(getattr(self, 'clock', None), 'entry_ready', None)
        return ready is None or ready()

    def _protection_clock_ready(self):
        ready = getattr(getattr(self, 'clock', None), 'protection_ready', None)
        return ready is None or ready()

    @property
    def clock_resume_pending(self):
        return self._clock_resume_day is not None

    def expired(self, now):
        return self._protection_clock_ready() and now > datetime.fromisoformat(self.grant.value['not_after_utc'])

    @staticmethod
    def order_id(child):
        return 'otdsv' + sha256(identifier(child).encode('ascii')).hexdigest()[:27]

    def _bind(self, session):
        if get_ident() != self.owner or session._controller.port is not self:
            raise TraderError('E_DSV_SDK_OWNER', 'SDK calls must use the bound DSV owner thread and port')
        state = session.snapshot()
        scope = state['scope']
        expected_config = getattr(self, '_initial_configuration_id', self.profile.content_hash)
        if (scope['account_key'] != self.account_key or scope['provider'] != self.provider or
                scope['configuration_id'] != expected_config or self.session not in (None, session)):
            raise TraderError('E_DSV_SDK_SCOPE', 'The session does not match the adapter scope')
        if self.session is None:
            session.disconnect('SDK_ATTACHED')
            self.session = session
            return session.snapshot()
        return state

    def disconnect(self, session):
        self._bind(session)
        self.enabled = False
        self.synchronized = False
        self.flat_confirmed = False
        self.dispatch_market = {}
        self.quote_observations = {}
        self._minute_chart_sample_at = None
        self._minute_chart_cache = {}
        if hasattr(self, '_minute_chart_raw_cache'):
            self._minute_chart_raw_cache.clear()
        if hasattr(self, '_minute_chart_signature'):
            self._minute_chart_signature.clear()
        if hasattr(self, '_verified_order_facts'):
            self._verified_order_facts.clear()
        if hasattr(self, '_verified_trade_facts'):
            self._verified_trade_facts.clear()
        if hasattr(self, '_trading_status_objs'):
            self._trading_status_objs.clear()
        if hasattr(self, '_trading_status_failed'):
            self._trading_status_failed.clear()
        if hasattr(self, '_broker_phase_overrides'):
            self._broker_phase_overrides.clear()
        self._trading_status_supported = None
        self._last_committed_round_mono_ns = None
        self._last_idle_signature = None
        self.market_health = evaluate_market_health(
            self.contracts,
            {},
            clock_health=self._health,
            synchronized=False,
            connection_complete=False,
            sdk_pump_gap_ns=None,
            max_quote_age_seconds=self.profile.to_record()['settings']['trade']['max_quote_age_seconds'],
        )
        self._local_returns.clear()
        if hasattr(self, '_local_order_first_seen'):
            self._local_order_first_seen.clear()
        self._local_probe_last_started_ns = None
        with self._probe_lock_obj():
            self._local_probe_generation = int(getattr(self, '_local_probe_generation', 0)) + 1
            state_name = getattr(self, '_probe_state', 'IDLE')
            task = getattr(self, '_probe_task', None)
            if state_name == 'COMPLETED':
                self._probe_task = None
                self._probe_state = 'IDLE'
            elif task is not None:
                task['reprobe_requested'] = False
        self.epoch = uuid4().hex
        session.disconnect('SDK_DISCONNECTED')

    def close(self, *, timeout_seconds: float = 1.0) -> None:
        """Stop accepting background broker probes and wait boundedly for any active or timed-out probe thread."""
        task = None
        with self._probe_lock_obj():
            self._probe_state = 'CLOSED'
            self._local_probe_generation = int(getattr(self, '_local_probe_generation', 0)) + 1
            task = getattr(self, '_probe_task', None)
            if task is not None:
                task['timed_out'] = True
                task['reprobe_requested'] = False
                cancel_ev = task.get('cancel_event')
                if cancel_ev is not None:
                    cancel_ev.set()
                self._probe_task = None
        if task is not None:
            thread = task.get('thread')
            if thread is not None and thread.is_alive() and thread is not current_thread():
                thread.join(timeout=max(0.0, float(timeout_seconds)))

    def _validate_added_quote(self, code, quote, *, require_schedule):
        return _validate_added_quote_impl(code, quote, require_schedule=require_schedule)

    def _read_added_contract_quotes(self, added, *, require_schedule, timeout_seconds=5.0):
        return _read_added_contract_quotes_impl(
            self, added, require_schedule=require_schedule, timeout_seconds=timeout_seconds,
        )

    def _merge_added_calendar(self, state, added, schedules):
        return _merge_added_calendar_impl(self, state, added, schedules)

    def _extend_grant_for_contracts(self, added, candidate_profile, merged_calendar, multipliers):
        return _extend_grant_for_contracts_impl(self.grant, added, candidate_profile, merged_calendar, multipliers)

    def prepare_added_contracts(self, session, added_contracts, candidate_profile):
        """Prepare quote, calendar, and grant updates before persisting hot-added contracts."""
        return _prepare_added_contracts_impl(self, session, added_contracts, candidate_profile)

    def probe_added_contract_quotes(self, added_contracts, *, existing_quotes=None):
        """Subscribe and probe newly added contract quotes without blocking the Owner loop."""
        added = tuple(added_contracts or ())
        require_schedule = any(not self.periods.get(code) for code in added)
        return _probe_added_contract_quotes_impl(
            self, added, require_schedule=require_schedule, existing_quotes=existing_quotes,
        )

    def finalize_prepared_added_contracts(
        self, session, added_contracts, candidate_profile, quotes, multipliers, schedules,
    ):
        """Finalize calendar and grant updates once newly added contract quotes are ready."""
        return _finalize_prepared_added_contracts_impl(
            self, session, added_contracts, candidate_profile, quotes, multipliers, schedules,
        )

    def _needs_standalone_calendar_refresh(self, sample):
        return _needs_standalone_calendar_refresh_impl(self, sample)

    def _record_calendar_refresh_failure(self, stage, *, reason=None, error=None):
        """Emit rate-limited, sanitized diagnostics when Standalone rollover cannot proceed."""
        _record_calendar_refresh_failure_impl(self, stage, reason=reason, error=error)

    def _maybe_refresh_standalone_calendar(self, session, sample):
        """Extend Standalone calendar and grant into the next trading day without auto-arming."""
        return _maybe_refresh_standalone_calendar_impl(self, session, sample)

    def _resolve_calendar_trading_day(self, current_day: str | None, now) -> str | None:
        """Resolve the active trading day from the bound calendar when no external resolver was supplied."""
        return _resolve_calendar_trading_day_impl(self, current_day, now)

    def _reconcile_trading_day_arg(self):
        resolver = getattr(self, '_trading_day_resolver', None)
        if callable(resolver):
            return resolver
        return self._resolve_calendar_trading_day

    def command(self, session, command, *, prepared_contracts=None):
        """Run a user command through the same owner and committed effect path."""
        state = self._bind(session)
        if command.get('action') == 'MANUAL_OPEN':
            authorized_day = command['expected_day']
            complete_fn = (
                (lambda: bool(self.connection.broker_connected and self.connection.complete()))
                if self.connection is not None else True
            )
            self.step(session, trading_day=self._reconcile_trading_day_arg(),
                      complete=complete_fn,
                      force_full_round=True)
            state = session.snapshot()
            if state['trading_day'] != authorized_day:
                raise TraderError('E_REVISION_CONFLICT', '交易日已切换，请重新确认人工开仓')
        if command.get('action') in {'START', 'STOP', 'CLOCK_RECOVER'}:
            self._clock_resume_day = None
        has_sync_isolation = bool(state.get('sync_pending_by_contract'))
        if command.get('action') == 'RECONCILE' and (not state.get('synchronized') or has_sync_isolation):
            for cache_attr in ('_verified_order_facts', '_verified_trade_facts'):
                cache = getattr(self, cache_attr, None)
                if isinstance(cache, dict):
                    cache.clear()
            self._native_fact_cache.clear()
            complete_fn = (
                (lambda: bool(self.connection.broker_connected and self.connection.complete()))
                if self.connection is not None else True
            )
            try:
                self.step(
                    session,
                    trading_day=self._reconcile_trading_day_arg(),
                    complete=complete_fn,
                    force_full_round=True,
                )
                state = session.snapshot()
                if state.get('sync_pending_by_contract') and getattr(self, 'owner_mode', None) == 'STANDALONE':
                    reconcile_receipt = self._handle_standalone_reconcile_pending(
                        session, state, command=command, complete_fn=complete_fn,
                    )
                    if reconcile_receipt is not None:
                        return reconcile_receipt
                    state = session.snapshot()
            except TraderError as error:
                session.set_owner_fault_detail(str(error))
                raise TraderError(error.code, f'重新核对失败（{error.code}）：{error}') from error
        if command.get('action') == 'REFRESH_STARTUP_EVIDENCE':
            complete_fn = (
                (lambda: bool(self.connection.broker_connected and self.connection.complete()))
                if self.connection is not None else True
            )
            self.enabled = False
            receipt = session.command(command)
            poll_cache = getattr(self, '_startup_fact_poll_state', None)
            if isinstance(poll_cache, dict):
                poll_cache.clear()
            self._last_idle_signature = None
            self.step(
                session,
                trading_day=self._reconcile_trading_day_arg(),
                complete=complete_fn,
                force_full_round=True,
            )
            return receipt
        if command.get('action') == 'CLOSE_ACCOUNT_INVENTORY':
            complete_fn = (
                (lambda: bool(self.connection.broker_connected and self.connection.complete()))
                if self.connection is not None else True
            )
            step_res = self.step(
                session,
                trading_day=self._reconcile_trading_day_arg(),
                complete=complete_fn,
                force_full_round=True,
            )
            if isinstance(step_res, dict) and step_res.get('type') == 'DISCONNECTED':
                raise TraderError('E_DSV_SYNC', '处置待核对持仓需要当前已连接的完整柜台持仓快照。')
            is_complete = complete_fn() if callable(complete_fn) else bool(complete_fn)
            if not is_complete or not self._protection_clock_ready() or bool((self._health or {}).get('reason')):
                raise TraderError('E_DSV_SYNC', '时钟或柜台快照尚未就绪，暂不能处置待核对持仓。')
            cid = command.get('contract_id')
            mkt = self.dispatch_market.get(cid)
            broker_positions = {}
            if isinstance(mkt, dict):
                has_sides = (
                    'long_qty' in mkt and mkt['long_qty'] is not None
                    and 'short_qty' in mkt and mkt['short_qty'] is not None
                )
                broker_positions[cid] = {
                    'long_qty': mkt['long_qty'] if has_sides else None,
                    'short_qty': mkt['short_qty'] if has_sides else None,
                    'position_known': bool(mkt.get('position_known', True)) and has_sides,
                }
            self.enabled = False
            receipt = session.command(command, broker_positions_by_contract=broker_positions)
            poll_cache = getattr(self, '_startup_fact_poll_state', None)
            if isinstance(poll_cache, dict):
                poll_cache.clear()
            self._last_idle_signature = None
            self.step(
                session,
                trading_day=self._reconcile_trading_day_arg(),
                complete=complete_fn,
                force_full_round=True,
            )
            return receipt
        if command.get('action') == 'RESOLVE_CROSS_DAY_ORDERS':
            complete_fn = (
                (lambda: bool(self.connection.broker_connected and self.connection.complete()))
                if self.connection is not None else True
            )
            step_res = self.step(
                session,
                trading_day=self._reconcile_trading_day_arg(),
                complete=complete_fn,
                force_full_round=True,
            )
            if isinstance(step_res, dict) and step_res.get('type') == 'DISCONNECTED':
                raise TraderError('E_DSV_SYNC', '跨日人工处置需要当前已连接的完整柜台持仓快照。')
            is_complete = complete_fn() if callable(complete_fn) else bool(complete_fn)
            if not is_complete or not self._protection_clock_ready() or bool((self._health or {}).get('reason')):
                raise TraderError('E_DSV_SYNC', '时钟或柜台快照尚未就绪，暂不能执行跨日人工处置。')
            state = session.snapshot()
            sample = self._clock_sample()
            windows = [_phase_query(self.calendar, code, sample.now_utc) for code in self.contracts]
            active = [w for w in windows if w['is_trading']]
            if active and any(w['trading_day'] != state['trading_day'] for w in active):
                raise TraderError('E_DSV_SYNC', '当前活跃盘段交易日与运行交易日不一致，暂不能执行跨日人工处置。')
            self._reap_timed_out_probe(time.monotonic_ns())
            with self._probe_lock_obj():
                probe_state = getattr(self, '_probe_state', 'IDLE')
            if probe_state in {'RUNNING', 'COMPLETED'}:
                raise TraderError('E_DSV_SYNC', '后台独立柜台探测正在进行或结果待消费，请等待核对完成后再执行跨日人工处置。')
            live_orders = self.api.get_order(account=self.account) or {}
            live_trades = self.api.get_trade(account=self.account) or {}
            live_trade_orders = {
                str(getattr(t, 'order_id', '')) for t in live_trades.values() if getattr(t, 'order_id', None)
            }
            live_real_orders = {
                str(oid): obj for oid, obj in live_orders.items() if not self._is_synthetic_local_order(obj)
            }
            all_pos_cache = None
            broker_positions = {}
            for child_id in (command.get('child_order_ids') or ()):
                order = state.get('orders', {}).get(child_id)
                if order is None:
                    continue
                cid = order['contract_id']
                if self._is_broker_presence_known(child_id, order):
                    raise TraderError('E_DSV_SYNC', f'委托 {child_id} 已观测到柜台存在证据，禁止跨日人工结案。')
                native_id = self.order_id(child_id)
                if native_id in live_trade_orders or native_id in live_real_orders:
                    src = 'MAIN_TRADE' if native_id in live_trade_orders else 'MAIN_ORDER'
                    self._record_pending_presence(
                        child_id, native_id, source=src, trading_day=order.get('native_trading_day'),
                    )
                    raise TraderError('E_DSV_SYNC', f'柜台存在委托 {child_id} 的实时委托或成交记录，禁止跨日人工结案。')
                for obj in live_real_orders.values():
                    if (
                        self._contract(obj) == cid
                        and getattr(obj, 'status', None) == 'ALIVE'
                        and getattr(obj, 'volume_left', 0)
                    ):
                        raise TraderError('E_DSV_SYNC', f'合约 {cid} 在柜台仍有活动委托，禁止跨日人工结案。')
                mkt = self.dispatch_market.get(cid)
                if isinstance(mkt, dict):
                    has_sides = (
                        'long_qty' in mkt and mkt['long_qty'] is not None
                        and 'short_qty' in mkt and mkt['short_qty'] is not None
                    )
                    broker_positions[cid] = {
                        'long_qty': mkt['long_qty'] if has_sides else None,
                        'short_qty': mkt['short_qty'] if has_sides else None,
                        'position_known': bool(mkt.get('position_known', True)) and has_sides,
                    }
                elif cid not in self.contracts:
                    if all_pos_cache is None:
                        snap_ok = (
                            bool(self.connection.broker_connected and self.connection.complete())
                            if self.connection is not None else True
                        )
                        all_pos_cache = self._capture_account_positions(
                            snapshot_complete=snap_ok, day_held=False,
                        )
                    if all_pos_cache['complete']:
                        entry = all_pos_cache['entries'].get(cid)
                        if entry is None:
                            broker_positions[cid] = {
                                'long_qty': 0,
                                'short_qty': 0,
                                'position_known': True,
                            }
                        elif entry.get('buckets_consistent', False):
                            broker_positions[cid] = {
                                'long_qty': entry['long_qty'],
                                'short_qty': entry['short_qty'],
                                'position_known': True,
                            }
            target_child_ids = list(command.get('child_order_ids') or ())
            with self._probe_lock_obj():
                probe_state = getattr(self, '_probe_state', 'IDLE')
                if probe_state in {'RUNNING', 'COMPLETED'}:
                    raise TraderError('E_DSV_SYNC', '后台独立柜台探测正在进行或结果待消费，请等待核对完成后再执行跨日人工处置。')
                presence_map = self._broker_presence_map()
                for child_id in target_child_ids:
                    if child_id in presence_map:
                        raise TraderError('E_DSV_SYNC', f'委托 {child_id} 已观测到柜台存在证据，禁止跨日人工结案。')
            self.enabled = False
            receipt = session.command(command, broker_positions_by_contract=broker_positions)
            self.step(
                session,
                trading_day=self._reconcile_trading_day_arg(),
                complete=complete_fn,
                force_full_round=True,
            )
            return receipt
        added = tuple(command.get('added_contracts') or ()) if command.get('action') == 'SAVE_PARAMETERS' else ()
        if added and prepared_contracts is None:
            candidate = DsvProfile.from_record(command['profile'])
            prepared_contracts = self.prepare_added_contracts(session, added, candidate)
        self.enabled = self.synchronized and state['synchronized']
        try:
            receipt = session.command(command)
            if (
                command.get('action') == 'RECONCILE'
                and getattr(self, 'owner_mode', None) == 'STANDALONE'
                and any(
                    isinstance(rec, dict) and rec.get('status') == 'EVIDENCE_PENDING'
                    for rec in (session.snapshot().get('startup_recovery') or {}).values()
                )
            ):
                self.enabled = False
                poll_cache = getattr(self, '_startup_fact_poll_state', None)
                if isinstance(poll_cache, dict):
                    poll_cache.clear()
                self._last_idle_signature = None
                complete_fn = (
                    (lambda: bool(self.connection.broker_connected and self.connection.complete()))
                    if self.connection is not None else True
                )
                self.step(
                    session,
                    trading_day=self._reconcile_trading_day_arg(),
                    complete=complete_fn,
                    force_full_round=True,
                )
            if command.get('action') == 'SAVE_PARAMETERS' and any(
                item.get('reason') == 'DSV_PARAMETERS_SAVED' for item in receipt.get('decisions', ())
            ):
                updated = DsvProfile.from_record(command['profile'])
                self.profile = updated
                self.contracts = tuple(row['code'] for row in updated.to_record()['settings']['symbols'])
                self._symbol_specs_map = {
                    row['code']: dict(row) for row in updated.to_record()['settings']['symbols']
                }
                if added and prepared_contracts is not None:
                    self.calendar = prepared_contracts['calendar']
                    self.periods = prepared_contracts['periods']
                    self.trading_days = prepared_contracts['trading_days']
                    if prepared_contracts['grant'] is not None:
                        self.grant = prepared_contracts['grant']
                    if self.connection is not None and self.grant is not None and callable(getattr(self.connection, 'update_scope', None)):
                        self.connection.update_scope(self.grant, self.calendar)
                    lengths = getattr(self, '_minute_serial_lengths', None)
                    if lengths is None:
                        lengths = {}
                        self._minute_serial_lengths = lengths
                    for code in added:
                        lengths[code] = self._kline_data_length(code)
                        self.quotes[code] = prepared_contracts['quotes'].get(code) or self.api.get_quote(code)
                        self.minutes[code] = self.api.get_kline_serial(code, 60, data_length=lengths[code])
                    self._minute_chart_sample_at = None
                    self._minute_chart_cache = {}
                    if hasattr(self, '_minute_chart_raw_cache'):
                        self._minute_chart_raw_cache.clear()
                    if hasattr(self, '_minute_chart_signature'):
                        self._minute_chart_signature.clear()
                    if hasattr(self, '_schedule_display_cache'):
                        self._schedule_display_cache.clear()
                    self._foreign_trades = None
            return receipt
        finally:
            self.enabled = False

    def step(self, session, *, trading_day, complete, force_full_round=False, _reconcile_evidence=None):
        state = self._bind(session)
        self.enabled = False
        try:
            poll_clock = getattr(self.clock, 'poll', None)
            if poll_clock is not None:
                poll_clock()
                if state['running'] and not self._entry_clock_ready():
                    session.disable_entries_for_clock()
                    self._clock_resume_day = (state['trading_day'] if self.grant is not None and state['synchronized']
                                              and not state.get('clock_recovery_required')
                                              and not state.get('scope_expired_at')
                                              and self.grant.in_window(self._clock_sample().utc) else None)
                    state = session.snapshot()
            timers = session.active_timers()
            idle_cap = getattr(self, '_idle_wait_seconds', 0.1)
            wait = poll_slice(timers, self._clock_sample(), maximum=idle_cap) if timers else idle_cap
            started = time.monotonic_ns()
            if self.connection is None:
                updated = self.api.wait_update(deadline=sdk_deadline(wait))
            else:
                epoch = self.connection.source_epoch
                self.connection.poll_updates(wait)
                updated = getattr(self.connection, 'last_poll_updated', None)
                if self.connection.source_epoch != epoch:
                    self._clock_resume_day = None
                    self.disconnect(session)
                    state = session.snapshot()
            after_pump = time.monotonic_ns()
            self.metrics = {
                'sdk_pump_ns': str(after_pump - started),
                'sdk_pump_gap_ns': (None if self._last_pump_ns is None else str(started - self._last_pump_ns)),
                'sdk_updated': updated,
                'source_epoch': str(self._current_source_epoch() or self.epoch),
            }
            self._last_pump_ns = started
            if updated is True:
                self._sdk_activity += 1
            sample = self._clock_sample()
            prior_sample = self._continuity.previous
            self._health = self._continuity.observe(sample)
            if self._health['reason']:
                self._clock_resume_day = None
            if self._health['reason'] and prior_sample is not None:
                self._health['previous_sample'] = prior_sample.paired_record()
            clock_health = getattr(self.clock, 'health', None)
            if clock_health is not None:
                self._health.update(clock_health(sample))
            elif self._reference is not None:
                self._health.update(self._reference.poll(sample, invalidate=bool(self._health['reason'])))
            else:
                self._health['reference_status'] = 'UNOBSERVED'
            synchronized = complete() if callable(complete) else complete
            if type(synchronized) is not bool:
                raise TraderError('E_DSV_SDK_SYNC', 'SDK synchronization must be supplied as a complete fact')
            if not synchronized:
                self.disconnect(session)
                self.pump_auxiliary_market_feed()
                return {'type': 'DISCONNECTED', 'synchronized': False}
            day_held = not self._protection_clock_ready() or bool((self._health or {}).get('reason'))
            calendar_refreshed = False
            if callable(trading_day):
                self._trading_day_resolver = trading_day
                current_day = state['trading_day']
                if not day_held:
                    calendar_refreshed = self._maybe_refresh_standalone_calendar(session, sample)
                trading_day = current_day if day_held else trading_day(current_day, sample.utc)
            if calendar_refreshed:
                force_full_round = True
                state = session.snapshot()
            if not force_full_round and self._can_skip_idle_round(
                state, sample, trading_day, updated=updated, timers=timers, day_held=day_held,
            ):
                gap_raw = self.metrics.get('sdk_pump_gap_ns')
                self.market_health = evaluate_market_health(
                    self.contracts,
                    self.dispatch_market,
                    clock_health=self._health,
                    synchronized=bool(self.synchronized),
                    connection_complete=True,
                    sdk_pump_gap_ns=None if gap_raw is None else int(gap_raw),
                    sdk_updated=updated,
                    max_quote_age_seconds=self.profile.to_record()['settings']['trade']['max_quote_age_seconds'],
                )
                self.pump_auxiliary_market_feed()
                return None
            facts_started = time.monotonic_ns()
            frame, market = self._frame(
                state, sample, trading_day, day_held=day_held, reconcile_evidence=_reconcile_evidence)
            self.metrics['native_facts_ns'] = str(time.monotonic_ns() - facts_started)
            gap_raw = self.metrics.get('sdk_pump_gap_ns')
            gap_ns = None if gap_raw is None else int(gap_raw)
            max_age_sec = self.profile.to_record()['settings']['trade']['max_quote_age_seconds']
            pre_health = evaluate_market_health(
                self.contracts,
                market,
                clock_health=self._health,
                synchronized=bool(frame.get('synchronized')),
                connection_complete=True,
                sdk_pump_gap_ns=gap_ns,
                sdk_updated=updated,
                max_quote_age_seconds=max_age_sec,
                allow_single_contract_stall=(self.connection is not None),
            )
            frame['feed_health_status'] = pre_health['status']
            frame['feed_entry_blocked'] = bool(pre_health['feed_entry_blocked'])
            self.enabled = True
            self.dispatch_market = dict(market)
            for um in frame.get('unconfigured_markets', ()):
                self.dispatch_market[um['contract_id']] = um
            receipt = session.apply_round(frame)
            if frame.get('broker_present_orders'):
                self._clear_committed_pending_presence(frame['broker_present_orders'])
            for fact in frame['native']:
                key = (fact['kind'], fact['child_order_id'], fact.get('native_trade_id'))
                self._native_fact_cache[key] = fact
            self.metrics.update(session.round_timing)
            state = session.snapshot()
            self.market_health = evaluate_market_health(
                self.contracts,
                market,
                clock_health=self._health,
                synchronized=bool(state['synchronized']),
                connection_complete=True,
                sdk_pump_gap_ns=gap_ns,
                sdk_updated=updated,
                max_quote_age_seconds=max_age_sec,
                allow_single_contract_stall=(self.connection is not None),
            )
            self._observe_auxiliary_market_feed(market, sample, trading_day)
            self._last_committed_round_mono_ns = sample.monotonic
            self._last_committed_ref_status = (self._health or {}).get('reference_status')
            self._last_idle_signature = self._idle_state_signature(state, trading_day)
            self._record_unknown_snapshots(state)
            self.synchronized = state['synchronized']
            self.flat_confirmed = (
                self.synchronized
                and frame.get('account_positions_complete', True)
                and not self.metrics['native_fill_waiting_day_contracts']
                and not frame.get('non_strategy_orders')
                and all(row['long_qty'] == row['short_qty'] == 0 and not row['external_orders']
                        for row in market.values())
                and all(um['long_qty'] == um['short_qty'] == 0
                        for um in frame.get('unconfigured_markets', ()))
            )
            self._try_resume_clock_entries(session, state, market)
            return receipt
        except BaseException as error:
            self.metrics = dict(getattr(self, 'metrics', None) or {}, sdk_updated='ERROR')
            self._clock_resume_day = None
            self.synchronized = False
            self.flat_confirmed = False
            self._last_step_error = f"{getattr(error, 'code', type(error).__name__)}: {error}"[:400]
            if not isinstance(error, TraderError) or error.code not in {
                'E_DSV_NATIVE_FACT', 'E_DSV_SDK_FACT', 'E_DSV_OWNERSHIP',
            }:
                self.dispatch_market = {}
                self.quote_observations = {}
            self._minute_chart_sample_at = None
            self._minute_chart_cache = {}
            if hasattr(self, '_minute_chart_raw_cache'):
                self._minute_chart_raw_cache.clear()
            if hasattr(self, '_minute_chart_signature'):
                self._minute_chart_signature.clear()
            if hasattr(self, '_verified_order_facts'):
                self._verified_order_facts.clear()
            if hasattr(self, '_verified_trade_facts'):
                self._verified_trade_facts.clear()
            if hasattr(self, '_trading_status_objs'):
                self._trading_status_objs.clear()
            if hasattr(self, '_trading_status_failed'):
                self._trading_status_failed.clear()
            if hasattr(self, '_broker_phase_overrides'):
                self._broker_phase_overrides.clear()
            if hasattr(self, '_startup_fact_poll_state'):
                self._startup_fact_poll_state.clear()
            self._trading_status_supported = None
            self._last_committed_round_mono_ns = None
            self._last_idle_signature = None
            self._local_returns.clear()
            self.epoch = uuid4().hex
            if not session._failed and session.snapshot().get('synchronized', True):
                session.disconnect('SDK_ROUND_FAILED')
            raise
        finally:
            self.enabled = False

    def poll_fault_hold(self, session, *, trading_day, complete):
        """Keep quotes and positions refreshed read-only during persistent DISARMED fault hold."""
        del trading_day, complete
        self._bind(session)
        self.enabled = False
        if self.connection is not None:
            try:
                self.connection.poll_updates(0.05)
            except Exception as error:
                self._emit_throttled_diag(
                    ('poll_fault_hold', 'poll_updates'),
                    'SDK_FAULT_HOLD_POLL_FAILED',
                    stage='poll_updates',
                    reason=type(error).__name__,
                )
                return
        else:
            try:
                self.api.wait_update(deadline=sdk_deadline(0.05))
            except Exception as error:
                self._emit_throttled_diag(
                    ('poll_fault_hold', 'wait_update'),
                    'SDK_FAULT_HOLD_POLL_FAILED',
                    stage='wait_update',
                    reason=type(error).__name__,
                )
                return
        sample = self._clock_sample()
        fault_positions = None
        if getattr(self, 'owner_mode', None) == 'STANDALONE':
            snap_ok = (
                bool(self.connection.broker_connected and self.connection.complete())
                if self.connection is not None else True
            )
            fault_positions = self._capture_account_positions(snapshot_complete=snap_ok, day_held=False)
        for code in self.contracts:
            try:
                quote = self.api.get_quote(code)
            except Exception as error:
                self._emit_throttled_diag(
                    ('poll_fault_hold', 'quote', code),
                    'SDK_FAULT_HOLD_QUOTE_FAILED',
                    contract_id=code,
                    reason=type(error).__name__,
                )
                quote = None
            if quote is not None:
                self.quotes[code] = quote
            if getattr(self, 'owner_mode', None) == 'STANDALONE':
                cur = dict(self.dispatch_market.get(code) or {})
                if fault_positions is not None and fault_positions['account_mapping_supported']:
                    entry = fault_positions['entries'].get(code)
                    if entry is not None:
                        cur['long_qty'] = entry['long_qty']
                        cur['short_qty'] = entry['short_qty']
                    elif fault_positions['raw_complete']:
                        cur['long_qty'] = 0
                        cur['short_qty'] = 0
                else:
                    try:
                        pos = self.api.get_position(code, account=self.account)
                    except Exception as error:
                        self._emit_throttled_diag(
                            ('poll_fault_hold', 'position', code),
                            'SDK_FAULT_HOLD_POSITION_FAILED',
                            contract_id=code,
                            reason=type(error).__name__,
                        )
                        pos = None
                    if pos is not None:
                        cur['long_qty'] = native_integer(getattr(pos, 'pos_long', 0))
                        cur['short_qty'] = native_integer(getattr(pos, 'pos_short', 0))
                if quote is not None:
                    last_px = number(getattr(quote, 'last_price', None))
                    if last_px is not None:
                        ticks = list(cur.get('ticks') or [])
                        if ticks:
                            ticks[-1] = dict(ticks[-1], last=last_px)
                        else:
                            ticks = [{'native_time': sample.now_utc, 'last': last_px}]
                        cur['ticks'] = ticks
                if cur:
                    self.dispatch_market[code] = cur
        self.pump_auxiliary_market_feed()

    def _try_resume_clock_entries(self, session, state, market):
        day = self._clock_resume_day
        if day is None:
            return
        sample = self._clock_sample()
        if (state['trading_day'] != day or state['running'] or state.get('scope_expired_at')
                or state.get('clock_recovery_required') or not self.grant.in_window(sample.utc)):
            self._clock_resume_day = None
            return
        if not self.synchronized or not self.clock.entry_stable() or not session.clock_resume_native_safe(state, market):
            return
        limit = Decimal(self.profile.to_record()['settings']['trade']['max_quote_age_seconds'])
        for code, row in market.items():
            observed = row['quote_observation']
            if (not row['ticks'] or observed['age_quality'] != 'VALID'
                    or not row['native_coverage'] or not row['market_session_active']):
                continue
            window = self.calendar.query(code, sample.now_utc)
            if (not window['is_trading'] or window['trading_day'] != day
                    or window['session']['session_id'] != row['calendar_session_id']):
                continue
            stamp = observed['source_time_raw']
            source = quote_timestamp(stamp, _BEIJING)
            age = source_age_ns(sample.utc, source, stamp)
            health = self.clock.health(sample) if hasattr(self.clock, 'health') else self._health
            elapsed = delta_ns(sample.utc, source.replace(microsecond=0))
            if quote_age_quality(age, health)[0] != 'VALID' or (limit > 0 and elapsed > limit * NS_PER_SECOND):
                continue
            session.resume_entries_for_clock()
            self._clock_resume_day = None
            return

    def _frame(self, state, sample, day, *, day_held=False, reconcile_evidence=None):
        if day not in self.trading_days or day < state['trading_day']:
            raise TraderError('E_DSV_SDK_SCOPE', 'Cabinet day is outside of the selected calendar')
        windows = {code: _phase_query(self.calendar, code, sample.now_utc) for code in self.contracts}
        active = [window for window in windows.values() if window['is_trading']]
        if day != state['trading_day'] and (not active or any(window['trading_day'] != day for window in active)):
            raise TraderError('E_DSV_SDK_SCOPE', 'A cabinet-day change requires matching active calendar sessions')
        active_day_mismatch = bool(active and any(window['trading_day'] != day for window in active))
        effective_day_held = bool(day_held or active_day_mismatch)
        bindings = {self.order_id(child): order for child, order in state['orders'].items()}
        orders = self.api.get_order(account=self.account)
        trades = self.api.get_trade(account=self.account)
        self._check_legacy_orders(orders, trades)
        native = self._order_facts(orders, bindings)
        foreign_orders = self._foreign_orders(orders, bindings)
        accepted = {self.order_id(order['child_order_id']): order.get('native_order_time_ns') for order in state['orders'].values()}
        accepted.update({fact['native_order_id']: fact['source_time_ns'] for fact in native if 'source_time_ns' in fact})
        details, foreign_trades, deferred = self._trade_facts(
            trades, bindings, day, accepted, needs_recovery=bool(state['orders']), day_held=effective_day_held)
        self.metrics['native_fill_waiting_day_contracts'] = len(deferred)
        has_sync_isolation = bool(state.get('sync_pending_by_contract'))
        self._record_unknown_snapshots(state, trading_day=day)
        snapshot_complete = (bool(self.connection.broker_connected and self.connection.complete())
                             if self.connection is not None else True)
        stale_local_orders, probe_reconcile_evidence = self._observe_stale_local_orders(
            state, orders, trades, native,
            day=day, day_held=effective_day_held, snapshot_complete=snapshot_complete,
        )
        active_evidence = reconcile_evidence or probe_reconcile_evidence
        reconcile = bool(
            not state['synchronized'] or has_sync_isolation or day != state['trading_day']
            or state.get('clock_recovery_required') or self._health.get('reason')
            or stale_local_orders or active_evidence
        )
        absent_orders = self._absent_unknown_orders(
            state, orders, trades, native,
            reconcile=reconcile,
            snapshot_complete=snapshot_complete,
            trading_day=day,
            day_held=effective_day_held,
            reconcile_evidence=active_evidence,
        )
        broker_present_orders = self._collect_pending_broker_presence(state)
        if broker_present_orders:
            present_ids = {item['child_order_id'] for item in broker_present_orders}
            absent_orders = [cid for cid in absent_orders if cid not in present_ids]
        if absent_orders:
            absent_set = set(absent_orders)
            native = [
                fact for fact in native
                if not (fact.get('kind') == 'LOCAL_ORDER' and fact['child_order_id'] in absent_set)
            ]
            stale_local_orders = [cid for cid in stale_local_orders if cid not in absent_set]
        coverage = [fact['child_order_id'] for fact in native if fact['kind'] == 'ORDER']
        if not reconcile:
            coverage = []
        changes = native + details
        self.metrics['native_facts_observed'] = len(changes)
        if not reconcile:
            changes = [fact for fact in changes if fact['kind'] == 'LOCAL_ORDER' or
                       self._native_fact_cache.get((fact['kind'], fact['child_order_id'],
                                                    fact.get('native_trade_id'))) != fact]
        self.metrics['native_facts_changed'] = len(changes)
        funds = self.api.get_account(account=self.account)
        account_positions = self._capture_account_positions(
            snapshot_complete=snapshot_complete,
            day_held=effective_day_held,
        )
        markets = []
        for code in self.contracts:
            quote_time, observation = self._observe_quote(code, sample, windows[code], day)
            market = self._market(code, day, sample.utc, funds, state['symbols'][code],
                                  code in foreign_orders or code in foreign_trades, state['orders'],
                                  quote_time=quote_time, window=windows[code], observation=observation,
                                  external_active=code in foreign_orders, sample=sample, trades=trades,
                                  position_snapshot=account_positions)
            if code in deferred:
                market.update(ticks=[], native_coverage=False, calendar_reason='CABINET_DAY_UNPROVED')
            if self.owner_mode == 'STANDALONE':
                market['position_known'] = bool(
                    market.get('position_known', True) and snapshot_complete and not effective_day_held
                )
            markets.append(market)
        sequence = state['sequence'] + 1
        frame = {'id': f'sdk-{self.epoch}-{sequence}', 'sequence': sequence, 'session_id': self.epoch,
                 'time_semantics_version': TIME_SEMANTICS, 'time_sample': sample.paired_record(),
                 'wall_time': sample.now_utc, 'decision_utc': sample.now_utc, 'authorization_time': sample.now_utc,
                 'clock_health': self._health, 'sdk_activity': self._sdk_activity,
                 'monotonic_ms': str(sample.monotonic // 1_000_000), 'trading_day': day,
                 'trading_days': self.trading_days, 'calendar_hash': self.calendar.content_hash,
                 'synchronized': True, 'market': markets,
                 'sync_orders': coverage,
                 'broker_order_snapshot_complete': bool(reconcile and snapshot_complete and not effective_day_held),
                 'absent_orders': absent_orders,
                 'native': changes}
        active_closes = {}
        for fact in native:
            if fact['kind'] == 'ORDER' and fact['status'] == 'ALIVE' and fact['trading_day'] == day:
                order = state['orders'][fact['child_order_id']]
                if order['effect'] == 'REDUCE':
                    active_closes.setdefault(order['contract_id'], {})[fact['native_order_id']] = max(
                        0, order['original_qty'] - fact['filled_qty'])
        for market in markets:
            if active_orders := active_closes.get(market['contract_id']):
                market['active_close_order_qty'] = active_orders
        if stale_local_orders:
            frame['sync_required_orders'] = stale_local_orders
        if broker_present_orders:
            frame['broker_present_orders'] = broker_present_orders
        if getattr(self, 'owner_mode', None) == 'STANDALONE':
            non_strategy = self._collect_non_strategy_orders(orders, bindings)
            frame['non_strategy_orders'] = non_strategy
            positions = account_positions['raw_positions']
            positions_complete = account_positions['raw_complete']
            frame['account_positions_complete'] = account_positions['complete']
            frame['unconfigured_markets'] = self._collect_unconfigured_markets(
                state, non_strategy, sample, day, funds, positions, positions_complete,
                account_positions=account_positions,
            )
            all_markets = markets + frame['unconfigured_markets']
            classified, origin_audit_update = self._manual_inventory(
                day, orders, trades, all_markets, sample, bindings, state=state,
            )
            if origin_audit_update is not None:
                frame['manual_origin_audit_update'] = origin_audit_update
            external_open = {}
            for order in non_strategy:
                if order['native_offset'] == 'OPEN':
                    code = order['contract_id']
                    external_open[code] = external_open.get(code, 0) + order['volume_left']
            for item in markets + frame['unconfigured_markets']:
                item['external_open_qty'] = external_open.get(item['contract_id'], 0)
                item['account_positions_complete'] = frame['account_positions_complete']
            for market in frame['unconfigured_markets']:
                if active_orders := active_closes.get(market['contract_id']):
                    market['active_close_order_qty'] = active_orders
            facts_complete = frame['account_positions_complete']
            statistics = {code: {'today_trades': [], 'session_windows': self.periods.get(code, ()),
                                 'evidence': {'invalid_trade_count': 0}} for code in self.contracts}
            self._append_startup_trades(statistics, day, trades, self.calendar)
            for code, payload in statistics.items():
                fills = classified.get(code, payload['today_trades'])
                for fill in fills:
                    binding = bindings.get(fill['order_id'])
                    fill['locally_booked'] = bool(binding and not binding.get('convergence_order')
                                                  and binding.get('target_reason') not in {'USER_REDUCE', 'USER_FLATTEN'})
                    if binding and binding.get('position_id') and fill['offset'] == 'OPEN':
                        fill['target_id'] = binding['position_id']
                payload['today_trades'] = fills
            frame['account_trade_statistics'] = statistics
            targets = self._contracts_needing_startup_facts(
                state, day, trades=trades, sample=sample, snapshot_complete=facts_complete,
            )
            if targets:
                frame['startup_account_facts'] = self._collect_startup_facts(
                    day,
                    trades,
                    target_contracts=targets,
                    snapshot_complete=facts_complete,
                )
                for code, payload in frame['startup_account_facts'].items():
                    payload['today_trades'] = statistics[code]['today_trades']
                poll_cache = getattr(self, '_startup_fact_poll_state', None)
                if poll_cache is None:
                    poll_cache = {}
                    self._startup_fact_poll_state = poll_cache
                for code in targets:
                    ready_state = self._startup_serial_ready_state(code)
                    trade_fp = self._startup_trade_fingerprint(code, trades)
                    pos_fp = self._startup_position_fingerprint(code)
                    serial_fp = self._startup_serial_fingerprint(code)
                    prev = poll_cache.get(code) or {}
                    unchanged_streak = (
                        int(prev.get('unchanged_streak') or 0) + 1
                        if (
                            prev.get('day') == day
                            and prev.get('snapshot_complete') == bool(facts_complete)
                            and prev.get('ready_state') == ready_state
                            and prev.get('trade_fp') == trade_fp
                            and prev.get('pos_fp') == pos_fp
                            and prev.get('serial_fp') == serial_fp
                        )
                        else 0
                    )
                    poll_cache[code] = {
                        'day': day,
                        'snapshot_complete': bool(facts_complete),
                        'ready_state': ready_state,
                        'trade_fp': trade_fp,
                        'pos_fp': pos_fp,
                        'serial_fp': serial_fp,
                        'last_check_mono_ns': sample.monotonic,
                        'unchanged_streak': unchanged_streak,
                    }
        return frame, {row['contract_id']: row for row in markets}

    def _capture_account_positions(self, *, snapshot_complete: bool = True, day_held: bool = False) -> dict:
        """Read the broker account-level position map once and reuse unchanged normalized entries."""
        if getattr(self, '_position_mapping_unsupported', False):
            snapshot = {
                'account_mapping_supported': False,
                'raw_complete': False,
                'complete': False,
                'raw_positions': {},
                'entries': {},
                'generation': getattr(self, '_position_snapshot_gen', 0),
                'sdk_activity': getattr(self, '_sdk_activity', 0),
            }
            self._current_position_snapshot = snapshot
            return snapshot
        try:
            positions = self.api.get_position(account=self.account)
        except TypeError:
            # Older mock / single-contract get_position(code) signature without zero-arg support.
            self._position_mapping_unsupported = True
            snapshot = {
                'account_mapping_supported': False,
                'raw_complete': False,
                'complete': False,
                'raw_positions': {},
                'entries': {},
                'generation': getattr(self, '_position_snapshot_gen', 0),
                'sdk_activity': getattr(self, '_sdk_activity', 0),
            }
            self._current_position_snapshot = snapshot
            return snapshot
        except Exception as error:
            self._emit_throttled_diag(
                ('read_all_positions',),
                'SDK_READ_ALL_POSITIONS_FAILED',
                reason=type(error).__name__,
            )
            snapshot = {
                'account_mapping_supported': True,
                'raw_complete': False,
                'complete': False,
                'read_failed': True,
                'invalid_contracts': set(),
                'raw_positions': {},
                'entries': {},
                'generation': getattr(self, '_position_snapshot_gen', 0),
                'sdk_activity': getattr(self, '_sdk_activity', 0),
            }
            self._current_position_snapshot = snapshot
            return snapshot
        if not hasattr(positions, 'items'):
            snapshot = {
                'account_mapping_supported': True,
                'raw_complete': False,
                'complete': False,
                'read_failed': True,
                'invalid_contracts': set(),
                'raw_positions': {},
                'entries': {},
                'generation': getattr(self, '_position_snapshot_gen', 0),
                'sdk_activity': getattr(self, '_sdk_activity', 0),
            }
            self._current_position_snapshot = snapshot
            return snapshot

        prev_cache = getattr(self, '_position_entry_cache', None)
        if prev_cache is None:
            prev_cache = {}
        new_cache = {}
        raw_positions = {}
        entries = {}
        invalid_contracts = set()
        raw_complete = True
        changed = False
        for code, pos in positions.items():
            if not (isinstance(code, str) and '.' in code):
                raw_complete = False
                continue
            sig = _position_raw_signature(pos)
            cached = prev_cache.get(code)
            if cached is not None and cached[0] == sig:
                entry, consistent = cached[1], cached[2]
            else:
                entry, consistent = _normalize_position_entry(code, pos)
                changed = True
            new_cache[code] = (sig, entry, consistent)
            if entry is None:
                raw_complete = False
                invalid_contracts.add(code)
                continue
            if not consistent:
                raw_complete = False
            raw_positions[code] = pos
            entries[code] = entry

        if len(new_cache) != len(prev_cache):
            changed = True
        self._position_entry_cache = new_cache
        complete = bool(raw_complete and snapshot_complete and not day_held)
        prev_snap = getattr(self, '_current_position_snapshot', None)
        if changed or prev_snap is None or prev_snap.get('complete') != complete:
            self._position_snapshot_gen = getattr(self, '_position_snapshot_gen', 0) + 1
        snapshot = {
            'account_mapping_supported': True,
            'raw_complete': raw_complete,
            'complete': complete,
            'snapshot_complete': bool(snapshot_complete and not day_held),
            'read_failed': False,
            'invalid_contracts': invalid_contracts,
            'raw_positions': raw_positions,
            'entries': entries,
            'generation': getattr(self, '_position_snapshot_gen', 0),
            'sdk_activity': getattr(self, '_sdk_activity', 0),
        }
        self._current_position_snapshot = snapshot
        return snapshot

    def _read_all_positions(self):
        snapshot = self._capture_account_positions(snapshot_complete=True, day_held=False)
        return snapshot['raw_positions'], snapshot['raw_complete']

    def _safe_all_positions(self):
        result, _ = self._read_all_positions()
        return result

    def _collect_non_strategy_orders(self, orders, bindings):
        if getattr(self, 'owner_mode', None) != 'STANDALONE':
            return []
        result = []
        for native_id, order in sorted(orders.items()):
            if (native_id not in bindings
                    and native_id not in self._legacy_native_orders
                    and getattr(order, 'status', None) == 'ALIVE'
                    and native_integer(getattr(order, 'volume_left', 0)) > 0):
                contract_id = self._contract(order)
                evidence = {
                    'native_order_id': str(native_id),
                    'contract_id': contract_id,
                    'direction': order.direction,
                    'native_offset': order.offset,
                    'volume_left': native_integer(order.volume_left, minimum=1),
                    'limit_price': number(order.limit_price),
                }
                stamp = getattr(order, 'insert_date_time', None)
                explicit_day = _explicit_broker_trading_day(order)
                inferred_day = explicit_day
                if inferred_day is None and type(stamp) is int and stamp > 0:
                    try:
                        inferred_day = native_day(self._calendar_for(contract_id), contract_id, str(stamp))['trading_day']
                    except TraderError as error:
                        if error.code not in {'E_FACT_BARRIER', 'E_CALENDAR_INCOMPLETE'}:
                            raise
                        inferred_day = None
                if inferred_day is not None:
                    evidence['order_trading_day'] = inferred_day
                if type(stamp) is int and stamp > 0 and order.offset == 'CLOSETODAY':
                    evidence['trading_day'] = inferred_day
                result.append(evidence)
        return result

    def _calendar_for(self, code):
        if code in getattr(self, 'contracts', ()):
            return self.calendar
        unconf = getattr(self, '_unconfigured_calendars', None) or {}
        if code in unconf:
            return unconf[code]
        cal = getattr(self, 'calendar', None)
        if cal is not None:
            try:
                if code in {row.get('contract_id') for row in cal.to_record().get('contracts', ())}:
                    return cal
            except Exception:
                pass
        return None

    def _live_trading_status(self, code):
        if getattr(self, 'owner_mode', None) != 'STANDALONE':
            return None
        getter = getattr(self.api, 'get_trading_status', None)
        if not callable(getter) or getattr(self.api, '_backtest', False):
            return None
        if getattr(self, '_trading_status_supported', None) is False:
            return None
        objs = getattr(self, '_trading_status_objs', None)
        if objs is None:
            objs = {}
            self._trading_status_objs = objs
        if code in objs:
            return normalize_trading_status(getattr(objs[code], 'trade_status', None))
        failed = getattr(self, '_trading_status_failed', None)
        if failed is None:
            failed = set()
            self._trading_status_failed = failed
        if code in failed:
            return None
        auth = getattr(self.api, '_auth', None)
        has_feature = getattr(auth, '_has_feature', None)
        if callable(has_feature):
            try:
                if not has_feature('tq_trading_status'):
                    self._trading_status_supported = False
                    return None
            except Exception:
                pass
        try:
            ts = getter(code)
        except Exception as error:
            msg = str(error)
            if '不支持' in msg or 'tq_trading_status' in msg or '回测' in msg:
                self._trading_status_supported = False
            else:
                failed.add(code)
            return None
        self._trading_status_supported = True
        objs[code] = ts
        return normalize_trading_status(getattr(ts, 'trade_status', None))

    def _unconfigured_calendar_for(self, code, quote, sample, day):
        existing = self._calendar_for(code)
        if existing is not None:
            return existing
        if quote is None or not self._protection_clock_ready():
            return None
        failed_at = getattr(self, '_unconfigured_calendar_failed_at', None)
        if failed_at is None:
            failed_at = {}
            self._unconfigured_calendar_failed_at = failed_at
        last_fail = failed_at.get(code)
        if last_fail is not None and (sample.monotonic - last_fail) < 2 * NS_PER_SECOND:
            return None
        try:
            _, schedule = self._validate_added_quote(code, quote, require_schedule=True)
        except TraderError:
            failed_at[code] = sample.monotonic
            return None
        cal_rec = self.calendar.to_record()
        target_days = sorted({
            period['trading_day']
            for row in cal_rec.get('contracts', ())
            for period in row.get('sessions', ())
        }) or [day]
        # Inspect configured contract sessions for each day to identify night sessions and prior day cleanly.
        ref_sessions = {}
        for row in cal_rec.get('contracts', ()):
            for period in row.get('sessions', ()):
                ref_sessions.setdefault(period['trading_day'], []).append(period)
        calendar_dates = None
        get_calendar = getattr(self.api, 'get_trading_calendar', None)
        if callable(get_calendar):
            try:
                cal_start = date.fromisoformat(target_days[0]) - timedelta(days=14)
                cal_end = date.fromisoformat(target_days[-1])
                calendar_dates = _calendar_dates(get_calendar(cal_start, cal_end), cal_start, cal_end)
            except Exception:
                calendar_dates = None
        sessions = []
        opened = [datetime.fromisoformat(cal_rec['coverage_from_utc'].replace('Z', '+00:00'))]
        closed = [datetime.fromisoformat(cal_rec['coverage_to_utc'].replace('Z', '+00:00'))]
        trading_date_list = (
            sorted(d for d, trading in calendar_dates.items() if trading)
            if calendar_dates is not None else None
        )
        authoritative_calendar = calendar_dates is not None and trading_date_list is not None
        for day_str in target_days:
            target = date.fromisoformat(day_str)
            day_refs = ref_sessions.get(day_str, ())
            if calendar_dates is not None and calendar_dates.get(target, False) and trading_date_list is not None:
                prior = next((d for d in reversed(trading_date_list) if d < target), None)
                if prior is None:
                    authoritative_calendar = False
                    prior = target - timedelta(days=3 if target.weekday() == 0 else 1)
                gap = [prior + timedelta(days=i) for i in range(1, (target - prior).days)]
                holiday_gap = any(d.weekday() < 5 and not calendar_dates[d] for d in gap)
            else:
                authoritative_calendar = False
                night_refs = [p for p in day_refs if '-night-' in str(p.get('session_id', ''))]
                if night_refs:
                    holiday_gap = False
                    prior = datetime.fromisoformat(night_refs[0]['open_utc'].replace('Z', '+00:00')).astimezone(_BEIJING).date()
                else:
                    prior = target - timedelta(days=3 if target.weekday() == 0 else 1)
                    holiday_gap = any(
                        p for p in day_refs
                        if is_night_session(datetime.fromisoformat(p['open_utc'].replace('Z', '+00:00')))
                    ) is False and bool(schedule['night']) and len(day_refs) == 0
            session_kinds = (('day', target),) if (holiday_gap or not schedule['night']) else (('night', prior), ('day', target))
            for kind, actual in session_kinds:
                kind_periods = schedule[kind]
                midnight = datetime.combine(actual, datetime.min.time(), _BEIJING)
                for index, (start_sec, end_sec) in enumerate(kind_periods):
                    begin = midnight + timedelta(seconds=start_sec)
                    finish = midnight + timedelta(seconds=end_sec)
                    sessions.append({
                        'session_id': f'{day_str}-{kind}-{index}',
                        'trading_day': day_str,
                        'open_utc': _utc(begin),
                        'close_utc': _utc(finish),
                        'is_opening_session': index == 0,
                        'force_close_at_end': index == len(kind_periods) - 1,
                    })
                    opened.append(begin.astimezone(timezone.utc))
                    closed.append(finish.astimezone(timezone.utc) + timedelta(seconds=1))
        if not sessions:
            failed_at[code] = sample.monotonic
            return None
        try:
            # Never fabricate complete=True from weekday fallback when TQ trading calendar is unavailable.
            cal = TradingCalendar.from_record({
                'schema_version': cal_rec['schema_version'],
                'calendar_id': f'{cal_rec["calendar_id"]}-unconf-{code}',
                'calendar_version': cal_rec['calendar_version'],
                'complete': bool(authoritative_calendar),
                'coverage_from_utc': _utc(min(opened)),
                'coverage_to_utc': _utc(max(closed)),
                'contracts': [{'contract_id': code, 'sessions': sessions}],
            })
        except TraderError:
            failed_at[code] = sample.monotonic
            return None
        self._unconfigured_calendars[code] = cal
        failed_at.pop(code, None)
        return cal

    _BROKER_PHASE_BACKOFF_SECONDS = (5, 15, 30, 60)

    def _record_broker_phase_rejection(self, code, last_msg):
        override = classify_market_phase_rejection(last_msg)
        if override is None:
            return
        overrides = getattr(self, '_broker_phase_overrides', None)
        if overrides is None:
            overrides = {}
            self._broker_phase_overrides = overrides
        quote = (getattr(self, 'quotes', None) or {}).get(code)
        try:
            mono = time.monotonic_ns()
        except Exception:
            mono = 0
        history = getattr(self, '_broker_phase_reject_counts', None)
        if history is None:
            history = {}
            self._broker_phase_reject_counts = history
        prev_count, prev_mono = history.get(code, (0, 0))
        if prev_mono and mono >= prev_mono and (mono - prev_mono) <= 180 * NS_PER_SECOND:
            count = prev_count + 1
        else:
            count = 1
        history[code] = (count, mono)
        backoff_s = self._BROKER_PHASE_BACKOFF_SECONDS[
            min(max(0, count - 1), len(self._BROKER_PHASE_BACKOFF_SECONDS) - 1)
        ]
        recorded_live_status = self._live_trading_status(code)
        overrides[code] = override | {
            'quote_stamp': None if quote is None else getattr(quote, 'datetime', None),
            'recorded_mono_ns': mono,
            'consecutive_rejects': count,
            'backoff_seconds': backoff_s,
            'recorded_live_status': recorded_live_status,
            'awaiting_status_transition': recorded_live_status == 'CONTINUOUS',
        }

    def _active_broker_phase_override(self, code, cal_phase, live_status, has_valid_quote, sample):
        overrides = getattr(self, '_broker_phase_overrides', None) or {}
        override = overrides.get(code)
        if override is None:
            return None
        if live_status is not None and live_status != 'CONTINUOUS':
            override['awaiting_status_transition'] = False
        if live_status == 'CONTINUOUS' and not override.get('awaiting_status_transition'):
            overrides.pop(code, None)
            history = getattr(self, '_broker_phase_reject_counts', None)
            if history is not None:
                history.pop(code, None)
            return None
        phase_name = (cal_phase or {}).get('market_phase')
        if (phase_name == 'CONTINUOUS' or live_status == 'CONTINUOUS') and has_valid_quote:
            backoff_s = int(override.get('backoff_seconds') or 5)
            elapsed_ns = sample.monotonic - int(override.get('recorded_mono_ns') or 0)
            if elapsed_ns >= backoff_s * NS_PER_SECOND:
                overrides.pop(code, None)
                return None
        return override

    def _current_permission(self, code, sample, *, quote_time=None, calendar_phase=None, cal=None,
                            has_valid_quote=None, require_live_quote=True):
        cal_obj = cal if cal is not None else self._calendar_for(code)
        if calendar_phase is None and cal_obj is not None:
            try:
                calendar_phase = _session_phase_query(cal_obj, code, sample.now_utc)
            except TraderError:
                calendar_phase = None
        if has_valid_quote is None:
            has_valid_quote = quote_time is not None
            if not has_valid_quote and not require_live_quote:
                has_valid_quote = False
        clock_unverified = not self._protection_clock_ready() or bool((getattr(self, '_health', None) or {}).get('reason'))
        live_status = self._live_trading_status(code)
        override = self._active_broker_phase_override(code, calendar_phase, live_status, bool(has_valid_quote), sample)
        return evaluate_market_permissions(
            contract_id=code,
            calendar_phase=calendar_phase,
            live_trading_status=live_status,
            has_valid_quote=bool(has_valid_quote),
            clock_unverified=clock_unverified,
            broker_phase_override=override,
            require_live_quote=require_live_quote,
        )

    def _collect_unconfigured_markets(
        self, state, non_strategy, sample, day, funds, all_positions, positions_ok, *, account_positions=None,
    ):
        ext_codes = {item['contract_id'] for item in non_strategy}
        conv_codes = {
            o['contract_id'] for o in state['orders'].values()
            if (
                o.get('convergence_order')
                or (isinstance(o.get('native_trading_day'), str) and o['native_trading_day'] < day)
            )
            and not execution_resolved(o)
            and o['contract_id'] not in self.contracts
        }
        target_codes = set(ext_codes - set(self.contracts)) | conv_codes
        entries = account_positions['entries'] if isinstance(account_positions, dict) else {}
        mapping_supported = bool(
            isinstance(account_positions, dict) and account_positions.get('account_mapping_supported')
        )
        snapshot_ok = bool(
            account_positions['complete'] if isinstance(account_positions, dict) else positions_ok
        )
        account_read_failed = bool(
            isinstance(account_positions, dict) and account_positions.get('read_failed')
        )
        account_snapshot_ready = bool(
            account_positions.get('snapshot_complete', snapshot_ok)
            if isinstance(account_positions, dict) else positions_ok
        )
        invalid_contracts = (
            set(account_positions.get('invalid_contracts') or ())
            if isinstance(account_positions, dict)
            else set()
        )
        if entries:
            for code, pos_entry in entries.items():
                if code in self.contracts:
                    continue
                if pos_entry['long_qty'] > 0 or pos_entry['short_qty'] > 0:
                    target_codes.add(code)
        else:
            for code, pos in all_positions.items():
                if code in self.contracts:
                    continue
                if native_integer(getattr(pos, 'pos_long', 0)) > 0 or native_integer(getattr(pos, 'pos_short', 0)) > 0:
                    target_codes.add(code)
        results = []
        for code in sorted(target_codes):
            pos_entry = entries.get(code) if mapping_supported else None
            pos = None if mapping_supported else all_positions.get(code)
            buckets_inconsistent = False
            if mapping_supported:
                if pos_entry is not None:
                    buckets_inconsistent = not pos_entry.get('buckets_consistent', False)
                    position_known = bool(
                        account_snapshot_ready
                        and not account_read_failed
                        and code not in invalid_contracts
                        and pos_entry.get('buckets_consistent', False)
                    )
                else:
                    # Absent from account-level mapping is zero only when the whole snapshot is complete.
                    position_known = bool(snapshot_ok and not account_read_failed and code not in invalid_contracts)
            else:
                position_known = bool(snapshot_ok)
                if pos is None:
                    try:
                        pos = self.api.get_position(code, account=self.account)
                    except Exception as error:
                        self._emit_throttled_diag(
                            ('unconfigured_position', code),
                            'SDK_UNCONFIGURED_POSITION_FAILED',
                            contract_id=code,
                            reason=type(error).__name__,
                        )
                        pos = None
                        position_known = False
                if pos is not None:
                    pos_entry, consistent = _normalize_position_entry(code, pos)
                    buckets_inconsistent = pos_entry is not None and not consistent
                    position_known = bool(snapshot_ok and pos_entry is not None and consistent)
            quote = self.quotes.get(code)
            if quote is None:
                try:
                    quote = self.api.get_quote(code)
                    if quote is not None:
                        self.quotes[code] = quote
                except Exception as error:
                    self._emit_throttled_diag(
                        ('unconfigured_quote', code),
                        'SDK_UNCONFIGURED_QUOTE_FAILED',
                        contract_id=code,
                        reason=type(error).__name__,
                    )
                    quote = None
            cal = self._unconfigured_calendar_for(code, quote, sample, day)
            window = None
            cal_session_id = None
            cal_reason = None
            qt = None
            observation = None
            if cal is not None:
                try:
                    window = _session_phase_query(cal, code, sample.now_utc)
                except TraderError:
                    window = None
            if (
                window is not None
                and (window.get('complete') or window.get('schedule_source') == 'INFERRED')
                and window.get('is_trading') is not None
            ):
                session = window['session']
                if session is None:
                    cal_contracts = {
                        c['contract_id']: c.get('sessions', ())
                        for c in cal.to_record().get('contracts', ())
                    }
                    periods = [p for p in cal_contracts.get(code, ()) if p.get('trading_day') == day]
                    next_sess = window.get('next_session')
                    session = next_sess if (next_sess and next_sess.get('trading_day') == day) else (
                        periods[0] if periods else {
                            'session_id': f'{code}:{day}:closed',
                            'open_utc': utc(sample.utc - timedelta(hours=1)),
                            'close_utc': utc(sample.utc + timedelta(hours=1)),
                            'is_opening_session': False,
                            'force_close_at_end': False,
                        }
                    )
                if quote is not None:
                    qt, observation = self._observe_quote(code, sample, window, day, cal=cal)
                perm = self._current_permission(
                    code, sample, quote_time=qt, calendar_phase=window, cal=cal,
                    has_valid_quote=(qt is not None),
                )
                active = bool(perm['continuous_matching'] and window['is_trading'] and window['trading_day'] == day)
                if active:
                    cal_session_id = session['session_id']
                else:
                    cal_reason = perm['wait_reason'] or 'OUTSIDE_SESSION'
            else:
                active = False
                session = {
                    'session_id': f'{code}:{day}:unconfigured',
                    'open_utc': utc(sample.utc - timedelta(minutes=5)),
                    'close_utc': utc(sample.utc + timedelta(hours=1)),
                    'is_opening_session': False,
                    'force_close_at_end': False,
                }
                perm = self._current_permission(
                    code, sample, quote_time=None, calendar_phase=None, cal=None,
                    has_valid_quote=False,
                )
                cal_reason = perm['wait_reason'] or 'UNCONFIGURED_SCHEDULE_UNKNOWN'
            tick = self._tick(code, quote, session, qt) if (active and quote is not None and qt is not None) else None
            if pos_entry is not None:
                pos_values = {field: pos_entry[field] for field in _POSITION}
                freezes = {field: pos_entry[field] for field in _CLOSE_FROZEN if field in pos_entry}
            elif pos is not None:
                pos_values = {
                    'long_qty': native_integer(getattr(pos, 'pos_long', 0)),
                    'short_qty': native_integer(getattr(pos, 'pos_short', 0)),
                    'long_today': native_integer(getattr(pos, 'pos_long_today', 0)),
                    'long_historical': native_integer(getattr(pos, 'pos_long_his', 0)),
                    'short_today': native_integer(getattr(pos, 'pos_short_today', 0)),
                    'short_historical': native_integer(getattr(pos, 'pos_short_his', 0)),
                }
                freezes = _close_freezes(pos)
            else:
                pos_values = dict(_ZERO_POSITION_FIELDS)
                freezes = {}
            entry = {
                'contract_id': code,
                'configured': False,
                'market_session_active': bool(active),
                'native_coverage': window['complete'] if window is not None else False,
                'calendar_reason': cal_reason,
                'session_open': session['open_utc'],
                'session_close': session['close_utc'],
                'ticks': [] if tick is None else [tick],
                'external_active_orders': code in ext_codes,
                'standalone_external_model': True,
                'market_permission': perm,
                **pos_values,
                'position_known': bool(position_known),
                'position_buckets_inconsistent': bool(buckets_inconsistent),
                **freezes,
            }
            if cal is not None:
                periods = next((item['sessions'] for item in cal.to_record()['contracts']
                                if item['contract_id'] == code), ())
                if session.get('force_close_at_end') and session.get('trading_day') == day:
                    entry['liquidation_at'] = session['close_utc']
                entry['prior_liquidation'] = next((period for period in reversed(periods)
                    if period['trading_day'] == day and period['force_close_at_end']
                    and datetime.fromisoformat(period['close_utc']) <= sample.utc), None)
            if observation is not None:
                entry['quote_observation'] = observation
            if cal_session_id is not None:
                entry['calendar_session_id'] = cal_session_id
            prof = getattr(self, 'profile', None)
            if prof is not None:
                entry['limit_fallback_ratio'] = str(
                    prof.to_record()['settings']['trade'].get('limit_fallback_ratio', '0.01'))
            for field, native_attr in (('min_order_qty', 'min_limit_order_volume'), ('max_order_qty', 'max_limit_order_volume')):
                val = getattr(quote, native_attr, None) if quote is not None else None
                if val is not None and active and not (type(val) is int and val == 0):
                    entry[field] = native_integer(val, minimum=1)
            results.append(entry)
        return results

    def _kline_data_length(self, code, trading_day=None):
        calendar = getattr(self, 'calendar', None)
        span = None
        if calendar is not None and hasattr(calendar, 'day_minute_span'):
            days = [trading_day] if trading_day else list(getattr(self, 'trading_days', ()) or ())
            spans = [s for d in days if (s := calendar.day_minute_span(code, d)) is not None]
            if spans:
                span = max(spans)
        if span is None:
            return 800
        return min(1200, max(500, int(span) + 180))

    @staticmethod
    def _ns_to_utc_dt(ns_val):
        seconds, nanos = divmod(int(ns_val), 1_000_000_000)
        return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds, microseconds=nanos // 1000)

    _STARTUP_POLL_BACKOFF_SECONDS = (1, 2, 5, 10, 15)

    def _startup_serial_ready_state(self, code):
        serial = (getattr(self, 'minutes', None) or {}).get(code)
        if serial is None:
            return ('NO_SERIAL',)
        ready = getattr(getattr(self, 'api', None), 'is_serial_ready', None)
        try:
            if callable(ready) and not ready(serial):
                return ('NOT_READY',)
            return ('READY',)
        except (AttributeError, TypeError, ValueError, ArithmeticError) as error:
            return ('ERROR', type(error).__name__)

    def _startup_position_fingerprint(self, code):
        snap = getattr(self, '_current_position_snapshot', None)
        if isinstance(snap, dict) and snap.get('account_mapping_supported'):
            entry = snap['entries'].get(code)
            if entry is not None:
                return (
                    entry['long_qty'],
                    entry['short_qty'],
                    entry['long_today'],
                    entry['long_historical'],
                    entry['short_today'],
                    entry['short_historical'],
                )
            if snap.get('raw_complete'):
                return (0, 0, 0, 0, 0, 0)
            return ('INCOMPLETE',)
        try:
            pos = self.api.get_position(code, account=self.account)
        except Exception as error:
            self._emit_throttled_diag(
                ('startup_position_fingerprint', code),
                'SDK_STARTUP_POSITION_READ_FAILED',
                contract_id=code,
                reason=type(error).__name__,
            )
            return ('ERR', type(error).__name__)
        if pos is None:
            return None
        return (
            getattr(pos, 'pos_long', None),
            getattr(pos, 'pos_short', None),
            getattr(pos, 'pos_long_today', None),
            getattr(pos, 'pos_long_his', None),
            getattr(pos, 'pos_short_today', None),
            getattr(pos, 'pos_short_his', None),
        )

    def _contracts_needing_startup_facts(self, state, day, *, trades=None, sample=None, snapshot_complete=None):
        recovery = state.get('startup_recovery')
        if recovery is None:
            if state.get('startup_inferred'):
                return []
            recovery = {}
        refresh_seq = int(state.get('startup_recovery_refresh_seq') or 0)
        candidates = []
        for code in self.contracts:
            rec = recovery.get(code)
            if rec is None:
                candidates.append(code)
                continue
            if rec.get('locked_by_boot') or rec.get('lifecycle_state') == 'ACTIVE_IN_BOOT':
                continue
            if rec.get('trading_day') != day:
                candidates.append(code)
                continue
            if rec.get('recovery_deferred_by_disposal'):
                candidates.append(code)
                continue
            if rec.get('status') == 'EVIDENCE_PENDING' or rec.get('reason') == 'MARKET_EVIDENCE_TIMEOUT':
                candidates.append(code)
                continue
            if not state.get('running') and refresh_seq > int(rec.get('last_refresh_seq') or 0):
                candidates.append(code)
        if sample is None or not candidates:
            return candidates

        poll_cache = getattr(self, '_startup_fact_poll_state', None)
        if poll_cache is None:
            poll_cache = {}
            self._startup_fact_poll_state = poll_cache

        targets = []
        for code in candidates:
            rec = recovery.get(code)
            if (
                rec is None
                or rec.get('trading_day') != day
                or rec.get('recovery_deferred_by_disposal')
                or (not state.get('running') and refresh_seq > int(rec.get('last_refresh_seq') or 0))
                or code not in poll_cache
            ):
                targets.append(code)
                continue
            cached = poll_cache[code]
            deadline_ms = rec.get('market_evidence_deadline_ms')
            if rec.get('wait_session_id') not in {None, getattr(self, 'epoch', None)} or (
                rec.get('status') == 'EVIDENCE_PENDING' and deadline_ms is not None
                and sample.monotonic // 1_000_000 >= deadline_ms
            ):
                targets.append(code)
                continue
            ready_state = self._startup_serial_ready_state(code)
            trade_fp = self._startup_trade_fingerprint(code, trades)
            pos_fp = self._startup_position_fingerprint(code)
            if (
                cached.get('day') != day
                or cached.get('snapshot_complete') != bool(snapshot_complete)
                or ready_state != cached.get('ready_state')
                or trade_fp != cached.get('trade_fp')
                or pos_fp != cached.get('pos_fp')
            ):
                targets.append(code)
                continue
            streak = int(cached.get('unchanged_streak') or 0)
            backoff_s = self._STARTUP_POLL_BACKOFF_SECONDS[
                min(streak, len(self._STARTUP_POLL_BACKOFF_SECONDS) - 1)
            ]
            elapsed_ns = sample.monotonic - int(cached.get('last_check_mono_ns') or 0)
            if elapsed_ns < backoff_s * NS_PER_SECOND:
                continue
            serial_fp = self._startup_serial_fingerprint(code)
            cached['last_check_mono_ns'] = sample.monotonic
            if serial_fp != cached.get('serial_fp'):
                cached['unchanged_streak'] = 0
                targets.append(code)
            else:
                cached['unchanged_streak'] = min(streak + 1, len(self._STARTUP_POLL_BACKOFF_SECONDS))
        return targets

    def _collect_startup_facts(self, day, trades, *, target_contracts=None, snapshot_complete=True):
        target_codes = tuple(self.contracts if target_contracts is None else target_contracts)
        calendar = getattr(self, 'calendar', None)
        lengths = getattr(self, '_minute_serial_lengths', None) or {}
        facts = {
            code: {
                'today_trades': [],
                'minute_bars': [],
                'has_prior_day_force_close': True,
                'session_windows': [],
                'evidence': {
                    'snapshot_complete': bool(snapshot_complete),
                    'invalid_trade_count': 0,
                    'calendar_complete': False,
                    'kline_serial_present': False,
                    'kline_serial_ready': False,
                    'kline_subscribed_length': 800,
                    'kline_raw_count': 0,
                    'kline_today_count': 0,
                    'kline_earliest_utc': None,
                    'kline_latest_utc': None,
                    'kline_covers_day_start': False,
                    'kline_buffer_truncated': False,
                    'kline_read_error': None,
                },
            }
            for code in target_codes
        }
        for code in target_codes:
            periods = (getattr(self, 'periods', None) or {}).get(code)
            if not periods and calendar is not None and hasattr(calendar, 'contract_sessions'):
                periods = calendar.contract_sessions(code)
            day_periods = [p for p in (periods or ()) if p.get('trading_day') == day]
            evidence = facts[code]['evidence']
            evidence['calendar_complete'] = bool(
                calendar is not None and getattr(calendar, 'is_complete', True) is not False and bool(day_periods)
            )
            if day_periods:
                facts[code]['has_prior_day_force_close'] = any(
                    bool(p.get('force_close_at_end')) for p in day_periods)
                facts[code]['session_windows'] = [
                    {
                        'trading_day': p.get('trading_day'),
                        'open_utc': p.get('open_utc'),
                        'close_utc': p.get('close_utc'),
                        'is_opening_session': bool(p.get('is_opening_session', False)),
                    }
                    for p in day_periods
                    if p.get('open_utc') and p.get('close_utc')
                ]
            serial = (getattr(self, 'minutes', None) or {}).get(code)
            subscribed_len = int(lengths.get(code) or (
                self._kline_data_length(code, day) if hasattr(self, '_kline_data_length') else 800
            ))
            evidence['kline_serial_present'] = serial is not None
            evidence['kline_subscribed_length'] = subscribed_len
            if serial is not None:
                ready = getattr(getattr(self, 'api', None), 'is_serial_ready', None)
                try:
                    is_ready = not callable(ready) or bool(ready(serial))
                    evidence['kline_serial_ready'] = is_ready
                    if is_ready:
                        raw_df = serial.tail(subscribed_len) if hasattr(serial, 'tail') else serial
                        extractor = getattr(self, '_extract_raw_bar_rows', _extract_raw_bar_rows_impl)
                        rows = extractor(raw_df)
                        evidence['kline_raw_count'] = len(rows)
                        raw_stamps = []
                        formatted_bars = []
                        for r in rows:
                            if not r or not r[0]:
                                continue
                            bar_ns = int(r[0])
                            raw_stamps.append(bar_ns)
                            attribution, _attr_reason = classify_trading_day_attribution(
                                calendar,
                                code,
                                target_trading_day=day,
                                source_time_ns=str(bar_ns),
                                session_windows=facts[code]['session_windows'],
                            )
                            if attribution != ATTRIBUTION_CONFIRMED_TODAY:
                                continue
                            ohlc = [number(v) for v in r[1:5]]
                            if len(ohlc) != 4 or any(v is None for v in ohlc):
                                continue
                            formatted_bars.append({
                                'datetime_ns': str(bar_ns),
                                'trading_day': day,
                                'attribution': ATTRIBUTION_CONFIRMED_TODAY,
                                'open': ohlc[0],
                                'high': ohlc[1],
                                'low': ohlc[2],
                                'close': ohlc[3],
                            })
                        facts[code]['minute_bars'] = formatted_bars
                        evidence['kline_today_count'] = len(formatted_bars)
                        if raw_stamps:
                            earliest_ns = min(raw_stamps)
                            latest_ns = max(raw_stamps)
                            earliest_dt = DsvSdkAdapter._ns_to_utc_dt(earliest_ns)
                            latest_dt = DsvSdkAdapter._ns_to_utc_dt(latest_ns)
                            evidence['kline_earliest_utc'] = utc_text(earliest_dt)
                            evidence['kline_latest_utc'] = utc_text(latest_dt)
                            if facts[code]['session_windows']:
                                first_open = min(
                                    datetime.fromisoformat(w['open_utc'].replace('Z', '+00:00'))
                                    for w in facts[code]['session_windows']
                                )
                                evidence['kline_covers_day_start'] = bool(earliest_dt <= first_open)
                                if len(rows) >= subscribed_len and earliest_dt > first_open:
                                    evidence['kline_buffer_truncated'] = True
                except (AttributeError, TypeError, ValueError, ArithmeticError) as error:
                    evidence['kline_read_error'] = type(error).__name__
                    diag_fn = getattr(self, '_emit_throttled_diag', None)
                    if callable(diag_fn):
                        diag_fn(
                            ('startup_kline_read', code),
                            'STARTUP_KLINE_READ_FAILED',
                            contract_id=code,
                            reason=type(error).__name__,
                        )
        DsvSdkAdapter._append_startup_trades(self, facts, day, trades, calendar)
        for payload in facts.values():
            trade_sigs = sorted(
                [
                    str(t['trade_id']),
                    str(t['order_id']),
                    str(t['direction']),
                    str(t['offset']),
                    int(t['quantity']),
                    str(t['price']),
                    t['source_time_ns'],
                    t['attribution'],
                ]
                for t in payload['today_trades']
            )
            payload['fact_signature'] = content_hash({
                'evidence': payload['evidence'],
                'trades': trade_sigs,
                'minute_bars': payload['minute_bars'],
                'session_windows': payload['session_windows'],
                'has_prior_day_force_close': payload['has_prior_day_force_close'],
            })
        return facts

    @staticmethod
    def _has_strategy_side_effect_for_side(state: dict | None, day: str, contract_id: str, side: str) -> bool:
        if not isinstance(state, dict):
            return False
        for order in (state.get('orders') or {}).values():
            if order.get('contract_id') != contract_id or order.get('native_trading_day') != day:
                continue
            if order.get('order_source') in {'MANUAL_OPEN', 'MANUAL_PENDING_CLOSE'}:
                continue
            if order.get('convergence_order'):
                if order.get('convergence_side') == side:
                    return True
                continue
            order_side = (
                ('LONG' if order.get('direction') == 'BUY' else 'SHORT')
                if order.get('effect') == 'OPEN'
                else ('SHORT' if order.get('direction') == 'BUY' else 'LONG')
            )
            if order_side == side:
                return True
        row = (state.get('symbols') or {}).get(contract_id) or {}
        position = row.get('position')
        if (
            isinstance(position, dict)
            and position.get('direction') == side
            and (position.get('activated_in_boot') or bool(position.get('children')))
        ):
            return True
        return False

    def _manual_inventory(self, day, orders, trades, markets, sample, bindings, *, state=None):
        store = getattr(self, 'manual_origins', None)
        origins = {}
        store_health = None
        if store is not None:
            origins = dict(store.match_orders(day, orders))
            store_health = store.health
            if store.is_degraded:
                self._emit_throttled_diag(
                    ('manual_origins', day, store_health.get('state')),
                    'MANUAL_ORIGIN_READ_FAILED',
                    state=store_health.get('state'),
                    error_kind=store_health.get('error_kind'),
                    reason=store_health.get('reason'),
                )
            elif store_health.get('recovered_from_corruption') and store_health.get('quarantine_path'):
                self._emit_throttled_diag(
                    ('manual_origins_corrupt', store_health.get('quarantine_path')),
                    'MANUAL_ORIGIN_CORRUPT_RECOVERED',
                    quarantine_path=store_health.get('quarantine_path'),
                )
            if store_health.get('alias_write_failed'):
                self._emit_throttled_diag(
                    ('manual_origins_alias', day),
                    'MANUAL_ORIGIN_ALIAS_WRITE_FAILED',
                    reason=store_health.get('alias_error'),
                )
        for order_id, order in bindings.items():
            if order.get('order_source') == 'MANUAL_OPEN' and order.get('native_trading_day') == day:
                origins[order_id] = (order['contract_id'], order['direction'], order['native_offset'], 'MANUAL_OPEN')
            elif (
                order['effect'] == 'REDUCE'
                and order.get('order_source') == 'MANUAL_PENDING_CLOSE'
                and order.get('inventory_source') in {'MANUAL', 'ALL'}
                and order.get('native_trading_day') == day
            ):
                origins[order_id] = (order['contract_id'], order['direction'], order['native_offset'], 'MANUAL_CLOSE')
            elif order['effect'] == 'REDUCE' and not order.get('convergence_order'):
                origins[order_id] = (order['contract_id'], order['direction'], order['native_offset'], 'STRATEGY_CLOSE')

        audit_day = ((state.get('manual_origin_audit') or {}).get(day) or {}) if isinstance(state, dict) else {}
        prev_degraded = audit_day.get('degraded_orders') or {}
        locked_non_manual = audit_day.get('locked_non_manual') or {}
        prev_reconfirmed = audit_day.get('reconfirmed_manual') or {}
        for oid in locked_non_manual:
            origins.pop(oid, None)

        new_degraded: dict[str, dict[str, str]] = {}
        new_locked: dict[str, dict[str, str]] = {}
        new_reconfirmed: dict[str, dict[str, str]] = {}

        if store is not None and store.is_degraded:
            market_codes = {m['contract_id'] for m in markets}
            probe_facts = {
                code: {'session_windows': [w for w in self.periods.get(code, ()) if w['trading_day'] == day],
                       'evidence': {'invalid_trade_count': 0}, 'today_trades': []}
                for code in market_codes
            }
            self._append_startup_trades(probe_facts, day, trades, self.calendar, calendar_for=self._calendar_for)
            for code, payload in probe_facts.items():
                for tr in payload['today_trades']:
                    oid = tr['order_id']
                    if tr['offset'] == 'OPEN' and oid not in origins and oid not in prev_degraded and oid not in locked_non_manual:
                        side = 'LONG' if tr['direction'] == 'BUY' else 'SHORT'
                        new_degraded[oid] = {'contract_id': code, 'side': side}
        elif store is not None and not store.is_degraded and prev_degraded:
            for oid, info in prev_degraded.items():
                if oid in locked_non_manual or oid in prev_reconfirmed:
                    continue
                origin_entry = origins.get(oid)
                if not origin_entry or origin_entry[3] != 'MANUAL_OPEN':
                    continue
                cid = info['contract_id']
                side = info['side']
                if self._has_strategy_side_effect_for_side(state, day, cid, side):
                    origins.pop(oid, None)
                    new_locked[oid] = {
                        'contract_id': cid,
                        'side': side,
                        'reason': 'STRATEGY_SIDE_EFFECT_ALREADY_EXECUTED',
                    }
                else:
                    new_reconfirmed[oid] = {
                        'contract_id': cid,
                        'side': side,
                        'reason': 'PROVENANCE_RECOVERED_WITHOUT_SIDE_EFFECT',
                    }

        audit_update = None
        if store_health is not None and (
            store_health.get('state') != 'HEALTHY'
            or store_health.get('recovered_from_corruption')
            or store_health.get('alias_write_failed')
            or new_degraded
            or new_locked
            or new_reconfirmed
            or (isinstance(state, dict) and (state.get('manual_origin_health') or {}).get('state') != store_health.get('state'))
        ):
            audit_update = {
                'day': day,
                'health': {
                    'state': store_health.get('state'),
                    'error_kind': store_health.get('error_kind'),
                    'reason': store_health.get('reason'),
                    'quarantine_path': store_health.get('quarantine_path'),
                    'recovered_from_corruption': bool(store_health.get('recovered_from_corruption')),
                    'alias_write_failed': bool(store_health.get('alias_write_failed')),
                    'alias_error': store_health.get('alias_error'),
                    'failure_streak': int(store_health.get('failure_streak') or 0),
                },
                'degraded_orders': new_degraded,
                'lock_non_manual': new_locked,
                'reconfirmed_manual': new_reconfirmed,
            }

        for market in markets:
            market['manual_origin_pending'] = False
        affected = {contract for contract, _, _, origin in origins.values() if origin == 'MANUAL_OPEN'}
        if not affected:
            return {}, audit_update
        facts = {
            code: {'session_windows': [w for w in self.periods.get(code, ()) if w['trading_day'] == day],
                   'evidence': {'invalid_trade_count': 0}, 'today_trades': []}
            for code in affected
        }
        self._append_startup_trades(facts, day, trades, self.calendar, calendar_for=self._calendar_for)
        result = {}
        close_seconds = self.profile.to_record()['settings']['trade']['close_before_seconds']
        for market in markets:
            code = market['contract_id']
            if code not in facts:
                continue
            retained, result[code] = classify_manual_inventory(facts[code]['today_trades'], origins, contract=code)
            cutoff = market.get('liquidation_at')
            prior = market.get('prior_liquidation') or {}
            force_close = bool(
                (cutoff and (datetime.fromisoformat(cutoff) - sample.utc).total_seconds() <= close_seconds)
                or prior.get('trading_day') == day
            )
            market['manual_force_close'] = force_close
            for side in ('long', 'short'):
                market['manual_' + side] = min(retained[side.upper()], market[side + '_today'])
        return result, audit_update

    def _append_startup_trades(self, facts, day, trades, calendar, *, calendar_for=None):
        seen = {}
        for tr_id, tr in sorted((trades or {}).items()):
            code = self._contract(tr)
            if code not in facts:
                continue
            stamp = getattr(tr, 'trade_date_time', None)
            source_time_ns = str(stamp) if (type(stamp) is int and stamp > 0) else None
            explicit_day = _explicit_broker_trading_day(tr)
            if explicit_day is not None:
                attribution = (
                    ATTRIBUTION_CONFIRMED_TODAY if explicit_day == day else ATTRIBUTION_CONFIRMED_OTHER_DAY
                )
                attr_reason = 'EXPLICIT_BROKER_TRADING_DAY'
            else:
                attribution, attr_reason = classify_trading_day_attribution(
                    calendar_for(code) if calendar_for else calendar,
                    code,
                    target_trading_day=day,
                    source_time_ns=source_time_ns,
                    session_windows=facts[code]['session_windows'],
                )
            if attribution == ATTRIBUTION_CONFIRMED_OTHER_DAY:
                continue
            try:
                qty = native_integer(getattr(tr, 'volume', 0), minimum=1)
                px = number(getattr(tr, 'price', None))
            except TraderError:
                facts[code]['evidence']['invalid_trade_count'] += 1
                continue
            if (
                price_value(px) is None
                or getattr(tr, 'direction', None) not in {'BUY', 'SELL'}
                or getattr(tr, 'offset', None) not in {'OPEN', 'CLOSE', 'CLOSETODAY', 'CLOSEYESTERDAY'}
                or not (getattr(tr, 'trade_id', None) or tr_id)
                or not getattr(tr, 'order_id', None)
            ):
                facts[code]['evidence']['invalid_trade_count'] += 1
                continue
            trade_id = str(getattr(tr, 'trade_id', None) or tr_id)
            identity = (code, tr.order_id, trade_id)
            values = (tr.direction, tr.offset, qty, px, source_time_ns)
            if identity in seen:
                if seen[identity] != values:
                    facts[code]['evidence']['invalid_trade_count'] += 1
                continue
            seen[identity] = values
            facts[code]['today_trades'].append({
                'trade_id': trade_id,
                'order_id': str(getattr(tr, 'order_id', '')),
                'direction': getattr(tr, 'direction', ''),
                'offset': getattr(tr, 'offset', ''),
                'quantity': qty,
                'price': px,
                'trading_day': day if attribution == ATTRIBUTION_CONFIRMED_TODAY else None,
                'source_time_ns': source_time_ns,
                'attribution': attribution,
                'attribution_reason': attr_reason,
            })

    def _diag(self):
        tracker = getattr(self, '_diagnostics', None)
        if tracker is None:
            tracker = OrderDiagnosticTracker(account_key=getattr(self, 'account_key', None))
            self._diagnostics = tracker
        return tracker

    def _emit_throttled_diag(self, key, event_type, *, interval_seconds=30.0, **fields):
        """Emit a rate-limited diagnostic event without disrupting the caller."""
        try:
            cache = getattr(self, '_throttled_diag_mono', None)
            if cache is None:
                cache = {}
                self._throttled_diag_mono = cache
            now = time.monotonic()
            last = cache.get(key)
            if last is not None and now - last < interval_seconds:
                return
            cache[key] = now
            self._diag().emit(event_type, component='SDK', **fields)
        except Exception:
            pass

    def _startup_serial_fingerprint(self, code):
        serial = (getattr(self, 'minutes', None) or {}).get(code)
        if serial is None:
            return ('NO_SERIAL', 0, None, None, None)
        ready = getattr(getattr(self, 'api', None), 'is_serial_ready', None)
        try:
            if callable(ready) and not ready(serial):
                return ('NOT_READY', 0, None, None, None)
            lengths = getattr(self, '_minute_serial_lengths', None) or {}
            subscribed_len = int(lengths.get(code) or self._kline_data_length(code))
            raw_df = serial.tail(subscribed_len) if hasattr(serial, 'tail') else serial
            rows = self._extract_raw_bar_rows(raw_df)
            if not rows:
                return ('READY', 0, None, None, None)
            hasher = blake2b(digest_size=16)
            for row in rows:
                hasher.update(repr(tuple(row[:5])).encode('utf-8'))
                hasher.update(b'\n')
            return ('READY', len(rows), rows[0][0], rows[-1][0], hasher.hexdigest())
        except (AttributeError, TypeError, ValueError, ArithmeticError) as error:
            return ('ERROR', type(error).__name__, None, None, None)

    def _startup_trade_fingerprint(self, code, trades):
        rows = []
        for tr_id, tr in sorted((trades or {}).items()):
            if self._contract(tr) != code:
                continue
            rows.append((
                str(getattr(tr, 'trade_id', tr_id)),
                str(getattr(tr, 'order_id', '')),
                getattr(tr, 'direction', ''),
                getattr(tr, 'offset', ''),
                getattr(tr, 'volume', None),
                getattr(tr, 'price', None),
                getattr(tr, 'trade_date_time', None),
            ))
        return tuple(rows)

    def _idle_state_signature(self, state, trading_day):
        quotes_sig = tuple(
            (
                code,
                getattr(q, 'datetime', None),
                getattr(q, 'last_price', None),
                getattr(q, 'bid_price1', None),
                getattr(q, 'ask_price1', None),
                getattr(q, 'highest', None),
                getattr(q, 'lowest', None),
                getattr(q, 'expired', None),
            )
            for code in self.contracts
            if (q := self.quotes.get(code)) is not None
        )
        trades = self.api.get_trade(account=self.account)
        standalone_sig = None
        if getattr(self, 'owner_mode', None) == 'STANDALONE':
            all_pos, positions_complete = self._read_all_positions()
            pending_targets = self._contracts_needing_startup_facts(state, trading_day)
            startup_sig = tuple(
                (
                    code,
                    self._startup_serial_fingerprint(code),
                    self._startup_trade_fingerprint(code, trades),
                )
                for code in pending_targets
            )
            standalone_sig = (
                bool(state.get('startup_inferred')),
                int(state.get('startup_recovery_refresh_seq') or 0),
                startup_sig,
                len(state.get('convergence_cancels', {})),
                bool(positions_complete),
                tuple(sorted(
                    (c, getattr(p, 'pos_long', 0), getattr(p, 'pos_short', 0))
                    for c, p in all_pos.items()
                    if getattr(p, 'pos_long', 0) or getattr(p, 'pos_short', 0)
                )),
                tuple(sorted(
                    (nid, getattr(o, 'status', None), getattr(o, 'volume_left', 0))
                    for nid, o in (self.api.get_order(account=self.account) or {}).items()
                    if getattr(o, 'status', None) == 'ALIVE'
                )),
                tuple((c, self._live_trading_status(c)) for c in self.contracts),
            )
        return (
            trading_day,
            bool(state.get('running')),
            bool(state.get('synchronized')),
            state.get('owner_fault_code'),
            state.get('clock_recovery_required'),
            len(state.get('orders', {})),
            len(self.api.get_order(account=self.account)),
            len(trades or ()),
            quotes_sig,
            standalone_sig,
        )

    def _can_skip_idle_round(self, state, sample, trading_day, *, updated, timers, day_held):
        if updated is not False or timers or day_held or self._clock_resume_day is not None:
            return False
        if not state.get('synchronized') or not self.synchronized or state.get('sequence', 0) <= 0:
            return False
        if trading_day != state.get('trading_day'):
            return False
        if getattr(self, 'owner_mode', None) == 'STANDALONE':
            if (state.get('cross_day_cleanup') or {}).get('active'):
                return False
            if self.manual_origins is not None and self.manual_origins.retry_due():
                return False
            recovery = state.get('startup_recovery')
            if recovery is None:
                if not state.get('startup_inferred'):
                    return False
            else:
                refresh_seq = int(state.get('startup_recovery_refresh_seq') or 0)
                if any(code not in recovery for code in self.contracts):
                    return False
                if any(
                    not (rec := recovery[code]).get('locked_by_boot')
                    and refresh_seq > int(rec.get('last_refresh_seq') or 0)
                    for code in self.contracts
                ):
                    return False
                if any(
                    isinstance(rec, dict) and active_startup_disposals(rec, 'MANUAL_CLOSE')
                    for rec in recovery.values()
                ):
                    return False
            if state.get('running'):
                if any(getattr(o, 'status', None) == 'ALIVE' and getattr(o, 'volume_left', 0)
                       for o in (self.api.get_order(account=self.account) or {}).values()):
                    return False
                all_pos, positions_complete = self._read_all_positions()
                if not positions_complete:
                    return False
                if any(getattr(p, 'pos_long', 0) or getattr(p, 'pos_short', 0)
                       for p in all_pos.values()):
                    return False
        health = self._health or {}
        if health.get('reason') or health.get('reference_status') != getattr(self, '_last_committed_ref_status', None):
            return False
        last_commit = getattr(self, '_last_committed_round_mono_ns', None)
        if last_commit is None or sample.monotonic - last_commit >= NS_PER_SECOND:
            return False
        if any(row.get('position') is not None for row in state.get('symbols', {}).values()):
            return False
        if any(not execution_resolved(order) for order in state.get('orders', {}).values()):
            return False
        if state.get('sync_pending_by_contract'):
            return False
        with self._probe_lock_obj():
            probe_busy = getattr(self, '_probe_state', 'IDLE') in {'RUNNING', 'TIMED_OUT', 'COMPLETED'}
        if probe_busy or self._has_uncommitted_broker_presence():
            return False
        if self._idle_state_signature(state, trading_day) != getattr(self, '_last_idle_signature', None):
            return False
        return True

    def _order_facts(self, orders, bindings):
        cache = getattr(self, '_verified_order_facts', None)
        if cache is None:
            cache = {}
            self._verified_order_facts = cache
        return _collect_order_facts_impl(
            orders,
            bindings,
            cache=cache,
            local_returns=self._local_returns,
            contracts=getattr(self, 'contracts', ()),
            owner_mode=getattr(self, 'owner_mode', None),
            calendar_for=self._calendar_for,
            default_calendar=getattr(self, 'calendar', None),
            account_key=self.account_key,
            provider=self.provider,
            record_phase_rejection=self._record_broker_phase_rejection,
        )

    def _trade_facts(self, trades, bindings, day, accepted, *, needs_recovery, day_held=False):
        cache = getattr(self, '_verified_trade_facts', None)
        if cache is None:
            cache = {}
            self._verified_trade_facts = cache
        sorted_facts, foreign_codes, deferred, updated_foreign_trades = _collect_trade_facts_impl(
            trades,
            bindings,
            day,
            accepted,
            needs_recovery=needs_recovery,
            day_held=day_held,
            cache=cache,
            legacy_native_orders=getattr(self, '_legacy_native_orders', {}),
            contracts=getattr(self, 'contracts', ()),
            owner_mode=getattr(self, 'owner_mode', None),
            calendar_for=self._calendar_for,
            default_calendar=getattr(self, 'calendar', None),
            account_key=self.account_key,
            provider=self.provider,
            grant=self.grant,
            foreign_trades=self._foreign_trades,
        )
        self._foreign_trades = updated_foreign_trades
        return sorted_facts, foreign_codes, deferred

    def _foreign_orders(self, orders, bindings):
        return _collect_foreign_orders_impl(orders, bindings)

    def _check_legacy_orders(self, orders, trades):
        _check_legacy_orders_impl(self._legacy_native_orders, orders, trades)

    def _fact(self, kind, order, native_id):
        return _build_fact_header(kind, order, native_id, account_key=self.account_key, provider=self.provider)

    @staticmethod
    def _contract(item):
        return _contract_code(item)

    def _observe_quote(self, code, sample, current_window, day, *, cal=None):
        return _observe_quote_impl(self, code, sample, current_window, day, cal=cal)

    def _market(self, code, day, now, funds, previous, external, orders, *, quote_time=None, window=None,
                observation=None, external_active=None, sample=None, trades=None, position_snapshot=None):
        return _build_market_impl(
            self, code, day, now, funds, previous, external, orders,
            quote_time=quote_time, window=window, observation=observation,
            external_active=external_active, sample=sample, trades=trades,
            position_snapshot=position_snapshot,
        )

    def _today_open_volume(self, code, day, orders, trades):
        """Count today's broker-confirmed open fills plus pending local open order remainder."""
        return _today_open_volume_impl(self, code, day, orders, trades)

    @staticmethod
    def _quote_time(quote):
        return _quote_time_impl(quote)

    def _tick(self, code, quote, session, moment):
        return _build_tick(code, quote, session, moment, serial=self.minutes.get(code), grant=self.grant)

    @staticmethod
    def _is_morning_opening_session(session):
        return _is_morning_opening_session_impl(session)

    @classmethod
    def _first_session_bar_open(cls, serial, session_open_utc, session_close_utc):
        return _first_session_bar_open_impl(serial, session_open_utc, session_close_utc)

    def _morning_open_price(self, code, quote, periods, session):
        return _morning_open_price_impl(quote, periods, session, serial=self.minutes.get(code))

    @staticmethod
    def _extract_raw_bar_rows(tail):
        return _extract_raw_bar_rows_impl(tail)

    def minute_chart_raw_snapshot(self):
        """Extract raw minute OHLC tuples on the Owner thread with signature + 2s cache."""
        return _minute_chart_raw_snapshot_impl(self)

    def minute_chart_bars(self):
        """Return a bounded display-only copy of the owner's native minute serials."""
        return _minute_chart_bars_impl(self)

    def _observe_auxiliary_market_feed(self, market, sample, trading_day):
        """P1 shadow-only observation: never alters strategy ticks or entry gates."""
        _observe_auxiliary_market_feed_impl(self, market, sample, trading_day)

    def pump_auxiliary_market_feed(self):
        """Drain auxiliary CTP quotes independently of TQ round commits or disconnects."""
        return _pump_auxiliary_market_feed_impl(self)

    def _safe_market_feed_summary(self):
        return _safe_market_feed_summary_impl(self)

    def projection_market_snapshot(self, contracts, trading_day, symbols_state):
        """Capture pure-data projection inputs on the Owner thread for off-thread rendering."""
        return _projection_market_snapshot_impl(self, contracts, trading_day, symbols_state)

    def display_market_details(self, code, trading_day=None, *, fresh=False):
        """Return bounded display-only quote and rollover metadata for Workbench views."""
        return _display_market_details_impl(self, code, trading_day=trading_day, fresh=fresh)

    def _authorized(self, effect, kind, *, require_enabled=True):
        if (get_ident() != self.owner or (require_enabled and not self.enabled)
                or self.session is None or self.session._closed):
            raise TraderError('E_DSV_SDK_OWNER', 'SDK dispatch requires a synchronized, bound owner')
        if (effect['kind'] != kind or effect['account_key'] != self.account_key or effect['provider'] != self.provider
                or effect['id'] in self._seen_effects or
                not self.session._journal.effect_is_prepared(effect)):
            raise TraderError('E_DSV_SDK_SCOPE', 'SDK dispatch requires an unreplayed committed effect')
        if effect.get('external_order') and getattr(self, 'owner_mode', None) == 'STANDALONE':
            return effect['native_order_id']
        return self.order_id(effect['child_order_id'])

    def check_manual_open(self, state: dict, command: dict) -> None:
        if self.owner_mode != 'STANDALONE' or not self.enabled:
            raise TraderError('E_AUTH', '人工开仓需要已同步的工作台 Owner')
        self.check_start(state)
        cid = command['contract_id']
        market = self.dispatch_market[cid].copy()
        settings = self.profile.to_record()['settings']
        spec = next(item for item in settings['symbols'] if item['code'] == cid)
        row = state['symbols'][cid]
        if (state.get('owner_fault_code') or state.get('storage_failed') or row.get('native_conflicts')
                or row.get('detached_positions') or cid in (state.get('sync_pending_by_contract') or {})
                or not market.get('account_positions_complete') or market.get('position_known') is not True
                or (self.market_health or {}).get('feed_entry_blocked')
                or not (market.get('market_permission') or {}).get('can_open') or not market.get('ticks')
                or market.get('external_active_orders') or market.get('pending_margin') is None):
            raise TraderError('E_NOT_READY', '账户、行情或委托尚未核对到可开仓状态')
        if self.manual_origins is not None:
            self.manual_origins.ensure_writable(state['trading_day'])
        tick = market['ticks'][-1]
        market['tick'] = tick
        if legal_price(tick, command['limit_price']) != command['limit_price']:
            raise TraderError('E_DSV_COMMAND', '限价须符合当前合约的报价单位及涨跌停范围')
        if any(order['contract_id'] == cid and not execution_resolved(order)
               for order in state['orders'].values()):
            raise TraderError('E_NOT_READY', '同合约存在未结委托，请在回报后重新确认')
        trade = settings['trade']
        occupied = occupied_contracts(state, self.dispatch_market.values())
        if trade['max_symbols_enabled'] and len(occupied | {cid}) > trade['max_symbols_on']:
            raise TraderError('E_DSV_COMMAND', '本次开仓将超出持仓品种上限')
        now = self._clock_sample().utc
        cutoff = market.get('liquidation_at')
        if cutoff and (datetime.fromisoformat(cutoff) - now).total_seconds() <= trade['close_before_seconds']:
            raise TraderError('E_NOT_READY', '已进入收盘强平时段')
        reason = self.opening_limit(state, market, spec, now, all_markets=self.dispatch_market)
        qty = command['quantity']
        if reason or _open_quantity_issue(market, qty):
            raise TraderError('E_DSV_SDK_SCOPE', reason or '人工开仓手数超出委托或当日额度')
        active = max(1, sum(not candidate['day_stop'] for candidate in state['symbols'].values()))
        allowed = _lots(market, trade, spec, active)
        if allowed is None or qty > allowed:
            raise TraderError('E_DSV_SDK_SCOPE', '人工开仓手数超出当前资金及风险预算')

    def opening_limit(self, state, market, spec, now, *, all_markets=None):
        if self.grant is None:
            return None
        value = self.grant.value
        if state.get('scope_expired_at') or not self.opening_window(state['trading_day'], now):
            return 'SCOPE_OPENING_WINDOW_CLOSED'
        if self.grant.daily_targets_per_contract is not None:
            used = state['symbols'][market['contract_id']]['target_count']
            if used >= self.grant.daily_targets_per_contract:
                return 'SCOPE_TARGET_LIMIT'
        elif state.get('sdk_scope_targets', 0) >= value['opening_attempts']:
            return 'SCOPE_TARGET_LIMIT'
        price = market['tick']['last']
        multiplier = market.get('multiplier')
        if price in (None, 'NaN') or multiplier in (None, '0') or Decimal(price) <= 0:
            return 'SCOPE_RISK_UNPROVED'
        per_lot = Decimal(spec['stop_offset']) * Decimal(multiplier)
        held_risk = sum((Decimal(row['position']['stop']) * Decimal(row['position']['sdk_multiplier']) *
                         (row['position']['owned'] if row['position']['entry_stopped']
                          and all(execution_resolved(state['orders'][child]) for child in row['position']['children'])
                          else row['position']['quantity'])
                         for row in state['symbols'].values() if row['position']), Decimal(0))
        markets_map = all_markets if isinstance(all_markets, dict) else (getattr(self, 'dispatch_market', None) or {})
        specs_map = getattr(self, '_symbol_specs_map', None)
        if specs_map is None:
            prof = getattr(self, 'profile', None)
            specs_map = {row['code']: row for row in prof.to_record()['settings']['symbols']} if prof is not None else {}
            self._symbol_specs_map = specs_map
        if getattr(self, 'owner_mode', None) == 'STANDALONE':
            if market.get('position_known') is False:
                return 'SCOPE_RISK_UNPROVED'
            markets_map = dict(getattr(self, 'dispatch_market', {}) or {}) | markets_map
            for cid, mkt in markets_map.items():
                if mkt.get('position_known') is False:
                    continue
                local_open = sum(
                    order_risk(child).reservation_qty for child in state['orders'].values()
                    if child['contract_id'] == cid and child['effect'] == 'OPEN'
                )
                pos = (state['symbols'].get(cid) or {}).get('position')
                # The strategy term above already reserves its filled lots and pending target.
                covered_open = sum(order_risk(state['orders'][key]).reservation_qty for key in pos['children']
                                   if state['orders'][key]['effect'] == 'OPEN') if pos else 0
                actual = mkt['long_qty'] + mkt['short_qty']
                qty = max(0, actual - (pos['owned'] if pos else 0)) + local_open - covered_open
                qty += mkt.get('external_open_qty', 0)
                if qty > 0:
                    cid_spec = specs_map.get(cid)
                    cid_mult = mkt.get('multiplier')
                    if (
                        cid_spec is None
                        or cid_mult in (None, '0')
                        or Decimal(str(cid_spec.get('stop_offset') or 0)) <= 0
                    ):
                        continue
                    held_risk += Decimal(str(cid_spec['stop_offset'])) * Decimal(str(cid_mult)) * qty
        available = max(Decimal(0), Decimal(value['risk_budget']) - held_risk)
        limit = 0 if per_lot <= 0 else int(available / per_lot)
        market['max_target_qty'] = min(market.get('max_target_qty', 2_147_483_647), limit)
        market['max_order_qty'] = min(market.get('max_order_qty', 2_147_483_647), value['max_order_quantity'], limit)
        if 'open_max_order_qty' in market:
            market['open_max_order_qty'] = min(market['open_max_order_qty'], market['max_order_qty'])
        effective_min = max(market.get('min_order_qty', 1), market.get('open_min_order_qty', 1))
        effective_max = min(
            market['max_order_qty'],
            market.get('open_max_order_qty', market['max_order_qty']),
            market['max_target_qty'],
        )
        return None if effective_max >= effective_min else 'SCOPE_QUANTITY_LIMIT'

    def send(self, effect):
        native = self._authorized(effect, 'SEND')
        rejection_reason = 'PRE_SEND_VALIDATION'
        # _authorized remains outside the proof boundary: a reused/ambiguous
        # effect must never be downgraded to definitely unsent.
        try:
            if not self._protection_clock_ready():
                rejection_reason = 'CLOCK_PROTECTION_WINDOW_EXPIRED'
                raise TraderError('E_DSV_SDK_CLOCK', 'Application UTC protection window expired')
            market = self.dispatch_market[effect['contract_id']]
            tick = market['ticks'][-1] if market['ticks'] else None
            standalone_model = bool(market.get('standalone_external_model'))
            ext_blocked = (
                market.get('external_active_orders', False) if (standalone_model and effect['native_offset'] == 'OPEN')
                else False if standalone_model
                else market['external_orders'])
            if (tick is None or ext_blocked or
                    legal_price(tick, Decimal(effect['limit_price'])) != effect['limit_price']):
                rejection_reason = 'FOREIGN_ACTIVE_ORDER' if ext_blocked and standalone_model else 'QUOTE_OR_PRICE_SCOPE'
                raise TraderError('E_DSV_SDK_SCOPE', 'A native dispatch requires a legal price and current scoped quote')
            clock = self._clock_sample()
            if (standalone_model or 'market_permission' in market) and getattr(self, 'calendar', None) is not None:
                perm = self._current_permission(effect['contract_id'], clock, has_valid_quote=(tick is not None))
                opening = effect['native_offset'] == 'OPEN'
                if (opening and not perm['can_open']) or (not opening and not perm['can_close']):
                    rejection_reason = perm['wait_reason'] or 'MARKET_PHASE_DISALLOWED'
                    raise TraderError('E_DSV_MARKET_PHASE', 'Market phase currently disallows order submission')
            if 'calendar_session_id' in market:
                cal_obj = self._calendar_for(effect['contract_id']) or self.calendar
                window = _session_phase_query(cal_obj, effect['contract_id'], clock.now_utc)
                if (self._continuity.compare(clock)['reason'] or not window['is_trading']
                        or window['trading_day'] != effect['trading_day']
                        or window['session']['session_id'] != market['calendar_session_id']):
                    rejection_reason = 'QUOTE_OR_PRICE_SCOPE'
                    raise TraderError('E_DSV_SDK_SCOPE', 'The selected quote or trading session changed before dispatch')
                live_quote = self.quotes[effect['contract_id']]
                if live_quote.datetime != tick['native_quote_stamp']:
                    live_source = None
                    try:
                        live_source = self._quote_time(live_quote)
                    except (TypeError, ValueError, OverflowError):
                        live_source = None
                    live_tick = (self._tick(effect['contract_id'], live_quote, window['session'], live_source)
                                 if live_source is not None else None)
                    limit_dec = Decimal(effect['limit_price'])
                    buy = effect['direction'] == 'BUY'
                    opp = None if live_tick is None else live_tick.get('ask1' if buy else 'bid1')
                    ref_price = opp if price_value(opp) is not None else (
                        None if live_tick is None else live_tick.get('last'))
                    if effect.get('price_intent') == 'PASSIVE':
                        # Passive queue orders must remain legal and must not overpay
                        # beyond the live opponent quote if the book moves favorably.
                        price_still_safe = (
                            live_tick is not None
                            and legal_price(live_tick, limit_dec) == effect['limit_price']
                            and price_value(opp) is not None
                            and (limit_dec <= Decimal(opp) if buy else limit_dec >= Decimal(opp))
                        )
                    else:
                        price_still_safe = (
                            live_tick is not None
                            and legal_price(live_tick, limit_dec) == effect['limit_price']
                            and price_value(ref_price) is not None
                            and (Decimal(ref_price) <= limit_dec if buy else Decimal(ref_price) >= limit_dec))
                    if not price_still_safe:
                        rejection_reason = 'QUOTE_REVISION_CHANGED'
                        raise TraderError('E_QUOTE_REVISION_CHANGED',
                                          'Quote revision changed before dispatch; reprice required')
                    tick = live_tick
                stamp = tick['native_quote_stamp']
                source = quote_timestamp(stamp, _BEIJING)
                age = source_age_ns(clock.utc, source, stamp)
                self.metrics.update(pre_dispatch_monotonic_ns=clock.monotonic_ns, pre_dispatch_quote_age_ns=str(age))
                health = self.clock.health(clock) if hasattr(self.clock, 'health') else self._health
                limit = Decimal(self.profile.to_record()['settings']['trade']['max_quote_age_seconds'])
                # Ordinary DSV entries compare against the source's whole second.
                elapsed = delta_ns(clock.utc, source.replace(microsecond=0))
                if (quote_age_quality(age, health)[0] == 'SOURCE_ANOMALY'
                        or (effect['native_offset'] == 'OPEN' and limit > 0 and elapsed > limit * NS_PER_SECOND)):
                    rejection_reason = 'QUOTE_AGE'
                    raise TraderError('E_DSV_SDK_SCOPE', 'The selected quote aged beyond its execution policy')
            if self.grant is not None:
                allow_unconf_reduce = bool(
                    standalone_model and (effect.get('convergence_order') or effect['native_offset'] != 'OPEN')
                )
                if ((effect['contract_id'] not in self.grant.value['contracts'] and not allow_unconf_reduce) or
                        not self.grant.permits_day(effect['trading_day']) or
                        effect['native_offset'] == 'OPEN' and (
                            getattr(self.session, '_state', {}).get('scope_expired_at')
                            or not self.opening_window(effect['trading_day'], clock.utc))):
                    rejection_reason = 'ACCOUNT_SCOPE_OR_WINDOW'
                    raise TraderError('E_DSV_SDK_SCOPE', 'The SDK request exceeded its explicit account scope')
            request = dict(symbol=effect['contract_id'], direction=effect['direction'],
                           offset=effect['native_offset'], volume=quantity(effect['quantity'], positive=True),
                           limit_price=float(Decimal(effect['limit_price'])), order_id=native, account=self.account)
            source = effect.get('order_source')
            if self.manual_origins is not None and (
                source == 'MANUAL_OPEN' or (
                    effect['native_offset'] != 'OPEN' and
                    market.get('manual_' + ('long' if effect['direction'] == 'SELL' else 'short'), 0) > 0
                )
            ):
                order = self.session._state['orders'][effect['child_order_id']]
                origin = 'STRATEGY_CLOSE'
                if source == 'MANUAL_OPEN':
                    origin = 'MANUAL_OPEN'
                elif order.get('inventory_source') in {'MANUAL', 'ALL'} or (
                    order.get('convergence_order') and market.get('manual_force_close')
                ):
                    origin = 'MANUAL_CLOSE'
                if source == 'MANUAL_OPEN':
                    rejection_reason = 'MANUAL_ORIGIN_STORAGE'
                    self.manual_origins.record(
                        day=effect['trading_day'], order_id=native, contract=effect['contract_id'],
                        direction=effect['direction'], offset=effect['native_offset'], origin=origin,
                        command_id=effect.get('command_id', effect['id']), child_id=effect['child_order_id'],
                    )
                else:
                    try:
                        self.manual_origins.record(
                            day=effect['trading_day'], order_id=native, contract=effect['contract_id'],
                            direction=effect['direction'], offset=effect['native_offset'], origin=origin,
                            command_id=effect.get('command_id', effect['id']), child_id=effect['child_order_id'],
                        )
                    except TraderError as origin_error:
                        if origin_error.code != 'E_STORAGE':
                            raise
                        self._emit_throttled_diag(
                            ('manual_origin_record_degraded', effect['contract_id']),
                            'MANUAL_ORIGIN_RECORD_DEGRADED',
                            contract_id=effect['contract_id'],
                            child_order_id=effect['child_order_id'],
                            origin=origin,
                            reason=str(origin_error),
                        )
        except Exception as error:
            error_code = getattr(error, 'code', 'E_DSV_PRE_SEND')
            self._diag().emit(
                'PRE_SEND_VALIDATION_REFUSED',
                contract_id=effect['contract_id'],
                child_order_id=effect['child_order_id'],
                effect_id=effect['id'],
                native_offset=effect.get('native_offset'),
                error_code=error_code,
                reason=rejection_reason,
                detail=type(error).__name__,
            )
            return SendNotAttempted(effect['id'], error_code,
                                    exception_record(error), rejection_reason)
        self._seen_effects.add(effect['id'])
        # Only exact pre-queue SDK validation/risk refusals proven to occur before
        # _send_pack may become SendNotAttempted; any other failure stays UNKNOWN.
        try:
            self.api.insert_order(**request)
        except Exception as error:
            refusal = self._sdk_send_refused_before_queue(error)
            if refusal is not None:
                error_code, sdk_reason = refusal
                self._diag().emit(
                    'SDK_SEND_REFUSED_BEFORE_QUEUE',
                    contract_id=effect['contract_id'],
                    child_order_id=effect['child_order_id'],
                    effect_id=effect['id'],
                    native_offset=effect.get('native_offset'),
                    error_code=error_code,
                    reason=sdk_reason,
                    detail=type(error).__name__,
                )
                return SendNotAttempted(effect['id'], error_code, exception_record(error), sdk_reason)
            self._diag().emit(
                'SDK_SEND_UNCERTAIN_EXCEPTION',
                contract_id=effect['contract_id'],
                child_order_id=effect['child_order_id'],
                effect_id=effect['id'],
                native_offset=effect.get('native_offset'),
                error_code=getattr(error, 'code', 'E_DSV_PORT_CALL'),
                reason='INSERT_ORDER_EXCEPTION_UNKNOWN',
                detail=type(error).__name__,
            )
            raise
        self._local_returns.add(effect['child_order_id'])
        self._diag().emit(
            'SDK_SEND_DISPATCHED',
            level=logging.INFO,
            component='EXECUTION',
            priority='HIGH',
            log_to_logger=False,
            contract_id=effect['contract_id'],
            child_order_id=effect['child_order_id'],
            effect_id=effect['id'],
            native_offset=effect.get('native_offset'),
            direction=effect.get('direction'),
            quantity=effect.get('quantity'),
            limit_price=str(effect.get('limit_price')) if effect.get('limit_price') is not None else None,
        )
        return None

    def _sdk_send_refused_before_queue(self, error):
        """Recognize synchronous SDK insert_order refusals proven before _send_pack."""
        try:
            from tqsdk.api import TqApi
            from tqsdk.auth import TqAuth
            from tqsdk.exceptions import TqRiskRuleError
            from tqsdk.risk_manager import TqRiskManager
        except ImportError:
            return None
        if getattr(self.api.insert_order, '__func__', None) is not TqApi.insert_order:
            return None
        loop = getattr(self.api, '_loop', None)
        is_running = getattr(loop, 'is_running', None)
        if callable(is_running) and is_running():
            return None
        pack_codes = {
            TqApi._get_insert_order_future_pack.__code__,
            TqApi._get_insert_order_stock_pack.__code__,
        }
        traceback = error.__traceback__
        while traceback is not None:
            if traceback.tb_frame.f_code is TqApi.insert_order.__code__:
                refusal = traceback.tb_next
                if refusal is None:
                    return ('E_DSV_SDK_SEND_VALIDATION', 'SDK_PRE_SEND_REFUSED')
                code = refusal.tb_frame.f_code
                if code is TqAuth._has_td_grants.__code__ and refusal.tb_next is None:
                    return ('E_DSV_SDK_SEND_VALIDATION', 'SDK_PERMISSION_REFUSED')
                if code is TqApi._ensure_symbol.__code__ and refusal.tb_next is None:
                    return ('E_DSV_SDK_SEND_VALIDATION', 'SDK_SYMBOL_REFUSED')
                if code in pack_codes:
                    nested = refusal.tb_next
                    if nested is None:
                        return ('E_DSV_SDK_SEND_VALIDATION', 'SDK_PRE_SEND_REFUSED')
                    if (type(error) is TqRiskRuleError
                            and nested.tb_frame.f_code is TqRiskManager._could_insert_order.__code__
                            and nested.tb_next is None):
                        return ('E_DSV_SDK_SEND_RISK', 'SDK_RISK_RULE_REFUSED')
                return None
            traceback = traceback.tb_next
        return None

    def cancel(self, effect):
        native = self._authorized(effect, 'CANCEL', require_enabled=False)
        try:
            if not self.enabled:
                raise TraderError('E_DSV_SDK_OWNER', 'SDK cancellation is waiting for the owner dispatch phase')
            if native != effect['native_order_id']:
                raise TraderError('E_DSV_SDK_SCOPE', 'SDK cancellation requires the original native order identity')
            if getattr(self, 'owner_mode', None) == 'STANDALONE' and getattr(self, 'calendar', None) is not None:
                perm = self._current_permission(
                    effect['contract_id'], self._clock_sample(), require_live_quote=False)
                if not perm['can_cancel']:
                    raise TraderError(
                        'E_DSV_MARKET_PHASE',
                        perm['wait_reason'] or 'Market phase currently disallows order cancellation',
                    )
            if (effect.get('external_order') or int(effect.get('cancel_seq') or 1) > 1) and getattr(
                    self, 'owner_mode', None) == 'STANDALONE':
                live_orders = self.api.get_order(account=self.account) or {}
                live = live_orders.get(native)
                if effect.get('external_order'):
                    if live is None or getattr(live, 'status', None) != 'ALIVE' or native_integer(getattr(live, 'volume_left', 0)) <= 0:
                        raise TraderError('E_DSV_SDK_SCOPE', 'Non-strategy order is already absent or terminal')
                elif live is not None and (getattr(live, 'status', None) != 'ALIVE' or native_integer(getattr(live, 'volume_left', 0)) <= 0):
                    raise TraderError('E_DSV_SDK_SCOPE', 'Strategy order is already terminal on broker snapshot')
        except Exception as error:
            return CancelNotAttempted(effect['id'], effect['native_order_id'],
                                      getattr(error, 'code', 'E_DSV_PRE_CANCEL'), exception_record(error))
        self._seen_effects.add(effect['id'])
        try:
            return self.api.cancel_order(native, account=self.account)
        except Exception as error:
            if self._sdk_cancel_refused_before_queue(error):
                return CancelNotAttempted(effect['id'], native, 'E_DSV_SDK_CANCEL_RISK', exception_record(error))
            raise

    def _sdk_cancel_refused_before_queue(self, error):
        """Recognize the pinned SDK's rejection before its _send_pack call."""
        try:
            from tqsdk.api import TqApi
            from tqsdk.exceptions import TqRiskRuleError
            from tqsdk.risk_manager import TqRiskManager
        except ImportError:
            return False
        if (type(error) is not TqRiskRuleError
                or getattr(self.api.cancel_order, '__func__', None) is not TqApi.cancel_order):
            return False
        traceback = error.__traceback__
        while traceback is not None:
            if traceback.tb_frame.f_code is TqApi.cancel_order.__code__:
                refusal = traceback.tb_next
                return (refusal is not None and refusal.tb_next is None
                        and refusal.tb_frame.f_code is TqRiskManager._could_cancel_order.__code__)
            traceback = traceback.tb_next
        return False
