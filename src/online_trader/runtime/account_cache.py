"""Rebuildable broker-account history cache; never an execution authority."""

from collections import deque
from collections.abc import Sequence
from concurrent.futures import Future
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
from threading import Condition, Event, Thread

from online_trader.contracts.codec import canonical_bytes, content_hash, strict_loads
from online_trader.domain.values import identifier, sequence
from online_trader.errors import TraderError
from online_trader.runtime.suppressed import log_suppressed

_LOG = logging.getLogger(__name__)


SCHEMA = 'ONLINE_TRADER_BROKER_HISTORY/2'
DAY_SCHEMA = 'ONLINE_TRADER_ACCOUNT_DAY_HISTORY/1'
LIVE_TRADE_SYNC_SOURCE = 'LIVE_TRADE_SYNC'
SECTIONS = ('coverage', 'funds', 'positions', 'orders', 'trades', 'owned-trades')
HISTORY_SYNC_CATEGORIES = ('TRADES', 'POSITIONS', 'FUNDS')
HISTORY_SYNC_STATES = frozenset({'RUNNING', 'COMPLETE', 'COMPLETE_EMPTY', 'FAILED', 'UNAVAILABLE'})
_FILTERABLE = {'positions', 'orders', 'trades', 'owned-trades'}
_SECTION_JSON_PATHS = {}
_CURSOR = re.compile(r'(0|[1-9][0-9]{0,18})\.([0-9]{1,9})\.([a-f0-9]{64})\Z')
_FIELDS = {
    'funds': ('balance', 'pre_balance', 'available', 'margin', 'frozen_margin', 'close_profit',
              'position_profit', 'float_profit', 'commission', 'risk_ratio', 'deposit', 'withdraw'),
    'positions': ('contract_id', 'long', 'short'),
    'orders': ('order_id', 'contract_id', 'direction', 'offset', 'quantity', 'remaining', 'status', 'limit_price'),
    'trades': ('trade_id', 'order_id', 'contract_id', 'direction', 'offset', 'quantity', 'price', 'commission',
               'source_time_ns'),
}


