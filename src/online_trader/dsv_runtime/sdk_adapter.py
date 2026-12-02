"""Bridge the explicit DSV owner to an already constructed TqSdk-shaped API."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, localcontext
from hashlib import sha256
import logging
from threading import Event, Lock, Thread, current_thread, get_ident
import time
from uuid import uuid4

from online_trader.configuration.dsv import DsvProfile
from online_trader.configuration.rollover import expiry_date
from online_trader.contracts.codec import canonical_bytes, content_hash
from online_trader.domain.values import decimal_text, decimal_value, identifier, quantity
from online_trader.dsv_core.transition import price_value
from online_trader.dsv_runtime.controller import CancelNotAttempted, SendNotAttempted, legal_price
from online_trader.dsv_runtime.order_risk import execution_resolved, order_risk
from online_trader.dsv_runtime.market_health import evaluate_market_health
from online_trader.dsv_runtime.market_permissions import (
    classify_market_phase_rejection,
    evaluate_market_permissions,
    normalize_trading_status,
)
from online_trader.dsv_runtime.order_diagnostics import OrderDiagnosticTracker, classify_broker_rejection
from online_trader.errors import TraderError, exception_record
from online_trader.gateway.dsv_facts import native_integer, utc
from online_trader.gateway.native_days import native_day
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


_BEIJING = timezone(timedelta(hours=8))
_PRICE_FIELDS = {'last': 'last_price', 'open': 'open', 'day_high': 'highest', 'day_low': 'lowest', 'bid1': 'bid_price1',
                 'ask1': 'ask_price1', 'tick_size': 'price_tick', 'lower_limit': 'lower_limit', 'upper_limit': 'upper_limit'}
_POSITION = {'long_qty': 'pos_long', 'short_qty': 'pos_short',
             'long_today': 'pos_long_today', 'long_historical': 'pos_long_his',
             'short_today': 'pos_short_today', 'short_historical': 'pos_short_his'}
_CLOSE_FROZEN = {
    f'{side}_frozen_{field}': f'volume_{side}_frozen{suffix}'
    for side in ('long', 'short')
    for field, suffix in (('qty', ''), ('today', '_today'), ('historical', '_his'))
}


def _close_freezes(position):
    return {field: native_integer(value) for field, attr in _CLOSE_FROZEN.items()
            if (value := getattr(position, attr, None)) is not None}


def _phase_query(cal, code, at_utc):
    fn = getattr(cal, 'phase_query', None)
    if callable(fn):
        return fn(code, at_utc)
    return cal.query(code, at_utc)


def _amount(value, *, rounding=None):
    text = number(value)
    if text is None:
        return None
    try:
        return decimal_text(decimal_value(text))
    except TraderError:
        amount = Decimal(text)
        if rounding is None or abs(amount) >= 10**18:
            return None
        with localcontext() as ctx:
            ctx.prec = 64
            return decimal_text(amount.quantize(Decimal('0.000000000001'), rounding=rounding))


class DsvSdkAdapter:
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
        self.minutes = {code: api.get_kline_serial(code, 60, data_length=500) for code in self.contracts}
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
        if _get(quote, 'expired') is not False:
            raise TraderError('E_INVALID_CONTRACT', f'所选合约 {code} 已到期或状态尚未确认。')
        if _get(quote, 'ins_class') != 'FUTURE':
            raise TraderError('E_INVALID_CONTRACT', f'所选代码 {code} 不是已确认的期货合约。')
        if _get(quote, 'instrument_id') != code:
            raise TraderError('E_INVALID_CONTRACT', f'行情服务返回的合约身份与 {code} 不符。')
        try:
            multiplier = Decimal(str(_get(quote, 'volume_multiple')))
        except InvalidOperation:
            multiplier = Decimal('NaN')
        if not multiplier.is_finite() or not 0 < multiplier <= 1_000_000_000 or multiplier != multiplier.to_integral_value():
            raise TraderError('E_INVALID_CONTRACT', f'所选合约 {code} 的合约乘数尚未确认。')
        schedule = None
        if require_schedule:
            periods = _get(quote, 'trading_time')
            schedule = {
                'day': _periods(_get(periods, 'day'), night=False),
                'night': _periods(_get(periods, 'night'), night=True),
            }
        return multiplier, schedule

    def _read_added_contract_quotes(self, added, *, require_schedule, timeout_seconds=5.0):
        quotes = {}
        for code in added:
            if code in self.quotes:
                quotes[code] = self.quotes[code]
                continue
            try:
                quotes[code] = self.api.get_quote(code)
            except TraderError:
                raise
            except (TimeoutError, ConnectionError, OSError) as error:
                self._emit_throttled_diag(
                    ('added_contract_quote_conn', code),
                    'SDK_ADDED_CONTRACT_QUOTE_FAILED',
                    contract_id=code,
                    error_code='E_STARTUP_METADATA',
                    reason=type(error).__name__,
                )
                raise TraderError(
                    'E_STARTUP_METADATA',
                    f'读取合约 {code} 行情资料时连接异常，请检查行情网络后重试。',
                ) from error
            except Exception as error:
                self._emit_throttled_diag(
                    ('added_contract_quote_invalid', code),
                    'SDK_ADDED_CONTRACT_QUOTE_FAILED',
                    contract_id=code,
                    error_code='E_INVALID_CONTRACT',
                    reason=type(error).__name__,
                )
                raise TraderError(
                    'E_INVALID_CONTRACT',
                    f'合约 {code} 不存在或无法识别，请检查合约代码是否有效。',
                ) from error
        if not require_schedule and self.grant is None:
            return quotes, {}, {}
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                multipliers, schedules = {}, {}
                for code in added:
                    mult, sched = self._validate_added_quote(code, quotes[code], require_schedule=require_schedule)
                    multipliers[code] = mult
                    if sched is not None:
                        schedules[code] = sched
                return quotes, multipliers, schedules
            except TraderError:
                if any(_get(quotes[code], 'expired') is True for code in added):
                    raise
                if time.monotonic() >= deadline:
                    break
                if self.connection is None:
                    updated = self.api.wait_update(deadline=sdk_deadline(0.5))
                else:
                    self.connection.poll_updates(0.5)
                    updated = getattr(self.connection, 'last_poll_updated', True)
                if updated is False:
                    break
        multipliers, schedules = {}, {}
        for code in added:
            mult, sched = self._validate_added_quote(code, quotes[code], require_schedule=require_schedule)
            multipliers[code] = mult
            if sched is not None:
                schedules[code] = sched
        return quotes, multipliers, schedules

    def _merge_added_calendar(self, state, added, schedules):
        calendar_record = self.calendar.to_record()
        periods_map = {row['contract_id']: list(row['sessions']) for row in calendar_record['contracts']}
        missing = [code for code in added if not periods_map.get(code)]
        if not missing:
            return self.calendar, self.periods, self.trading_days
        get_calendar = getattr(self.api, 'get_trading_calendar', None)
        if not callable(get_calendar):
            raise TraderError('E_CALENDAR_INCOMPLETE', '新增合约缺少交易日历信息，请检查行情连接或重启服务后再试。')
        target_days = sorted({period['trading_day'] for sessions in periods_map.values() for period in sessions})
        if not target_days:
            raise TraderError('E_CALENDAR_INCOMPLETE', '当前运行会话缺少已确认的交易日历。')
        cal_start = date.fromisoformat(target_days[0]) - timedelta(days=14)
        cal_end = date.fromisoformat(target_days[-1])
        calendar_dates = _calendar_dates(get_calendar(cal_start, cal_end), cal_start, cal_end)
        trading_date_list = sorted(day for day, trading in calendar_dates.items() if trading)
        sample = self._clock_sample()
        local_day = sample.utc.astimezone(_BEIJING).date()
        all_opened = [datetime.fromisoformat(calendar_record['coverage_from_utc'].replace('Z', '+00:00'))]
        all_closed = [datetime.fromisoformat(calendar_record['coverage_to_utc'].replace('Z', '+00:00'))]
        for code in missing:
            sessions = []
            for day_str in target_days:
                target = date.fromisoformat(day_str)
                if not calendar_dates.get(target, False):
                    raise TraderError('E_CALENDAR_INCOMPLETE', f'交易日 {day_str} 未出现在行情日历中。')
                prior = next((day for day in reversed(trading_date_list) if day < target), None)
                if prior is None:
                    raise TraderError('E_CALENDAR_INCOMPLETE', '未取得上一完整交易日。')
                gap = [prior + timedelta(days=i) for i in range(1, (target - prior).days)]
                holiday_gap = any(day.weekday() < 5 and not calendar_dates[day] for day in gap)
                if holiday_gap and local_day < target and schedules[code]['night']:
                    raise TraderError('E_CALENDAR_INCOMPLETE', '节假日前后的夜盘安排尚未确认，暂不支持运行时热新增。')
                session_kinds = (('day', target),) if holiday_gap else (('night', prior), ('day', target))
                for kind, actual in session_kinds:
                    kind_periods = schedules[code][kind]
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
                        all_opened.append(begin.astimezone(timezone.utc))
                        all_closed.append(finish.astimezone(timezone.utc) + timedelta(seconds=1))
            if not sessions:
                raise TraderError('E_CALENDAR_INCOMPLETE', f'新增合约 {code} 没有有效交易时段。')
            periods_map[code] = sessions
        merged_record = {
            'schema_version': calendar_record['schema_version'],
            'calendar_id': calendar_record['calendar_id'],
            'calendar_version': calendar_record['calendar_version'],
            'complete': True,
            'coverage_from_utc': _utc(min(all_opened)),
            'coverage_to_utc': _utc(max(all_closed)),
            'contracts': [{'contract_id': code, 'sessions': sessions} for code, sessions in periods_map.items()],
        }
        merged_calendar = TradingCalendar.from_record(merged_record)
        for code in missing:
            window = merged_calendar.query(code, sample.now_utc)
            if not window['complete'] or (window['is_trading'] and window['trading_day'] != state['trading_day']):
                raise TraderError('E_CALENDAR_INCOMPLETE', f'新增合约 {code} 当前交易时段与运行中交易日不一致。')
        merged_periods = {row['contract_id']: row['sessions'] for row in merged_calendar.to_record()['contracts']}
        all_contracts = tuple(dict.fromkeys((*self.contracts, *added)))
        day_sets = [{period['trading_day'] for period in merged_periods[code]} for code in all_contracts]
        merged_days = sorted(set.intersection(*day_sets)) if day_sets else []
        return merged_calendar, merged_periods, merged_days

    def _extend_grant_for_contracts(self, added, candidate_profile, merged_calendar, multipliers):
        if self.grant is None:
            return None
        value = self.grant.value
        symbols = candidate_profile.to_record()['settings']['symbols']
        value['contracts'] = [row['code'] for row in symbols]
        value['profile_hash'] = candidate_profile.content_hash
        value['calendar_hash'] = merged_calendar.content_hash
        added_set = set(added)
        added_exposure = Decimal(0)
        max_qty = value['max_order_quantity']
        for row in symbols:
            if row['code'] in added_set:
                stop = Decimal(row['stop_offset'])
                if stop > 0:
                    added_exposure += stop * multipliers[row['code']] * max_qty
        value['risk_budget'] = decimal_text(Decimal(value['risk_budget']) + added_exposure)
        return DsvSimulationGrant.parse(canonical_bytes(value))

    def prepare_added_contracts(self, session, added_contracts, candidate_profile):
        """Prepare quote, calendar, and grant updates before persisting hot-added contracts."""
        state = self._bind(session)
        added = tuple(added_contracts or ())
        if not added:
            return None
        previous_enabled = self.enabled
        self.enabled = False
        try:
            require_schedule = any(not self.periods.get(code) for code in added)
            quotes, multipliers, schedules = self._read_added_contract_quotes(
                added, require_schedule=require_schedule,
            )
            merged_calendar, merged_periods, merged_days = self._merge_added_calendar(state, added, schedules)
            updated_grant = self._extend_grant_for_contracts(
                added, candidate_profile, merged_calendar, multipliers,
            )
            return {
                'calendar': merged_calendar,
                'periods': merged_periods,
                'trading_days': merged_days,
                'grant': updated_grant,
                'quotes': quotes,
            }
        finally:
            self.enabled = previous_enabled

    def _needs_standalone_calendar_refresh(self, sample):
        if getattr(self, 'owner_mode', None) != 'STANDALONE':
            return False
        if self.grant is None or self.calendar is None or not self.contracts:
            return False
        if not callable(getattr(self.api, 'get_trading_calendar', None)):
            return False
        not_after = datetime.fromisoformat(self.grant.value['not_after_utc'].replace('Z', '+00:00'))
        if sample.utc > not_after:
            return True
        return any(not self.calendar.query(code, sample.now_utc)['complete'] for code in self.contracts)

    def _record_calendar_refresh_failure(self, stage, *, reason=None, error=None):
        """Emit rate-limited, sanitized diagnostics when Standalone rollover cannot proceed."""
        now_mono = time.monotonic()
        raw_code = getattr(error, 'code', None) if error is not None else None
        error_code = raw_code if isinstance(raw_code, str) and raw_code.startswith('E_') else None
        exc_type = type(error).__name__ if error is not None else 'NONE'
        resolved_reason = reason or error_code or exc_type
        key = (stage, error_code, exc_type, resolved_reason)
        previous = getattr(self, '_last_calendar_refresh_diag', None)
        if previous is not None and previous[0] == key and now_mono - previous[1] < 300.0:
            return
        self._last_calendar_refresh_diag = (key, now_mono)
        self._diag().emit(
            'CALENDAR_ROLLOVER_FAILED',
            level=logging.WARNING,
            component='OWNER',
            priority='HIGH',
            stage=stage,
            reason=resolved_reason,
            category=exc_type,
            error_code=error_code,
        )

    def _maybe_refresh_standalone_calendar(self, session, sample):
        """Extend Standalone calendar and grant into the next trading day without auto-arming."""
        if not self._needs_standalone_calendar_refresh(sample):
            return False
        now_mono = time.monotonic()
        last_attempt = getattr(self, '_last_calendar_refresh_attempt_mono', None)
        if last_attempt is not None and now_mono - last_attempt < 30.0:
            return False
        self._last_calendar_refresh_attempt_mono = now_mono
        stage = 'QUOTE_SCHEDULE'
        try:
            local = sample.utc.astimezone(_BEIJING)
            local_day = local.date()
            schedules = {}
            for code in self.contracts:
                quote = self.quotes.get(code)
                if quote is None:
                    quote = self.api.get_quote(code)
                    self.quotes[code] = quote
                if _get(quote, 'expired') is not False:
                    self._record_calendar_refresh_failure(stage, reason='CONTRACT_EXPIRED')
                    return False
                periods = _get(quote, 'trading_time')
                schedules[code] = {
                    'day': _periods(_get(periods, 'day'), night=False),
                    'night': _periods(_get(periods, 'night'), night=True),
                }
            stage = 'SDK_CALENDAR_FETCH'
            cal_start = local_day - timedelta(days=20)
            cal_end = local_day + timedelta(days=20)
            raw_calendar = self.api.get_trading_calendar(cal_start, cal_end)
            stage = 'CALENDAR_PARSE'
            calendar_dates = _calendar_dates(raw_calendar, cal_start, cal_end)
            days = sorted(day for day, trading in calendar_dates.items() if trading)
            candidates = [
                day for day in days
                if any(
                    datetime.combine(day, datetime.min.time(), _BEIJING) + timedelta(seconds=periods['day'][-1][1]) > local
                    for periods in schedules.values()
                )
            ]
            if not candidates:
                self._record_calendar_refresh_failure(stage, reason='NO_CANDIDATE_DAY')
                return False
            target = candidates[0]
            target_str = target.isoformat()
            prior = next((day for day in reversed(days) if day < target), None)
            if prior is None:
                self._record_calendar_refresh_failure(stage, reason='PRIOR_DAY_MISSING')
                return False
            gap = [prior + timedelta(days=i) for i in range(1, (target - prior).days)]
            holiday_gap = any(day.weekday() < 5 and not calendar_dates[day] for day in gap)
            if holiday_gap and local.date() < target and any(schedules[code]['night'] for code in self.contracts):
                self._record_calendar_refresh_failure(stage, reason='HOLIDAY_GAP_UNCONFIRMED')
                return False
            stage = 'BUILD_CALENDAR'
            session_kinds = (('day', target),) if holiday_gap else (('night', prior), ('day', target))
            calendar_record = self.calendar.to_record()
            periods_map = {row['contract_id']: list(row['sessions']) for row in calendar_record['contracts']}
            all_opened = [datetime.fromisoformat(calendar_record['coverage_from_utc'].replace('Z', '+00:00'))]
            all_closed = [datetime.fromisoformat(calendar_record['coverage_to_utc'].replace('Z', '+00:00'))]
            new_closes = []
            changed = False
            for code in self.contracts:
                existing = periods_map.get(code) or []
                if any(item.get('trading_day') == target_str for item in existing):
                    for item in existing:
                        if item.get('trading_day') == target_str:
                            new_closes.append(datetime.fromisoformat(item['close_utc'].replace('Z', '+00:00')))
                    continue
                appended = []
                for kind, actual in session_kinds:
                    kind_periods = schedules[code][kind]
                    midnight = datetime.combine(actual, datetime.min.time(), _BEIJING)
                    for index, (start_sec, end_sec) in enumerate(kind_periods):
                        begin = midnight + timedelta(seconds=start_sec)
                        finish = midnight + timedelta(seconds=end_sec)
                        appended.append({
                            'session_id': f'{target_str}-{kind}-{index}',
                            'trading_day': target_str,
                            'open_utc': _utc(begin),
                            'close_utc': _utc(finish),
                            'is_opening_session': index == 0,
                            'force_close_at_end': index == len(kind_periods) - 1,
                        })
                        all_opened.append(begin.astimezone(timezone.utc))
                        all_closed.append(finish.astimezone(timezone.utc) + timedelta(seconds=1))
                        new_closes.append(finish.astimezone(timezone.utc))
                if not appended:
                    self._record_calendar_refresh_failure(stage, reason='EMPTY_SESSIONS')
                    return False
                periods_map[code] = existing + appended
                changed = True
            if not new_closes:
                self._record_calendar_refresh_failure(stage, reason='NO_NEW_CLOSES')
                return False
            merged_record = {
                'schema_version': calendar_record['schema_version'],
                'calendar_id': calendar_record['calendar_id'],
                'calendar_version': calendar_record['calendar_version'],
                'complete': True,
                'coverage_from_utc': _utc(min(all_opened)),
                'coverage_to_utc': _utc(max(all_closed)),
                'contracts': [{'contract_id': code, 'sessions': sessions} for code, sessions in periods_map.items()],
            }
            extended_calendar = TradingCalendar.from_record(merged_record)
            stage = 'BUILD_GRANT'
            grant_value = self.grant.value
            new_days = sorted(set(grant_value.get('trading_days', [grant_value['trading_day']])) | {target_str})
            if len(new_days) > 366:
                self._record_calendar_refresh_failure(stage, reason='TRADING_DAYS_LIMIT_EXCEEDED')
                return False
            start_dt = datetime.fromisoformat(grant_value['not_before_utc'].replace('Z', '+00:00'))
            old_end_dt = datetime.fromisoformat(grant_value['not_after_utc'].replace('Z', '+00:00'))
            new_end_dt = max(old_end_dt, max(new_closes))
            if (new_end_dt - start_dt).total_seconds() > 366 * 86400:
                self._record_calendar_refresh_failure(stage, reason='GRANT_WINDOW_LIMIT_EXCEEDED')
                return False
            if not changed and new_end_dt <= old_end_dt and target_str in grant_value.get('trading_days', ()):
                return False
            grant_value['trading_days'] = new_days
            grant_value['not_after_utc'] = _utc(new_end_dt)
            grant_value['calendar_hash'] = extended_calendar.content_hash
            grant_value['resume_entries_on_day_change'] = False
            extended_grant = DsvSimulationGrant.parse(canonical_bytes(grant_value))
            extended_periods = {row['contract_id']: row['sessions'] for row in extended_calendar.to_record()['contracts']}
            day_sets = [{period['trading_day'] for period in extended_periods[code]} for code in self.contracts]
            extended_days = sorted(set.intersection(*day_sets)) if day_sets else []
            if target_str not in extended_days:
                self._record_calendar_refresh_failure(stage, reason='TARGET_DAY_INTERSECTION_MISSING')
                return False
        except Exception as error:
            self._record_calendar_refresh_failure(stage, error=error)
            return False
        # Commit journal disarm/rollover state before mutating live adapter scope;
        # storage or owner invariant failures must propagate (never be swallowed).
        clearer = getattr(session, 'clear_scope_expired_for_rollover', None)
        if callable(clearer):
            clearer(
                trading_days=extended_days,
                calendar_hash=extended_calendar.content_hash,
                not_after_utc=grant_value['not_after_utc'],
            )
        self.calendar = extended_calendar
        self.periods = extended_periods
        self.trading_days = extended_days
        self.grant = extended_grant
        if self.connection is not None and callable(getattr(self.connection, 'update_scope', None)):
            self.connection.update_scope(extended_grant, extended_calendar)
        if hasattr(self, '_schedule_display_cache'):
            self._schedule_display_cache.clear()
        self._last_idle_signature = None
        self._foreign_trades = None
        self._last_calendar_refresh_diag = None
        return True

    def _resolve_calendar_trading_day(self, current_day: str | None, now) -> str | None:
        """Resolve the active trading day from the bound calendar when no external resolver was supplied."""
        if getattr(self, 'calendar', None) is None or not getattr(self, 'contracts', ()):
            return current_day
        now_utc = now if isinstance(now, str) else utc_text(now)
        windows = [self.calendar.query(code, now_utc) for code in self.contracts]
        if any(not window.get('complete') for window in windows):
            return current_day
        active_windows = [
            window for window in windows
            if window.get('is_trading') and window.get('session')
        ]
        if not active_windows:
            return current_day
        active_days = {window['session'].get('trading_day') for window in active_windows}
        if len(active_days) > 1:
            raise TraderError('E_DSV_SCOPE', 'Active contracts disagree on cabinet trading day')
        candidate = next(iter(active_days))
        if candidate and (not current_day or candidate >= current_day):
            return candidate
        return current_day

    def _reconcile_trading_day_arg(self):
        resolver = getattr(self, '_trading_day_resolver', None)
        if callable(resolver):
            return resolver
        return self._resolve_calendar_trading_day

    def command(self, session, command, *, prepared_contracts=None):
        """Run a user command through the same owner and committed effect path."""
        state = self._bind(session)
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
                        all_pos_cache = self._read_all_positions()
                    all_positions, pos_ok = all_pos_cache
                    if pos_ok:
                        pos_obj = all_positions.get(cid)
                        broker_positions[cid] = {
                            'long_qty': 0 if pos_obj is None else native_integer(getattr(pos_obj, 'pos_long', 0)),
                            'short_qty': 0 if pos_obj is None else native_integer(getattr(pos_obj, 'pos_short', 0)),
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
            if command.get('action') == 'SAVE_PARAMETERS' and any(
                item.get('reason') == 'DSV_PARAMETERS_SAVED' for item in receipt.get('decisions', ())
            ):
                updated = DsvProfile.from_record(command['profile'])
                self.profile = updated
                self.contracts = tuple(row['code'] for row in updated.to_record()['settings']['symbols'])
                if added and prepared_contracts is not None:
                    self.calendar = prepared_contracts['calendar']
                    self.periods = prepared_contracts['periods']
                    self.trading_days = prepared_contracts['trading_days']
                    if prepared_contracts['grant'] is not None:
                        self.grant = prepared_contracts['grant']
                    if self.connection is not None and self.grant is not None and callable(getattr(self.connection, 'update_scope', None)):
                        self.connection.update_scope(self.grant, self.calendar)
                    for code in added:
                        self.quotes[code] = prepared_contracts['quotes'].get(code) or self.api.get_quote(code)
                        self.minutes[code] = self.api.get_kline_serial(code, 60, data_length=500)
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
                cur = dict(self.dispatch_market.get(code) or {})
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
        markets = []
        for code in self.contracts:
            quote_time, observation = self._observe_quote(code, sample, windows[code], day)
            market = self._market(code, day, sample.utc, funds, state['symbols'][code],
                                  code in foreign_orders or code in foreign_trades, state['orders'],
                                  quote_time=quote_time, window=windows[code], observation=observation,
                                  external_active=code in foreign_orders, sample=sample, trades=trades)
            if code in deferred:
                market.update(ticks=[], native_coverage=False, calendar_reason='CABINET_DAY_UNPROVED')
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
            frame['unconfigured_markets'] = self._collect_unconfigured_markets(
                state, non_strategy, sample, day, funds)
            for market in frame['unconfigured_markets']:
                if active_orders := active_closes.get(market['contract_id']):
                    market['active_close_order_qty'] = active_orders
            if not state.get('startup_inferred'):
                frame['startup_account_facts'] = self._collect_startup_facts(day, trades)
        return frame, {row['contract_id']: row for row in markets}

    def _read_all_positions(self):
        try:
            positions = self.api.get_position(account=self.account)
        except TypeError:
            # Older mock / single-contract get_position(code) signature without zero-arg support.
            return {}, True
        except Exception as error:
            self._emit_throttled_diag(
                ('read_all_positions',),
                'SDK_READ_ALL_POSITIONS_FAILED',
                reason=type(error).__name__,
            )
            return {}, False
        if not hasattr(positions, 'items'):
            return {}, False
        result = {}
        for code, pos in positions.items():
            if isinstance(code, str) and '.' in code and hasattr(pos, 'pos_long'):
                result[code] = pos
        return result, True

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
                if type(stamp) is int and stamp > 0 and order.offset == 'CLOSETODAY':
                    try:
                        evidence['trading_day'] = native_day(self._calendar_for(contract_id), contract_id, str(stamp))['trading_day']
                    except TraderError as error:
                        if error.code not in {'E_FACT_BARRIER', 'E_CALENDAR_INCOMPLETE'}:
                            raise
                        # No proved offset bucket. The order reserves both buckets.
                        evidence['trading_day'] = None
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
        for day_str in target_days:
            target = date.fromisoformat(day_str)
            day_refs = ref_sessions.get(day_str, ())
            if calendar_dates is not None and calendar_dates.get(target, False) and trading_date_list is not None:
                prior = next((d for d in reversed(trading_date_list) if d < target), None)
                if prior is None:
                    prior = target - timedelta(days=3 if target.weekday() == 0 else 1)
                gap = [prior + timedelta(days=i) for i in range(1, (target - prior).days)]
                holiday_gap = any(d.weekday() < 5 and not calendar_dates[d] for d in gap)
            else:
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
            cal = TradingCalendar.from_record({
                'schema_version': cal_rec['schema_version'],
                'calendar_id': f'{cal_rec["calendar_id"]}-unconf-{code}',
                'calendar_version': cal_rec['calendar_version'],
                'complete': True,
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
                calendar_phase = _phase_query(cal_obj, code, sample.now_utc)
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

    def _collect_unconfigured_markets(self, state, non_strategy, sample, day, funds):
        all_positions, positions_ok = self._read_all_positions()
        ext_codes = {item['contract_id'] for item in non_strategy}
        conv_codes = {
            o['contract_id'] for o in state['orders'].values()
            if o.get('convergence_order') and not execution_resolved(o) and o['contract_id'] not in self.contracts
        }
        target_codes = set(ext_codes - set(self.contracts)) | conv_codes
        for code, pos in all_positions.items():
            if code in self.contracts:
                continue
            if native_integer(getattr(pos, 'pos_long', 0)) > 0 or native_integer(getattr(pos, 'pos_short', 0)) > 0:
                target_codes.add(code)
        results = []
        for code in sorted(target_codes):
            pos = all_positions.get(code)
            position_known = positions_ok
            if pos is None:
                try:
                    pos = self.api.get_position(code, account=self.account)
                    if pos is not None:
                        position_known = True
                except Exception as error:
                    self._emit_throttled_diag(
                        ('unconfigured_position', code),
                        'SDK_UNCONFIGURED_POSITION_FAILED',
                        contract_id=code,
                        reason=type(error).__name__,
                    )
                    pos = None
                    position_known = False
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
                    window = _phase_query(cal, code, sample.now_utc)
                except TraderError:
                    window = None
            if window is not None and window.get('complete') and window.get('is_trading') is not None:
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
                'long_qty': 0 if pos is None else native_integer(getattr(pos, 'pos_long', 0)),
                'short_qty': 0 if pos is None else native_integer(getattr(pos, 'pos_short', 0)),
                'long_today': 0 if pos is None else native_integer(getattr(pos, 'pos_long_today', 0)),
                'long_historical': 0 if pos is None else native_integer(getattr(pos, 'pos_long_his', 0)),
                'short_today': 0 if pos is None else native_integer(getattr(pos, 'pos_short_today', 0)),
                'short_historical': 0 if pos is None else native_integer(getattr(pos, 'pos_short_his', 0)),
                'position_known': bool(position_known),
                **_close_freezes(pos),
            }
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

    def _collect_startup_facts(self, day, trades):
        facts = {code: {'today_trades': [], 'minute_bars': [], 'has_prior_day_force_close': True, 'session_windows': []}
                 for code in self.contracts}
        for code in self.contracts:
            periods = self.periods.get(code)
            if periods:
                day_periods = [p for p in periods if p.get('trading_day') == day]
                facts[code]['has_prior_day_force_close'] = any(
                    bool(p.get('force_close_at_end')) for p in day_periods)
                facts[code]['session_windows'] = [
                    {
                        'trading_day': p.get('trading_day'),
                        'open_utc': p.get('open_utc'),
                        'close_utc': p.get('close_utc'),
                    }
                    for p in day_periods
                    if p.get('open_utc') and p.get('close_utc')
                ]
            serial = self.minutes.get(code)
            if serial is not None:
                ready = getattr(self.api, 'is_serial_ready', None)
                try:
                    if not callable(ready) or ready(serial):
                        tail = serial.tail(400) if hasattr(serial, 'tail') else serial
                        rows = self._extract_raw_bar_rows(tail)
                        formatted_bars = []
                        for r in rows:
                            if not r or not r[0]:
                                continue
                            bar_ns = int(r[0])
                            if self.calendar is not None:
                                try:
                                    if native_day(self.calendar, code, str(bar_ns))['trading_day'] != day:
                                        continue
                                except TraderError:
                                    continue
                            ohlc = [number(v) for v in r[1:5]]
                            if len(ohlc) != 4 or any(v is None for v in ohlc):
                                continue
                            formatted_bars.append({
                                'datetime_ns': str(bar_ns),
                                'trading_day': day,
                                'open': ohlc[0],
                                'high': ohlc[1],
                                'low': ohlc[2],
                                'close': ohlc[3],
                            })
                        facts[code]['minute_bars'] = formatted_bars
                except (AttributeError, TypeError, ValueError, ArithmeticError):
                    pass
        for tr_id, tr in sorted((trades or {}).items()):
            code = self._contract(tr)
            if code not in facts:
                continue
            stamp = getattr(tr, 'trade_date_time', None)
            if type(stamp) is int and stamp > 0:
                try:
                    if native_day(self.calendar, code, str(stamp))['trading_day'] != day:
                        continue
                except TraderError:
                    pass
            try:
                qty = native_integer(getattr(tr, 'volume', 0), minimum=1)
                px = number(getattr(tr, 'price', None))
            except TraderError:
                continue
            if px is None:
                continue
            facts[code]['today_trades'].append({
                'trade_id': str(getattr(tr, 'trade_id', tr_id)),
                'order_id': str(getattr(tr, 'order_id', '')),
                'direction': getattr(tr, 'direction', ''),
                'offset': getattr(tr, 'offset', ''),
                'quantity': qty,
                'price': px,
                'source_time_ns': None if stamp is None else str(stamp),
            })
        return facts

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

    def _unknown_cache(self):
        cache = getattr(self, '_unknown_snapshots', None)
        if cache is None:
            cache = {}
            self._unknown_snapshots = cache
        return cache

    def _current_source_epoch(self):
        if getattr(self, 'connection', None) is None:
            return None
        return getattr(self.connection, 'source_epoch', None)

    def _current_trade_epoch(self):
        conn = getattr(self, 'connection', None)
        if conn is None:
            return None
        td_epoch = getattr(conn, 'td_source_epoch', None)
        if td_epoch is not None:
            return td_epoch
        return getattr(conn, 'source_epoch', None)

    def _probe_lock_obj(self) -> Lock:
        lock = getattr(self, '_local_probe_lock', None)
        if lock is None:
            lock = Lock()
            self._local_probe_lock = lock
        return lock

    def _broker_presence_map(self) -> dict[str, dict]:
        presence = getattr(self, '_broker_presence', None)
        if presence is None:
            presence = {}
            self._broker_presence = presence
        return presence

    def _record_pending_presence(
        self,
        child_id: str,
        native_id: str,
        *,
        source: str,
        trading_day: str | None = None,
    ) -> None:
        with self._probe_lock_obj():
            presence = self._broker_presence_map()
            if child_id not in presence:
                presence[child_id] = {
                    'child_order_id': child_id,
                    'native_order_id': str(native_id),
                    'source': source,
                    'trading_day': trading_day,
                    'committed': False,
                }

    def _collect_pending_broker_presence(self, state) -> list[dict]:
        orders = state.get('orders') or {}
        with self._probe_lock_obj():
            presence = {cid: dict(val) for cid, val in self._broker_presence_map().items()}
        observations = []
        for child_id in sorted(presence):
            item = presence[child_id]
            order = orders.get(child_id)
            if order is None:
                continue
            if item.get('committed') and order.get('broker_presence_observed') and order.get('send_state') != 'DEFINITELY_NOT_SENT':
                continue
            if order.get('broker_presence_observed') and order.get('send_state') != 'DEFINITELY_NOT_SENT':
                continue
            obs = {
                'child_order_id': child_id,
                'native_order_id': item['native_order_id'],
                'source': item['source'],
                'trading_day': item.get('trading_day') or order.get('native_trading_day') or state.get('trading_day'),
            }
            observations.append(obs)
        return observations

    def _clear_committed_pending_presence(self, committed: list[dict]) -> None:
        if not committed:
            return
        with self._probe_lock_obj():
            presence = self._broker_presence_map()
            for item in committed:
                entry = presence.get(item['child_order_id'])
                if entry is not None:
                    entry['committed'] = True

    def _has_uncommitted_broker_presence(self) -> bool:
        with self._probe_lock_obj():
            return any(not entry.get('committed') for entry in self._broker_presence_map().values())

    def _is_broker_presence_known(self, child_id: str, order: dict | None) -> bool:
        if isinstance(order, dict) and bool(order.get('broker_presence_observed')):
            return True
        with self._probe_lock_obj():
            return child_id in self._broker_presence_map()

    def _order_first_observed_ns(self, child_id: str, order: dict | None) -> int | None:
        candidates = []
        first_seen = getattr(self, '_local_order_first_seen', None) or {}
        entry = first_seen.get(child_id)
        if isinstance(entry, dict) and type(entry.get('first_seen_ns')) is int:
            candidates.append(entry['first_seen_ns'])
        elif type(entry) is int:
            candidates.append(entry)
        unk_entry = self._unknown_cache().get(child_id)
        if isinstance(unk_entry, dict) and type(unk_entry.get('first_seen_ns')) is int:
            candidates.append(unk_entry['first_seen_ns'])
        if isinstance(order, dict):
            err = order.get('last_dispatch_error')
            if isinstance(err, dict):
                raw_ret = err.get('returned_monotonic_ns') or err.get('dispatch_monotonic_ns')
                if isinstance(raw_ret, str) and raw_ret.isdecimal():
                    candidates.append(int(raw_ret))
        return max(candidates) if candidates else None

    def probe_status_summary(self) -> dict:
        """Return a thread-safe read-only summary of background broker probe state."""
        timed_out_info = None
        with self._probe_lock_obj():
            timed_out_info = self._refresh_probe_state_locked(time.monotonic_ns())
            state_name = getattr(self, '_probe_state', 'IDLE')
            task = getattr(self, '_probe_task', None)
            last_outcome = getattr(self, '_last_reconcile_outcome', None)
            summary = {
                'state': state_name,
                'in_flight': state_name in {'RUNNING', 'TIMED_OUT'},
                'timed_out_waiting_exit': state_name == 'TIMED_OUT',
                'task_id': None if task is None else task.get('task_id'),
                'mode': None if task is None else task.get('mode'),
                'generation': int(getattr(self, '_local_probe_generation', 0)),
                'pending_operator_reconcile': bool(
                    task is not None
                    and state_name in {'RUNNING', 'COMPLETED'}
                    and (task.get('mode') == 'OPERATOR_RECONCILE' or task.get('reprobe_requested'))
                ),
                'last_outcome': dict(last_outcome) if isinstance(last_outcome, dict) else None,
            }
        if timed_out_info is not None:
            self._emit_probe_timed_out_diag(timed_out_info)
        return summary

    @staticmethod
    def _is_synthetic_local_order(order) -> bool:
        if order is None:
            return False
        status = getattr(order, 'status', None)
        stamp = getattr(order, 'insert_date_time', None)
        try:
            vol_orig = getattr(order, 'volume_orign', None)
            vol_left = getattr(order, 'volume_left', None)
            filled = 0 if vol_orig is None or vol_left is None else int(vol_orig) - int(vol_left)
        except (TypeError, ValueError):
            filled = -1
        return (
            status == 'ALIVE'
            and filled == 0
            and (stamp is None or (type(stamp) is int and stamp == 0))
            and getattr(order, '_this_session', False) is True
            and not getattr(order, 'exchange_order_id', None)
            and getattr(order, 'is_error', None) is not True
        )

    def _record_unknown_snapshots(self, state, *, trading_day=None):
        cache = self._unknown_cache()
        current_epoch = self._current_trade_epoch()
        adapter_epoch = getattr(self, 'epoch', None)
        now_ns = time.monotonic_ns()
        active_unknown = set()
        for child_id, order in state.get('orders', {}).items():
            if order.get('send_state') == 'UNKNOWN' and not execution_resolved(order):
                active_unknown.add(child_id)
                if child_id not in cache:
                    err = order.get('last_dispatch_error') if isinstance(order.get('last_dispatch_error'), dict) else {}
                    raw_ret = err.get('returned_monotonic_ns') or err.get('dispatch_monotonic_ns')
                    first_ns = min(now_ns, int(raw_ret)) if isinstance(raw_ret, str) and raw_ret.isdecimal() else now_ns
                    cache[child_id] = {
                        'source_epoch': current_epoch,
                        'adapter_epoch': adapter_epoch,
                        'trading_day': order.get('native_trading_day') or trading_day or state.get('trading_day'),
                        'first_seen_ns': first_ns,
                    }
        for child_id in list(cache):
            if child_id not in active_unknown:
                cache.pop(child_id, None)

    def _validate_reconcile_evidence_at_commit(
        self,
        evidence: dict | None,
        *,
        current_day: str | None,
        current_epoch,
        adapter_epoch,
        day_held: bool,
        snapshot_complete: bool,
    ) -> bool:
        if not isinstance(evidence, dict):
            return False
        if not snapshot_complete or day_held:
            return False
        if not self._protection_clock_ready() or bool((self._health or {}).get('reason')):
            return False
        if evidence.get('mode') != 'OPERATOR_RECONCILE':
            return False
        if evidence.get('generation') != int(getattr(self, '_local_probe_generation', 0)):
            return False
        if evidence.get('source_epoch') != current_epoch:
            return False
        if evidence.get('adapter_epoch') != adapter_epoch:
            return False
        if evidence.get('account_key') != self.account_key:
            return False
        if current_day is None or evidence.get('expected_day') != current_day or evidence.get('probe_trading_day') != current_day:
            return False
        started_ns = evidence.get('started_ns')
        captured_ns = evidence.get('captured_ns')
        if type(started_ns) is not int or type(captured_ns) is not int or captured_ns < started_ns:
            return False
        return True

    def _absent_unknown_orders(
        self,
        state,
        orders,
        trades,
        native,
        *,
        reconcile,
        snapshot_complete,
        trading_day=None,
        day_held=False,
        reconcile_evidence=None,
        explicit_absent=None,
    ):
        if not reconcile or not snapshot_complete or day_held:
            return []
        cache = self._unknown_cache()
        current_epoch = self._current_trade_epoch()
        adapter_epoch = getattr(self, 'epoch', None)
        current_day = trading_day or state.get('trading_day')
        seen_children = {
            fact['child_order_id'] for fact in native if fact.get('kind') in {'ORDER', 'TRADE'}
        }
        trade_orders = {
            str(getattr(trade, 'order_id', ''))
            for trade in (trades or {}).values()
            if getattr(trade, 'order_id', None)
        }
        raw_orders = orders or {}
        raw_real_orders = {
            str(oid) for oid, obj in raw_orders.items() if not self._is_synthetic_local_order(obj)
        }
        absent = []
        for child_id, order in state.get('orders', {}).items():
            if (order.get('send_state') != 'UNKNOWN' or execution_resolved(order)
                    or order.get('native_id') is not None or order.get('filled_qty')
                    or order.get('broker_state') not in {None, 'NOT_SEEN'}):
                continue
            if self._is_broker_presence_known(child_id, order) or child_id in seen_children:
                continue
            recorded = cache.get(child_id)
            if recorded is None:
                continue
            order_day = order.get('native_trading_day')
            if current_day is None or order_day != current_day:
                continue
            if recorded.get('trading_day') is not None and recorded.get('trading_day') != current_day:
                continue
            if getattr(self, 'connection', None) is not None and recorded.get('source_epoch') is not None:
                fresh_snapshot = current_epoch is not None and current_epoch > recorded['source_epoch']
            else:
                fresh_snapshot = adapter_epoch is not None and adapter_epoch != recorded.get('adapter_epoch')
            if not fresh_snapshot:
                continue
            native_id = self.order_id(child_id)
            if native_id in trade_orders:
                self._record_pending_presence(child_id, native_id, source='MAIN_TRADE', trading_day=order_day)
                continue
            if native_id in raw_real_orders:
                self._record_pending_presence(child_id, native_id, source='MAIN_ORDER', trading_day=order_day)
                continue
            if native_id not in raw_orders and native_id not in trade_orders:
                absent.append(child_id)
        if reconcile_evidence is not None:
            if not self._validate_reconcile_evidence_at_commit(
                reconcile_evidence,
                current_day=current_day,
                current_epoch=current_epoch,
                adapter_epoch=adapter_epoch,
                day_held=day_held,
                snapshot_complete=snapshot_complete,
            ):
                self._emit_throttled_diag(
                    ('local_order_probe', 'evidence_invalidated'),
                    'LOCAL_ORDER_PROBE_EVIDENCE_INVALIDATED',
                    level=logging.WARNING,
                    task_id=reconcile_evidence.get('task_id'),
                    reason='PROVENANCE_MISMATCH_AT_COMMIT',
                )
                return absent
            started_ns = reconcile_evidence['started_ns']
            candidates = reconcile_evidence.get('candidate_child_ids') or ()
            for child_id in sorted(candidates):
                if child_id in absent or child_id in seen_children:
                    continue
                order = state.get('orders', {}).get(child_id)
                if order is None or self._is_broker_presence_known(child_id, order):
                    continue
                if (order.get('send_state') not in {'UNKNOWN', 'CALL_RETURNED'}
                        or execution_resolved(order)
                        or order.get('native_id') is not None
                        or order.get('filled_qty')
                        or order.get('broker_state') not in {None, 'NOT_SEEN'}):
                    continue
                order_day = order.get('native_trading_day')
                if current_day is None or order_day != current_day:
                    continue
                first_obs_ns = self._order_first_observed_ns(child_id, order)
                if first_obs_ns is not None and started_ns < first_obs_ns:
                    continue
                native_id = self.order_id(child_id)
                if native_id in trade_orders:
                    self._record_pending_presence(child_id, native_id, source='MAIN_TRADE', trading_day=order_day)
                    continue
                if native_id in raw_real_orders:
                    self._record_pending_presence(child_id, native_id, source='MAIN_ORDER', trading_day=order_day)
                    continue
                absent.append(child_id)
                self._local_returns.discard(child_id)
                first_seen = getattr(self, '_local_order_first_seen', None)
                if isinstance(first_seen, dict):
                    first_seen.pop(child_id, None)
        elif explicit_absent:
            # Bare child-ID sets lack provenance (generation/epoch/day/capture time) and are
            # rejected fail-closed so unverified absence evidence can never release reservations.
            self._emit_throttled_diag(
                ('local_order_probe', 'bare_absent_rejected'),
                'LOCAL_ORDER_PROBE_EVIDENCE_INVALIDATED',
                level=logging.WARNING,
                reason='MISSING_EVIDENCE_PROVENANCE',
            )
        return absent

    def _normalize_probe_result(
        self,
        raw,
        *,
        started_ns: int,
        source_epoch,
        adapter_epoch,
        generation: int,
        expected_day: str | None,
        target_child_ids: frozenset[str],
        task_id: str | None = None,
        mode: str = 'AUTO_DIAGNOSTIC',
    ) -> dict:
        result = {
            'task_id': task_id,
            'mode': mode,
            'started_ns': started_ns,
            'captured_ns': None,
            'completed_ns': None,
            'source_epoch': source_epoch,
            'adapter_epoch': adapter_epoch,
            'generation': generation,
            'expected_day': expected_day,
            'trading_day': None,
            'account_key': None,
            'complete': False,
            'target_child_ids': target_child_ids,
            'order_ids': None,
            'trade_order_ids': None,
            'error': None,
        }
        if isinstance(raw, dict):
            order_ids = raw.get('order_ids')
            trade_order_ids = raw.get('trade_order_ids')
            if order_ids is None or trade_order_ids is None:
                result['error'] = 'E_PROBE_SCHEMA: probe snapshot missing order_ids or trade_order_ids'
                return result
            result['order_ids'] = frozenset(str(oid) for oid in order_ids)
            result['trade_order_ids'] = frozenset(str(oid) for oid in trade_order_ids)
            result['trading_day'] = raw.get('trading_day')
            result['account_key'] = raw.get('account_key')
            result['complete'] = raw.get('complete') is True
            captured_ns = raw.get('captured_ns')
            result['captured_ns'] = captured_ns if type(captured_ns) is int else None
            return result
        if isinstance(raw, tuple) and len(raw) == 2:
            # Legacy 2-tuple probes can report FOUND_ON_BROKER diagnostics but lack
            # trading_day / completeness / capture timestamp proof for absence.
            order_ids, trade_order_ids = raw
            result['order_ids'] = frozenset(str(oid) for oid in order_ids)
            result['trade_order_ids'] = frozenset(str(oid) for oid in trade_order_ids)
            return result
        result['error'] = f'E_PROBE_SCHEMA: unsupported probe return type {type(raw).__name__}'
        return result

    def _probe_evidence_sufficient(self, probe_result: dict, *, expected_day: str | None) -> bool:
        if probe_result.get('error') is not None:
            return False
        if probe_result.get('complete') is not True:
            return False
        if probe_result.get('order_ids') is None or probe_result.get('trade_order_ids') is None:
            return False
        if probe_result.get('account_key') != self.account_key:
            return False
        if expected_day is None or probe_result.get('trading_day') != expected_day:
            return False
        started_ns = probe_result.get('started_ns')
        captured_ns = probe_result.get('captured_ns')
        if type(started_ns) is not int or type(captured_ns) is not int or captured_ns < started_ns:
            return False
        return True

    def _emit_probe_timed_out_diag(self, timed_out_info: tuple) -> None:
        self._diag().emit(
            'LOCAL_ORDER_PROBE_TIMED_OUT',
            level=logging.WARNING,
            component='SDK',
            task_id=timed_out_info[0],
            mode=timed_out_info[1],
            timeout_ms=timed_out_info[2] // 1_000_000,
            reason='PROBE_TASK_TIMED_OUT_WAITING_EXIT',
        )

    def _refresh_probe_state_locked(self, now_ns: int) -> tuple | None:
        """Advance probe state transitions under ``_local_probe_lock``.

        Enforces at most one live probe thread at all times: a timed-out probe
        transitions to ``TIMED_OUT``, immediately revokes its result permission,
        and keeps blocking new probes until the live worker thread actually exits.
        """
        state_name = getattr(self, '_probe_state', 'IDLE')
        if state_name == 'CLOSED':
            return None
        task = getattr(self, '_probe_task', None)
        if task is None:
            if state_name != 'IDLE':
                self._probe_state = 'IDLE'
            return None
        thread = task.get('thread')
        if state_name == 'TIMED_OUT':
            if thread is None or not thread.is_alive():
                self._probe_task = None
                self._probe_state = 'IDLE'
            return None
        if state_name == 'RUNNING':
            if thread is not None and not thread.is_alive() and task.get('result') is None:
                self._probe_task = None
                self._probe_state = 'IDLE'
                return None
            if now_ns - task['started_ns'] >= task['timeout_ns']:
                task['timed_out'] = True
                task['reprobe_requested'] = False
                cancel_ev = task.get('cancel_event')
                if cancel_ev is not None:
                    cancel_ev.set()
                self._probe_state = 'TIMED_OUT'
                self._local_probe_generation = int(getattr(self, '_local_probe_generation', 0)) + 1
                if task.get('mode') == 'OPERATOR_RECONCILE':
                    self._last_reconcile_outcome = {
                        'status': 'TIMED_OUT',
                        'task_id': task.get('task_id'),
                        'reason': 'LOCAL_ORDER_PROBE_TIMED_OUT',
                        'at_ns': str(now_ns),
                    }
                timed_out_info = (task.get('task_id'), task.get('mode'), task.get('timeout_ns'))
                if thread is None or not thread.is_alive():
                    self._probe_task = None
                    self._probe_state = 'IDLE'
                return timed_out_info
        return None

    def _reap_timed_out_probe(self, now_ns: int) -> bool:
        with self._probe_lock_obj():
            timed_out_info = self._refresh_probe_state_locked(now_ns)
        if timed_out_info is not None:
            self._emit_probe_timed_out_diag(timed_out_info)
            return True
        return False

    def _start_or_reuse_probe(
        self,
        probe_fn,
        *,
        mode: str,
        target_child_ids: list[str],
        expected_day: str,
        now_ns: int,
        current_td_epoch,
        adapter_epoch,
        enforce_cooldown: bool,
    ) -> tuple[str, str | None]:
        self._reap_timed_out_probe(now_ns)
        targets = frozenset(target_child_ids)
        if not targets:
            return 'EMPTY', None
        task = None
        status = 'UNAVAILABLE'
        task_id = None
        with self._probe_lock_obj():
            state_name = getattr(self, '_probe_state', 'IDLE')
            if state_name == 'CLOSED':
                return 'CLOSED', None
            current_gen = int(getattr(self, '_local_probe_generation', 0))
            active = getattr(self, '_probe_task', None)
            if state_name == 'TIMED_OUT' and active is not None:
                return 'TIMED_OUT', active.get('task_id')
            if state_name in {'RUNNING', 'COMPLETED'} and active is not None:
                task_id = active.get('task_id')
                if mode == 'OPERATOR_RECONCILE':
                    compatible = (
                        not active.get('timed_out')
                        and active.get('generation') == current_gen
                        and active.get('source_epoch') == current_td_epoch
                        and active.get('adapter_epoch') == adapter_epoch
                        and active.get('expected_day') == expected_day
                        and targets <= active.get('target_child_ids', frozenset())
                        and (
                            state_name == 'RUNNING'
                            or (
                                isinstance(active.get('result'), dict)
                                and active['result'].get('error') is None
                            )
                        )
                    )
                    if compatible:
                        active['mode'] = 'OPERATOR_RECONCILE'
                        if isinstance(active.get('result'), dict):
                            active['result']['mode'] = 'OPERATOR_RECONCILE'
                        active['reprobe_requested'] = False
                        status = 'PROMOTED'
                    else:
                        active['reprobe_requested'] = True
                        status = 'IN_FLIGHT'
                else:
                    status = 'IN_FLIGHT'
            else:
                cooldown_ns = int(self._LOCAL_ORDER_PROBE_COOLDOWN_SECONDS * NS_PER_SECOND)
                last_started = getattr(self, '_local_probe_last_started_ns', None)
                if enforce_cooldown and last_started is not None and now_ns - last_started < cooldown_ns:
                    return 'COOLDOWN', None
                task_id = 'probe-' + uuid4().hex[:16]
                task = {
                    'task_id': task_id,
                    'mode': mode,
                    'generation': current_gen,
                    'started_ns': now_ns,
                    'timeout_ns': int(self._LOCAL_ORDER_PROBE_TIMEOUT_SECONDS * NS_PER_SECOND),
                    'source_epoch': current_td_epoch,
                    'adapter_epoch': adapter_epoch,
                    'expected_day': expected_day,
                    'target_child_ids': targets,
                    'cancel_event': Event(),
                    'timed_out': False,
                    'reprobe_requested': False,
                    'result': None,
                    'thread': None,
                }
                self._probe_task = task
                self._probe_state = 'RUNNING'
                self._local_probe_last_started_ns = now_ns
                thread = Thread(
                    target=self._run_local_order_probe,
                    args=(probe_fn,),
                    kwargs={'task': task},
                    name='OnlineTrader-BrokerOrderProbe',
                    daemon=True,
                )
                task['thread'] = thread
                status = 'STARTED'
        if task is not None:
            self._diag().emit(
                'LOCAL_ORDER_PROBE_STARTED',
                level=logging.INFO,
                component='SDK',
                task_id=task_id,
                mode=mode,
                count=len(target_child_ids),
                child_order_ids=list(target_child_ids)[:5],
                reason='OPERATOR_RECONCILE_PROBE' if mode == 'OPERATOR_RECONCILE' else 'STALE_LOCAL_ORDER_TIMEOUT',
            )
            task['thread'].start()
        return status, task_id

    def _run_local_order_probe(
        self,
        probe,
        *,
        task: dict | None = None,
        started_ns: int | None = None,
        source_epoch=None,
        adapter_epoch=None,
        generation: int | None = None,
        expected_day: str | None = None,
        target_child_ids: frozenset[str] | None = None,
    ) -> None:
        if task is not None:
            started_ns = task['started_ns']
            source_epoch = task['source_epoch']
            adapter_epoch = task['adapter_epoch']
            generation = task['generation']
            expected_day = task['expected_day']
            target_child_ids = task['target_child_ids']
            task_id = task['task_id']
            mode = task['mode']
        else:
            task_id = None
            mode = 'AUTO_DIAGNOSTIC'
            target_child_ids = target_child_ids or frozenset()
            generation = 0 if generation is None else generation
            started_ns = time.monotonic_ns() if started_ns is None else started_ns
        result = None
        try:
            raw = probe()
            result = self._normalize_probe_result(
                raw,
                started_ns=started_ns,
                source_epoch=source_epoch,
                adapter_epoch=adapter_epoch,
                generation=generation,
                expected_day=expected_day,
                target_child_ids=target_child_ids,
                task_id=task_id,
                mode=mode,
            )
        except Exception as error:
            result = {
                'task_id': task_id,
                'mode': mode,
                'started_ns': started_ns,
                'captured_ns': None,
                'completed_ns': None,
                'source_epoch': source_epoch,
                'adapter_epoch': adapter_epoch,
                'generation': generation,
                'expected_day': expected_day,
                'trading_day': None,
                'account_key': None,
                'complete': False,
                'target_child_ids': target_child_ids,
                'order_ids': None,
                'trade_order_ids': None,
                'error': f'{getattr(error, "code", type(error).__name__)}: {error}'[:240],
            }
        finally:
            if result is None:
                result = {
                    'task_id': task_id,
                    'mode': mode,
                    'started_ns': started_ns,
                    'captured_ns': None,
                    'completed_ns': None,
                    'source_epoch': source_epoch,
                    'adapter_epoch': adapter_epoch,
                    'generation': generation,
                    'expected_day': expected_day,
                    'trading_day': None,
                    'account_key': None,
                    'complete': False,
                    'target_child_ids': target_child_ids,
                    'order_ids': None,
                    'trade_order_ids': None,
                    'error': 'E_PROBE_ABORTED: probe exited unexpectedly',
                }
            result['completed_ns'] = time.monotonic_ns()
            # Positive broker existence evidence always wins, even if a disconnect
            # or timeout bumped generation while the probe was running.
            if (
                result.get('error') is None
                and result.get('account_key') in {None, self.account_key}
                and (result.get('order_ids') or result.get('trade_order_ids'))
            ):
                p_orders = result.get('order_ids') or frozenset()
                p_trades = result.get('trade_order_ids') or frozenset()
                obs_day = result.get('trading_day') or expected_day
                for cid in target_child_ids:
                    nid = self.order_id(cid)
                    if nid in p_trades:
                        self._record_pending_presence(cid, nid, source='PROBE_TRADE', trading_day=obs_day)
                    elif nid in p_orders:
                        self._record_pending_presence(cid, nid, source='PROBE_ORDER', trading_day=obs_day)
            with self._probe_lock_obj():
                if task is not None:
                    if getattr(self, '_probe_task', None) is task:
                        state_name = getattr(self, '_probe_state', 'IDLE')
                        if state_name == 'CLOSED':
                            self._probe_task = None
                        elif (
                            state_name == 'TIMED_OUT'
                            or task.get('timed_out')
                            or int(getattr(self, '_local_probe_generation', 0)) != generation
                        ):
                            self._probe_task = None
                            self._probe_state = 'IDLE'
                        else:
                            result['mode'] = task['mode']
                            task['result'] = result
                            self._probe_state = 'COMPLETED'
                elif (
                    getattr(self, '_probe_state', 'IDLE') != 'CLOSED'
                    and int(getattr(self, '_local_probe_generation', 0)) == generation
                ):
                    self._probe_task = {
                        'task_id': task_id,
                        'mode': mode,
                        'generation': generation,
                        'started_ns': started_ns,
                        'timeout_ns': int(self._LOCAL_ORDER_PROBE_TIMEOUT_SECONDS * NS_PER_SECOND),
                        'source_epoch': source_epoch,
                        'adapter_epoch': adapter_epoch,
                        'expected_day': expected_day,
                        'target_child_ids': target_child_ids,
                        'cancel_event': Event(),
                        'timed_out': False,
                        'reprobe_requested': False,
                        'result': result,
                        'thread': None,
                    }
                    self._probe_state = 'COMPLETED'

    def _observe_stale_local_orders(
        self,
        state,
        orders,
        trades,
        native,
        *,
        day: str,
        day_held: bool,
        snapshot_complete: bool,
    ) -> tuple[list[str], dict | None]:
        """Isolate stale CALL_RETURNED and unconfirmed UNKNOWN orders per contract and manage probes.

        AUTO_DIAGNOSTIC probes NEVER terminate orders or release risk reservations.
        Only an OPERATOR_RECONCILE probe carrying full provenance can produce absence
        evidence, which is re-verified at commit time inside ``_absent_unknown_orders``.
        """
        if getattr(self, 'owner_mode', None) != 'STANDALONE':
            return [], None
        now_ns = time.monotonic_ns()
        self._reap_timed_out_probe(now_ns)
        first_seen = getattr(self, '_local_order_first_seen', None)
        if first_seen is None:
            first_seen = {}
            self._local_order_first_seen = first_seen
        real_seen = {fact['child_order_id'] for fact in native if fact.get('kind') in {'ORDER', 'TRADE'}}
        main_trade_orders = {
            str(getattr(trade, 'order_id', ''))
            for trade in (trades or {}).values()
            if getattr(trade, 'order_id', None)
        }
        main_real_orders = {
            str(oid) for oid, obj in (orders or {}).items() if not self._is_synthetic_local_order(obj)
        }
        current_td_epoch = self._current_trade_epoch()
        adapter_epoch = getattr(self, 'epoch', None)
        current_gen = int(getattr(self, '_local_probe_generation', 0))
        pending_local = []
        main_evidence_children = set()
        for child_id, order in state.get('orders', {}).items():
            if (
                child_id in real_seen
                or order.get('send_state') not in {'CALL_RETURNED', 'UNKNOWN'}
                or order.get('native_id') is not None
                or order.get('broker_state') not in {None, 'NOT_SEEN'}
                or order.get('filled_qty')
                or execution_resolved(order)
            ):
                continue
            order_day = order.get('native_trading_day') or day
            native_id = self.order_id(child_id)
            if native_id in main_trade_orders or native_id in main_real_orders:
                src = 'MAIN_TRADE' if native_id in main_trade_orders else 'MAIN_ORDER'
                self._record_pending_presence(child_id, native_id, source=src, trading_day=order_day)
                main_evidence_children.add(child_id)
                self._emit_throttled_diag(
                    ('local_order_main_evidence', child_id),
                    'LOCAL_ORDER_MAIN_EVIDENCE_SEEN',
                    contract_id=order['contract_id'],
                    child_order_id=child_id,
                    native_order_id=native_id,
                    reason='MAIN_CONNECTION_TRADE_OR_ORDER_EVIDENCE_PRESENT',
                )
            pending_local.append(child_id)
            entry = first_seen.get(child_id)
            if isinstance(entry, int):
                first_seen[child_id] = {
                    'first_seen_ns': entry,
                    'source_epoch': current_td_epoch,
                    'adapter_epoch': adapter_epoch,
                    'trading_day': order_day,
                }
            elif entry is None:
                init_ns = now_ns
                if order.get('send_state') == 'UNKNOWN':
                    err = order.get('last_dispatch_error') if isinstance(order.get('last_dispatch_error'), dict) else {}
                    raw_ret = err.get('returned_monotonic_ns') or err.get('dispatch_monotonic_ns')
                    if isinstance(raw_ret, str) and raw_ret.isdecimal():
                        init_ns = min(now_ns, int(raw_ret))
                first_seen[child_id] = {
                    'first_seen_ns': init_ns,
                    'source_epoch': current_td_epoch,
                    'adapter_epoch': adapter_epoch,
                    'trading_day': order_day,
                }
        pending_set = set(pending_local)
        for child_id in list(first_seen):
            if child_id not in pending_set:
                first_seen.pop(child_id, None)
        stale_ns = int(self._LOCAL_ORDER_STALE_SECONDS * NS_PER_SECOND)
        timed_out = [
            cid for cid in pending_local
            if (
                state['orders'][cid].get('send_state') == 'UNKNOWN'
                or now_ns - first_seen[cid]['first_seen_ns'] >= stale_ns
            )
        ]
        probe_candidates = [
            cid for cid in timed_out
            if (
                cid not in main_evidence_children
                and not self._is_broker_presence_known(cid, state['orders'][cid])
                and state['orders'][cid].get('native_trading_day') == day
            )
        ]

        probe_lock = self._probe_lock_obj()
        probe_result = None
        reprobe_requested = False
        with probe_lock:
            if getattr(self, '_probe_state', 'IDLE') == 'COMPLETED' and getattr(self, '_probe_task', None) is not None:
                task = self._probe_task
                probe_result = task.get('result')
                reprobe_requested = bool(task.get('reprobe_requested'))
                self._probe_task = None
                self._probe_state = 'IDLE'

        reconcile_evidence = None
        if probe_result is not None:
            is_operator = probe_result.get('mode') == 'OPERATOR_RECONCILE'
            stale_epoch = (
                probe_result.get('generation') != current_gen
                or probe_result.get('source_epoch') != current_td_epoch
                or probe_result.get('adapter_epoch') != adapter_epoch
            )
            if stale_epoch:
                self._emit_throttled_diag(
                    ('local_order_probe', 'stale_epoch'),
                    'LOCAL_ORDER_PROBE_DISCARDED_STALE_EPOCH',
                    task_id=probe_result.get('task_id'),
                    reason='CONNECTION_EPOCH_CHANGED',
                )
                if is_operator:
                    self._last_reconcile_outcome = {
                        'status': 'INVALIDATED_STALE_EPOCH',
                        'task_id': probe_result.get('task_id'),
                        'reason': 'CONNECTION_EPOCH_CHANGED',
                        'at_ns': str(now_ns),
                    }
            elif probe_result.get('error'):
                self._emit_throttled_diag(
                    ('local_order_probe', 'failed'),
                    'LOCAL_ORDER_PROBE_FAILED',
                    stage='operator_reconcile_probe' if is_operator else 'broker_snapshot_probe',
                    task_id=probe_result.get('task_id'),
                    reason=probe_result['error'],
                )
                if is_operator:
                    self._last_reconcile_outcome = {
                        'status': 'FAILED',
                        'task_id': probe_result.get('task_id'),
                        'reason': probe_result['error'],
                        'at_ns': str(now_ns),
                    }
            else:
                order_ids = probe_result.get('order_ids') or frozenset()
                trade_order_ids = probe_result.get('trade_order_ids') or frozenset()
                targets = probe_result.get('target_child_ids') or frozenset()
                started_ns = probe_result.get('started_ns')
                sufficient = (
                    snapshot_complete
                    and not day_held
                    and self._protection_clock_ready()
                    and not bool((self._health or {}).get('reason'))
                    and self._probe_evidence_sufficient(probe_result, expected_day=day)
                )
                absent_candidates = []
                for cid in timed_out:
                    order = state['orders'][cid]
                    native_id = self.order_id(cid)
                    if native_id in order_ids or native_id in trade_order_ids:
                        src = 'PROBE_TRADE' if native_id in trade_order_ids else 'PROBE_ORDER'
                        self._record_pending_presence(
                            cid, native_id, source=src,
                            trading_day=probe_result.get('trading_day') or order.get('native_trading_day') or day,
                        )
                        self._emit_throttled_diag(
                            ('local_order_probe', 'found', cid),
                            'LOCAL_ORDER_PROBE_FOUND_ON_BROKER',
                            contract_id=order['contract_id'],
                            child_order_id=cid,
                            native_order_id=native_id,
                            reason='ORDER_EXISTS_ON_BROKER_AWAITING_PUSH',
                        )
                        continue
                    first_obs_ns = self._order_first_observed_ns(cid, order)
                    if (
                        sufficient
                        and cid in targets
                        and not self._is_broker_presence_known(cid, order)
                        and cid not in main_evidence_children
                        and order.get('native_trading_day') == day
                        and type(started_ns) is int
                        and (first_obs_ns is None or started_ns >= first_obs_ns)
                    ):
                        if is_operator:
                            absent_candidates.append(cid)
                        else:
                            self._emit_throttled_diag(
                                ('local_order_probe', 'absent_evidence', cid),
                                'LOCAL_ORDER_PROBE_ABSENT_EVIDENCE',
                                level=logging.WARNING,
                                contract_id=order['contract_id'],
                                position_id=order.get('position_id'),
                                child_order_id=cid,
                                native_order_id=native_id,
                                authority_effect='NONE',
                                reason='CONTRACT_ISOLATED_AWAITING_RECONCILE',
                            )
                if is_operator:
                    if absent_candidates:
                        reconcile_evidence = {
                            'task_id': probe_result.get('task_id'),
                            'mode': 'OPERATOR_RECONCILE',
                            'generation': probe_result.get('generation'),
                            'source_epoch': probe_result.get('source_epoch'),
                            'adapter_epoch': probe_result.get('adapter_epoch'),
                            'expected_day': day,
                            'probe_trading_day': probe_result.get('trading_day'),
                            'account_key': probe_result.get('account_key'),
                            'started_ns': started_ns,
                            'captured_ns': probe_result.get('captured_ns'),
                            'completed_ns': probe_result.get('completed_ns'),
                            'candidate_child_ids': frozenset(absent_candidates),
                        }
                        self._last_reconcile_outcome = {
                            'status': 'ABSENCE_VERIFIED',
                            'task_id': probe_result.get('task_id'),
                            'child_order_ids': sorted(absent_candidates),
                            'at_ns': str(now_ns),
                        }
                    else:
                        self._last_reconcile_outcome = {
                            'status': 'INSUFFICIENT_EVIDENCE' if not sufficient else 'NOT_RELEASABLE',
                            'task_id': probe_result.get('task_id'),
                            'sufficient': sufficient,
                            'at_ns': str(now_ns),
                        }

        probe_fn = getattr(self, '_broker_snapshot_probe', None)
        if probe_candidates and callable(probe_fn) and snapshot_complete and not day_held:
            if reprobe_requested:
                self._start_or_reuse_probe(
                    probe_fn,
                    mode='OPERATOR_RECONCILE',
                    target_child_ids=probe_candidates,
                    expected_day=day,
                    now_ns=now_ns,
                    current_td_epoch=current_td_epoch,
                    adapter_epoch=adapter_epoch,
                    enforce_cooldown=False,
                )
            elif reconcile_evidence is None:
                self._start_or_reuse_probe(
                    probe_fn,
                    mode='AUTO_DIAGNOSTIC',
                    target_child_ids=probe_candidates,
                    expected_day=day,
                    now_ns=now_ns,
                    current_td_epoch=current_td_epoch,
                    adapter_epoch=adapter_epoch,
                    enforce_cooldown=True,
                )
        return timed_out, reconcile_evidence

    def _classify_reconcile_pending(self, state, *, day: str) -> dict[str, list[str]]:
        pending_map = state.get('sync_pending_by_contract') or {}
        orders_map = state.get('orders') or {}
        live_orders = self.api.get_order(account=self.account) or {}
        live_trades = self.api.get_trade(account=self.account) or {}
        trade_orders = {
            str(getattr(t, 'order_id', '')) for t in live_trades.values() if getattr(t, 'order_id', None)
        }
        real_orders = {
            str(oid) for oid, obj in live_orders.items() if not self._is_synthetic_local_order(obj)
        }
        eligible: list[str] = []
        cross_day: list[str] = []
        present: list[str] = []
        other: list[str] = []
        for children in pending_map.values():
            for child_id in children:
                order = orders_map.get(child_id)
                if order is None or execution_resolved(order):
                    continue
                order_day = order.get('native_trading_day')
                if order_day != day:
                    cross_day.append(child_id)
                    continue
                if self._is_broker_presence_known(child_id, order):
                    present.append(child_id)
                    continue
                if (
                    order.get('send_state') not in {'UNKNOWN', 'CALL_RETURNED'}
                    or order.get('native_id') is not None
                    or order.get('broker_state') not in {None, 'NOT_SEEN'}
                    or order.get('filled_qty')
                ):
                    other.append(child_id)
                    continue
                native_id = self.order_id(child_id)
                if native_id in trade_orders or native_id in real_orders:
                    src = 'MAIN_TRADE' if native_id in trade_orders else 'MAIN_ORDER'
                    self._record_pending_presence(child_id, native_id, source=src, trading_day=order_day)
                    present.append(child_id)
                    continue
                eligible.append(child_id)
        return {
            'eligible': eligible,
            'cross_day': cross_day,
            'present': present,
            'other': other,
        }

    def _handle_standalone_reconcile_pending(self, session, state, *, command, complete_fn):
        """Handle explicit operator RECONCILE non-blockingly via the unified background probe."""
        day = state['trading_day']
        classified = self._classify_reconcile_pending(state, day=day)
        eligible = classified['eligible']
        probe_fn = getattr(self, '_broker_snapshot_probe', None)
        if eligible and callable(probe_fn):
            is_complete = complete_fn() if callable(complete_fn) else bool(complete_fn)
            if not is_complete or not self._protection_clock_ready() or bool((self._health or {}).get('reason')):
                raise TraderError('E_DSV_SYNC', '时钟或柜台快照尚未就绪，暂不能启动独立核对。')
            sample = self._clock_sample()
            windows = [_phase_query(self.calendar, code, sample.now_utc) for code in self.contracts]
            active = [w for w in windows if w['is_trading']]
            if active and any(w['trading_day'] != day for w in active):
                raise TraderError('E_DSV_SYNC', '当前活跃盘段交易日与运行交易日不一致，暂不能启动独立核对。')
            now_ns = time.monotonic_ns()
            status, task_id = self._start_or_reuse_probe(
                probe_fn,
                mode='OPERATOR_RECONCILE',
                target_child_ids=eligible,
                expected_day=day,
                now_ns=now_ns,
                current_td_epoch=self._current_trade_epoch(),
                adapter_epoch=getattr(self, 'epoch', None),
                enforce_cooldown=False,
            )
            if status == 'TIMED_OUT':
                raise TraderError(
                    'E_DSV_SYNC',
                    '上一次独立柜台核对已超时，旧探测线程尚未退出，暂不启动新核对；正常合约继续运行，请稍候重试或重启。',
                )
            if status in {'STARTED', 'PROMOTED', 'IN_FLIGHT'}:
                reason = (
                    'BROKER_RECONCILE_PROBE_STARTED'
                    if status == 'STARTED'
                    else 'BROKER_RECONCILE_PROBE_IN_PROGRESS'
                )
                return {
                    'type': 'COMMAND',
                    'input_id': command.get('id'),
                    'state_after_digest': content_hash(state),
                    'decisions': [{
                        'reason': reason,
                        'probe_task_id': task_id,
                        'target_child_ids': list(eligible),
                        'rule_ids': ['I01', 'I02'],
                    }],
                    'effects': [],
                }
        if classified['cross_day']:
            sample_ids = ','.join(classified['cross_day'][:5])
            raise TraderError(
                'E_DSV_SYNC',
                f'存在跨交易日未结异常委托（{sample_ids}），禁止自动核对释放，请核对柜台历史委托成交与当前持仓后执行跨日人工处置。',
            )
        if classified['present']:
            sample_ids = ','.join(classified['present'][:5])
            raise TraderError(
                'E_DSV_SYNC',
                f'柜台已确认委托存在（{sample_ids}），正等待主连接推送回报，禁止释放占量。',
            )
        return None

    def _verify_reconcile_absent_orders(self, state, *, day: str, complete_fn) -> set[str]:
        """Compatibility helper: return currently eligible same-day probe candidates without blocking."""
        if not callable(getattr(self, '_broker_snapshot_probe', None)):
            return set()
        if not self._protection_clock_ready() or bool((self._health or {}).get('reason')):
            return set()
        if not (complete_fn() if callable(complete_fn) else bool(complete_fn)):
            return set()
        classified = self._classify_reconcile_pending(state, day=day)
        if not classified['eligible']:
            return set()
        # Never block the Owner thread synchronously; require async probe evidence instead.
        with self._probe_lock_obj():
            task = getattr(self, '_probe_task', None)
            probe_result = (
                task.get('result')
                if getattr(self, '_probe_state', 'IDLE') == 'COMPLETED' and isinstance(task, dict)
                else None
            )
        if not isinstance(probe_result, dict):
            return set()
        if (
            probe_result.get('generation') != int(getattr(self, '_local_probe_generation', 0))
            or probe_result.get('source_epoch') != self._current_trade_epoch()
            or probe_result.get('adapter_epoch') != getattr(self, 'epoch', None)
            or not self._probe_evidence_sufficient(probe_result, expected_day=day)
        ):
            return set()
        order_ids = probe_result.get('order_ids') or frozenset()
        trade_order_ids = probe_result.get('trade_order_ids') or frozenset()
        targets = probe_result.get('target_child_ids') or frozenset()
        started_ns = probe_result.get('started_ns')
        verified = set()
        for child_id in classified['eligible']:
            if child_id not in targets or self._is_broker_presence_known(child_id, state['orders'].get(child_id)):
                continue
            native_id = self.order_id(child_id)
            if native_id in order_ids or native_id in trade_order_ids:
                self._record_pending_presence(
                    child_id, native_id,
                    source='PROBE_TRADE' if native_id in trade_order_ids else 'PROBE_ORDER',
                    trading_day=day,
                )
                continue
            first_obs_ns = self._order_first_observed_ns(child_id, state['orders'].get(child_id))
            if type(started_ns) is int and (first_obs_ns is None or started_ns >= first_obs_ns):
                verified.add(child_id)
        return verified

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
        standalone_sig = None
        if getattr(self, 'owner_mode', None) == 'STANDALONE':
            all_pos = self._safe_all_positions()
            standalone_sig = (
                bool(state.get('startup_inferred')),
                len(state.get('convergence_cancels', {})),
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
            len(self.api.get_trade(account=self.account)),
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
            if not state.get('startup_inferred'):
                return False
            if state.get('running'):
                if any(getattr(o, 'status', None) == 'ALIVE' and getattr(o, 'volume_left', 0)
                       for o in (self.api.get_order(account=self.account) or {}).values()):
                    return False
                if any(getattr(p, 'pos_long', 0) or getattr(p, 'pos_short', 0)
                       for p in self._safe_all_positions().values()):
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
        result = []
        cache = getattr(self, '_verified_order_facts', None)
        if cache is None:
            cache = {}
            self._verified_order_facts = cache
        for native_id, binding in bindings.items():
            order = orders.get(native_id)
            if order is None or not order.volume_orign or not order.status:
                continue
            stamp = getattr(order, 'insert_date_time', None)
            last_msg = getattr(order, 'last_msg', None)
            sig = (
                order.order_id, getattr(order, 'exchange_id', None), getattr(order, 'instrument_id', None),
                order.direction, order.offset, order.volume_orign, order.limit_price,
                order.volume_left, order.status, getattr(order, 'is_error', None),
                stamp, last_msg, getattr(order, '_this_session', False),
                getattr(order, 'exchange_order_id', None),
                binding['send_state'], binding['native_trading_day'],
            )
            cached = cache.get(native_id) if order.status == 'FINISHED' else None
            if cached is not None and cached[0] == sig:
                result.append(cached[1])
                continue
            if (order.order_id != native_id or self._contract(order) != binding['contract_id'] or
                    order.direction != binding['direction'] or order.offset != binding['native_offset'] or
                    native_integer(order.volume_orign, minimum=1) != binding['original_qty'] or
                    number(order.limit_price) != binding['limit_price']):
                raise TraderError('E_DSV_SDK_FACT', 'SDK order differs from the durable original child')
            filled = binding['original_qty'] - native_integer(order.volume_left)
            rejected = getattr(order, 'is_error', None) is True
            if type(stamp) is int and stamp > 0:
                cal_for_contract = self._calendar_for(binding['contract_id']) or self.calendar
                try:
                    actual = native_day(cal_for_contract, binding['contract_id'], str(stamp))['trading_day']
                except TraderError:
                    if getattr(self, 'owner_mode', None) == 'STANDALONE' and binding['contract_id'] not in self.contracts:
                        actual = binding['native_trading_day']
                    else:
                        raise
                if actual != binding['native_trading_day']:
                    raise TraderError('E_DSV_SDK_FACT', 'SDK order belongs to a different cabinet day')
            elif not rejected:
                is_synthetic_local = (
                    order.status == 'ALIVE' and filled == 0 and (stamp is None or type(stamp) is int and stamp == 0)
                    and getattr(order, '_this_session', False) is True
                    and not getattr(order, 'exchange_order_id', None))
                if (
                    is_synthetic_local
                    and (
                        (
                            binding['send_state'] == 'DEFINITELY_NOT_SENT'
                            and (binding.get('local_send_rejection') or {}).get('rejection_reason')
                            == 'BROKER_NEGATIVE_RECONCILED'
                        )
                        or (
                            isinstance(binding.get('cross_day_manual_resolution'), dict)
                            and not binding['cross_day_manual_resolution'].get('superseded_by_native')
                            and not binding['cross_day_manual_resolution'].get('superseded_by_broker_presence')
                        )
                        or (
                            binding['send_state'] == 'NATIVE_SEEN'
                            and binding.get('native_order_time_ns') is None
                            and int(binding.get('filled_qty') or 0) > 0
                        )
                    )
                ):
                    continue
                is_local_pending = is_synthetic_local and (
                    (
                        binding['send_state'] == 'CALL_RETURNED'
                        and (
                            binding['child_order_id'] in self._local_returns
                            or getattr(self, 'owner_mode', None) == 'STANDALONE'
                        )
                    )
                    or binding['send_state'] == 'UNKNOWN'
                )
                if is_local_pending:
                    fact = self._fact('LOCAL_ORDER', binding, native_id)
                    result.append(fact)
                    continue
                raise TraderError('E_DSV_SDK_FACT', 'SDK order is missing its native acceptance time')
            if not 0 <= filled <= binding['original_qty'] or order.status not in {'ALIVE', 'FINISHED'} or (
                    rejected and (filled or order.status != 'FINISHED')):
                raise TraderError('E_DSV_SDK_FACT', 'SDK order cumulative status is contradictory')
            status = ('REJECTED' if rejected else 'FILLED' if filled == binding['original_qty'] else 'CANCELLED'
                      ) if order.status == 'FINISHED' else 'ALIVE'
            self._local_returns.discard(binding['child_order_id'])
            temporal = {'source_time_ns': str(stamp)} if type(stamp) is int and stamp > 0 else {}
            if isinstance(last_msg, str) and last_msg:
                temporal['native_message'] = last_msg[:200]
            rejection = {}
            if status == 'REJECTED':
                category, detail = classify_broker_rejection(last_msg)
                rejection = {'rejection_category': category, 'rejection_detail': detail}
                if getattr(self, 'owner_mode', None) == 'STANDALONE':
                    self._record_broker_phase_rejection(binding['contract_id'], last_msg)
            elif status == 'CANCELLED':
                category, detail = classify_broker_rejection(last_msg)
                if category != 'UNCLASSIFIED':
                    rejection = {'rejection_category': category, 'rejection_detail': detail}
                if getattr(self, 'owner_mode', None) == 'STANDALONE':
                    self._record_broker_phase_rejection(binding['contract_id'], last_msg)
            fact = self._fact('ORDER', binding, native_id) | {'status': status, 'filled_qty': filled} | temporal | rejection
            if order.status == 'FINISHED':
                cache[native_id] = (sig, fact)
            result.append(fact)
        return result

    def _trade_facts(self, trades, bindings, day, accepted, *, needs_recovery, day_held=False):
        facts, foreign = [], {}
        deferred = set()
        cache = getattr(self, '_verified_trade_facts', None)
        if cache is None:
            cache = {}
            self._verified_trade_facts = cache
        for native_trade, trade in trades.items():
            binding = bindings.get(trade.order_id)
            if binding is None:
                if trade.order_id in self._legacy_native_orders:
                    continue
                code = self._contract(trade)
                if code in self.contracts:
                    foreign[native_trade] = code, getattr(trade, 'trade_date_time', None)
                continue
            stamp = getattr(trade, 'trade_date_time', None)
            ordered = accepted.get(trade.order_id)
            sig = (
                trade.trade_id, trade.order_id, getattr(trade, 'exchange_id', None),
                getattr(trade, 'instrument_id', None), trade.direction, trade.offset,
                stamp, trade.price, trade.volume, ordered, day, binding['native_trading_day'],
            )
            cached = cache.get(native_trade)
            if cached is not None and cached[0] == sig:
                facts.append((stamp, cached[1]))
                continue
            if (trade.trade_id != native_trade or self._contract(trade) != binding['contract_id'] or
                    trade.direction != binding['direction'] or trade.offset != binding['native_offset']):
                raise TraderError(
                    'E_DSV_SDK_FACT',
                    f'SDK trade does not match the durable original child ({binding["contract_id"]} {native_trade})',
                )
            if type(stamp) is not int or stamp <= 0:
                raise TraderError(
                    'E_DSV_SDK_FACT',
                    f'SDK trade needs an exact positive nanosecond timestamp ({binding["contract_id"]} {native_trade}: {stamp})',
                )
            if ordered is not None and stamp + 5_000_000_000 < int(ordered):
                raise TraderError(
                    'E_DSV_SDK_FACT',
                    f'Native trade precedes its original order timestamp ({binding["contract_id"]} {native_trade}: {stamp} < {ordered})',
                )
            cal_for_contract = self._calendar_for(binding['contract_id']) or self.calendar
            try:
                proof = native_day(cal_for_contract, binding['contract_id'], str(stamp))
            except TraderError:
                if getattr(self, 'owner_mode', None) == 'STANDALONE' and binding['contract_id'] not in self.contracts:
                    proof = {'trading_day': day}
                else:
                    raise
            if proof['trading_day'] < binding['native_trading_day']:
                raise TraderError(
                    'E_DSV_SDK_FACT',
                    f'SDK trade precedes its original order cabinet day ({binding["contract_id"]} {native_trade}: '
                    f'{proof["trading_day"]} < {binding["native_trading_day"]})',
                )
            if proof['trading_day'] > day:
                if day_held:
                    deferred.add(binding['contract_id'])
                    continue
                raise TraderError('E_DSV_SDK_FACT', 'SDK trade belongs to an unobserved future cabinet day')
            price = number(trade.price)
            decimal_value(price, positive=True)
            fact = self._fact('TRADE', binding, trade.order_id) | {
                'native_trade_id': native_trade, 'quantity': native_integer(trade.volume, minimum=1), 'price': price,
                'fill_day': proof['trading_day'], 'source_time_ns': str(stamp)}
            cache[native_trade] = (sig, fact)
            facts.append((stamp, fact))
        if self._foreign_trades is None:
            self._foreign_trades = set()
            for identity, (code, stamp) in foreign.items():
                if not needs_recovery and self.grant is None:
                    self._foreign_trades.add(identity)
                elif type(stamp) is int and stamp > 0:
                    try:
                        dated = native_day(self.calendar, code, str(stamp))['trading_day']
                    except TraderError:
                        continue
                    if dated < day and not any(order['contract_id'] == code and order['native_trading_day'] <= dated
                                               for order in bindings.values()):
                        self._foreign_trades.add(identity)
        return [fact for _, fact in sorted(facts, key=lambda item: item[0])], {
            code for native_trade, (code, _) in foreign.items() if native_trade not in self._foreign_trades}, deferred

    def _foreign_orders(self, orders, bindings):
        result = set()
        for native_id, order in orders.items():
            if native_id not in bindings and order.status == 'ALIVE' and order.volume_left:
                result.add(self._contract(order))
        return result

    def _check_legacy_orders(self, orders, trades):
        if not self._legacy_native_orders:
            return
        by_order = {}
        for trade_id, trade in trades.items():
            if trade.order_id in self._legacy_native_orders:
                by_order.setdefault(trade.order_id, {})[trade_id] = trade
        for native_id, expected in self._legacy_native_orders.items():
            native = orders.get(native_id)
            if native is not None:
                if (native.status != 'FINISHED' or self._contract(native) != expected['contract_id']
                        or native.direction != expected['direction'] or native.offset != expected['offset']
                        or native.volume_orign != expected['quantity'] or number(native.limit_price) != expected['limit_price']
                        or native.volume_orign - native.volume_left != expected['filled']):
                    raise TraderError('E_DSV_SDK_FACT', 'Original archived SDK order changed after migration')
            current = 0
            for identity, trade in by_order.get(native_id, {}).items():
                current += native_integer(trade.volume, minimum=1)
                if (expected['fills'].get(identity) != {'quantity': trade.volume, 'price': number(trade.price)}
                        or self._contract(trade) != expected['contract_id'] or trade.direction != expected['direction']
                        or trade.offset != expected['offset']):
                    raise TraderError('E_DSV_SDK_FACT', 'Original archived SDK trade changed after migration')
            if current > expected['filled']:
                raise TraderError('E_DSV_SDK_FACT', 'Original archived SDK fills increased after migration')

    def _fact(self, kind, order, native_id):
        return {'kind': kind, 'account_key': self.account_key, 'provider': self.provider,
                'contract_id': order['contract_id'], 'direction': order['direction'], 'native_offset': order['native_offset'],
                'child_order_id': order['child_order_id'], 'native_order_id': native_id, 'trading_day': order['native_trading_day']}

    @staticmethod
    def _contract(item):
        return item.exchange_id + '.' + item.instrument_id

    def _observe_quote(self, code, sample, current_window, day, *, cal=None):
        cal_obj = cal if cal is not None else self.calendar
        quote = self.quotes[code]
        previous = self.quote_observations.get(code)
        last_change = None if previous is None else previous[2]
        raw = getattr(quote, 'datetime', None)
        malformed = False
        try:
            source = self._quote_time(quote)
        except (TypeError, ValueError, OverflowError):
            source, malformed = None, True
        session = None
        source_phase = None
        if source is not None:
            source_phase = _phase_query(cal_obj, code, utc(source))
            session = source_phase['session']
        raw_age = None if source is None else source_age_ns(sample.utc, source, raw)
        quality, reason = 'UNKNOWN', 'QUOTE_UNAVAILABLE'
        if not self._protection_clock_ready():
            quality, reason = 'CLOCK_UNVERIFIED', 'CLOCK_PROTECTION_WINDOW_EXPIRED'
            source = None
        elif malformed:
            quality, reason = 'SOURCE_ANOMALY', 'QUOTE_TIMESTAMP_INVALID'
        elif source is not None:
            precise_time = source, source_fraction_tail(raw)
            active = current_window['session']
            if session is None:
                if source_phase and source_phase.get('market_phase') in {'AUCTION_ORDERING', 'AUCTION_MATCH'}:
                    quality, age_reason = quote_age_quality(raw_age, self._health)
                    reason = 'AUCTION_QUOTE' if quality == 'VALID' else age_reason
                    if quality != 'SOURCE_ANOMALY' and (previous is None or raw != previous[1]):
                        last_change = sample.monotonic
                        self.quote_observations[code] = precise_time, raw, last_change
                else:
                    quality, reason = 'SOURCE_ANOMALY', 'QUOTE_SESSION_UNKNOWN'
            elif active is None:
                reason = 'QUOTE_OUTSIDE_CURRENT_SESSION'
            elif (session['session_id'], session['trading_day']) != (active['session_id'], day):
                quality, reason = 'SOURCE_ANOMALY', 'QUOTE_SESSION_MISMATCH'
            elif previous is not None and precise_time < previous[0]:
                quality, reason = 'SOURCE_ANOMALY', 'QUOTE_TIME_REGRESSION'
            else:
                quality, reason = quote_age_quality(raw_age, self._health)
                if quality != 'SOURCE_ANOMALY' and (previous is None or raw != previous[1]):
                    last_change = sample.monotonic
                    self.quote_observations[code] = precise_time, raw, last_change
        observation = {'source_time_raw': raw if source is not None else None,
                       'source_time_utc': None if source is None else utc(source),
                       'observed_at_utc': sample.now_utc, 'observed_mono_ns': sample.monotonic_ns,
                       'source_epoch': self.epoch, 'quote_identity': raw if source is not None else None,
                       'last_distinct_quote_mono_ns': None if last_change is None else str(last_change),
                       'source_age_raw_ns': None if raw_age is None else str(raw_age),
                       'silence_ns': None if last_change is None else str(max(0, sample.monotonic - last_change)),
                       'age_quality': quality, 'reason': reason,
                       'quote_session': None if session is None else session['session_id']}
        return (source if quality in {'VALID', 'CLOCK_UNVERIFIED'} else None), observation

    def _market(self, code, day, now, funds, previous, external, orders, *, quote_time=None, window=None,
                observation=None, external_active=None, sample=None, trades=None):
        if window is None:
            window = _phase_query(self.calendar, code, utc(now))
        active = bool(window['is_trading'] and window['trading_day'] == day)
        periods = [period for period in self.periods[code] if period['trading_day'] == day]
        session = window['session'] if active else next(
            (period for period in periods if datetime.fromisoformat(period['open_utc']) > now), periods[-1])
        position = self.api.get_position(code, account=self.account)
        quote = self.quotes[code]
        tick = self._tick(code, quote, session, quote_time) if active else None
        standalone_model = getattr(self, 'owner_mode', None) == 'STANDALONE'
        active_ext = bool(external if external_active is None else external_active)
        result = {'contract_id': code, 'session_open': session['open_utc'], 'session_close': session['close_utc'],
                  'opening_session': session['is_opening_session'], 'ticks': [] if tick is None else [tick],
                  'external_orders': active_ext if standalone_model else bool(external),
                  ' native_coverage': window['complete']}
        result.pop(' native_coverage', None)
        result['native_coverage'] = window['complete']
        result['market_session_active'] = active
        if standalone_model:
            result['standalone_external_model'] = True
            result['external_active_orders'] = active_ext
            sample_for_perm = sample if sample is not None else ClockSample(
                utc(now), str(time.monotonic_ns()), getattr(self, '_clock_epoch', None))
            has_valid_quote = bool(
                tick is not None and (observation is None or observation.get('age_quality') == 'VALID')
            )
            result['market_permission'] = self._current_permission(
                code, sample_for_perm, quote_time=quote_time, calendar_phase=window,
                has_valid_quote=has_valid_quote,
            )
        prof = getattr(self, 'profile', None)
        if prof is not None:
            result['limit_fallback_ratio'] = str(
                prof.to_record()['settings']['trade'].get('limit_fallback_ratio', '0.01'))
        if observation is not None:
            prior_liquidation = next((period for period in reversed(periods) if period['force_close_at_end']
                                      and datetime.fromisoformat(period['close_utc']) <= now), None)
            result.update(calendar_session_id=session['session_id'] if active else None,
                          calendar_reason=('CALENDAR_COVERAGE_UNKNOWN' if not window['complete'] else
                                           'CABINET_DAY_UNPROVED' if window['is_trading'] and not active else None),
                          prior_liquidation=prior_liquidation,
                          quote_observation=observation | {
                              'native_candle_id': None if tick is None else tick['candle_id'],
                              'native_candle_ns': None if tick is None else tick['native_candle_ns']})
        for field, native in _POSITION.items():
            result[field] = native_integer(getattr(position, native))
        result.update(_close_freezes(position))
        if active:
            if self.grant is not None and previous.get('position'):
                result['max_order_qty'] = self.grant.value['max_order_quantity']
            end_hour = datetime.fromisoformat(session['close_utc']).astimezone(_BEIJING).hour
            if end_hour == 15 or end_hour >= 21 or end_hour < 3:
                result['entry_close'] = session['close_utc']
            if session['force_close_at_end']:
                result['liquidation_at'] = session['close_utc']
            if self._is_morning_opening_session(session):
                result['morning_open_price'] = self._morning_open_price(code, quote, periods, session)
        if (tick and (night := previous.get('night_reference')) and not night['complete']
                and not is_night_session(datetime.fromisoformat(session['open_utc']))
                and self.calendar.query(code, night['native_time'])['trading_day'] == day):
            result['night_boundary'] = night['native_time']
        raw_quote_margin = _amount(getattr(quote, 'margin', None), rounding=ROUND_CEILING)
        quote_margin = raw_quote_margin if price_value(raw_quote_margin) is not None else None
        result.update(available=_amount(funds.available, rounding=ROUND_FLOOR), equity=_amount(funds.balance, rounding=ROUND_FLOOR),
                      margin=_amount(funds.margin, rounding=ROUND_CEILING), frozen_margin=_amount(funds.frozen_margin, rounding=ROUND_CEILING),
                      margin_per_lot=quote_margin,
                      margin_per_lot_source='QUOTE_INTERNAL' if quote_margin is not None else 'ESTIMATED_15PCT',
                      multiplier=_amount(getattr(quote, 'volume_multiple', None)),
                      symbol_margin=_amount(getattr(position, 'margin', None), rounding=ROUND_CEILING))
        if result['symbol_margin'] is None and not (result['long_qty'] or result['short_qty']):
            result['symbol_margin'] = '0'
        risk = number(funds.risk_ratio)
        if risk is not None and -1 < Decimal(risk) < 10**16:
            result['risk_ratio'] = decimal_text(Decimal(risk).quantize(Decimal('0.000000000001'), rounding=ROUND_FLOOR))
        # SDK frozen margin covers native-acknowledged children; calls still
        # invisible to the SDK reserve local margin until they are reconciled.
        pending = '0'
        for order in orders.values():
            if (order['effect'] == 'OPEN' and order['send_state'] != 'NATIVE_SEEN'
                    and order_risk(order).reservation_qty):
                pending = None
                break
        result['pending_margin'] = pending
        expiry = expiry_date(getattr(quote, 'expire_datetime', None))
        if expiry is not None and now is not None:
            # DSV subtracts the full Beijing timestamp from expiry-day midnight,
            # then floors through timedelta.days; a date-only subtraction is one
            # day too large after midnight. Keep the decision independent of host TZ.
            midnight = datetime.combine(expiry, datetime.min.time(), tzinfo=_BEIJING)
            result['days_to_expiry'] = str((midnight - (quote_time or now).astimezone(_BEIJING)).days)
        for field, native in (('min_order_qty', 'min_limit_order_volume'), ('max_order_qty', 'max_limit_order_volume')):
            value = getattr(quote, native, None)
            if value is not None and active and not (type(value) is int and value == 0):
                actual = native_integer(value, minimum=1)
                result[field] = min(actual, result.get(field, actual))
        if active:
            open_min_raw = getattr(quote, 'open_min_limit_order_volume', None)
            if open_min_raw is not None and not (type(open_min_raw) is int and open_min_raw == 0):
                open_min = native_integer(open_min_raw, minimum=1)
                result['open_min_order_qty'] = max(open_min, result.get('min_order_qty', open_min))
            open_max_raw = getattr(quote, 'open_max_limit_order_volume', None)
            if open_max_raw is not None and not (type(open_max_raw) is int and open_max_raw == 0):
                open_max = native_integer(open_max_raw, minimum=1)
                result['open_max_order_qty'] = min(open_max, result.get('max_order_qty', open_max))
            open_limit_raw = getattr(quote, 'open_limit', None)
            if open_limit_raw is not None and not (type(open_limit_raw) is int and open_limit_raw == 0):
                open_limit_val = native_integer(open_limit_raw, minimum=0)
                if open_limit_val > 0:
                    result['open_limit'] = open_limit_val
                    result['today_open_volume'] = self._today_open_volume(code, day, orders, trades)
        return result

    def _today_open_volume(self, code, day, orders, trades):
        """Count today's broker-confirmed open fills plus pending local open order remainder."""
        opened = 0
        for tr in (trades or {}).values():
            if self._contract(tr) != code or getattr(tr, 'offset', '') != 'OPEN':
                continue
            stamp = getattr(tr, 'trade_date_time', None)
            if type(stamp) is int and stamp > 0:
                try:
                    if native_day(self.calendar, code, str(stamp))['trading_day'] != day:
                        continue
                except TraderError:
                    pass
            try:
                opened += native_integer(getattr(tr, 'volume', 0), minimum=1)
            except TraderError:
                continue
        for order in (orders or {}).values():
            if (order.get('contract_id') == code
                    and order.get('effect') == 'OPEN'
                    and not execution_resolved(order)
                    and order.get('native_trading_day', day) == day):
                opened += max(0, int(order.get('original_qty', 0)) - int(order.get('filled_qty', 0)))
        return opened

    @staticmethod
    def _quote_time(quote):
        stamp = getattr(quote, 'datetime', None)
        if not stamp or getattr(quote, 'expired', False):
            return None
        return quote_timestamp(stamp, _BEIJING)

    def _tick(self, code, quote, session, moment):
        start, end = map(datetime.fromisoformat, (session['open_utc'], session['close_utc']))
        if moment is None or not start <= moment < end:
            return None
        native_time = utc(moment)
        stamp = quote.datetime
        serial = self.minutes.get(code)
        try:
            if serial is None:
                raise KeyError(code)
            tail = serial.iloc[-1]['datetime']
            minute = int(tail)
            candle = str(minute) if minute > 0 and minute == tail else None
        except (IndexError, KeyError, TypeError, ValueError, OverflowError):
            candle = None
        if candle is not None and self.grant is not None:
            # The legacy owner derives its opaque ID from the UTC minute.
            kline_stamp = datetime.fromtimestamp((minute // 1_000_000_000), timezone.utc)
            candle = code + ':' + kline_stamp.strftime('%Y%m%dT%H%M')
        return {'native_time': native_time, 'candle_id': candle,
                'native_candle_ns': str(minute) if candle is not None else None, 'native_quote_stamp': stamp,
                **{name: _amount(getattr(quote, field, None)) for name, field in _PRICE_FIELDS.items()}}

    @staticmethod
    def _is_morning_opening_session(session):
        if not session or not session.get('is_opening_session'):
            return False
        local_open = datetime.fromisoformat(session['open_utc']).astimezone(_BEIJING)
        return 3 <= local_open.hour < 12

    @classmethod
    def _first_session_bar_open(cls, serial, session_open_utc, session_close_utc):
        if serial is None:
            return None
        start_ns = int(datetime.fromisoformat(session_open_utc).timestamp() * NS_PER_SECOND)
        end_ns = int(datetime.fromisoformat(session_close_utc).timestamp() * NS_PER_SECOND)
        rows = None
        if hasattr(serial, 'columns'):
            try:
                rows = list(zip(serial['datetime'].tolist(), serial['open'].tolist()))
            except (KeyError, AttributeError, TypeError):
                rows = None
        if rows is None and hasattr(serial, 'to_dict'):
            try:
                rows = [(row.get('datetime'), row.get('open')) for row in serial.to_dict('records')]
            except (AttributeError, TypeError):
                rows = None
        if rows is None:
            seq = getattr(serial, 'iloc', serial)
            if isinstance(seq, (list, tuple)):
                rows = [
                    (row.get('datetime'), row.get('open'))
                    for row in seq
                    if isinstance(row, dict)
                ]
        if not rows:
            return None
        earliest_ns = None
        earliest_open = None
        for raw_dt, raw_open in rows:
            try:
                bar_ns = int(raw_dt)
            except (TypeError, ValueError, OverflowError):
                continue
            if bar_ns <= 0 or bar_ns != raw_dt or not (start_ns <= bar_ns < end_ns):
                continue
            formatted = _amount(raw_open)
            if price_value(formatted) is None:
                continue
            if earliest_ns is None or bar_ns < earliest_ns:
                earliest_ns = bar_ns
                earliest_open = formatted
        return earliest_open

    def _morning_open_price(self, code, quote, periods, session):
        has_night_session = any(
            is_night_session(datetime.fromisoformat(period['open_utc']))
            for period in periods
        )
        if has_night_session:
            return self._first_session_bar_open(
                self.minutes.get(code), session['open_utc'], session['close_utc'],
            )
        raw_open = _amount(getattr(quote, 'open', None))
        return raw_open if price_value(raw_open) is not None else None

    @staticmethod
    def _extract_raw_bar_rows(tail):
        if hasattr(tail, 'columns'):
            try:
                return list(zip(
                    tail['datetime'].tolist(),
                    tail['open'].tolist(),
                    tail['high'].tolist(),
                    tail['low'].tolist(),
                    tail['close'].tolist(),
                ))
            except (KeyError, AttributeError, TypeError):
                pass
        records = tail.to_dict('records')
        return [
            (row.get('datetime'), row.get('open'), row.get('high'), row.get('low'), row.get('close'))
            for row in records
        ]

    def minute_chart_raw_snapshot(self):
        """Extract raw minute OHLC tuples on the Owner thread with signature + 2s cache."""
        now = time.monotonic()
        raw_cache = getattr(self, '_minute_chart_raw_cache', None)
        if raw_cache is None:
            raw_cache = {}
            self._minute_chart_raw_cache = raw_cache
        sig_cache = getattr(self, '_minute_chart_signature', None)
        if sig_cache is None:
            sig_cache = {}
            self._minute_chart_signature = sig_cache
        if self._minute_chart_sample_at is None:
            raw_cache.clear()
            sig_cache.clear()
        elif now - self._minute_chart_sample_at < 2:
            return raw_cache
        ready = getattr(self.api, 'is_serial_ready', None)
        raw_result = {}
        changed = False
        for code, serial in self.minutes.items():
            try:
                if callable(ready) and not ready(serial):
                    continue
                tail = serial.tail(48)
                rows = self._extract_raw_bar_rows(tail)
                sig = (len(rows), rows[-1] if rows else None)
                if sig_cache.get(code) == sig and code in raw_cache:
                    raw_result[code] = raw_cache[code]
                else:
                    raw_result[code] = rows
                    sig_cache[code] = sig
                    changed = True
            except (AttributeError, TypeError, ValueError, ArithmeticError):
                continue
        if set(raw_result) != set(raw_cache):
            changed = True
        self._minute_chart_sample_at = now
        if changed or not raw_cache:
            self._minute_chart_raw_cache = raw_result
            self._minute_chart_cache = {}
        return self._minute_chart_raw_cache

    def minute_chart_bars(self):
        """Return a bounded display-only copy of the owner's native minute serials."""
        raw = self.minute_chart_raw_snapshot()
        if self._minute_chart_cache:
            return self._minute_chart_cache
        from online_trader.dsv_runtime.standalone_projection import format_minute_chart_bars
        self._minute_chart_cache = format_minute_chart_bars(raw)
        return self._minute_chart_cache

    def _observe_auxiliary_market_feed(self, market, sample, trading_day):
        """P1 shadow-only observation: never alters strategy ticks or entry gates."""
        manager = getattr(self, '_market_feed_manager', None)
        if manager is None or not manager.observe_active:
            return
        try:
            all_codes = tuple(self.dispatch_market.keys()) or self.contracts
            manager.update_subscriptions(all_codes)
            source_epoch = self._current_source_epoch() or 1
            try:
                epoch_int = int(source_epoch)
            except (TypeError, ValueError):
                epoch_int = 1
            for code, entry in (market or {}).items():
                ticks = entry.get('ticks') or ()
                if not ticks:
                    continue
                obs = entry.get('quote_observation') or {}
                raw_first = obs.get('last_distinct_quote_mono_ns')
                try:
                    first_obs_ns = int(raw_first) if raw_first is not None else int(sample.monotonic)
                except (TypeError, ValueError):
                    first_obs_ns = int(sample.monotonic)
                manager.observe_tq_tick(
                    code,
                    ticks[-1],
                    observation=obs,
                    source_epoch=epoch_int,
                    received_mono_ns=first_obs_ns,
                    owner_consumed_mono_ns=int(sample.monotonic),
                    trading_day=trading_day,
                    session_id=entry.get('calendar_session_id'),
                    quote_obj=self.quotes.get(code),
                )
            manager.drain_auxiliary()
            if isinstance(self.market_health, dict):
                from online_trader.dsv_runtime.market_health import attach_auxiliary_feed_health
                self.market_health = attach_auxiliary_feed_health(self.market_health, manager.projection_summary())
        except Exception as error:
            self._emit_throttled_diag(
                ('aux_market_feed', 'observe'),
                'MD_AUX_OBSERVE_FAILED',
                reason=type(error).__name__,
            )

    def pump_auxiliary_market_feed(self):
        """Drain auxiliary CTP quotes independently of TQ round commits or disconnects."""
        manager = getattr(self, '_market_feed_manager', None)
        if manager is None or not manager.observe_active:
            return 0
        try:
            all_codes = tuple(self.dispatch_market.keys()) or self.contracts
            manager.update_subscriptions(all_codes)
            processed = manager.drain_auxiliary()
            if isinstance(self.market_health, dict):
                from online_trader.dsv_runtime.market_health import attach_auxiliary_feed_health
                self.market_health = attach_auxiliary_feed_health(self.market_health, manager.projection_summary())
            return processed
        except Exception as error:
            self._emit_throttled_diag(
                ('aux_market_feed', 'pump'),
                'MD_AUX_PUMP_FAILED',
                reason=type(error).__name__,
            )
            return 0

    def _safe_market_feed_summary(self):
        manager = getattr(self, '_market_feed_manager', None)
        if manager is None:
            return None
        try:
            return manager.projection_summary()
        except Exception as error:
            self._emit_throttled_diag(
                ('aux_market_feed', 'projection'),
                'MD_AUX_PROJECTION_FAILED',
                reason=type(error).__name__,
            )
            return None

    def projection_market_snapshot(self, contracts, trading_day, symbols_state):
        """Capture pure-data projection inputs on the Owner thread for off-thread rendering."""
        import copy as _copy
        dispatch_copy = {}
        details_copy = {}
        for contract in contracts:
            market = self.dispatch_market.get(contract) or {}
            mtick = (market.get('ticks') or [None])[-1]
            dispatch_copy[contract] = {
                key: market.get(key)
                for key in ('long_qty', 'short_qty', 'margin_per_lot', 'multiplier', 'market_session_active', 'market_permission')
            }
            if mtick is not None and mtick.get('last') is not None:
                dispatch_copy[contract]['last_price'] = mtick.get('last')
            sym = (symbols_state or {}).get(contract) or {}
            tick = sym.get('tick') or {}
            quote_obs = sym.get('quote_observation') or {}
            fresh = bool(tick and quote_obs.get('age_quality') == 'VALID'
                         and sym.get('market_session_active') is not False)
            details = self.display_market_details(contract, trading_day, fresh=fresh)
            if details:
                details_copy[contract] = details
        unconfigured_dispatch = {}
        configured_set = set(contracts)
        for contract, market in self.dispatch_market.items():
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
                'market_session_active': market.get('market_session_active', True),
                'last_price': None if utick is None else utick.get('last'),
                'calendar_reason': market.get('calendar_reason'),
            }
        sched_cache = getattr(self, '_schedule_display_cache', None)
        if sched_cache is None:
            sched_cache = {}
            self._schedule_display_cache = sched_cache
        sched_key = (trading_day, tuple(contracts))
        if sched_key not in sched_cache:
            from online_trader.dsv_runtime.standalone_projection import _schedule_display
            sched_cache[sched_key] = _schedule_display(self, trading_day, list(contracts))
        return {
            'profile_hash': self.profile.content_hash,
            'calendar_hash': self.grant.value['calendar_hash'] if self.grant is not None else None,
            'broker_connected': bool(self.connection and self.connection.broker_connected),
            'adapter_synchronized': bool(self.synchronized),
            'clock_health': _copy.deepcopy(self._health) if isinstance(self._health, dict) else None,
            'market_health': _copy.deepcopy(getattr(self, 'market_health', None)),
            'schedule_display': sched_cache[sched_key],
            'dispatch_market': dispatch_copy,
            'unconfigured_dispatch_market': unconfigured_dispatch,
            'market_details': details_copy,
            'minute_raw': self.minute_chart_raw_snapshot(),
            'market_feed': self._safe_market_feed_summary(),
        }

    def display_market_details(self, code, trading_day=None, *, fresh=False):
        """Return bounded display-only quote and rollover metadata for Workbench views."""
        details = {}
        quote = self.quotes.get(code)
        if fresh and quote is not None:
            for field in (
                'open', 'pre_settlement', 'settlement', 'volume', 'open_interest',
                'bid_volume1', 'ask_volume1', 'commission',
            ):
                try:
                    value = number(getattr(quote, field, None))
                except (AttributeError, TypeError, ValueError, ArithmeticError, TraderError):
                    value = None
                if value is not None:
                    details[field] = value
        reader = getattr(self.connection, 'rollover_market_facts', None)
        if callable(reader) and trading_day:
            try:
                facts = reader(code, trading_day)
            except (AttributeError, TypeError, ValueError, OSError, TraderError):
                facts = None
            if facts:
                details['rollover'] = facts
        return details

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

    def opening_limit(self, state, market, spec, now):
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
                window = _phase_query(cal_obj, effect['contract_id'], clock.now_utc)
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
