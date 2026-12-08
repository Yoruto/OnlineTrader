"""Resolve a native nanosecond timestamp using an immutable explicit calendar.

This is provenance for a received fact, never entry or recovery authority.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re
from typing import Any

from online_trader.contracts.codec import content_hash
from online_trader.errors import TraderError


ATTRIBUTION_CONFIRMED_TODAY = 'CONFIRMED_TODAY'
ATTRIBUTION_CONFIRMED_OTHER_DAY = 'CONFIRMED_OTHER_DAY'
ATTRIBUTION_UNCONFIRMED = 'UNCONFIRMED'
PRE_OPEN_AUCTION_SECONDS = 300
_CHINA_TIME = timezone(timedelta(hours=8))
_DAY_SESSION_OPENS = {(9, 0), (9, 30)}


def _has_opening_auction(start: datetime, is_opening_session: bool) -> bool:
    local_start = start.astimezone(_CHINA_TIME)
    # Contracts with a night session may mark only the night open in the calendar.
    return is_opening_session or (local_start.hour, local_start.minute) in _DAY_SESSION_OPENS


def _parse_iso_date(value: Any) -> date | None:
    if type(value) is not str:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == text else None


def _parse_utc_datetime(
    *,
    source_time_ns: str | int | None = None,
    timestamp_utc: str | datetime | None = None,
) -> datetime | None:
    if source_time_ns is not None and type(source_time_ns) is not bool:
        raw_ns = str(source_time_ns).strip() if isinstance(source_time_ns, (int, str)) else None
        if raw_ns and re.fullmatch(r'[1-9][0-9]{0,18}', raw_ns):
            ns_val = int(raw_ns)
            if 0 < ns_val <= 9_223_372_036_854_775_807:
                seconds, nanos = divmod(ns_val, 1_000_000_000)
                return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
                    seconds=seconds, microseconds=nanos // 1000,
                )
        return None
    if isinstance(timestamp_utc, datetime):
        if timestamp_utc.tzinfo is None:
            return timestamp_utc.replace(tzinfo=timezone.utc)
        return timestamp_utc.astimezone(timezone.utc)
    if type(timestamp_utc) is str:
        text = timestamp_utc.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            return None
        if parsed.utcoffset() is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _classify_with_windows(
    dt: datetime,
    target_day: str,
    windows: list[tuple[datetime, datetime, str, bool]],
) -> tuple[str, str]:
    target_windows = [item for item in windows if item[2] == target_day]
    if not target_windows:
        return ATTRIBUTION_UNCONFIRMED, 'TARGET_DAY_NOT_IN_CALENDAR'
    for start, end, s_day, _is_open in windows:
        if start <= dt < end:
            if s_day == target_day:
                return ATTRIBUTION_CONFIRMED_TODAY, 'IN_SESSION'
            return ATTRIBUTION_CONFIRMED_OTHER_DAY, 'OTHER_DAY_SESSION'
    for start, end, s_day, _is_open in windows:
        if dt == end:
            if s_day == target_day:
                return ATTRIBUTION_CONFIRMED_TODAY, 'EXACT_SESSION_CLOSE'
            return ATTRIBUTION_CONFIRMED_OTHER_DAY, 'OTHER_DAY_SESSION_CLOSE'
    for start, _end, s_day, is_open in windows:
        if _has_opening_auction(start, is_open) and 0 < (start - dt).total_seconds() <= PRE_OPEN_AUCTION_SECONDS:
            if s_day == target_day:
                return ATTRIBUTION_CONFIRMED_TODAY, 'PRE_OPEN_AUCTION'
            return ATTRIBUTION_CONFIRMED_OTHER_DAY, 'OTHER_DAY_PRE_OPEN_AUCTION'
    earliest_target = min(
        start - timedelta(seconds=PRE_OPEN_AUCTION_SECONDS if _has_opening_auction(start, is_open) else 0)
        for start, _end, _s_day, is_open in target_windows
    )
    latest_target = max(end for _start, end, _s_day, _is_open in target_windows)
    if dt < earliest_target or dt > latest_target:
        return ATTRIBUTION_CONFIRMED_OTHER_DAY, 'OUTSIDE_TARGET_DAY_SPAN'
    return ATTRIBUTION_UNCONFIRMED, 'OUTSIDE_TRADING_SESSION_GAP'


def classify_trading_day_attribution(
    calendar: Any,
    contract_id: str,
    *,
    target_trading_day: str,
    source_time_ns: str | int | None = None,
    timestamp_utc: str | datetime | None = None,
    item_trading_day: str | None = None,
    session_windows: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Classify an event into CONFIRMED_TODAY, CONFIRMED_OTHER_DAY, or UNCONFIRMED.

    Uses the authoritative ``TradingCalendar`` (or explicit ``session_windows``)
    without guessing from Beijing civil dates or weekdays.
    """
    target_date = _parse_iso_date(target_trading_day)
    if target_date is None:
        return ATTRIBUTION_UNCONFIRMED, 'INVALID_TARGET_DAY'
    target_day = target_date.isoformat()

    if item_trading_day is not None and str(item_trading_day).strip():
        item_date = _parse_iso_date(str(item_trading_day).strip())
        if item_date is None:
            return ATTRIBUTION_UNCONFIRMED, 'INVALID_ITEM_DAY'
        if item_date.isoformat() == target_day:
            return ATTRIBUTION_CONFIRMED_TODAY, 'EXPLICIT_TRADING_DAY'
        return ATTRIBUTION_CONFIRMED_OTHER_DAY, 'EXPLICIT_OTHER_DAY'

    dt = _parse_utc_datetime(source_time_ns=source_time_ns, timestamp_utc=timestamp_utc)
    if dt is None:
        return ATTRIBUTION_UNCONFIRMED, 'INVALID_TIMESTAMP'

    if calendar is not None:
        is_complete = getattr(calendar, 'is_complete', None)
        sessions = None
        if hasattr(calendar, 'contract_sessions'):
            try:
                sessions = calendar.contract_sessions(contract_id)
            except TraderError:
                return ATTRIBUTION_UNCONFIRMED, 'CALENDAR_INCOMPLETE'
        elif hasattr(calendar, 'to_record'):
            record = calendar.to_record()
            is_complete = bool(record.get('complete')) if is_complete is None else is_complete
            for row in record.get('contracts', ()):
                if row.get('contract_id') == contract_id:
                    sessions = tuple(row.get('sessions') or ())
                    break
        if is_complete is False or not sessions:
            return ATTRIBUTION_UNCONFIRMED, 'CALENDAR_INCOMPLETE'
        parsed: list[tuple[datetime, datetime, str, bool]] = []
        for row in sessions:
            s_start = _parse_utc_datetime(timestamp_utc=row.get('open_utc'))
            s_end = _parse_utc_datetime(timestamp_utc=row.get('close_utc'))
            s_day = row.get('trading_day')
            if s_start is None or s_end is None or s_start >= s_end or _parse_iso_date(s_day) is None:
                continue
            parsed.append((s_start, s_end, str(s_day), bool(row.get('is_opening_session', False))))
        return _classify_with_windows(dt, target_day, parsed)

    if session_windows:
        parsed_windows: list[tuple[datetime, datetime, str, bool]] = []
        for win in session_windows:
            if not isinstance(win, dict):
                continue
            win_day = str(win.get('trading_day') or target_day).strip()
            if _parse_iso_date(win_day) is None:
                continue
            o_dt = _parse_utc_datetime(timestamp_utc=win.get('open_utc'))
            c_dt = _parse_utc_datetime(timestamp_utc=win.get('close_utc'))
            if o_dt is not None and c_dt is not None and o_dt < c_dt:
                parsed_windows.append((o_dt, c_dt, win_day, bool(win.get('is_opening_session', False))))
        if not parsed_windows:
            return ATTRIBUTION_UNCONFIRMED, 'NO_SESSION_WINDOWS'
        return _classify_with_windows(dt, target_day, parsed_windows)

    return ATTRIBUTION_UNCONFIRMED, 'CALENDAR_REQUIRED'


def native_day(calendar, contract_id, source_time_ns):
    if (calendar is None or type(source_time_ns) is not str
            or not re.fullmatch(r'[1-9][0-9]{0,18}', source_time_ns)
            or int(source_time_ns) > 9223372036854775807):
        raise TraderError('E_FACT_BARRIER', 'An exact native timestamp and bound calendar are required')
    seconds, nanos = divmod(int(source_time_ns), 1_000_000_000)
    # Integer arithmetic preserves a timestamp immediately before a boundary.
    at = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds, microseconds=nanos // 1000)
    window = calendar.query(contract_id, at.isoformat().replace('+00:00', 'Z'))
    if not window['complete'] or not window['is_trading']:
        raise TraderError('E_CALENDAR_INCOMPLETE', 'Native time has no proved active cabinet-day session')
    proof = {'contract_id': contract_id, 'source_time_ns': source_time_ns,
             'trading_day': window['trading_day'], 'calendar_hash': calendar.content_hash,
             'session_id': window['session']['session_id'],
             'source': 'NATIVE_TIMESTAMP_BOUND_EXPLICIT_CALENDAR'}
    return proof | {'evidence_hash': content_hash(proof)}
