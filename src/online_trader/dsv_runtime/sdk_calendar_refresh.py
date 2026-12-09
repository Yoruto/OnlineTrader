"""Standalone trading-calendar rollover and trading-day resolution helpers (M01).

No threads, no SDK lifecycle ownership, and no send/cancel authority live here.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import logging
import time
from typing import Any

from online_trader.contracts.codec import canonical_bytes
from online_trader.dsv_runtime.sdk_native_facts import BEIJING
from online_trader.errors import TraderError
from online_trader.online_scope import DsvSimulationGrant
from online_trader.runtime.startup_metadata import _calendar_dates, _get, _periods, _utc, day_rollover_cutoff
from online_trader.scheduling.calendar import TradingCalendar
from online_trader.scheduling.clock import utc_text


def needs_standalone_calendar_refresh(adapter: Any, sample: Any) -> bool:
    if adapter.grant is None or adapter.calendar is None or not adapter.contracts:
        return False
    if not callable(getattr(adapter.api, 'get_trading_calendar', None)):
        return False
    not_after = datetime.fromisoformat(adapter.grant.value['not_after_utc'].replace('Z', '+00:00'))
    if sample.utc > not_after:
        return True
    return any(not adapter.calendar.query(code, sample.now_utc)['complete'] for code in adapter.contracts)


def record_calendar_refresh_failure(
    adapter: Any,
    stage: str,
    *,
    reason: str | None = None,
    error: BaseException | None = None,
) -> None:
    """Emit rate-limited, sanitized diagnostics when Standalone rollover cannot proceed."""
    now_mono = time.monotonic()
    raw_code = getattr(error, 'code', None) if error is not None else None
    error_code = raw_code if isinstance(raw_code, str) and raw_code.startswith('E_') else None
    exc_type = type(error).__name__ if error is not None else 'NONE'
    resolved_reason = reason or error_code or exc_type
    key = (stage, error_code, exc_type, resolved_reason)
    previous = getattr(adapter, '_last_calendar_refresh_diag', None)
    if previous is not None and previous[0] == key and now_mono - previous[1] < 300.0:
        return
    adapter._last_calendar_refresh_diag = (key, now_mono)
    adapter._diag().emit(
        'CALENDAR_ROLLOVER_FAILED',
        level=logging.WARNING,
        component='OWNER',
        priority='HIGH',
        stage=stage,
        reason=resolved_reason,
        category=exc_type,
        error_code=error_code,
    )


def maybe_refresh_standalone_calendar(adapter: Any, session: Any, sample: Any) -> bool:
    """Extend Standalone calendar and grant into the next trading day without auto-arming."""
    if not needs_standalone_calendar_refresh(adapter, sample):
        return False
    now_mono = time.monotonic()
    last_attempt = getattr(adapter, '_last_calendar_refresh_attempt_mono', None)
    if last_attempt is not None and now_mono - last_attempt < 30.0:
        return False
    adapter._last_calendar_refresh_attempt_mono = now_mono
    stage = 'QUOTE_SCHEDULE'
    try:
        local = sample.utc.astimezone(BEIJING)
        local_day = local.date()
        schedules: dict[str, dict[str, Any]] = {}
        active_contracts: list[str] = []
        for code in adapter.contracts:
            quote = adapter.quotes.get(code)
            if quote is None:
                quote = adapter.api.get_quote(code)
                adapter.quotes[code] = quote
            if _get(quote, 'expired') is not False:
                record_calendar_refresh_failure(adapter, stage, reason=f'CONTRACT_EXPIRED:{code}')
                continue
            periods = _get(quote, 'trading_time')
            schedules[code] = {
                'day': _periods(_get(periods, 'day'), night=False),
                'night': _periods(_get(periods, 'night'), night=True),
            }
            active_contracts.append(code)
        if not active_contracts:
            record_calendar_refresh_failure(adapter, stage, reason='CONTRACT_EXPIRED')
            return False
        stage = 'SDK_CALENDAR_FETCH'
        cal_start = local_day - timedelta(days=20)
        cal_end = local_day + timedelta(days=20)
        raw_calendar = adapter.api.get_trading_calendar(cal_start, cal_end)
        stage = 'CALENDAR_PARSE'
        calendar_dates = _calendar_dates(raw_calendar, cal_start, cal_end)
        cache = getattr(adapter, '_trading_date_cache', None)
        if isinstance(cache, dict):
            cache.update(calendar_dates)
        else:
            try:
                adapter._trading_date_cache = dict(calendar_dates)
            except (AttributeError, TypeError):
                pass
        days = sorted(day for day, trading in calendar_dates.items() if trading)
        candidates = [
            day
            for day in days
            if any(
                day_rollover_cutoff(day, day_close_seconds=periods['day'][-1][1]) > local
                for periods in schedules.values()
            )
        ]
        if not candidates:
            record_calendar_refresh_failure(adapter, stage, reason='NO_CANDIDATE_DAY')
            return False
        target = candidates[0]
        target_str = target.isoformat()
        prior = next((day for day in reversed(days) if day < target), None)
        if prior is None:
            record_calendar_refresh_failure(adapter, stage, reason='PRIOR_DAY_MISSING')
            return False
        gap = [prior + timedelta(days=i) for i in range(1, (target - prior).days)]
        holiday_gap = any(day.weekday() < 5 and not calendar_dates[day] for day in gap)
        stage = 'BUILD_CALENDAR'
        session_kinds = (('day', target),) if holiday_gap else (('night', prior), ('day', target))
        calendar_record = adapter.calendar.to_record()
        periods_map = {row['contract_id']: list(row['sessions']) for row in calendar_record['contracts']}
        all_opened = [datetime.fromisoformat(calendar_record['coverage_from_utc'].replace('Z', '+00:00'))]
        all_closed = [datetime.fromisoformat(calendar_record['coverage_to_utc'].replace('Z', '+00:00'))]
        new_closes = []
        changed = False
        for code in active_contracts:
            existing = periods_map.get(code) or []
            if any(item.get('trading_day') == target_str for item in existing):
                for item in existing:
                    if item.get('trading_day') == target_str:
                        new_closes.append(datetime.fromisoformat(item['close_utc'].replace('Z', '+00:00')))
                continue
            appended = []
            for kind, actual in session_kinds:
                kind_periods = schedules[code][kind]
                midnight = datetime.combine(actual, datetime.min.time(), BEIJING)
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
                    all_opened.append(
                        (begin - timedelta(seconds=300) if index == 0 else begin).astimezone(timezone.utc)
                    )
                    all_closed.append(finish.astimezone(timezone.utc) + timedelta(seconds=1))
                    new_closes.append(finish.astimezone(timezone.utc))
            if not appended:
                record_calendar_refresh_failure(adapter, stage, reason='EMPTY_SESSIONS')
                return False
            periods_map[code] = existing + appended
            changed = True
        if not new_closes:
            record_calendar_refresh_failure(adapter, stage, reason='NO_NEW_CLOSES')
            return False
        target_rollover = day_rollover_cutoff(target).astimezone(timezone.utc)
        all_closed.append(target_rollover + timedelta(seconds=1))
        new_closes.append(target_rollover)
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
        grant_value = adapter.grant.value
        new_days = sorted(set(grant_value.get('trading_days', [grant_value['trading_day']])) | {target_str})
        if len(new_days) > 366:
            record_calendar_refresh_failure(adapter, stage, reason='TRADING_DAYS_LIMIT_EXCEEDED')
            return False
        start_dt = datetime.fromisoformat(grant_value['not_before_utc'].replace('Z', '+00:00'))
        old_end_dt = datetime.fromisoformat(grant_value['not_after_utc'].replace('Z', '+00:00'))
        new_end_dt = max(old_end_dt, max(new_closes))
        if (new_end_dt - start_dt).total_seconds() > 366 * 86400:
            record_calendar_refresh_failure(adapter, stage, reason='GRANT_WINDOW_LIMIT_EXCEEDED')
            return False
        if not changed and new_end_dt <= old_end_dt and target_str in grant_value.get('trading_days', ()):
            return False
        grant_value['trading_days'] = new_days
        grant_value['not_after_utc'] = _utc(new_end_dt)
        grant_value['calendar_hash'] = extended_calendar.content_hash
        grant_value['resume_entries_on_day_change'] = False
        extended_grant = DsvSimulationGrant.parse(canonical_bytes(grant_value))
        extended_periods = {row['contract_id']: row['sessions'] for row in extended_calendar.to_record()['contracts']}
        day_sets = [{period['trading_day'] for period in extended_periods[code]} for code in active_contracts if code in extended_periods]
        extended_days = sorted(set.intersection(*day_sets)) if day_sets else []
        if target_str not in extended_days:
            record_calendar_refresh_failure(adapter, stage, reason='TARGET_DAY_INTERSECTION_MISSING')
            return False
    except Exception as error:
        record_calendar_refresh_failure(adapter, stage, error=error)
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
    adapter.calendar = extended_calendar
    adapter.periods = extended_periods
    adapter.trading_days = extended_days
    adapter.grant = extended_grant
    if adapter.connection is not None and callable(getattr(adapter.connection, 'update_scope', None)):
        adapter.connection.update_scope(extended_grant, extended_calendar)
    if hasattr(adapter, '_schedule_display_cache'):
        adapter._schedule_display_cache.clear()
    adapter._last_idle_signature = None
    adapter._foreign_trades = None
    adapter._last_calendar_refresh_diag = None
    return True


def resolve_calendar_trading_day(adapter: Any, current_day: str | None, now: Any) -> str | None:
    """Resolve the active trading day from the bound calendar when no external resolver was supplied."""
    if getattr(adapter, 'calendar', None) is None or not getattr(adapter, 'contracts', ()):
        return current_day
    now_utc = now if isinstance(now, str) else utc_text(now)
    windows = [adapter.calendar.query(code, now_utc) for code in adapter.contracts]
    if any(not window.get('complete') for window in windows):
        return current_day
    active_windows = [window for window in windows if window.get('is_trading') and window.get('session')]
    if not active_windows:
        if current_day:
            try:
                now_dt = datetime.fromisoformat(now_utc.replace('Z', '+00:00'))
                cutoff = day_rollover_cutoff(date.fromisoformat(current_day))
            except ValueError:
                return current_day
            if now_dt >= cutoff:
                upcoming_days = {
                    window['next_session'].get('trading_day')
                    for window in windows
                    if window.get('next_session') and window['next_session'].get('trading_day')
                }
                if len(upcoming_days) == 1:
                    candidate = next(iter(upcoming_days))
                    if candidate > current_day:
                        return candidate
        return current_day
    active_days = {window['session'].get('trading_day') for window in active_windows if window['session'].get('trading_day')}
    if not active_days:
        return current_day
    candidate = max(active_days)
    if candidate and (not current_day or candidate >= current_day):
        return candidate
    return current_day
