"""Machine-local order provenance for one Standalone Owner. Broker fills remain authoritative."""

from __future__ import annotations

import os
import sqlite3
from hashlib import sha256
from contextlib import closing
from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path

from online_trader.errors import TraderError


class ManualOrderOrigins:
    def __init__(self, account_key: str, provider: str):
        self.scope = (account_key, provider)
        self._day: str | None = None
        self._orders: dict[str, tuple[str, str, str, str]] = {}
        self._exchange_ids: dict[str, str] = {}
        self.path: Path | None = None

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
        if day != self._day:
            self.path = path = self._path()
            records = {}
            aliases = {}
            if path.is_file():
                try:
                    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
                        rows = conn.execute(
                            'SELECT order_id, contract, direction, offset, origin, exchange_id FROM order_origins '
                            'WHERE account=? AND provider=? AND day=?', (*self.scope, day),
                        )
                        for key, contract, direction, offset, origin, exchange_id in rows:
                            records[key] = (contract, direction, offset, origin)
                            if exchange_id:
                                aliases[key] = exchange_id
                except sqlite3.Error as error:
                    raise TraderError('E_STORAGE', '本机委托来源读取失败，需重新核对') from error
            self._day, self._orders = day, records
            self._exchange_ids = aliases
        return self._orders

    def match_orders(self, day: str, orders: Mapping) -> dict[str, tuple[str, str, str, str]]:
        records = self.orders(day)
        if not records:
            return {}
        matched = dict(records)
        updates = []
        by_exchange = {}
        for key, exchange in self._exchange_ids.items():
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
            try:
                with closing(sqlite3.connect(self.path)) as conn, conn:
                    conn.executemany('UPDATE order_origins SET exchange_id=? WHERE account=? AND provider=? '
                                     'AND day=? AND order_id=?', updates)
            except sqlite3.Error as error:
                raise TraderError('E_STORAGE', '人工来源柜台委托关联保存失败，等待重新核对') from error
            self._exchange_ids.update({row[-1]: row[0] for row in updates})
        return matched

    def record(self, *, day: str, order_id: str, contract: str, direction: str, offset: str,
               origin: str, command_id: str, child_id: str) -> None:
        records = self.orders(day)
        path = self.path
        cutoff = (date.fromisoformat(day) - timedelta(days=31)).isoformat()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute(
                    'CREATE TABLE IF NOT EXISTS order_origins (account TEXT, provider TEXT, day TEXT, '
                    'order_id TEXT, contract TEXT, direction TEXT, offset TEXT, origin TEXT, command_id TEXT, '
                    'child_id TEXT, exchange_id TEXT, PRIMARY KEY(account, provider, day, order_id))'
                )
                conn.execute('DELETE FROM order_origins WHERE account=? AND provider=? AND day<?', (*self.scope, cutoff))
                conn.execute('INSERT INTO order_origins VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)', (
                    *self.scope, day, order_id, contract, direction, offset, origin, command_id, child_id,
                ))
        except (OSError, sqlite3.Error) as error:
            raise TraderError('E_STORAGE', '本机委托来源写入失败，委托尚未发送') from error
        records[order_id] = (contract, direction, offset, origin)