def _utc_now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _open(path):
    connection = sqlite3.connect(Path(path), timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA busy_timeout=5000')
    return connection


def _open_readonly(path):
    target = Path(path).resolve()
    connection = sqlite3.connect(f'{target.as_uri()}?mode=ro', uri=True, timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA busy_timeout=5000')
    connection.execute('PRAGMA query_only=ON')
    return connection


_CORRUPT_SQLITE_MARKERS = ('malformed', 'not a database', 'corrupt', 'file is encrypted')


def _is_sqlite_corruption(error: BaseException) -> bool:
    if not isinstance(error, sqlite3.DatabaseError):
        return False
    if not isinstance(error, sqlite3.OperationalError):
        return True
    detail = str(error).casefold()
    return any(marker in detail for marker in _CORRUPT_SQLITE_MARKERS)


def quarantine_corrupt_cache(path: Path | str) -> Path | None:
    """Move a corrupted rebuildable cache file (and WAL/SHM sidecars) aside without deleting evidence."""
    target = Path(path).resolve()
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    quarantined: Path | None = None
    for suffix in ('', '-wal', '-shm'):
        candidate = target.with_name(target.name + suffix)
        if not candidate.exists():
            continue
        dest = target.with_name(f'{target.name}.corrupt-{stamp}{suffix}')
        candidate.replace(dest)
        if suffix == '':
            quarantined = dest
    return quarantined


def _initialize_cache_once(
    target: Path,
    account_key: str,
    provider: str,
    *,
    environment: str = 'ONLINE_SIM',
) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(_open(target)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=NORMAL')
        db.executescript('''
            CREATE TABLE IF NOT EXISTS broker_history_scope(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                schema_version TEXT NOT NULL,
                account_key TEXT NOT NULL,
                environment TEXT NOT NULL,
                provider TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            );
        ''')
        scope = db.execute('SELECT schema_version,account_key,environment,provider FROM broker_history_scope').fetchall()
        expected = (SCHEMA, account_key, environment, provider)
        if not scope:
            db.execute('INSERT INTO broker_history_scope VALUES(1,?,?,?,?,?)', (*expected, _utc_now()))
            db.commit()
        elif tuple(scope[0]) != expected:
            raise TraderError('E_SCOPE', 'The broker history cache belongs to another account or provider')
        else:
            db.commit()
        db.execute('BEGIN IMMEDIATE')
        for statement in _OFFICIAL_HISTORY_DDL:
            db.execute(statement)
        if _trade_commission_column(db) == 'NULL':
            db.execute('ALTER TABLE historical_trades ADD COLUMN commission REAL')
        db.commit()
    return target


# Official settlement history only (T-1 and earlier). The DB is bound to one account/provider
# by broker_history_scope, so account_key is not repeated in the keys. source_name is metadata
# and never part of a business key: one authoritative settlement source per account/day.
_OFFICIAL_HISTORY_DDL = (
    '''CREATE TABLE IF NOT EXISTS historical_trades(
        trading_day TEXT NOT NULL,
        contract_id TEXT NOT NULL,
        direction TEXT NOT NULL,
        offset TEXT NOT NULL,
        trade_id TEXT NOT NULL,
        source_name TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        observed_at_utc TEXT NOT NULL,
        commission REAL,
        PRIMARY KEY (trading_day, contract_id, direction, offset, trade_id)
    )''',
    '''CREATE TABLE IF NOT EXISTS historical_positions(
        trading_day TEXT NOT NULL,
        contract_id TEXT NOT NULL,
        source_name TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        observed_at_utc TEXT NOT NULL,
        PRIMARY KEY (trading_day, contract_id)
    )''',
    '''CREATE TABLE IF NOT EXISTS historical_funds(
        trading_day TEXT PRIMARY KEY,
        source_name TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        observed_at_utc TEXT NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS history_sync_status(
        trading_day TEXT NOT NULL,
        category TEXT NOT NULL,
        status TEXT NOT NULL,
        source_name TEXT,
        record_count INTEGER NOT NULL DEFAULT 0,
        reason TEXT,
        updated_at_utc TEXT NOT NULL,
        PRIMARY KEY (trading_day, category)
    )''',
)
_DIRECTIONS = frozenset({'BUY', 'SELL'})
_OFFSETS = frozenset({'OPEN', 'CLOSE', 'CLOSETODAY', 'CLOSEYESTERDAY'})


def _trade_key(row: dict) -> tuple[str, str, str, str, str] | None:
    """Full business key; contract_id must carry the exchange prefix (e.g. SHFE.rb2701)."""
    day, cid = row.get('trading_day'), row.get('contract_id')
    direction, offset, tid = row.get('direction'), row.get('offset'), row.get('trade_id')
    if (type(day) is not str or type(cid) is not str or '.' not in cid.strip('.')
            or direction not in _DIRECTIONS or offset not in _OFFSETS or type(tid) is not str or not tid):
        return None
    return day, cid, direction, offset, tid


def _position_key(row: dict) -> tuple[str, str] | None:
    day, cid = row.get('trading_day'), row.get('contract_id')
    if type(day) is not str or type(cid) is not str or '.' not in cid.strip('.'):
        return None
    return day, cid


def initialize_cache(
    path: Path | str,
    account_key: str,
    provider: str,
    *,
    environment: str = 'ONLINE_SIM',
    rebuild_on_corrupt: bool = True,
    quarantine_record: list[Path] | None = None,
) -> Path:
    target = Path(path).resolve()
    try:
        return _initialize_cache_once(target, account_key, provider, environment=environment)
    except sqlite3.DatabaseError as error:
        if not rebuild_on_corrupt or not _is_sqlite_corruption(error):
            raise
        quarantined = quarantine_corrupt_cache(target)
        if quarantined is not None and quarantine_record is not None:
            quarantine_record.append(quarantined)
        return _initialize_cache_once(target, account_key, provider, environment=environment)


def _loads_cached_section(raw, expected_type):
    if type(raw) is not str:
        raise TraderError('E_SCHEMA', 'Malformed cached historical settlement section')
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        raise TraderError('E_SCHEMA', 'Malformed cached historical settlement section') from error
    if type(value) is not expected_type:
        raise TraderError('E_SCHEMA', 'Malformed cached historical settlement section')
    return value


class BrokerHistoryWriter:
    """Single-writer background thread for official ended-day settlement history."""

    def __init__(self, path, account_key, provider, *, on_error=None):
        quarantined: list[Path] = []
        self.path = initialize_cache(path, account_key, provider, quarantine_record=quarantined)
        self.account_key = account_key
        self.provider = provider
        self.on_error = on_error
        self.rebuilt_from_corrupt: Path | None = quarantined[0] if quarantined else None
        if self.rebuilt_from_corrupt is not None and on_error is not None:
            try:
                on_error(
                    TraderError(
                        'E_STORAGE',
                        f'检测到历史缓存损坏，已隔离至 {self.rebuilt_from_corrupt.name} 并自动重建。',
                    )
                )
            except Exception as callback_error:
                log_suppressed(_LOG, 'account_cache.on_corrupt_rebuild_callback', callback_error)
        self._closed = Event()
        self.close_completed = None
        self._cond = Condition()
        self._history_batches = deque(maxlen=128)
        self._stop_requested = False
        self.thread = Thread(target=self._run, name='broker-history-cache', daemon=True)
        self.thread.start()

    def submit_day_results(
        self,
        trading_day: str,
        *,
        source_name: str,
        results: dict[str, tuple[str, list[dict], str | None]],
        result_future: Future[bool] | None = None,
    ) -> bool:
        """Enqueue one ended trading day's official settlement results (per category) to the sole writer."""
        try:
            _day(trading_day)
        except TraderError:
            raise TraderError('E_SCHEMA', 'Invalid historical sync trading day') from None
        for category, (status, _rows, _reason) in results.items():
            if category not in HISTORY_SYNC_CATEGORIES or status not in HISTORY_SYNC_STATES:
                raise TraderError('E_SCHEMA', 'Invalid historical sync category or state')
        if self._closed.is_set():
            if result_future is not None and not result_future.done():
                result_future.set_exception(TraderError('E_STORAGE', '历史缓存写线程已关闭，写入请求未提交。'))
            return False
        batch = {
            'trading_day': trading_day,
            'source_name': str(source_name or 'UNKNOWN'),
            'results': {cat: (st, list(rows or ()), reason) for cat, (st, rows, reason) in results.items()},
            'observed': _utc_now(),
            'future': result_future,
        }
        with self._cond:
            if self._closed.is_set() or self._stop_requested:
                if result_future is not None and not result_future.done():
                    result_future.set_exception(TraderError('E_STORAGE', '历史缓存写线程已关闭，写入请求未提交。'))
                return False
            if self._history_batches.maxlen is not None and len(self._history_batches) >= self._history_batches.maxlen:
                evicted = self._history_batches.popleft()
                evicted_future = evicted.get('future')
                if evicted_future is not None and not evicted_future.done():
                    evicted_future.set_exception(TraderError('E_STORAGE', '历史缓存写队列已满，旧批次被丢弃。'))
            self._history_batches.append(batch)
            self._cond.notify_all()
        return True

    def _write_history_batch(self, batch: dict) -> None:
        day = batch['trading_day']
        source_name = batch['source_name']
        observed = batch['observed']
        with closing(_open(self.path)) as db:
            db.execute('PRAGMA synchronous=NORMAL')
            for category, (status, rows, reason) in batch['results'].items():
                rows = [row for row in rows if type(row) is dict and row.get('trading_day') == day]
                if status == 'COMPLETE':
                    key_fn = _trade_key if category == 'TRADES' else _position_key if category == 'POSITIONS' else (
                        lambda row: (row['trading_day'],))
                    keyed = [(key_fn(row), row) for row in rows]
                    if any(key is None for key, _ in keyed):
                        # Never cache an official row without its full business key; keep the last good cache.
                        status, reason = 'FAILED', '结算单记录缺少交易所前缀、方向或开平，已保留上次成功缓存。'
                    else:
                        if not keyed:
                            status = 'COMPLETE_EMPTY'
                        table = {'TRADES': 'historical_trades', 'POSITIONS': 'historical_positions',
                                 'FUNDS': 'historical_funds'}[category]
                        # The official statement for this day replaces the cached one atomically.
                        db.execute(f'DELETE FROM {table} WHERE trading_day=?', (day,))
                        for key, row in keyed:
                            fee = row.get('commission')
                            if category == 'TRADES' and type(fee) is float:
                                payload = {field: value for field, value in row.items() if field != 'commission'}
                            else:
                                payload = row
                            values = (*key, source_name, canonical_bytes(payload).decode('utf-8'), observed)
                            if category == 'TRADES':
                                db.execute(
                                    'INSERT OR REPLACE INTO historical_trades '
                                    '(trading_day, contract_id, direction, offset, trade_id, source_name, payload_json, '
                                    'observed_at_utc, commission) VALUES(?,?,?,?,?,?,?,?,?)',
                                    (*values, fee),
                                )
                            else:
                                placeholders = ','.join('?' for _ in values)
                                db.execute(f'INSERT OR REPLACE INTO {table} VALUES({placeholders})', values)
                count = len(rows) if status in {'COMPLETE', 'COMPLETE_EMPTY'} else 0
                db.execute(
                    '''INSERT INTO history_sync_status
                       (trading_day, category, status, source_name, record_count, reason, updated_at_utc)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(trading_day, category) DO UPDATE SET
                           status=excluded.status,
                           source_name=excluded.source_name,
                           record_count=excluded.record_count,
                           reason=excluded.reason,
                           updated_at_utc=excluded.updated_at_utc''',
                    (day, category, status, source_name, count, reason, observed),
                )
            db.commit()

    def submit_live_trades(
        self,
        trading_day: str,
        trades: Sequence[dict],
        *,
        source_name: str = LIVE_TRADE_SYNC_SOURCE,
        result_future: Future[int] | None = None,
    ) -> bool:
        """Enqueue confirmed intraday trades for local cache persistence without overwriting official settlement."""
        try:
            _day(trading_day)
        except TraderError:
            raise TraderError('E_SCHEMA', 'Invalid live trade sync trading day') from None
        if self._closed.is_set():
            if result_future is not None and not result_future.done():
                result_future.set_exception(TraderError('E_STORAGE', '历史缓存写线程已关闭，写入请求未提交。'))
            return False
        batch = {
            'kind': 'LIVE_TRADES',
            'trading_day': trading_day,
            'source_name': str(source_name or LIVE_TRADE_SYNC_SOURCE),
            'trades': [dict(row) for row in (trades or ()) if isinstance(row, dict)],
            'observed': _utc_now(),
            'future': result_future,
        }
        with self._cond:
            if self._closed.is_set() or self._stop_requested:
                if result_future is not None and not result_future.done():
                    result_future.set_exception(TraderError('E_STORAGE', '历史缓存写线程已关闭，写入请求未提交。'))
                return False
            if self._history_batches.maxlen is not None and len(self._history_batches) >= self._history_batches.maxlen:
                evicted = self._history_batches.popleft()
                evicted_future = evicted.get('future')
                if evicted_future is not None and not evicted_future.done():
                    evicted_future.set_exception(TraderError('E_STORAGE', '历史缓存写队列已满，旧批次被丢弃。'))
            self._history_batches.append(batch)
            self._cond.notify_all()
        return True

    def _write_live_trades_batch(self, batch: dict) -> int:
        day = batch['trading_day']
        source_name = batch['source_name']
        observed = batch['observed']
        rows = [row for row in batch['trades'] if type(row) is dict and row.get('trading_day') == day]
        keyed = [(key, row) for row in rows if (key := _trade_key(row)) is not None]
        if not keyed:
            return 0
        with closing(_open(self.path)) as db:
            db.execute('PRAGMA synchronous=NORMAL')
            settled = db.execute(
                'SELECT status, source_name FROM history_sync_status WHERE trading_day=? AND category=?',
                (day, 'TRADES'),
            ).fetchone()
            if (
                settled is not None
                and settled['status'] == 'COMPLETE'
                and settled['source_name'] != LIVE_TRADE_SYNC_SOURCE
            ):
                return 0
            written = 0
            for key, row in keyed:
                raw_fee = row.get('commission')
                fee_val: float | None = None
                if raw_fee is not None and type(raw_fee) is not bool:
                    try:
                        parsed_fee = float(raw_fee)
                        if math.isfinite(parsed_fee):
                            fee_val = parsed_fee
                    except (TypeError, ValueError):
                        fee_val = None
                payload = (
                    {field: value for field, value in row.items() if field != 'commission'}
                    if fee_val is not None else row
                )
                db.execute(
                    'INSERT OR REPLACE INTO historical_trades '
                    '(trading_day, contract_id, direction, offset, trade_id, source_name, payload_json, '
                    'observed_at_utc, commission) VALUES(?,?,?,?,?,?,?,?,?)',
                    (*key, source_name, canonical_bytes(payload).decode('utf-8'), observed, fee_val),
                )
                written += 1
            db.commit()
            return written

    def _run(self):
        while True:
            with self._cond:
                while not self._history_batches and not self._stop_requested:
                    self._cond.wait()
                if self._history_batches:
                    history_batch = self._history_batches.popleft()
                else:
                    return
            future = history_batch.get('future')
            try:
                if history_batch.get('kind') == 'LIVE_TRADES':
                    result_value: object = self._write_live_trades_batch(history_batch)
                else:
                    self._write_history_batch(history_batch)
                    result_value = True
            except Exception as error:
                if future is not None and not future.done():
                    future.set_exception(error)
                if _is_sqlite_corruption(error):
                    try:
                        quarantined = quarantine_corrupt_cache(self.path)
                        initialize_cache(self.path, self.account_key, self.provider, rebuild_on_corrupt=False)
                        self.rebuilt_from_corrupt = quarantined
                    except Exception as rebuild_error:
                        log_suppressed(_LOG, 'account_cache.corrupt_rebuild', rebuild_error)
                if self.on_error is not None:
                    try:
                        self.on_error(error)
                    except Exception as callback_error:
                        log_suppressed(_LOG, 'account_cache.history_batch_error_callback', callback_error)
            else:
                if future is not None and not future.done():
                    future.set_result(result_value)

    def close(self, timeout=3.0):
        self._closed.set()
        with self._cond:
            self._stop_requested = True
            self._cond.notify_all()
        self.thread.join(timeout=timeout)
        completed = not self.thread.is_alive()
        self.close_completed = completed
        return completed


def _scope(db, account_key):
    rows = db.execute('SELECT schema_version,account_key,environment,provider,created_at_utc FROM broker_history_scope').fetchall()
    if len(rows) != 1 or rows[0]['schema_version'] != SCHEMA or rows[0]['account_key'] != account_key:
        raise TraderError('E_SCOPE', 'History cache does not belong to the selected account')
    return rows[0]


def read_settlement_trades(path, account_key, *, from_day: str, to_day: str) -> dict:
    """Read cached official settlement trades and per-day TRADES sync status (read-only, T-1 and earlier)."""
    target = Path(path).resolve()
    if not target.is_file():
        return {'day_status': {}, 'trades': []}
    try:
        with closing(_open_readonly(target)) as db:
            _scope(db, account_key)
            tables = _existing_tables(db)
            day_status = {
                row['trading_day']: row['status']
                for row in _read_day_sync_rows(db, tables, from_day=from_day, to_day=to_day)
                if row['category'] == 'TRADES'
            }
            trades = []
            if 'historical_trades' in tables:
                for row in db.execute(
                    'SELECT trading_day, contract_id, direction, payload_json FROM historical_trades '
                    'WHERE trading_day BETWEEN ? AND ? AND source_name != ? ORDER BY trading_day, contract_id, trade_id',
                    (from_day, to_day, LIVE_TRADE_SYNC_SOURCE),
                ):
                    material = _loads_cached_section(row['payload_json'], dict)
                    trades.append({
                        'trading_day': row['trading_day'], 'contract_id': row['contract_id'],
                        'direction': row['direction'], 'quantity': material.get('quantity'),
                        'price': material.get('price'),
                    })
    except sqlite3.Error as error:
        raise TraderError('E_STORAGE', 'Cannot read the broker history cache') from error
    return {'day_status': day_status, 'trades': trades}


def recent_history(path, account_key, *, before=None, limit=5):
    """Legacy read-only endpoint retained until PR-4 removes ViewProcess; intraday snapshots are no longer cached."""
    if type(limit) is not int or not 1 <= limit <= 20:
        raise TraderError('E_SCHEMA', 'History page size must be between 1 and 20')
    if before is not None:
        sequence(before, positive=True)
    target = Path(path).resolve()
    if not target.is_file():
        return {'account_key': account_key, 'read_at_event_seq': '0', 'next_before': None,
                'coverage': 'NOT_SYNCHRONIZED', 'observations': []}
    try:
        with closing(_open_readonly(target)) as db:
            _scope(db, account_key)
    except sqlite3.Error:
        raise TraderError('E_STORAGE', 'Cannot read the broker history cache') from None
    return {'account_key': account_key, 'read_at_event_seq': '0', 'next_before': None,
            'coverage': 'OFFICIAL_SETTLEMENT_ONLY', 'observations': []}


def _day(value):
    try:
        if type(value) is str and date.fromisoformat(value).isoformat() == value:
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise TraderError('E_HISTORY_DATE', 'Use a calendar date in YYYY-MM-DD form')


def _trade_commission_column(db) -> str:
    # Read-only consumers can still open a cache before its writer has migrated it.
    columns = {row[1] for row in db.execute('PRAGMA table_info(historical_trades)')}
    return 'commission' if 'commission' in columns else 'NULL'


def _historical_trade_payload(row) -> dict:
    material = _loads_cached_section(row['payload_json'], dict)
    if row['stored_commission'] is not None:
        # Preserve decimal text at the workspace/report protocol boundary.
        material['commission'] = str(row['stored_commission'])
    else:
        material.setdefault('commission', None)
    return material


def _existing_tables(db) -> set[str]:
    return {
        row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _aggregate_category_status(rows: list[dict], category: str) -> dict | None:
    """Aggregate per-(trading_day, category) rows into a range-level summary (including PARTIAL)."""
    if not rows:
        return None
    days = sorted({r['trading_day'] for r in rows})
    statuses = {r['status'] for r in rows}
    failed_days = sorted({r['trading_day'] for r in rows if r['status'] == 'FAILED'})
    ok_days = sorted({r['trading_day'] for r in rows if r['status'] in {'COMPLETE', 'COMPLETE_EMPTY'}})
    total_records = sum(int(r['record_count'] or 0) for r in rows if r['status'] in {'COMPLETE', 'COMPLETE_EMPTY'})
    latest = max(rows, key=lambda r: (r['updated_at_utc'] or '', r['trading_day']))
    if 'RUNNING' in statuses:
        agg_status = 'RUNNING'
        reason = latest['reason']
    elif ok_days and any(r['status'] in {'FAILED', 'UNAVAILABLE'} for r in rows):
        agg_status = 'PARTIAL'
        incomplete_days = sorted({r['trading_day'] for r in rows if r['status'] in {'FAILED', 'UNAVAILABLE'}})
        reason = f"部分交易日未完成：{', '.join(incomplete_days)}"
    elif failed_days and not ok_days:
        agg_status = 'FAILED'
        first_fail = next(r for r in rows if r['status'] == 'FAILED')
        reason = first_fail['reason'] or f"查询失败：{', '.join(failed_days)}"
    elif statuses == {'UNAVAILABLE'}:
        agg_status = 'UNAVAILABLE'
        reason = latest['reason']
    elif ok_days:
        agg_status = 'COMPLETE' if any(r['status'] == 'COMPLETE' for r in rows) else 'COMPLETE_EMPTY'
        reason = latest['reason']
    else:
        agg_status = latest['status']
        reason = latest['reason']
    return {
        'category': category,
        'status': agg_status,
        'from_day': days[0],
        'to_day': days[-1],
        'source_name': latest['source_name'],
        'record_count': total_records,
        'failed_days': failed_days,
        'reason': reason,
        'updated_at_utc': latest['updated_at_utc'],
    }


def _read_day_sync_rows(db, tables: set[str], *, from_day: str | None = None, to_day: str | None = None) -> list[dict]:
    if 'history_sync_status' not in tables:
        return []
    clauses, params = [], []
    if from_day is not None:
        clauses.append('trading_day >= ?')
        params.append(from_day)
    if to_day is not None:
        clauses.append('trading_day <= ?')
        params.append(to_day)
    where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
    return [
        {
            'trading_day': row['trading_day'],
            'category': row['category'],
            'status': row['status'],
            'source_name': row['source_name'],
            'record_count': int(row['record_count'] or 0),
            'reason': row['reason'],
            'updated_at_utc': row['updated_at_utc'],
        }
        for row in db.execute(
            f'SELECT trading_day, category, status, source_name, record_count, reason, updated_at_utc '
            f'FROM history_sync_status{where} ORDER BY trading_day, category',
            params,
        )
    ]


def _read_sync_status_map(db, tables: set[str], *, from_day: str | None = None, to_day: str | None = None) -> dict[str, dict]:
    rows = _read_day_sync_rows(db, tables, from_day=from_day, to_day=to_day)
    grouped: dict[str, list[dict]] = {cat: [] for cat in HISTORY_SYNC_CATEGORIES}
    for row in rows:
        if row['category'] in grouped:
            grouped[row['category']].append(row)
    result: dict[str, dict] = {}
    for cat in HISTORY_SYNC_CATEGORIES:
        summary = _aggregate_category_status(grouped[cat], cat)
        if summary is not None:
            result[cat] = summary
    return result


def read_history_sync_status(path, account_key, *, from_day: str | None = None, to_day: str | None = None):
    """Return aggregated per-category (TRADES/POSITIONS/FUNDS) official settlement sync statuses."""
    target = Path(path).resolve()
    if not target.is_file():
        return {}
    try:
        with closing(_open_readonly(target)) as db:
            _scope(db, account_key)
            return _read_sync_status_map(db, _existing_tables(db), from_day=from_day, to_day=to_day)
    except sqlite3.Error:
        raise TraderError('E_STORAGE', 'Cannot read the broker history sync status') from None


def read_history_sync_days(path, account_key, *, from_day: str | None = None, to_day: str | None = None) -> list[dict]:
    """Return per-(trading_day, category) sync status rows for detailed inspection."""
    target = Path(path).resolve()
    if not target.is_file():
        return []
    try:
        with closing(_open_readonly(target)) as db:
            _scope(db, account_key)
            return _read_day_sync_rows(db, _existing_tables(db), from_day=from_day, to_day=to_day)
    except sqlite3.Error:
        raise TraderError('E_STORAGE', 'Cannot read the broker history sync status') from None


def read_account_days(path, account_key, *, from_day, to_day, section='coverage', contract=None, cursor=None, limit=50):
    first, last = _day(from_day), _day(to_day)
    if (not 0 <= (last - first).days < 366 or section not in SECTIONS
            or type(limit) is not int or not 1 <= limit <= 200):
        raise TraderError('E_SCHEMA', 'Choose a supported date range, section and page size')
    if contract is not None:
        if section not in _FILTERABLE:
            raise TraderError('E_SCHEMA', 'This history section has no contract filter')
        identifier(contract)
    target = Path(path).resolve()
    base = {'account_key': identifier(account_key), 'from_day': from_day, 'to_day': to_day,
            'section': section, 'contract': contract, 'schema_version': DAY_SCHEMA, 'environment': 'ONLINE_SIM'}
    if not target.is_file():
        return base | {'read_at_event_seq': '0', 'coverage': [], 'records': [], 'next_cursor': None, 'sync_status': {}}
    day_sync: dict[str, dict[str, dict]] = {}
    records = []
    sync_status = {}
    try:
        with closing(_open_readonly(target)) as db:
            scope = _scope(db, account_key)
            tables = _existing_tables(db)
            sync_rows = _read_day_sync_rows(db, tables, from_day=from_day, to_day=to_day)
            for row in sync_rows:
                day_sync.setdefault(row['trading_day'], {})[row['category']] = row
            sync_status = _read_sync_status_map(db, tables, from_day=from_day, to_day=to_day)
            checkpoint = 0
            offset, expected = 0, None
            if cursor is not None:
                match = _CURSOR.fullmatch(cursor) if type(cursor) is str else None
                if match is None:
                    raise TraderError('E_HISTORY_CURSOR', 'The history cursor is invalid')
                requested, offset, expected = int(match[1]), int(match[2]), match[3]
                if requested > checkpoint:
                    raise TraderError('E_HISTORY_CURSOR', 'The history cursor exceeds this cache checkpoint')
                checkpoint = requested
            digest = content_hash({key: base[key] for key in ('account_key', 'from_day', 'to_day', 'section', 'contract')}
                                  | {'created_at_utc': scope['created_at_utc'], 'checkpoint': str(checkpoint)})
            if expected is not None and expected != digest:
                raise TraderError('E_HISTORY_CURSOR', 'The history cursor belongs to another query')
            selected = {}
            if section == 'funds' and 'historical_funds' in tables:
                for row in db.execute(
                    'SELECT trading_day, source_name, payload_json, observed_at_utc '
                    'FROM historical_funds WHERE trading_day BETWEEN ? AND ? ORDER BY trading_day',
                    (from_day, to_day),
                ):
                    material = _loads_cached_section(row['payload_json'], dict)
                    selected[(row['trading_day'], 'FUNDS')] = {
                        'trading_day': row['trading_day'], 'gateway_identity': row['source_name'],
                        'source_epoch': 0, 'trading_day_basis': 'OFFICIAL_SETTLEMENT',
                        'record_id': 'FUNDS', 'event_type': 'BROKER_HISTORY_SYNC',
                        'event_seq': '0', 'first_event_seq': '0',
                        'observed_at_utc': row['observed_at_utc'], 'status': 'SYNCED',
                        'fact': {f: material.get(f) for f in _FIELDS['funds']},
                    }
            elif section == 'trades' and 'historical_trades' in tables:
                for row in db.execute(
                    'SELECT trading_day, contract_id, direction, offset, trade_id, source_name, payload_json, observed_at_utc, '
                    f'{_trade_commission_column(db)} AS stored_commission FROM historical_trades WHERE trading_day BETWEEN ? AND ? '
                    'ORDER BY trading_day, contract_id, direction, offset, trade_id',
                    (from_day, to_day),
                ):
                    if contract is not None and row['contract_id'] != contract:
                        continue
                    material = _historical_trade_payload(row)
                    key = (row['trading_day'], row['contract_id'], row['direction'], row['offset'], row['trade_id'])
                    record_id = f"{row['contract_id']}:{row['direction']}:{row['offset']}:{row['trade_id']}"
                    is_live_sync = row['source_name'] == LIVE_TRADE_SYNC_SOURCE
                    selected[key] = {
                        'trading_day': row['trading_day'], 'gateway_identity': row['source_name'],
                        'source_epoch': 0,
                        'trading_day_basis': 'LIVE_TRADE_SYNC' if is_live_sync else 'OFFICIAL_SETTLEMENT',
                        'record_id': record_id, 'event_type': 'BROKER_HISTORY_SYNC',
                        'event_seq': '0', 'first_event_seq': '0',
                        'observed_at_utc': row['observed_at_utc'],
                        'status': 'LIVE_SYNC' if is_live_sync else 'SYNCED',
                        'fact': {f: material.get(f) for f in _FIELDS['trades']},
                    }
            elif section == 'positions' and 'historical_positions' in tables:
                for row in db.execute(
                    'SELECT trading_day, contract_id, source_name, payload_json, observed_at_utc '
                    'FROM historical_positions WHERE trading_day BETWEEN ? AND ? ORDER BY trading_day, contract_id',
                    (from_day, to_day),
                ):
                    if contract is not None and row['contract_id'] != contract:
                        continue
                    material = _loads_cached_section(row['payload_json'], dict)
                    key = (row['trading_day'], row['contract_id'])
                    selected[key] = {
                        'trading_day': row['trading_day'], 'gateway_identity': row['source_name'],
                        'source_epoch': 0, 'trading_day_basis': 'OFFICIAL_SETTLEMENT',
                        'record_id': row['contract_id'], 'event_type': 'BROKER_HISTORY_SYNC',
                        'event_seq': '0', 'first_event_seq': '0',
                        'observed_at_utc': row['observed_at_utc'], 'status': 'SYNCED',
                        'fact': {f: material.get(f) for f in _FIELDS['positions']},
                    }
            records = [selected[key] for key in sorted(selected)]
    except sqlite3.Error:
        raise TraderError('E_STORAGE', 'Cannot read the broker history cache') from None
    coverage = []
    for day_offset in range((last - first).days + 1):
        day = (first + timedelta(days=day_offset)).isoformat()
        cats = day_sync.get(day) or {}
        statuses = {item['status'] for item in cats.values()}
        ok = bool(statuses) and statuses <= {'COMPLETE', 'COMPLETE_EMPTY'}
        has_ok = bool(statuses & {'COMPLETE', 'COMPLETE_EMPTY'})
        has_fail = 'FAILED' in statuses
        if ok:
            day_status = 'COMPLETE'
        elif has_ok and has_fail:
            day_status = 'PARTIAL'
        elif has_fail:
            day_status = 'FAILED'
        elif statuses == {'UNAVAILABLE'}:
            day_status = 'UNAVAILABLE'
        elif 'RUNNING' in statuses:
            day_status = 'RUNNING'
        else:
            day_status = 'NOT_OBSERVED'
        coverage.append({'trading_day': day,
                         'status': day_status,
                         'complete_day': ok,
                         'observation_count': len(cats),
                         'complete_observation_count': sum(1 for item in cats.values() if item['status'] in {'COMPLETE', 'COMPLETE_EMPTY'}),
                         'latest_observation_event_seq': None,
                         'latest_complete_event_seq': None,
                         'verified_flat_stop_event_seq': None,
                         'owned_trade_count': 0})
    page = records[offset:offset + limit]
    next_cursor = f'{checkpoint}.{offset + len(page)}.{digest}' if offset + len(page) < len(records) else None
    return base | {'read_at_event_seq': str(checkpoint), 'coverage': coverage,
                   'records': page, 'next_cursor': next_cursor, 'sync_status': sync_status}


def broker_report(path, account_key):
    target = Path(path).resolve()
    if not target.is_file():
        return {'schema_version': 'BROKER_ACCOUNT_REPORT/1', 'account_key': account_key,
                'read_at_snapshot_seq': '0', 'coverage': 'NOT_SYNCHRONIZED', 'daily': [], 'trades': []}
    daily, trades = {}, {}
    with closing(_open_readonly(target)) as db:
        db.execute('BEGIN')
        _scope(db, account_key)
        tables = _existing_tables(db)
        if 'historical_funds' in tables:
            for row in db.execute(
                'SELECT trading_day, payload_json, observed_at_utc FROM historical_funds ORDER BY trading_day'
            ):
                funds = _loads_cached_section(row['payload_json'], dict)
                daily[row['trading_day']] = {
                    'trading_day': row['trading_day'], 'observed_at_utc': row['observed_at_utc'],
                    **{key: funds.get(key) for key in ('balance', 'pre_balance', 'available', 'margin',
                                                       'close_profit', 'position_profit', 'float_profit',
                                                       'commission', 'deposit', 'withdraw')},
                }
        if 'historical_trades' in tables:
            for row in db.execute(
                'SELECT trading_day, contract_id, direction, offset, trade_id, payload_json, '
                f'{_trade_commission_column(db)} AS stored_commission FROM historical_trades ORDER BY trading_day, contract_id, direction, offset, trade_id'
            ):
                key = (row['trading_day'], row['contract_id'], row['direction'], row['offset'], row['trade_id'])
                trades[key] = _historical_trade_payload(row)
    return {'schema_version': 'BROKER_ACCOUNT_REPORT/1', 'account_key': account_key,
            'read_at_snapshot_seq': '0',
            'coverage': 'OFFICIAL_SETTLEMENT' if (daily or trades) else 'NOT_SYNCHRONIZED',
            'daily': [daily[key] for key in sorted(daily)],
            'trades': [trades[key] for key in sorted(trades)]}
