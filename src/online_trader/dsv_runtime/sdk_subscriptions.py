"""Added-contract quote validation, calendar merge, and grant extension helpers (M01).

No threads, no SDK lifecycle ownership, and no send/cancel authority live here.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import time
from typing import Any

from online_trader.contracts.codec import canonical_bytes
from online_trader.domain.values import decimal_text
from online_trader.dsv_runtime.sdk_native_facts import BEIJING
from online_trader.errors import TraderError
from online_trader.online_scope import DsvSimulationGrant
from online_trader.runtime.startup_metadata import _calendar_dates, _get, _periods, _utc
from online_trader.scheduling.calendar import TradingCalendar
from online_trader.scheduling.clock import sdk_deadline


def validate_added_quote(code: str, quote: Any, *, require_schedule: bool) -> tuple[Decimal, dict[str, Any] | None]:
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


def read_added_contract_quotes(
    adapter: Any,
    added: tuple[str, ...] | list[str],
    *,
    require_schedule: bool,
    timeout_seconds: float = 5.0,
) -> tuple[dict[str, Any], dict[str, Decimal], dict[str, dict[str, Any]]]:
    quotes: dict[str, Any] = {}
    for code in added:
        if code in adapter.quotes:
            quotes[code] = adapter.quotes[code]
            continue
        try:
            quotes[code] = adapter.api.get_quote(code)
        except TraderError:
            raise
        except (TimeoutError, ConnectionError, OSError) as error:
            adapter._emit_throttled_diag(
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
            adapter._emit_throttled_diag(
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
    if not require_schedule and adapter.grant is None:
        return quotes, {}, {}
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            multipliers: dict[str, Decimal] = {}
            schedules: dict[str, dict[str, Any]] = {}
            for code in added:
                mult, sched = validate_added_quote(code, quotes[code], require_schedule=require_schedule)
                multipliers[code] = mult
                if sched is not None:
                    schedules[code] = sched
            return quotes, multipliers, schedules
        except TraderError:
            if any(_get(quotes[code], 'expired') is True for code in added):
                raise
            if time.monotonic() >= deadline:
                break
            if adapter.connection is None:
                updated = adapter.api.wait_update(deadline=sdk_deadline(0.5))
            else:
                adapter.connection.poll_updates(0.5)
                updated = getattr(adapter.connection, 'last_poll_updated', True)
            if updated is False:
                break
    multipliers = {}
    schedules = {}
    for code in added:
        mult, sched = validate_added_quote(code, quotes[code], require_schedule=require_schedule)
        multipliers[code] = mult
        if sched is not None:
            schedules[code] = sched
    return quotes, multipliers, schedules


def cached_trading_calendar_dates(
    adapter: Any,
    cal_start: date,
    cal_end: date,
) -> dict[date, bool]:
    """Return market-wide trading-day flags for ``[cal_start, cal_end]``, reusing cached dates."""
    cache = getattr(adapter, '_trading_date_cache', None)
    if not isinstance(cache, dict):
        cache = {}
        try:
            adapter._trading_date_cache = cache
        except (AttributeError, TypeError):
            pass
    span = (cal_end - cal_start).days + 1
    if span > 0 and all((cal_start + timedelta(days=offset)) in cache for offset in range(span)):
        return {cal_start + timedelta(days=offset): cache[cal_start + timedelta(days=offset)] for offset in range(span)}
    get_calendar = getattr(adapter.api, 'get_trading_calendar', None)
    if not callable(get_calendar):
        raise TraderError('E_CALENDAR_INCOMPLETE', '新增合约缺少交易日历信息，请检查行情连接或重启服务后再试。')
    fetched = _calendar_dates(get_calendar(cal_start, cal_end), cal_start, cal_end)
    cache.update(fetched)
    return fetched


def merge_added_calendar(
    adapter: Any,
    state: dict[str, Any],
    added: tuple[str, ...] | list[str],
    schedules: dict[str, dict[str, Any]],
) -> tuple[TradingCalendar, dict[str, list[dict[str, Any]]], list[str]]:
    calendar_record = adapter.calendar.to_record()
    periods_map = {row['contract_id']: list(row['sessions']) for row in calendar_record['contracts']}
    missing = [code for code in added if not periods_map.get(code)]
    if not missing:
        return adapter.calendar, adapter.periods, adapter.trading_days
    target_days = sorted({period['trading_day'] for sessions in periods_map.values() for period in sessions})
    if not target_days:
        raise TraderError('E_CALENDAR_INCOMPLETE', '当前运行会话缺少已确认的交易日历。')
    cal_start = date.fromisoformat(target_days[0]) - timedelta(days=14)
    cal_end = date.fromisoformat(target_days[-1])
    calendar_dates = cached_trading_calendar_dates(adapter, cal_start, cal_end)
    trading_date_list = sorted(day for day, trading in calendar_dates.items() if trading)
    sample = adapter._clock_sample()
    local_day = sample.utc.astimezone(BEIJING).date()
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
                midnight = datetime.combine(actual, datetime.min.time(), BEIJING)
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
                    all_opened.append(
                        (begin - timedelta(seconds=300) if index == 0 else begin).astimezone(timezone.utc)
                    )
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
    all_contracts = tuple(dict.fromkeys((*adapter.contracts, *added)))
    day_sets = [{period['trading_day'] for period in merged_periods[code]} for code in all_contracts]
    merged_days = sorted(set.intersection(*day_sets)) if day_sets else []
    return merged_calendar, merged_periods, merged_days


def extend_grant_for_contracts(
    grant: DsvSimulationGrant | None,
    added: tuple[str, ...] | list[str],
    candidate_profile: Any,
    merged_calendar: TradingCalendar,
    multipliers: dict[str, Decimal],
) -> DsvSimulationGrant | None:
    if grant is None:
        return None
    value = grant.value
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


def probe_added_contract_quotes(
    adapter: Any,
    added: tuple[str, ...] | list[str],
    *,
    require_schedule: bool,
    existing_quotes: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], dict[str, Decimal], dict[str, dict[str, Any]]]:
    """Subscribe and check newly added contracts once without blocking the Owner loop.

    Returns ``('READY', quotes, multipliers, schedules)`` when all metadata is available,
    or ``('PENDING', quotes, {}, {})`` when newly subscribed quotes are still awaiting
    their initial SDK metadata update. Expired/invalid contracts fail fast immediately.
    """
    quotes: dict[str, Any] = dict(existing_quotes or {})
    for code in added:
        if code in quotes:
            continue
        if code in adapter.quotes:
            quotes[code] = adapter.quotes[code]
            continue
        try:
            quotes[code] = adapter.api.get_quote(code)
        except TraderError:
            raise
        except (TimeoutError, ConnectionError, OSError) as error:
            adapter._emit_throttled_diag(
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
            adapter._emit_throttled_diag(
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
    if not require_schedule and adapter.grant is None:
        return 'READY', quotes, {}, {}
    try:
        multipliers: dict[str, Decimal] = {}
        schedules: dict[str, dict[str, Any]] = {}
        for code in added:
            mult, sched = validate_added_quote(code, quotes[code], require_schedule=require_schedule)
            multipliers[code] = mult
            if sched is not None:
                schedules[code] = sched
        return 'READY', quotes, multipliers, schedules
    except TraderError as error:
        if error.code == 'E_INVALID_CONTRACT' or any(_get(quotes[code], 'expired') is True for code in added):
            raise
        return 'PENDING', quotes, {}, {}


def finalize_prepared_added_contracts(
    adapter: Any,
    session: Any,
    added_contracts: Any,
    candidate_profile: Any,
    quotes: dict[str, Any],
    multipliers: dict[str, Decimal],
    schedules: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    state = adapter._bind(session)
    added = tuple(added_contracts or ())
    if not added:
        return None
    previous_enabled = adapter.enabled
    adapter.enabled = False
    try:
        merged_calendar, merged_periods, merged_days = merge_added_calendar(adapter, state, added, schedules)
        updated_grant = extend_grant_for_contracts(
            adapter.grant, added, candidate_profile, merged_calendar, multipliers,
        )
        return {
            'calendar': merged_calendar,
            'periods': merged_periods,
            'trading_days': merged_days,
            'grant': updated_grant,
            'quotes': quotes,
        }
    finally:
        adapter.enabled = previous_enabled


def prepare_added_contracts(
    adapter: Any,
    session: Any,
    added_contracts: Any,
    candidate_profile: Any,
) -> dict[str, Any] | None:
    state = adapter._bind(session)
    added = tuple(added_contracts or ())
    if not added:
        return None
    previous_enabled = adapter.enabled
    adapter.enabled = False
    try:
        require_schedule = any(not adapter.periods.get(code) for code in added)
        quotes, multipliers, schedules = read_added_contract_quotes(
            adapter, added, require_schedule=require_schedule,
        )
        merged_calendar, merged_periods, merged_days = merge_added_calendar(adapter, state, added, schedules)
        updated_grant = extend_grant_for_contracts(
            adapter.grant, added, candidate_profile, merged_calendar, multipliers,
        )
        return {
            'calendar': merged_calendar,
            'periods': merged_periods,
            'trading_days': merged_days,
            'grant': updated_grant,
            'quotes': quotes,
        }
    finally:
        adapter.enabled = previous_enabled
