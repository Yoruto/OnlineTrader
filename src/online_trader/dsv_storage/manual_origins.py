"""Minimal machine-local SQLite manual order provenance (M04).

Broker fills remain authoritative. Prior-boot records are loaded at most once
per trading day so mid-boot DB failures never flip attribution; mid-boot manual
orders are tracked in memory immediately and written to SQLite best-effort
without ever blocking trading.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import logging
import os
from pathlib import Path
import socket
import sqlite3
from uuid import uuid4

_LOGGER = logging.getLogger(__name__)

_CREATE_TABLE_SQL = (
    'CREATE TABLE IF NOT EXISTS order_origins (account TEXT, provider TEXT, day TEXT, '
    'order_id TEXT, contract TEXT, direction TEXT, offset TEXT, origin TEXT, command_id TEXT, '
    'child_id TEXT, exchange_id TEXT, PRIMARY KEY(account, provider, day, order_id))'
)


def _is_corruption_error(error: sqlite3.Error) -> bool:
    code = getattr(error, 'sqlite_errorcode', None)
    corrupt_codes = {
        c for c in (
            getattr(sqlite3, 'SQLITE_CORRUPT', None),
            getattr(sqlite3, 'SQLITE_NOTADB', None),
            getattr(sqlite3, 'SQLITE_FORMAT', None),
        )
        if c is not None
    }
    if code in corrupt_codes:
        return True
    text = str(error).lower()
    return isinstance(error, sqlite3.DatabaseError) and any(
        token in text
        for token in ('file is not a database', 'not a database', 'malformed', 'corrupt', 'no such table', 'no such column')
    )


class ManualOrderOrigins:
    """Keep one lightweight SQLite table for same-day manual order provenance."""

    def __init__(self, account_key: str, provider: str):
        self.scope = (account_key, provider)
        self._loaded_day: str | None = None
        self._orders: dict[str, tuple[str, str, str, str]] = {}
        self._exchange_ids: dict[str, str] = {}
        self.path: Path | None = None

    @staticmethod
    def _path() -> Path | None:
        base = os.environ.get('LOCALAPPDATA')
        if not base:
            return None
        machine_id = None
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r'SOFTWARE\Microsoft\Cryptography',
                access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                machine_id = str(winreg.QueryValueEx(key, 'MachineGuid')[0])
        except Exception:
            machine_id = socket.gethostname() or 'local'
        suffix = sha256(machine_id.encode('utf-8')).hexdigest()[:24]
        return Path(base) / 'OnlineTrader' / f'manual-origins-v1-{suffix}.db'

    @staticmethod
    def _quarantine_corrupt(path: Path) -> None:
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        quarantine = path.with_name(f'{path.name}.corrupt.{stamp}.{uuid4().hex[:8]}')
        path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, quarantine)
        for suffix in ('-wal', '-shm', '-journal'):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists():
                try:
                    os.replace(sidecar, path.with_name(f'{quarantine.name}{suffix}'))
                except OSError:
                    continue

    def orders(self, day: str) -> dict[str, tuple[str, str, str, str]]:
        """Load prior-boot records at most once per trading day; never flip attribution mid-boot."""
        if day == self._loaded_day:
            return self._orders
        self._loaded_day = day
        self._orders = {}
        self._exchange_ids = {}
        try:
            self.path = path = self._path()
        except Exception as error:
            _LOGGER.warning('Manual origins path unavailable: %s', error)
            self.path = None
            return self._orders
        if path is None or not path.is_file():
            return self._orders
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as conn:
                rows = conn.execute(
                    'SELECT order_id, contract, direction, offset, origin, exchange_id FROM order_origins '
                    'WHERE account=? AND provider=? AND day=?',
                    (*self.scope, day),
                )
                for key, contract, direction, offset, origin, exchange_id in rows:
                    self._orders[key] = (contract, direction, offset, origin)
                    if exchange_id:
                        self._exchange_ids[key] = exchange_id
        except sqlite3.Error as error:
            _LOGGER.warning('Manual origins read degraded for %s (non-blocking): %s', day, error)
            if _is_corruption_error(error):
                try:
                    self._quarantine_corrupt(path)
                except OSError as move_err:
                    _LOGGER.warning('Manual origins corrupt file quarantine failed: %s', move_err)
        except OSError as error:
            _LOGGER.warning('Manual origins read OS error for %s (non-blocking): %s', day, error)
        return self._orders

    def match_orders(self, day: str, orders: Mapping) -> dict[str, tuple[str, str, str, str]]:
        records = self.orders(day)
        if not records:
            return {}
        matched = dict(records)
        updates = []
        by_exchange: dict[tuple[str, str, str, str], tuple[str, str, str, str] | None] = {}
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
            if key in records and (records[key][:3] != binding or self._exchange_ids.get(key, exchange) != exchange):
                matched.pop(key, None)
                continue
            if key in records and key not in self._exchange_ids:
                updates.append((exchange, *self.scope, day, key))
            elif key not in records and (origin := by_exchange.get((*binding, exchange))):
                matched[key] = origin
        if updates:
            self._exchange_ids.update({row[-1]: row[0] for row in updates})
            if self.path is not None:
                try:
                    with closing(sqlite3.connect(self.path, timeout=0.05)) as conn, conn:
                        conn.executemany(
                            'UPDATE order_origins SET exchange_id=? WHERE account=? AND provider=? '
                            'AND day=? AND order_id=?',
                            updates,
                        )
                except (OSError, sqlite3.Error) as error:
                    _LOGGER.warning('Manual origins alias update failed (non-blocking): %s', error)
        return matched

    def record(
        self,
        *,
        day: str,
        order_id: str,
        contract: str,
        direction: str,
        offset: str,
        origin: str,
        command_id: str,
        child_id: str,
    ) -> None:
        """Record manual provenance in memory immediately and persist best-effort to SQLite."""
        if self._loaded_day != day:
            self.orders(day)
        entry = (contract, direction, offset, origin)
        self._orders[order_id] = entry
        try:
            path = self._path()
        except Exception as error:
            _LOGGER.warning('Manual origins path unavailable on write (non-blocking): %s', error)
            return
        self.path = path
        if path is None:
            return
        cutoff = (date.fromisoformat(day) - timedelta(days=31)).isoformat()

        def _write_once() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path, timeout=0.05)) as conn, conn:
                conn.execute(_CREATE_TABLE_SQL)
                conn.execute(
                    'DELETE FROM order_origins WHERE account=? AND provider=? AND day<?',
                    (*self.scope, cutoff),
                )
                conn.execute(
                    'INSERT OR REPLACE INTO order_origins VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)',
                    (*self.scope, day, order_id, contract, direction, offset, origin, command_id, child_id),
                )

        try:
            _write_once()
        except sqlite3.Error as error:
            if _is_corruption_error(error) and path.is_file():
                try:
                    self._quarantine_corrupt(path)
                    _write_once()
                    return
                except (OSError, sqlite3.Error) as recover_error:
                    _LOGGER.warning('Manual origins recovery write failed (non-blocking): %s', recover_error)
                    return
            _LOGGER.warning('Manual origins write failed (non-blocking): %s', error)
        except OSError as error:
            _LOGGER.warning('Manual origins OS write error (non-blocking): %s', error)
