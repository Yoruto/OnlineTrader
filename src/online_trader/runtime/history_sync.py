"""Minimal single-flight background account history synchronization worker.

Queries historical trades, positions, and funds by the user's configured account
channel without ever holding or invoking the Owner's live trading TqApi, and
commits all batches exclusively through the single BrokerHistoryWriter thread.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta, timezone
import threading
import time
from typing import Any, Protocol

from online_trader.errors import TraderError
from online_trader.gateway.ctp_settlement import (
    SIMNOW_APP_ID,
    SIMNOW_AUTH_CODE,
    SIMNOW_BROKER_ID,
    SIMNOW_TRADE_FRONTS,
    fetch_simnow_settlements_subprocess,
    probe_ctp_td_binding,
)
from online_trader.runtime.account_cache import (
    HISTORY_SYNC_CATEGORIES,
    BrokerHistoryWriter,
)


_BEIJING = timezone(timedelta(hours=8))


class AccountHistorySource(Protocol):
    """Account-channel historical query adapter (non-trading, read-only)."""

    source_name: str

    def fetch_category(
        self,
        category: str,
        *,
        account_key: str,
        provider: str,
        from_day: str | None,
        to_day: str | None,
    ) -> tuple[str, list[dict[str, Any]], str | None]:
        """Return ``(status, rows, reason)`` for one category (TRADES/POSITIONS/FUNDS)."""


class AccountChannelUnavailableSource:
    """Honest fail-closed source when the active account channel lacks historical query APIs."""

    def __init__(self, *, provider: str, reason: str | None = None) -> None:
        self.provider = provider
        self.source_name = f'ACCOUNT_CHANNEL:{provider}'
        self.reason = reason or (
            '当前账号通道（tqsdk 3.10.5）仅提供当日实时账户事实，暂不支持跨日历史回溯查询；'
            '实时观测到的当日成交、持仓、资金与委托将继续自动记录。'
        )

    def fetch_category(
        self,
        category: str,
        *,
        account_key: str,
        provider: str,
        from_day: str | None,
        to_day: str | None,
    ) -> tuple[str, list[dict[str, Any]], str | None]:
        return 'UNAVAILABLE', [], self.reason


class SimNowCtpHistorySource:
    """Read-only SimNow account history source backed by isolated CTP ``ReqQrySettlementInfo``.

    Within one sync cycle (``TRADES`` -> ``POSITIONS`` -> ``FUNDS``), settlement statements
    for the requested trading-day range are queried once in an isolated child process and
    reused across all three categories to respect CTP 1 req/s rate limits.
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
        self._max_days_per_sync = max(1, int(max_days_per_sync))
        self._cache_lock = threading.Lock()
        self._batch_cache_key: tuple[str, str | None, str | None] | None = None
        self._batch_cache_mono: float = 0.0
        self._batch_cache_response: dict[str, Any] | None = None

    def _resolve_query_days(self, from_day: str | None, to_day: str | None) -> list[str]:
        end_iso = to_day if isinstance(to_day, str) and to_day else datetime.now(_BEIJING).date().isoformat()
        try:
            end_date = date.fromisoformat(end_iso)
        except ValueError:
            return []
        start_date: date | None = None
        if isinstance(from_day, str) and from_day:
            try:
                start_date = date.fromisoformat(from_day)
            except ValueError:
                return []
            if start_date > end_date:
                return []

        if self._trading_days_calendar:
            valid = sorted({
                day for day in self._trading_days_calendar
                if isinstance(day, str)
                and day <= end_iso
                and (from_day is None or day >= from_day)
            })
            if valid:
                return valid[-self._max_days_per_sync:]

        # Fallback when no calendar is supplied (for example, an explicit manual range sync):
        # query Mon-Fri dates only; holidays/non-trading days return empty statements cleanly.
        if start_date is None:
            days: list[str] = []
            cursor = end_date
            target = min(5, self._max_days_per_sync)
            while len(days) < target and (end_date - cursor).days <= 20:
                if cursor.weekday() < 5:
                    days.append(cursor.isoformat())
                cursor -= timedelta(days=1)
            return sorted(days)

        days = []
        cursor = start_date
        while cursor <= end_date:
            if cursor.weekday() < 5:
                days.append(cursor.isoformat())
            cursor += timedelta(days=1)
        return days[-self._max_days_per_sync:]

    def _resolve_simnow_auth(self) -> tuple[str, str]:
        from online_trader.gateway.simnow import credentials as resolve_simnow_credentials

        resolved = resolve_simnow_credentials(self._credential_source)
        return str(resolved['simnow_username']), str(resolved['simnow_password'])

    def _fetch_batch(
        self,
        *,
        account_key: str,
        from_day: str | None,
        to_day: str | None,
    ) -> dict[str, Any]:
        cache_key = (account_key, from_day, to_day)
        now_mono = time.monotonic()
        with self._cache_lock:
            if (
                self._batch_cache_key == cache_key
                and self._batch_cache_response is not None
                and (now_mono - self._batch_cache_mono) <= 30.0
            ):
                return self._batch_cache_response

        days = self._resolve_query_days(from_day, to_day)
        if not days:
            response: dict[str, Any] = {
                'ok': True,
                'days': {},
                'day_errors': {},
                'error': None,
                'error_code': None,
            }
        elif self._fetcher is None and not probe_ctp_td_binding()[0]:
            response = {
                'ok': False,
                'days': {},
                'day_errors': {},
                'error': '当前运行环境未安装 openctp_ctp.tdapi，无法查询 SimNow CTP 结算单。',
                'error_code': 'E_DEPENDENCY',
            }
        else:
            user_id, password = self._resolve_simnow_auth()
            fetcher = self._fetcher if self._fetcher is not None else fetch_simnow_settlements_subprocess
            response = fetcher(
                user_id=user_id,
                password=password,
                trading_days=days,
                broker_id=self._broker_id,
                app_id=self._app_id,
                auth_code=self._auth_code,
                fronts=self._fronts,
                known_contracts=self._known_contracts,
            )

        with self._cache_lock:
            self._batch_cache_key = cache_key
            self._batch_cache_mono = time.monotonic()
            self._batch_cache_response = response
        return response

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._batch_cache_key = None
            self._batch_cache_response = None
            self._batch_cache_mono = 0.0

    def fetch_category(
        self,
        category: str,
        *,
        account_key: str,
        provider: str,
        from_day: str | None,
        to_day: str | None,
    ) -> tuple[str, list[dict[str, Any]], str | None]:
        if provider != 'TQ_SIMNOW':
            return 'UNAVAILABLE', [], '当前账号通道非 SimNow，暂不支持 CTP 结算单历史查询。'
        try:
            response = self._fetch_batch(account_key=account_key, from_day=from_day, to_day=to_day)
        finally:
            if category == HISTORY_SYNC_CATEGORIES[-1]:
                self.clear_cache()

        if not response.get('ok'):
            code = response.get('error_code')
            reason = str(response.get('error') or 'SimNow CTP 结算单查询失败。')
            if code == 'E_DEPENDENCY':
                return 'UNAVAILABLE', [], reason
            return 'FAILED', [], reason

        days_map = response.get('days') or {}
        day_errors = response.get('day_errors') or {}
        if not days_map and day_errors:
            first_day, first_err = next(iter(day_errors.items()))
            return 'FAILED', [], f'{first_day} 结算单查询失败：{first_err}'

        rows: list[dict[str, Any]] = []
        for day_key in sorted(days_map):
            day_data = days_map[day_key]
            if not isinstance(day_data, dict):
                continue
            if category == 'TRADES':
                for item in day_data.get('trades') or ():
                    if isinstance(item, dict):
                        rows.append(item)
            elif category == 'POSITIONS':
                for item in day_data.get('positions') or ():
                    if isinstance(item, dict):
                        rows.append(item)
            elif category == 'FUNDS':
                funds_row = day_data.get('funds')
                if isinstance(funds_row, dict):
                    rows.append(funds_row)

        if rows:
            if day_errors:
                return 'COMPLETE', rows, f'已通过 SimNow CTP 结算单同步（另有 {len(day_errors)} 个交易日查询异常）。'
            return 'COMPLETE', rows, f'已通过 SimNow CTP 结算单同步 {len(days_map)} 个交易日。'
        if day_errors:
            first_day, first_err = next(iter(day_errors.items()))
            return 'FAILED', [], f'{first_day} 结算单查询失败：{first_err}'
        return 'COMPLETE_EMPTY', [], f'SimNow CTP 结算单在所选 {len(days_map)} 个交易日内无记录。'


