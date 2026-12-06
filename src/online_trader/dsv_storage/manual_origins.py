"""Machine-local order provenance for one Standalone Owner. Broker fills remain authoritative."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
from uuid import uuid4

from online_trader.errors import TraderError

_CREATE_TABLE_SQL = (
    'CREATE TABLE IF NOT EXISTS order_origins (account TEXT, provider TEXT, day TEXT, '
    'order_id TEXT, contract TEXT, direction TEXT, offset TEXT, origin TEXT, command_id TEXT, '
    'child_id TEXT, exchange_id TEXT, PRIMARY KEY(account, provider, day, order_id))'
)
_BACKOFF_SECONDS = (1.0, 2.0, 5.0, 10.0, 15.0)
_SQLITE_BUSY_CODES = frozenset({
    code for code in (getattr(sqlite3, 'SQLITE_BUSY', None), getattr(sqlite3, 'SQLITE_LOCKED', None))
    if code is not None
})
_SQLITE_CORRUPT_CODES = frozenset({
    code for code in (
        getattr(sqlite3, 'SQLITE_CORRUPT', None),
        getattr(sqlite3, 'SQLITE_NOTADB', None),
        getattr(sqlite3, 'SQLITE_FORMAT', None),
    )
    if code is not None
})


def _is_lock_error(error: sqlite3.Error) -> bool:
    code = getattr(error, 'sqlite_errorcode', None)
    if code in _SQLITE_BUSY_CODES:
        return True
    text = str(error).lower()
    return any(token in text for token in ('database is locked', 'database table is locked', 'database is busy', 'locked', 'busy'))


def _is_corruption_error(error: sqlite3.Error) -> bool:
    if _is_lock_error(error):
        return False
    code = getattr(error, 'sqlite_errorcode', None)
    if code in _SQLITE_CORRUPT_CODES:
        return True
    text = str(error).lower()
    return isinstance(error, sqlite3.DatabaseError) and any(
        token in text
        for token in (
            'file is not a database',
            'not a database',
            'malformed',
            'corrupt',
            'no such table',
            'no such column',
            'database schema',
        )
    )


class ManualOrderOrigins:
    def __init__(self, account_key: str, provider: str, *, monotonic: Callable[[], float] | None = None):
        self.scope = (account_key, provider)
        self._mono = monotonic if monotonic is not None else time.monotonic
        self._day: str | None = None
        self._orders: dict[str, tuple[str, str, str, str]] = {}
        self._exchange_ids: dict[str, str] = {}
        self._trusted_records: dict[str, dict[str, tuple[str, str, str, str]]] = {}
        self.path: Path | None = None
        self._degraded_day: str | None = None
        self._failure_streak: int = 0
        self._retry_after_mono: float | None = None
        self._health: dict[str, Any] = {
            'state': 'HEALTHY',
            'error_kind': None,
            'reason': None,
            'quarantine_path': None,
            'recovered_from_corruption': False,
            'alias_write_failed': False,
            'alias_error': None,
            'failure_streak': 0,
            'retry_after_mono': None,
        }

    @property
    def health(self) -> dict[str, Any]:
        return dict(self._health)

    @property
    def is_degraded(self) -> bool:
        return self._health['state'] in {'DEGRADED_LOCKED', 'DEGRADED_UNAVAILABLE'}

    def retry_due(self) -> bool:
        return self._retry_after_mono is not None and self._mono() >= self._retry_after_mono

    def _record_degraded(self, day: str, *, state: str, error_kind: str, reason: str) -> None:
        self._degraded_day = day
        self._failure_streak += 1
        delay = _BACKOFF_SECONDS[min(self._failure_streak - 1, len(_BACKOFF_SECONDS) - 1)]
        retry_at = self._mono() + delay
        self._retry_after_mono = retry_at
        self._health.update(
            state=state,
            error_kind=error_kind,
            reason=reason[:200],
            failure_streak=self._failure_streak,
            retry_after_mono=retry_at,
        )

    def _record_healthy(self, *, quarantine_path: str | None = None, recovered_corrupt: bool = False) -> None:
        self._degraded_day = None
        self._failure_streak = 0
        self._retry_after_mono = None
        self._health.update(
            state='HEALTHY',
            error_kind='CORRUPT' if recovered_corrupt else None,
            reason=None,
            failure_streak=0,
            retry_after_mono=None,
        )
        if quarantine_path is not None:
            self._health['quarantine_path'] = quarantine_path
        if recovered_corrupt:
            self._health['recovered_from_corruption'] = True

    @staticmethod
    def _quarantine_and_recreate(path: Path) -> Path:
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        token = uuid4().hex[:8]
        quarantine_path = path.with_name(f'{path.name}.corrupt.{stamp}.{token}')
        path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, quarantine_path)
        for suffix in ('-wal', '-shm', '-journal'):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists():
                sidecar_dest = path.with_name(f'{quarantine_path.name}{suffix}')
                try:
                    os.replace(sidecar, sidecar_dest)
                except OSError:
                    # Best-effort sidecar isolation; primary corrupted file is already quarantined.
                    continue
        tmp_path = path.with_name(f'.{path.name}.new.{token}')
        try:
            with closing(sqlite3.connect(tmp_path, timeout=0.05)) as conn, conn:
                conn.execute(_CREATE_TABLE_SQL)
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    # Leave leftover temp file cleanup to OS if unlinking is transiently denied.
                    pass
        return quarantine_path

    @staticmethod
    def _path() -> Path:
        base = os.environ.get('LOCALAPPDATA')
        if not base:
            raise TraderError('E_STORAGE', '无法定位本机人工委托来源目录')
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography',
                                access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                machine_id = winreg.QueryValueEx(key, 'MachineGuid')[0]
        except OSError as error:
            raise TraderError('E_STORAGE', '无法核对本机人工来源身份') from error
        suffix = sha256(machine_id.encode('utf-8')).hexdigest()[:24]
        return Path(base) / 'OnlineTrader' / f'manual-origins-v1-{suffix}.db'

    def orders(self, day: str) -> dict[str, tuple[str, str, str, str]]:
        if day == self._day and not self.is_degraded:
            return self._orders
        if (
            self.is_degraded
            and self._degraded_day == day
            and self._retry_after_mono is not None
            and self._mono() < self._retry_after_mono
        ):
            return dict(self._trusted_records.get(day, {}))
        try:
            self.path = path = self._path()
        except (TraderError, OSError) as error:
            self.path = None
            self._record_degraded(day, state='DEGRADED_UNAVAILABLE', error_kind='UNAVAILABLE', reason=str(error))
            return dict(self._trusted_records.get(day, {}))
        records: dict[str, tuple[str, str, str, str]] = {}
        aliases: dict[str, str] = {}
        recovered_corrupt = False
        quarantine_path: str | None = None
        if path.is_file():
            try:
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as conn:
                    rows = conn.execute(
                        'SELECT order_id, contract, direction, offset, origin, exchange_id FROM order_origins '
                        'WHERE account=? AND provider=? AND day=?', (*self.scope, day),
                    )
                    for key, contract, direction, offset, origin, exchange_id in rows:
                        records[key] = (contract, direction, offset, origin)
                        if exchange_id:
                            aliases[key] = exchange_id
            except sqlite3.Error as error:
                if _is_lock_error(error):
                    self._record_degraded(day, state='DEGRADED_LOCKED', error_kind='LOCKED', reason=str(error))
                    return dict(self._trusted_records.get(day, {}))
                if _is_corruption_error(error):
                    try:
                        quarantined = self._quarantine_and_recreate(path)
                    except (OSError, sqlite3.Error) as recover_error:
                        self._record_degraded(
                            day,
                            state='DEGRADED_UNAVAILABLE',
                            error_kind='CORRUPT_RECOVERY_FAILED',
                            reason=f'{error}; recovery={recover_error}',
                        )
                        return dict(self._trusted_records.get(day, {}))
                    recovered_corrupt = True
                    quarantine_path = str(quarantined)
                    records = {}
                    aliases = {}
                else:
                    self._record_degraded(day, state='DEGRADED_UNAVAILABLE', error_kind='SQLITE_ERROR', reason=str(error))
                    return dict(self._trusted_records.get(day, {}))
            except OSError as error:
                self._record_degraded(day, state='DEGRADED_UNAVAILABLE', error_kind='OS_ERROR', reason=str(error))
                return dict(self._trusted_records.get(day, {}))
        trusted = self._trusted_records.setdefault(day, {})
        for key, value in records.items():
            trusted[key] = value
        merged = dict(trusted)
        self._day = day
        self._orders = merged
        self._exchange_ids = aliases
        self._record_healthy(quarantine_path=quarantine_path, recovered_corrupt=recovered_corrupt)
        return self._orders

    def match_orders(self, day: str, orders: Mapping) -> dict[str, tuple[str, str, str, str]]:
        records = self.orders(day)
        if not records:
            return {}
        matched = dict(records)
        updates = []
        by_exchange = {}
        for key, exchange in self._exchange_ids.items():
            if key not in records:
                continue
            contract, direction, offset, _ = records[key]
            identity = (contract, direction, offset, exchange)
            by_exchange[identity] = None if identity in by_exchange else records[key]
        for key, order in orders.items():
            exchange = getattr(order, 'exchange_order_id', '')
            if not exchange:
                continue
            binding = (f'{order.exchange_id}.{order.instrument_id}', order.direction, order.offset)
            if key in records and (records[key][:3] != binding or
                                   self._exchange_ids.get(key, exchange) != exchange):
                matched.pop(key, None)
                continue
            if key in records and key not in self._exchange_ids:
                updates.append((exchange, *self.scope, day, key))
            elif key not in records and (origin := by_exchange.get((*binding, exchange))):
                matched[key] = origin
        if updates:
            self._exchange_ids.update({row[-1]: row[0] for row in updates})
            if self.path is not None and not self.is_degraded:
                try:
                    with closing(sqlite3.connect(self.path, timeout=0.05)) as conn, conn:
                        conn.executemany('UPDATE order_origins SET exchange_id=? WHERE account=? AND provider=? '
                                         'AND day=? AND order_id=?', updates)
                    self._health['alias_write_failed'] = False
                    self._health['alias_error'] = None
                except (OSError, sqlite3.Error) as error:
                    self._health['alias_write_failed'] = True
                    self._health['alias_error'] = f'{type(error).__name__}: {error}'[:200]
                    if isinstance(error, sqlite3.Error) and _is_corruption_error(error):
                        try:
                            quarantined = self._quarantine_and_recreate(self.path)
                            self._health['quarantine_path'] = str(quarantined)
                            self._health['recovered_from_corruption'] = True
                        except (OSError, sqlite3.Error):
                            self._record_degraded(
                                day,
                                state='DEGRADED_UNAVAILABLE',
                                error_kind='ALIAS_CORRUPT_RECOVERY_FAILED',
                                reason=str(error),
                            )
        return matched

    def ensure_writable(self, day: str) -> Path:
        """Verify provenance DB can be written before accepting a local MANUAL_OPEN."""
        try:
            path = self._path()
        except (TraderError, OSError) as error:
            self.path = None
            self._record_degraded(day, state='DEGRADED_UNAVAILABLE', error_kind='UNAVAILABLE', reason=str(error))
            raise TraderError('E_STORAGE', '本机委托来源存储不可用，已拒绝人工开仓') from error
        self.path = path
        if path.is_file():
            self.orders(day)
            if self.is_degraded:
                raise TraderError('E_STORAGE', '本机委托来源存储暂不可用，已拒绝人工开仓')
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path, timeout=0.05)) as conn, conn:
                conn.execute(_CREATE_TABLE_SQL)
        except sqlite3.Error as error:
            if _is_corruption_error(error) and path.is_file():
                try:
                    quarantined = self._quarantine_and_recreate(path)
                    self._record_healthy(quarantine_path=str(quarantined), recovered_corrupt=True)
                    return path
                except (OSError, sqlite3.Error) as recover_error:
                    self._record_degraded(day, state='DEGRADED_UNAVAILABLE', error_kind='CORRUPT_RECOVERY_FAILED', reason=str(recover_error))
                    raise TraderError('E_STORAGE', '本机委托来源存储修复失败，已拒绝人工开仓') from recover_error
            state_name = 'DEGRADED_LOCKED' if _is_lock_error(error) else 'DEGRADED_UNAVAILABLE'
            err_kind = 'LOCKED' if _is_lock_error(error) else 'SQLITE_ERROR'
            self._record_degraded(day, state=state_name, error_kind=err_kind, reason=str(error))
            raise TraderError('E_STORAGE', '本机委托来源存储写入校验失败，已拒绝人工开仓') from error
        except OSError as error:
            self._record_degraded(day, state='DEGRADED_UNAVAILABLE', error_kind='OS_ERROR', reason=str(error))
            raise TraderError('E_STORAGE', '本机委托来源目录不可写，已拒绝人工开仓') from error
        return path

    def record(self, *, day: str, order_id: str, contract: str, direction: str, offset: str,
               origin: str, command_id: str, child_id: str) -> None:
        try:
            path = self._path()
        except (TraderError, OSError) as error:
            self.path = None
            self._record_degraded(day, state='DEGRADED_UNAVAILABLE', error_kind='UNAVAILABLE', reason=str(error))
            raise TraderError('E_STORAGE', '本机委托来源写入失败，委托尚未发送') from error
        self.path = path
        cutoff = (date.fromisoformat(day) - timedelta(days=31)).isoformat()

        def _write_once() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path, timeout=0.05)) as conn, conn:
                conn.execute(_CREATE_TABLE_SQL)
                conn.execute('DELETE FROM order_origins WHERE account=? AND provider=? AND day<?', (*self.scope, cutoff))
                conn.execute('INSERT OR REPLACE INTO order_origins VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)', (
                    *self.scope, day, order_id, contract, direction, offset, origin, command_id, child_id,
                ))

        try:
            _write_once()
        except sqlite3.Error as error:
            if _is_corruption_error(error) and path.is_file():
                try:
                    quarantined = self._quarantine_and_recreate(path)
                    _write_once()
                    self._record_healthy(quarantine_path=str(quarantined), recovered_corrupt=True)
                except (OSError, sqlite3.Error) as recover_error:
                    self._record_degraded(day, state='DEGRADED_UNAVAILABLE', error_kind='CORRUPT_RECOVERY_FAILED', reason=str(recover_error))
                    raise TraderError('E_STORAGE', '本机委托来源写入失败，委托尚未发送') from recover_error
            else:
                state_name = 'DEGRADED_LOCKED' if _is_lock_error(error) else 'DEGRADED_UNAVAILABLE'
                err_kind = 'LOCKED' if _is_lock_error(error) else 'SQLITE_ERROR'
                self._record_degraded(day, state=state_name, error_kind=err_kind, reason=str(error))
                raise TraderError('E_STORAGE', '本机委托来源写入失败，委托尚未发送') from error
        except OSError as error:
            self._record_degraded(day, state='DEGRADED_UNAVAILABLE', error_kind='OS_ERROR', reason=str(error))
            raise TraderError('E_STORAGE', '本机委托来源写入失败，委托尚未发送') from error
        else:
            if not self.is_degraded or self._degraded_day == day:
                self._record_healthy()
        entry = (contract, direction, offset, origin)
        self._trusted_records.setdefault(day, {})[order_id] = entry
        if self._day == day:
            self._orders[order_id] = entry
        elif self._day is None:
            self._day = day
            self._orders = dict(self._trusted_records[day])
