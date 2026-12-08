"""Minimal single-flight background account history synchronization worker.

Queries historical trades, positions, and funds by the user's configured account
channel without ever holding or invoking the Owner's live trading TqApi, and
commits all batches exclusively through the single BrokerHistoryWriter thread.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from datetime import date, timedelta
import json
from pathlib import Path
import threading
from typing import Any, Protocol

from online_trader.errors import TraderError
from online_trader.gateway.ctp_settlement import (
    SIMNOW_APP_ID,
    SIMNOW_AUTH_CODE,
    SIMNOW_BROKER_ID,
    SIMNOW_TRADE_FRONTS,
    fetch_simnow_settlements_subprocess,
)
from online_trader.runtime.account_cache import (
    HISTORY_SYNC_CATEGORIES,
    BrokerHistoryWriter,
)


class AccountHistorySource(Protocol):
    """Account-channel historical query adapter (non-trading, read-only)."""

    source_name: str

    def fetch_days(
        self,
        days: Sequence[str],
        *,
        account_key: str,
        provider: str,
    ) -> dict[str, dict[str, tuple[str, list[dict[str, Any]], str | None]]]:
        """Return ``{day: {category: (status, rows, reason)}}`` for ended trading days."""


class AccountChannelUnavailableSource:
    """Honest fail-closed source when the active account channel lacks official settlement history APIs."""

    def __init__(self, *, provider: str, reason: str | None = None) -> None:
        self.provider = provider
        self.source_name = f'ACCOUNT_CHANNEL:{provider}'
        self.reason = reason or (
            '当前账号通道不支持官方历史结算单查询；当日成交、持仓、资金与委托由实时柜台视图展示，不以盘中快照冒充历史。'
        )

    def fetch_days(
        self,
        days: Sequence[str],
        *,
        account_key: str,
        provider: str,
    ) -> dict[str, dict[str, tuple[str, list[dict[str, Any]], str | None]]]:
        return {
            day: {category: ('UNAVAILABLE', [], self.reason) for category in HISTORY_SYNC_CATEGORIES}
            for day in days
        }


class SimNowCtpHistorySource:
    """Read-only SimNow account history source backed by isolated CTP ``ReqQrySettlementInfo``.

    Settlement statements for each ended trading day are queried once in an isolated child
    process and parsed once for ``TRADES``, ``POSITIONS``, and ``FUNDS`` while respecting
    CTP 1 req/s rate limits. No cross-batch in-memory cache is retained after a batch ends.
    """

    source_name = 'SIMNOW_CTP_SETTLEMENT'

    def __init__(
        self,
        *,
        credential_source: Any,
        trading_days_calendar: Sequence[str] | None = None,
        known_contracts: Sequence[str] | None = None,
        broker_id: str = SIMNOW_BROKER_ID,
        app_id: str = SIMNOW_APP_ID,
        auth_code: str = SIMNOW_AUTH_CODE,
        fronts: Sequence[str] = SIMNOW_TRADE_FRONTS,
        fetcher: Callable[..., dict[str, Any]] | None = None,
        max_days_per_sync: int = 31,
    ) -> None:
        self._credential_source = credential_source
        self._trading_days_calendar = tuple(trading_days_calendar) if trading_days_calendar else ()
        self._known_contracts = tuple(known_contracts) if known_contracts else ()
        self._broker_id = broker_id
        self._app_id = app_id
        self._auth_code = auth_code
        self._fronts = tuple(fronts)
        self._fetcher = fetcher
        self.max_days_per_sync = max(1, int(max_days_per_sync))

    def _resolve_simnow_auth(self) -> tuple[str, str]:
        from online_trader.gateway.simnow import credentials as resolve_simnow_credentials

        resolved = resolve_simnow_credentials(self._credential_source)
        return str(resolved['simnow_username']), str(resolved['simnow_password'])

    def fetch_days(
        self,
        days: Sequence[str],
        *,
        account_key: str,
        provider: str,
    ) -> dict[str, dict[str, tuple[str, list[dict[str, Any]], str | None]]]:
        query_days = sorted({d for d in days if isinstance(d, str) and d})
        if not query_days:
            return {}
        if provider != 'TQ_SIMNOW':
            reason = '当前账号通道非 SimNow，暂不支持 CTP 官方结算单历史查询。'
            return {
                day: {cat: ('UNAVAILABLE', [], reason) for cat in HISTORY_SYNC_CATEGORIES}
                for day in query_days
            }
        user_id, password = self._resolve_simnow_auth()
        fetcher = self._fetcher if self._fetcher is not None else fetch_simnow_settlements_subprocess
        response = fetcher(
            user_id=user_id,
            password=password,
            trading_days=query_days,
            broker_id=self._broker_id,
            app_id=self._app_id,
            auth_code=self._auth_code,
            fronts=self._fronts,
            known_contracts=self._known_contracts,
        )

        if not response.get('ok'):
            code = response.get('error_code')
            reason = str(response.get('error') or 'SimNow CTP 结算单查询失败。')
            state = 'UNAVAILABLE' if code == 'E_DEPENDENCY' else 'FAILED'
            return {
                day: {cat: (state, [], reason) for cat in HISTORY_SYNC_CATEGORIES}
                for day in query_days
            }

        days_map = response.get('days') or {}
        day_errors = response.get('day_errors') or {}
        per_day: dict[str, dict[str, tuple[str, list[dict[str, Any]], str | None]]] = {}
        for day in query_days:
            if day in day_errors:
                err_reason = f'{day} 结算单查询失败：{day_errors[day]}'
                per_day[day] = {cat: ('FAILED', [], err_reason) for cat in HISTORY_SYNC_CATEGORIES}
                continue
            day_data = days_map.get(day)
            if not isinstance(day_data, dict):
                reason = f'{day} 官方结算单无记录。'
                per_day[day] = {cat: ('COMPLETE_EMPTY', [], reason) for cat in HISTORY_SYNC_CATEGORIES}
                continue
            statement_day = day_data.get('statement_day')
            if not statement_day:
                reason = f'{day} 官方结算单缺少结算日期，无法确认是否属于请求交易日。'
                per_day[day] = {cat: ('FAILED', [], reason) for cat in HISTORY_SYNC_CATEGORIES}
                continue
            if isinstance(statement_day, str) and statement_day != day:
                reason = f'{day} 官方结算单无当日记录（柜台返回 {statement_day} 结算单）。'
                per_day[day] = {cat: ('COMPLETE_EMPTY', [], reason) for cat in HISTORY_SYNC_CATEGORIES}
                continue
            trades = [item for item in (day_data.get('trades') or ()) if isinstance(item, dict)]
            positions = [item for item in (day_data.get('positions') or ()) if isinstance(item, dict)]
            funds_row = day_data.get('funds')
            funds = [funds_row] if isinstance(funds_row, dict) else []
            per_day[day] = {
                'TRADES': (
                    'COMPLETE' if trades else 'COMPLETE_EMPTY',
                    trades,
                    f'已同步 {day} 官方结算成交（{len(trades)} 条）。' if trades else f'{day} 官方结算无成交记录。',
                ),
                'POSITIONS': (
                    'COMPLETE' if positions else 'COMPLETE_EMPTY',
                    positions,
                    f'已同步 {day} 官方结算持仓（{len(positions)} 条）。' if positions else f'{day} 官方结算无持仓记录。',
                ),
                'FUNDS': (
                    'COMPLETE' if funds else 'COMPLETE_EMPTY',
                    funds,
                    f'已同步 {day} 官方结算资金。' if funds else f'{day} 官方结算无资金记录。',
                ),
            }
        return per_day


def load_authoritative_trading_days(run_directory: str | Path | None) -> tuple[str, ...]:
    """Read authoritative trading days from ``calendar.json`` inside a run directory.

    Returns an empty tuple when the file is missing, unreadable, or incomplete — never
    fabricates Mon-Fri dates.
    """
    if not run_directory:
        return ()
    cal_path = Path(run_directory) / 'calendar.json'
    if not cal_path.is_file():
        return ()
    try:
        data = json.loads(cal_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return ()
    if not isinstance(data, dict) or data.get('complete') is False:
        return ()
    days: set[str] = set()
    contracts = data.get('contracts')
    if isinstance(contracts, dict):
        for periods in contracts.values():
            if not isinstance(periods, list):
                continue
            for period in periods:
                if isinstance(period, dict):
                    td = period.get('trading_day')
                    if isinstance(td, str) and td:
                        days.add(td)
    elif isinstance(contracts, list):
        for item in contracts:
            if isinstance(item, dict):
                for period in (item.get('sessions') or item.get('periods') or ()):
                    if isinstance(period, dict):
                        td = period.get('trading_day')
                        if isinstance(td, str) and td:
                            days.add(td)
    raw_days = data.get('trading_days')
    if isinstance(raw_days, list):
        for td in raw_days:
            if isinstance(td, str) and td:
                days.add(td)
    return tuple(sorted(days))


def resolve_ended_trading_days(
    *,
    current_trading_day: str | None,
    trading_days_calendar: Sequence[str] | None,
    from_day: str | None = None,
    to_day: str | None = None,
) -> list[str]:
    """Return sorted ended trading days (strictly < current_trading_day) from the authoritative calendar.

    Never synthesizes Mon-Fri dates when the authoritative calendar is missing.
    """
    if not trading_days_calendar or current_trading_day is None:
        return []
    try:
        date.fromisoformat(current_trading_day)
    except (TypeError, ValueError):
        return []
    if from_day is not None:
        try:
            date.fromisoformat(from_day)
        except (TypeError, ValueError):
            return []
    if to_day is not None:
        try:
            date.fromisoformat(to_day)
        except (TypeError, ValueError):
            return []
    if from_day is not None and to_day is not None and from_day > to_day:
        return []
    return sorted({
        day for day in trading_days_calendar
        if isinstance(day, str)
        and day < current_trading_day
        and (from_day is None or day >= from_day)
        and (to_day is None or day <= to_day)
    })


def compute_recent_trading_days(
    trading_day: str,
    trading_days_calendar: Sequence[str] | None,
    *,
    count: int = 5,
) -> tuple[str, str] | None:
    """Compute the inclusive ``(from_day, to_day)`` range for the last ``count`` ENDED trading days (T-1 and earlier).

    Strictly excludes ``trading_day`` itself and strictly requires an explicit authoritative
    trading-day calendar sequence (never falls back to natural or Mon-Fri days).
    """
    if count <= 0 or not trading_days_calendar:
        return None
    try:
        date.fromisoformat(trading_day)
    except (TypeError, ValueError):
        return None
    ended_days = resolve_ended_trading_days(
        current_trading_day=trading_day,
        trading_days_calendar=trading_days_calendar,
    )
    if not ended_days:
        return None
    window = ended_days[-count:]
    return window[0], window[-1]


class AccountHistorySyncWorker:
    """Single-flight background worker coordinating ended-day official settlement syncs."""

    def __init__(
        self,
        writer: BrokerHistoryWriter,
        *,
        account_key: str,
        provider: str,
        source: AccountHistorySource | None = None,
        trading_days_calendar: Sequence[str] | None = None,
        current_trading_day: str | None = None,
        calendar_reader: Callable[[date, date], Sequence[str]] | None = None,
        batch_size: int = 31,
        write_timeout: float = 10.0,
        on_complete: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._writer = writer
        self.account_key = account_key
        self.provider = provider
        self._source: AccountHistorySource = (
            source if source is not None else AccountChannelUnavailableSource(provider=provider)
        )
        self._trading_days_calendar: tuple[str, ...] = tuple(trading_days_calendar) if trading_days_calendar else ()
        self._current_trading_day: str | None = current_trading_day
        self._calendar_reader = calendar_reader
        self._batch_size = max(1, int(getattr(self._source, 'max_days_per_sync', batch_size)))
        self._write_timeout = max(0.1, float(write_timeout))
        self._on_complete = on_complete
        self._lock = threading.Lock()
        self._running = False
        self._closed = False
        self._thread: threading.Thread | None = None
        self._last_results: dict[str, Any] = {}

    def update_calendar(
        self,
        *,
        current_trading_day: str | None = None,
        trading_days_calendar: Sequence[str] | None = None,
    ) -> None:
        with self._lock:
            if current_trading_day is not None:
                self._current_trading_day = current_trading_day
            if trading_days_calendar is not None:
                self._trading_days_calendar = tuple(trading_days_calendar)

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    def snapshot_status(self) -> dict[str, Any]:
        with self._lock:
            return {key: dict(val) if isinstance(val, dict) else val for key, val in self._last_results.items()}

    def _effective_calendar(
        self,
        current_trading_day: str | None,
        trading_days_calendar: Sequence[str] | None,
    ) -> tuple[str | None, tuple[str, ...]]:
        with self._lock:
            cur = current_trading_day if current_trading_day is not None else self._current_trading_day
            cal = tuple(trading_days_calendar) if trading_days_calendar is not None else self._trading_days_calendar
        return cur, cal

    def request_startup_sync(
        self,
        trading_day: str,
        trading_days_calendar: Sequence[str] | None,
        *,
        count: int = 5,
    ) -> tuple[bool, str | None]:
        self.update_calendar(current_trading_day=trading_day, trading_days_calendar=trading_days_calendar)
        if self._calendar_reader is not None:
            if count <= 0:
                return False, '没有可同步的已结束交易日。'
            end = date.fromisoformat(trading_day) - timedelta(days=1)
            return self._start_calendar_sync('STARTUP_5D', end - timedelta(days=30), end, count=count)
        day_range = compute_recent_trading_days(trading_day, trading_days_calendar, count=count)
        if day_range is None:
            reason = '权威交易日历尚未覆盖最近已结束交易日（T-1 及以前），已跳过自动历史回溯（不使用自然日或周一至周五推算）。'
            return False, reason
        days = resolve_ended_trading_days(
            current_trading_day=trading_day,
            trading_days_calendar=trading_days_calendar,
            from_day=day_range[0],
            to_day=day_range[1],
        )
        return self._start(mode='STARTUP_5D', days=days)

    def request_range_sync(
        self,
        from_day: str,
        to_day: str,
        *,
        current_trading_day: str | None = None,
        trading_days_calendar: Sequence[str] | None = None,
    ) -> tuple[bool, str | None]:
        try:
            first, last = date.fromisoformat(from_day), date.fromisoformat(to_day)
        except (TypeError, ValueError):
            raise TraderError('E_SCHEMA', '请指定有效的起止交易日（YYYY-MM-DD）') from None
        if first > last:
            raise TraderError('E_SCHEMA', '开始交易日不能晚于结束交易日')
        cur, cal = self._effective_calendar(current_trading_day, trading_days_calendar)
        if self._calendar_reader is not None and cur is not None:
            return self._start_calendar_sync('RANGE', first, min(last, date.fromisoformat(cur) - timedelta(days=1)))
        if not cal:
            return False, '缺少完整权威交易日历，无法确定已结束历史交易日（不使用周一至周五推算）。'
        days = resolve_ended_trading_days(
            current_trading_day=cur,
            trading_days_calendar=cal,
            from_day=from_day,
            to_day=to_day,
        )
        if not days:
            return False, '所选区间内没有已结束的历史交易日（当日由实时柜台视图展示）。'
        return self._start(mode='RANGE', days=days)

    def request_full_sync(
        self,
        *,
        current_trading_day: str | None = None,
        trading_days_calendar: Sequence[str] | None = None,
    ) -> tuple[bool, str | None]:
        cur, cal = self._effective_calendar(current_trading_day, trading_days_calendar)
        if self._calendar_reader is not None and cur is not None:
            current = date.fromisoformat(cur)
            return self._start_calendar_sync('FULL', current - timedelta(days=365), current - timedelta(days=1))
        if not cal:
            return False, '缺少完整权威交易日历，无法执行全量历史结算单同步。'
        days = resolve_ended_trading_days(
            current_trading_day=cur,
            trading_days_calendar=cal,
        )
        if not days:
            return False, '权威交易日历中暂无可同步的已结束历史交易日。'
        return self._start(mode='FULL', days=days)

    def _start_calendar_sync(
        self, mode: str, first: date, last: date, *, count: int | None = None,
    ) -> tuple[bool, str | None]:
        if first > last:
            return False, '所选区间内没有已结束的历史交易日。'
        reader = self._calendar_reader
        assert reader is not None

        def read_days() -> list[str]:
            days = sorted(set(reader(first, last)))
            return days[-count:] if count is not None else days

        return self._start(mode=mode, days=[], read_days=read_days)

    def _start(
        self, *, mode: str, days: list[str], read_days: Callable[[], list[str]] | None = None,
    ) -> tuple[bool, str | None]:
        if not days and read_days is None:
            return False, '没有可同步的已结束历史交易日。'
        with self._lock:
            if self._closed:
                return False, '历史同步服务已关闭。'
            if self._running:
                return False, '已有历史同步任务正在执行，请等待当前任务完成后再发起。'
            self._running = True
            worker = threading.Thread(
                target=self._run,
                kwargs={'mode': mode, 'days': list(days), 'read_days': read_days},
                name='account-history-sync',
                daemon=True,
            )
            self._thread = worker
        worker.start()
        return True, None

    def _run(self, *, mode: str, days: list[str], read_days: Callable[[], list[str]] | None = None) -> None:
        day_results: dict[str, dict[str, dict[str, Any]]] = {}
        write_failures: list[str] = []
        calendar_error = None
        try:
            if read_days is not None:
                try:
                    days = read_days()
                except Exception as error:
                    calendar_error = f'读取权威交易日历失败（{getattr(error, "code", type(error).__name__)}）。'
                    return
                if not days:
                    calendar_error = '所选区间内没有已结束的历史交易日。'
                    return
            for start in range(0, len(days), self._batch_size):
                if self._closed:
                    break
                chunk = days[start:start + self._batch_size]
                for day in chunk:
                    self._writer.submit_day_results(
                        day,
                        source_name=self._source.source_name,
                        results={cat: ('RUNNING', [], f'正在同步（{mode}）') for cat in HISTORY_SYNC_CATEGORIES},
                    )
                try:
                    fetched = self._source.fetch_days(
                        chunk,
                        account_key=self.account_key,
                        provider=self.provider,
                    )
                except Exception as error:
                    err_reason = f'{getattr(error, "code", type(error).__name__)}: {error}'
                    fetched = {
                        day: {cat: ('FAILED', [], err_reason) for cat in HISTORY_SYNC_CATEGORIES}
                        for day in chunk
                    }
                for day in chunk:
                    if self._closed:
                        break
                    per_cat = fetched.get(day) or {
                        cat: ('FAILED', [], f'{day} 未返回官方结算结果。') for cat in HISTORY_SYNC_CATEGORIES
                    }
                    normalized: dict[str, tuple[str, list[dict[str, Any]], str | None]] = {}
                    day_results[day] = {}
                    for cat in HISTORY_SYNC_CATEGORIES:
                        status, rows, reason = per_cat.get(cat, ('FAILED', [], f'{day} 缺少 {cat} 结果。'))
                        if status == 'COMPLETE' and not rows:
                            status = 'COMPLETE_EMPTY'
                        normalized[cat] = (status, list(rows or ()), reason)
                        day_results[day][cat] = {
                            'trading_day': day,
                            'category': cat,
                            'status': status,
                            'source_name': self._source.source_name,
                            'record_count': len(rows or ()),
                            'reason': reason,
                        }
                    commit_future: Future[bool] = Future()
                    submitted = self._writer.submit_day_results(
                        day,
                        source_name=self._source.source_name,
                        results=normalized,
                        result_future=commit_future,
                    )
                    write_error: BaseException | None = None
                    if not submitted:
                        write_error = (
                            commit_future.exception()
                            if commit_future.done() and not commit_future.cancelled()
                            else TraderError('E_STORAGE', '历史缓存写线程已关闭，写入请求未提交。')
                        )
                    else:
                        try:
                            commit_future.result(timeout=self._write_timeout)
                        except FutureTimeoutError:
                            write_error = TraderError(
                                'E_STORAGE',
                                f'历史缓存写入超时（>{self._write_timeout:g}s）。',
                            )
                        except Exception as error:
                            write_error = error
                    if write_error is not None:
                        err_reason = (
                            f'历史缓存写入失败：{getattr(write_error, "code", type(write_error).__name__)}: '
                            f'{write_error}'
                        )
                        write_failures.append(err_reason)
                        for cat in HISTORY_SYNC_CATEGORIES:
                            day_results[day][cat] = {
                                'trading_day': day,
                                'category': cat,
                                'status': 'FAILED',
                                'source_name': self._source.source_name,
                                'record_count': 0,
                                'reason': err_reason,
                            }
        finally:
            all_statuses = {
                item.get('status')
                for per_cat in day_results.values()
                for item in per_cat.values()
            }
            if calendar_error or write_failures or all_statuses == {'FAILED'}:
                overall_status = 'FAILED'
            elif all_statuses == {'UNAVAILABLE'}:
                overall_status = 'UNAVAILABLE'
            elif 'FAILED' in all_statuses:
                overall_status = 'PARTIAL'
            else:
                overall_status = 'COMPLETE'
            with self._lock:
                self._last_results = {
                    'mode': mode,
                    'status': overall_status,
                    'write_failed': bool(write_failures),
                    'error': write_failures[-1] if write_failures else calendar_error,
                    'from_day': days[0] if days else None,
                    'to_day': days[-1] if days else None,
                    'days': day_results,
                }
                self._running = False
            if self._on_complete is not None:
                try:
                    self._on_complete(self.snapshot_status())
                except Exception:
                    pass

    def close(self, timeout: float = 2.0) -> None:
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
