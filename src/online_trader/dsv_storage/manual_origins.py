"""Minimal machine-local SQLite manual order provenance (PR-5).

Broker fills remain authoritative. Only orders explicitly recorded by this local
instance on the current trading day are recognized as local manual origins via
exact native order ID match; anything unproven is treated as non-manual.
In-memory registration happens first; SQLite uses WAL + synchronous=NORMAL with
lightweight corrupt-file rename-aside self-recovery so persistence never blocks
trading or leaves the user in an unrecoverable dead-end.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import logging
import os
from pathlib import Path
import queue
import socket
import sqlite3
import threading
import time
from uuid import uuid4

_LOGGER = logging.getLogger(__name__)
_WARN_INTERVAL_SECONDS = 60.0
_WRITE_QUEUE_MAXSIZE = 256

# Retain existing nullable columns (command_id, child_id, exchange_id) for zero-migration
# compatibility with existing same-day databases; new code neither reads nor relies on them.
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
    """Keep one lightweight WAL SQLite table for same-day exact-ID manual order provenance."""

    def __init__(
        self,
        account_key: str,
        provider: str,
        *,
        on_degraded: Callable[[dict[str, str]], None] | None = None,
    ):
        self.scope = (account_key, provider)
        self._loaded_day: str | None = None
        self._orders: dict[str, tuple[str, str, str, str]] = {}
        self.path: Path | None = None
        self._last_warn_mono: float = 0.0
        self._on_degraded = on_degraded
        self._write_queue: queue.Queue[tuple[Path, str, str, str, str, str, str, str] | threading.Event | None] = (
            queue.Queue(maxsize=_WRITE_QUEUE_MAXSIZE)
        )
        self._writer_lock = threading.Lock()
        self._writer_thread: threading.Thread | None = None
        self._closed = False

    def _warn_throttled(self, message: str, *args) -> None:
        now = time.monotonic()
        if self._last_warn_mono == 0.0 or now - self._last_warn_mono >= _WARN_INTERVAL_SECONDS:
            self._last_warn_mono = now
            _LOGGER.warning(message, *args)

    def _report_degraded(
        self,
        *,
        contract_id: str,
        child_order_id: str,
        origin: str,
        reason: str,
    ) -> None:
        callback = self._on_degraded
        if callback is None:
            return
        try:
            callback({
                'contract_id': contract_id,
                'child_order_id': child_order_id,
                'origin': origin,
                'reason': reason,
            })
        except Exception:
            pass

    def _ensure_writer(self) -> None:
        with self._writer_lock:
            if self._closed or (self._writer_thread is not None and self._writer_thread.is_alive()):
                return
            thread = threading.Thread(target=self._writer_loop, name='ManualOrderOriginsWriter', daemon=True)
            self._writer_thread = thread
            thread.start()

    def _persist_item(
        self,
        path: Path,
        day: str,
        order_id: str,
        contract: str,
        direction: str,
        offset: str,
        origin: str,
        child_id: str,
    ) -> None:
        def _write_once() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path, timeout=0.5)) as conn:
                conn.execute('PRAGMA busy_timeout=500')
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('PRAGMA synchronous=NORMAL')
                with conn:
                    conn.execute(_CREATE_TABLE_SQL)
                    # Retain only current trading day for this account/provider.
                    conn.execute(
                        'DELETE FROM order_origins WHERE account=? AND provider=? AND day<?',
                        (*self.scope, day),
                    )
                    conn.execute(
                        'INSERT OR REPLACE INTO order_origins VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)',
                        (*self.scope, day, order_id, contract, direction, offset, origin),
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
                    self._warn_throttled('Manual origins recovery write failed (non-blocking): %s', recover_error)
                    self._report_degraded(
                        contract_id=contract, child_order_id=child_id, origin=origin, reason=str(recover_error),
                    )
                    return
            self._warn_throttled('Manual origins write failed (non-blocking): %s', error)
            self._report_degraded(contract_id=contract, child_order_id=child_id, origin=origin, reason=str(error))
        except OSError as error:
            self._warn_throttled('Manual origins OS write error (non-blocking): %s', error)
            self._report_degraded(contract_id=contract, child_order_id=child_id, origin=origin, reason=str(error))

    def _writer_loop(self) -> None:
        while True:
            item = self._write_queue.get()
            try:
                if item is None:
                    return
                if isinstance(item, threading.Event):
                    item.set()
                    continue
                self._persist_item(*item)
            finally:
                self._write_queue.task_done()

    def flush(self, timeout_seconds: float = 1.0) -> bool:
        """Wait up to ``timeout_seconds`` for already-enqueued writes to finish."""
        with self._writer_lock:
            thread = self._writer_thread
            if thread is None or not thread.is_alive():
                return True
        fence = threading.Event()
        try:
            self._write_queue.put(fence, timeout=max(0.01, timeout_seconds))
        except queue.Full:
            return False
        return fence.wait(timeout=max(0.01, timeout_seconds))

    def close(self, timeout_seconds: float = 1.0) -> None:
        """Stop the background writer thread cleanly within ``timeout_seconds``."""
        with self._writer_lock:
            self._closed = True
            thread = self._writer_thread
        if thread is None or not thread.is_alive():
            return
        try:
            self._write_queue.put_nowait(None)
        except queue.Full:
            try:
                self._write_queue.put(None, timeout=min(0.1, max(0.01, timeout_seconds)))
            except queue.Full:
                return
        thread.join(timeout=max(0.01, timeout_seconds))

    @staticmethod
    def _path() -> Path | None:
        base = os.environ.get('LOCALAPPDATA')
        if not base:
            return None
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
        """Move a corrupted SQLite file (and sidecars) aside so future writes self-recover."""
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
        """Load prior-boot records for ``day`` at most once per trading day; never flip attribution mid-boot."""
        if day == self._loaded_day:
            return self._orders
        self._loaded_day = day
        self._orders = {}
        try:
            self.path = path = self._path()
        except Exception as error:
            self._warn_throttled('Manual origins path unavailable (non-blocking): %s', error)
            self.path = None
            return self._orders
        if path is None or not path.is_file():
            return self._orders
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as conn:
                rows = conn.execute(
                    'SELECT order_id, contract, direction, offset, origin FROM order_origins '
                    'WHERE account=? AND provider=? AND day=?',
                    (*self.scope, day),
                )
                for key, contract, direction, offset, origin in rows:
                    self._orders[key] = (contract, direction, offset, origin)
        except sqlite3.Error as error:
            self._warn_throttled('Manual origins read degraded for %s (non-blocking): %s', day, error)
            if _is_corruption_error(error):
                try:
                    self._quarantine_corrupt(path)
                except OSError as move_err:
                    self._warn_throttled('Manual origins corrupt file quarantine failed: %s', move_err)
        except OSError as error:
            self._warn_throttled('Manual origins read OS error for %s (non-blocking): %s', day, error)
        return self._orders

    def match_orders(self, day: str, orders: Mapping) -> dict[str, tuple[str, str, str, str]]:
        """Match broker orders strictly by exact native order ID (no exchange_order_id alias guessing)."""
        records = self.orders(day)
        if not records:
            return {}
        matched = dict(records)
        for key, order in orders.items():
            if key not in records:
                continue
            binding = (f'{order.exchange_id}.{order.instrument_id}', order.direction, order.offset)
            if records[key][:3] != binding:
                matched.pop(key, None)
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
        command_id: str = '',
        child_id: str = '',
    ) -> None:
        """Record manual provenance in memory immediately and enqueue best-effort async persistence."""
        del command_id
        if self._loaded_day != day:
            self.orders(day)
        self._orders[order_id] = (contract, direction, offset, origin)
        if self._closed:
            return
        try:
            path = self._path()
        except Exception as error:
            self._warn_throttled('Manual origins path unavailable on write (non-blocking): %s', error)
            self._report_degraded(contract_id=contract, child_order_id=child_id, origin=origin, reason=str(error))
            return
        self.path = path
        if path is None:
            return
        try:
            self._write_queue.put_nowait((path, day, order_id, contract, direction, offset, origin, child_id))
        except queue.Full:
            self._warn_throttled('Manual origins write queue full (non-blocking); keeping in-memory attribution only')
            self._report_degraded(
                contract_id=contract, child_order_id=child_id, origin=origin, reason='WRITE_QUEUE_FULL',
            )
            return
        self._ensure_writer()