def compute_recent_trading_days(
    trading_day: str,
    trading_days_calendar: Sequence[str] | None,
    *,
    count: int = 5,
) -> tuple[str, str] | None:
    """Compute the inclusive ``(from_day, to_day)`` range for the last ``count`` trading days.

    Strictly requires an explicit trading-day calendar sequence; never falls back to
    natural calendar days so weekends/holidays cannot silently shrink coverage.
    """
    if count <= 0 or not trading_days_calendar:
        return None
    try:
        date.fromisoformat(trading_day)
    except (TypeError, ValueError):
        return None
    valid_days = sorted({
        day for day in trading_days_calendar
        if isinstance(day, str) and day <= trading_day
    })
    if not valid_days:
        return None
    window = valid_days[-count:]
    return window[0], window[-1]


class AccountHistorySyncWorker:
    """Single-flight background worker coordinating 5-day startup, range, and full syncs."""

    def __init__(
        self,
        writer: BrokerHistoryWriter,
        *,
        account_key: str,
        provider: str,
        source: AccountHistorySource | None = None,
        on_complete: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    ) -> None:
        self._writer = writer
        self.account_key = account_key
        self.provider = provider
        self._source: AccountHistorySource = (
            source if source is not None else AccountChannelUnavailableSource(provider=provider)
        )
        self._on_complete = on_complete
        self._lock = threading.Lock()
        self._running = False
        self._closed = False
        self._thread: threading.Thread | None = None
        self._last_results: dict[str, dict[str, Any]] = {}

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    def snapshot_status(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {key: dict(val) for key, val in self._last_results.items()}

    def request_startup_sync(
        self,
        trading_day: str,
        trading_days_calendar: Sequence[str] | None,
        *,
        count: int = 5,
    ) -> tuple[bool, str | None]:
        day_range = compute_recent_trading_days(trading_day, trading_days_calendar, count=count)
        if day_range is None:
            reason = '交易日历尚未覆盖最近 5 个交易日，已跳过自动历史回溯（不使用自然日代替）。'
            for category in HISTORY_SYNC_CATEGORIES:
                self._writer.submit_history_batch(
                    category,
                    source_name=self._source.source_name,
                    from_day=None,
                    to_day=trading_day,
                    rows=[],
                    final_status='UNAVAILABLE',
                    reason=reason,
                )
            return False, reason
        return self._start(mode='STARTUP_5D', from_day=day_range[0], to_day=day_range[1])

    def request_range_sync(self, from_day: str, to_day: str) -> tuple[bool, str | None]:
        try:
            first, last = date.fromisoformat(from_day), date.fromisoformat(to_day)
        except (TypeError, ValueError):
            raise TraderError('E_SCHEMA', '请指定有效的起止交易日（YYYY-MM-DD）') from None
        if first > last:
            raise TraderError('E_SCHEMA', '开始交易日不能晚于结束交易日')
        return self._start(mode='RANGE', from_day=from_day, to_day=to_day)

    def request_full_sync(self, to_day: str | None = None) -> tuple[bool, str | None]:
        return self._start(mode='FULL', from_day=None, to_day=to_day)

    def _start(self, *, mode: str, from_day: str | None, to_day: str | None) -> tuple[bool, str | None]:
        with self._lock:
            if self._closed:
                return False, '历史同步服务已关闭。'
            if self._running:
                return False, '已有历史同步任务正在执行，请等待当前任务完成后再发起。'
            self._running = True
            worker = threading.Thread(
                target=self._run,
                kwargs={'mode': mode, 'from_day': from_day, 'to_day': to_day},
                name='account-history-sync',
                daemon=True,
            )
            self._thread = worker
        worker.start()
        return True, None

    def _run(self, *, mode: str, from_day: str | None, to_day: str | None) -> None:
        results: dict[str, dict[str, Any]] = {}
        try:
            for category in HISTORY_SYNC_CATEGORIES:
                if self._closed:
                    break
                self._writer.submit_history_batch(
                    category,
                    source_name=self._source.source_name,
                    from_day=from_day,
                    to_day=to_day,
                    rows=[],
                    final_status='RUNNING',
                    reason=f'正在同步（{mode}）',
                )
                try:
                    status, rows, reason = self._source.fetch_category(
                        category,
                        account_key=self.account_key,
                        provider=self.provider,
                        from_day=from_day,
                        to_day=to_day,
                    )
                    if status == 'COMPLETE' and not rows:
                        status = 'COMPLETE_EMPTY'
                except Exception as error:
                    status = 'FAILED'
                    rows = []
                    reason = f'{getattr(error, "code", type(error).__name__)}: {error}'
                self._writer.submit_history_batch(
                    category,
                    source_name=self._source.source_name,
                    from_day=from_day,
                    to_day=to_day,
                    rows=rows,
                    final_status=status,
                    reason=reason,
                )
                results[category] = {
                    'category': category,
                    'status': status,
                    'from_day': from_day,
                    'to_day': to_day,
                    'source_name': self._source.source_name,
                    'record_count': len(rows),
                    'reason': reason,
                }
        finally:
            with self._lock:
                self._last_results = results
                self._running = False
            if self._on_complete is not None:
                try:
                    self._on_complete(dict(results))
                except Exception:
                    pass

    def close(self, timeout: float = 2.0) -> None:
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
