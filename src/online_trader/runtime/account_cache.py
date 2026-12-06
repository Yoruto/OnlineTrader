"""Rebuildable broker-account history cache; never an execution authority."""

from collections import deque
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
from threading import Condition, Event, Thread

from online_trader.contracts.codec import canonical_bytes, content_hash, strict_loads
from online_trader.domain.values import identifier, sequence
from online_trader.errors import TraderError
from online_trader.runtime.suppressed import log_suppressed

_LOG = logging.getLogger(__name__)


SCHEMA = 'ONLINE_TRADER_BROKER_HISTORY/1'
DAY_SCHEMA = 'ONLINE_TRADER_ACCOUNT_DAY_HISTORY/1'
SECTIONS = ('coverage', 'funds', 'positions', 'orders', 'trades', 'owned-trades')
HISTORY_SYNC_CATEGORIES = ('TRADES', 'POSITIONS', 'FUNDS')
HISTORY_SYNC_STATES = frozenset({'RUNNING', 'COMPLETE', 'COMPLETE_EMPTY', 'FAILED', 'UNAVAILABLE'})
_FILTERABLE = {'positions', 'orders', 'trades', 'owned-trades'}
_SECTION_JSON_PATHS = {
    'funds': '$.funds',
    'positions': '$.positions',
    'orders': '$.orders',
    'trades': '$.trades',
}
_BUSINESS_HASH_FIELDS = (
    'trading_day', 'gateway_identity', 'source_epoch', 'complete',
    'funds', 'positions', 'orders', 'trades',
)
_CURSOR = re.compile(r'(0|[1-9][0-9]{0,18})\.([0-9]{1,9})\.([a-f0-9]{64})\Z')
_FIELDS = {
    'funds': ('balance', 'pre_balance', 'available', 'margin', 'frozen_margin', 'close_profit',
              'position_profit', 'float_profit', 'commission', 'risk_ratio', 'deposit', 'withdraw'),
    'positions': ('contract_id', 'long', 'short'),
    'orders': ('order_id', 'contract_id', 'direction', 'offset', 'quantity', 'remaining', 'status', 'limit_price'),
    'trades': ('trade_id', 'order_id', 'contract_id', 'direction', 'offset', 'quantity', 'price', 'source_time_ns'),
}


def _utc_now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _open(path):
    connection = sqlite3.connect(Path(path), timeout=2)
    connection.row_factory = sqlite3.Row
    return connection


def _open_readonly(path):
    target = Path(path).resolve()
    connection = sqlite3.connect(f'{target.as_uri()}?mode=ro', uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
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
            CREATE TABLE IF NOT EXISTS broker_snapshots(
                snapshot_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_id TEXT NOT NULL UNIQUE,
                trading_day TEXT NOT NULL,
                gateway_identity TEXT NOT NULL,
                source_epoch INTEGER NOT NULL,
                observed_at_utc TEXT NOT NULL,
                complete INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS broker_snapshots_day
                ON broker_snapshots(trading_day, snapshot_seq);
            CREATE TABLE IF NOT EXISTS history_coverage(
                trading_day TEXT NOT NULL,
                category TEXT NOT NULL,
                coverage_state TEXT NOT NULL,
                source_epoch INTEGER NOT NULL,
                updated_at_utc TEXT NOT NULL,
                PRIMARY KEY (trading_day, category)
            );
            CREATE TABLE IF NOT EXISTS historical_trades(
                trading_day TEXT NOT NULL,
                source_name TEXT NOT NULL,
                trade_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                observed_at_utc TEXT NOT NULL,
                PRIMARY KEY (trading_day, source_name, trade_id)
            );
            CREATE TABLE IF NOT EXISTS historical_positions(
                trading_day TEXT NOT NULL,
                source_name TEXT NOT NULL,
                contract_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                observed_at_utc TEXT NOT NULL,
                PRIMARY KEY (trading_day, source_name, contract_id)
            );
            CREATE TABLE IF NOT EXISTS historical_funds(
                trading_day TEXT NOT NULL,
                source_name TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                observed_at_utc TEXT NOT NULL,
                PRIMARY KEY (trading_day, source_name)
            );
            CREATE TABLE IF NOT EXISTS observed_orders(
                trading_day TEXT NOT NULL,
                gateway_identity TEXT NOT NULL,
                order_id TEXT NOT NULL,
                state_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                observed_at_utc TEXT NOT NULL,
                PRIMARY KEY (trading_day, gateway_identity, order_id)
            );
            CREATE TABLE IF NOT EXISTS history_sync_status(
                category TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                from_day TEXT,
                to_day TEXT,
                source_name TEXT,
                record_count INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                updated_at_utc TEXT NOT NULL
            );
        ''')
        scope = db.execute('SELECT schema_version,account_key,environment,provider FROM broker_history_scope').fetchall()
        expected = (SCHEMA, account_key, environment, provider)
        if not scope:
            db.execute('INSERT INTO broker_history_scope VALUES(1,?,?,?,?,?)', (*expected, _utc_now()))
        elif [tuple(scope[0])] != [expected]:
            raise TraderError('E_SCOPE', 'The broker history cache belongs to another account or provider')
        db.commit()
    return target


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


def _validate_snapshot(snapshot, account_key):
    if (type(snapshot) is not dict or snapshot.get('account_key') != account_key
            or type(snapshot.get('snapshot_id')) is not str or not snapshot['snapshot_id']
            or type(snapshot.get('trading_day')) is not str
            or type(snapshot.get('gateway_identity')) is not str or not snapshot['gateway_identity']
            or type(snapshot.get('source_epoch')) is not int or snapshot['source_epoch'] < 1
            or type(snapshot.get('complete')) is not bool
            or type(snapshot.get('funds')) is not dict
            or any(type(snapshot.get(key)) is not list for key in ('positions', 'orders', 'trades'))):
        raise TraderError('E_ACCOUNT_SYNC', 'The broker snapshot is incomplete for history caching')
    try:
        if date.fromisoformat(snapshot['trading_day']).isoformat() != snapshot['trading_day']:
            raise ValueError()
    except ValueError:
        raise TraderError('E_ACCOUNT_SYNC', 'The broker snapshot has no valid cabinet day') from None
    return canonical_bytes(snapshot)


def _snapshot_business_hash(snapshot):
    return content_hash({key: snapshot.get(key) for key in _BUSINESS_HASH_FIELDS})


def _loads_cached_section(raw, expected_type):
    if type(raw) is not str:
        raise TraderError('E_SCHEMA', 'Malformed cached broker snapshot section')
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        raise TraderError('E_SCHEMA', 'Malformed cached broker snapshot section') from error
    if type(value) is not expected_type:
        raise TraderError('E_SCHEMA', 'Malformed cached broker snapshot section')
    return value


class BrokerHistoryWriter:
    """Bounded asynchronous snapshot writer; trading never waits on cache I/O."""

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
        self._last_business_hash = self._load_latest_business_hash()
        self._closed = Event()
        self.close_completed = None
        self._cond = Condition()
        self._priority_item = None
        self._priority_overflow = deque(maxlen=4)
        self._regular_item = None
        self._history_batches = deque(maxlen=64)
        self._observed_order_hashes = {}
        self._stop_requested = False
        self._next_offer_seq = 0
        self._last_committed_seq = 0
        self._last_committed_complete_seq = 0
        self._completed_tokens = deque(maxlen=128)
        self._completed_token_set = set()
        self._token_outcomes = {}
        self._token_outcome_order = deque(maxlen=128)
        self._last_priority_sync = {'token': None, 'status': None, 'error_code': None}
        self.thread = Thread(target=self._run, name='broker-history-cache', daemon=True)
        self.thread.start()

    def _load_latest_business_hash(self):
        try:
            if not self.path.is_file():
                return None
            with closing(_open_readonly(self.path)) as db:
                row = db.execute(
                    'SELECT payload_json FROM broker_snapshots ORDER BY snapshot_seq DESC LIMIT 1'
                ).fetchone()
            if row is None:
                return None
            payload = json.loads(row['payload_json'])
            if type(payload) is not dict:
                return None
            return _snapshot_business_hash(payload)
        except (sqlite3.Error, TraderError, json.JSONDecodeError, TypeError, ValueError):
            return None

    @staticmethod
    def _normalize_tokens(sync_token, sync_tokens):
        raw = [sync_token, *(sync_tokens or ())]
        return [tok for tok in dict.fromkeys(raw) if tok is not None]

    def _is_valid_priority_snapshot(self, snapshot):
        try:
            _validate_snapshot(snapshot, self.account_key)
        except (TraderError, TypeError, ValueError):
            return False
        return True

    def _set_token_outcome_locked(self, token, *, status, error_code=None):
        if token is None:
            return
        if token not in self._token_outcomes and len(self._token_outcome_order) == self._token_outcome_order.maxlen:
            evicted = self._token_outcome_order.popleft()
            self._token_outcomes.pop(evicted, None)
        if token not in self._token_outcomes:
            self._token_outcome_order.append(token)
        self._token_outcomes[token] = {'token': token, 'status': status, 'error_code': error_code}
        if status in {'COMMITTED', 'DEDUPED'}:
            if token not in self._completed_token_set:
                if len(self._completed_tokens) == self._completed_tokens.maxlen:
                    evicted = self._completed_tokens.popleft()
                    self._completed_token_set.discard(evicted)
                self._completed_tokens.append(token)
                self._completed_token_set.add(token)
        else:
            self._completed_token_set.discard(token)

    def offer(self, snapshot, observed_at_utc=None, *, priority=False, sync_token=None, sync_tokens=(), capture_seq=None):
        tokens = self._normalize_tokens(sync_token, sync_tokens)
        if self._closed.is_set():
            with self._cond:
                for tok in tokens:
                    self._set_token_outcome_locked(tok, status='CLOSED')
            return
        observed = observed_at_utc or _utc_now()
        with self._cond:
            if self._closed.is_set() or self._stop_requested:
                for tok in tokens:
                    self._set_token_outcome_locked(tok, status='CLOSED')
                return
            if capture_seq is None:
                seq = self._next_offer_seq + 1
            else:
                seq = int(capture_seq)
            self._next_offer_seq = max(self._next_offer_seq, seq)
            item = {
                'snapshot': snapshot,
                'observed': observed,
                'tokens': tokens,
                'seq': seq,
                'priority': bool(priority),
            }
            for tok in tokens:
                self._set_token_outcome_locked(tok, status='PENDING')
            if priority:
                existing = self._priority_item
                if existing is None:
                    self._priority_item = item
                else:
                    compatible = (
                        item['seq'] >= existing['seq']
                        and self._is_valid_priority_snapshot(existing['snapshot'])
                        and self._is_valid_priority_snapshot(item['snapshot'])
                        and (item['snapshot']['complete'] is True or existing['snapshot']['complete'] is not True)
                    )
                    if compatible:
                        merged = list(dict.fromkeys([*existing['tokens'], *item['tokens']]))[:64]
                        self._priority_item = item | {'tokens': merged}
                    else:
                        if len(self._priority_overflow) == self._priority_overflow.maxlen:
                            dropped = self._priority_overflow.popleft()
                            for tok in dropped['tokens']:
                                self._set_token_outcome_locked(tok, status='DROPPED')
                        self._priority_overflow.append(item)
            else:
                existing_reg = self._regular_item
                if existing_reg is None or seq >= existing_reg['seq']:
                    merged_reg = (
                        list(dict.fromkeys([*existing_reg['tokens'], *tokens]))[:64]
                        if existing_reg is not None else tokens
                    )
                    self._regular_item = item | {'tokens': merged_reg}
                else:
                    for tok in tokens:
                        self._set_token_outcome_locked(tok, status='STALE_SKIPPED')
            self._cond.notify_all()

    def has_completed_sync(self, token):
        if token is None:
            return False
        with self._cond:
            return token in self._completed_token_set

    def sync_outcome(self, token):
        if token is None:
            return None
        with self._cond:
            record = self._token_outcomes.get(token)
            return None if record is None else dict(record)

    def sync_status(self):
        with self._cond:
            return dict(self._last_priority_sync)

    def _record_sync_outcome(self, tokens, *, status, error_code=None):
        token_list = list(tokens) if isinstance(tokens, (list, tuple)) else ([tokens] if tokens is not None else [])
        with self._cond:
            for tok in token_list:
                self._set_token_outcome_locked(tok, status=status, error_code=error_code)
            last_token = token_list[-1] if token_list else None
            self._last_priority_sync = {'token': last_token, 'status': status, 'error_code': error_code}

    def submit_history_batch(
        self,
        category: str,
        *,
        source_name: str,
        from_day: str | None,
        to_day: str | None,
        rows: list[dict],
        final_status: str,
        reason: str | None = None,
    ) -> bool:
        """Enqueue a historical backfill batch onto the sole account-history.db writer thread."""
        if category not in HISTORY_SYNC_CATEGORIES or final_status not in HISTORY_SYNC_STATES:
            raise TraderError('E_SCHEMA', 'Invalid historical sync category or state')
        if self._closed.is_set():
            return False
        batch = {
            'category': category,
            'source_name': str(source_name or 'UNKNOWN'),
            'from_day': from_day,
            'to_day': to_day,
            'rows': list(rows or ()),
            'final_status': final_status,
            'reason': reason,
            'observed': _utc_now(),
        }
        with self._cond:
            if self._closed.is_set() or self._stop_requested:
                return False
            self._history_batches.append(batch)
            self._cond.notify_all()
        return True

    def _write_history_batch(self, batch: dict) -> None:
        category = batch['category']
        source_name = batch['source_name']
        observed = batch['observed']
        rows = batch['rows']
        with closing(_open(self.path)) as db:
            db.execute('PRAGMA synchronous=NORMAL')
            if category == 'TRADES':
                for row in rows:
                    if type(row) is not dict:
                        continue
                    day = row.get('trading_day')
                    tid = row.get('trade_id')
                    if type(day) is not str or type(tid) is not str or not tid:
                        continue
                    db.execute(
                        '''INSERT INTO historical_trades(trading_day, source_name, trade_id, payload_json, observed_at_utc)
                           VALUES(?,?,?,?,?)
                           ON CONFLICT(trading_day, source_name, trade_id) DO UPDATE SET
                               payload_json=excluded.payload_json,
                               observed_at_utc=excluded.observed_at_utc''',
                        (day, source_name, tid, canonical_bytes(row).decode('utf-8'), observed),
                    )
            elif category == 'POSITIONS':
                for row in rows:
                    if type(row) is not dict:
                        continue
                    day = row.get('trading_day')
                    cid = row.get('contract_id')
                    if type(day) is not str or type(cid) is not str or not cid:
                        continue
                    db.execute(
                        '''INSERT INTO historical_positions(trading_day, source_name, contract_id, payload_json, observed_at_utc)
                           VALUES(?,?,?,?,?)
                           ON CONFLICT(trading_day, source_name, contract_id) DO UPDATE SET
                               payload_json=excluded.payload_json,
                               observed_at_utc=excluded.observed_at_utc''',
                        (day, source_name, cid, canonical_bytes(row).decode('utf-8'), observed),
                    )
            elif category == 'FUNDS':
                for row in rows:
                    if type(row) is not dict:
                        continue
                    day = row.get('trading_day')
                    if type(day) is not str or not day:
                        continue
                    db.execute(
                        '''INSERT INTO historical_funds(trading_day, source_name, payload_json, observed_at_utc)
                           VALUES(?,?,?,?)
                           ON CONFLICT(trading_day, source_name) DO UPDATE SET
                               payload_json=excluded.payload_json,
                               observed_at_utc=excluded.observed_at_utc''',
                        (day, source_name, canonical_bytes(row).decode('utf-8'), observed),
                    )
            db.execute(
                '''INSERT INTO history_sync_status
                   (category, status, from_day, to_day, source_name, record_count, reason, updated_at_utc)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(category) DO UPDATE SET
                       status=excluded.status,
                       from_day=excluded.from_day,
                       to_day=excluded.to_day,
                       source_name=excluded.source_name,
                       record_count=excluded.record_count,
                       reason=excluded.reason,
                       updated_at_utc=excluded.updated_at_utc''',
                (
                    category,
                    batch['final_status'],
                    batch['from_day'],
                    batch['to_day'],
                    source_name,
                    len(rows),
                    batch['reason'],
                    observed,
                ),
            )
            db.commit()

    def _upsert_changed_observed_orders(self, db, snapshot: dict, observed: str) -> None:
        """Passively record broker orders only when newly seen or key fields change."""
        day = snapshot['trading_day']
        gateway = snapshot['gateway_identity']
        for order in snapshot.get('orders') or ():
            if type(order) is not dict:
                continue
            oid = order.get('order_id')
            if type(oid) is not str or not oid:
                continue
            key_fields = {field: order.get(field) for field in _FIELDS['orders']}
            state_hash = content_hash(key_fields)
            cache_key = (day, gateway, oid)
            if self._observed_order_hashes.get(cache_key) == state_hash:
                continue
            db.execute(
                '''INSERT INTO observed_orders
                   (trading_day, gateway_identity, order_id, state_hash, payload_json, observed_at_utc)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(trading_day, gateway_identity, order_id) DO UPDATE SET
                       state_hash=excluded.state_hash,
                       payload_json=excluded.payload_json,
                       observed_at_utc=excluded.observed_at_utc
                   WHERE observed_orders.state_hash != excluded.state_hash''',
                (day, gateway, oid, state_hash, canonical_bytes(key_fields).decode('utf-8'), observed),
            )
            self._observed_order_hashes[cache_key] = state_hash
            if len(self._observed_order_hashes) > 4096:
                self._observed_order_hashes.pop(next(iter(self._observed_order_hashes)))

    def _run(self):
        while True:
            history_batch = None
            with self._cond:
                while (
                    self._priority_item is None
                    and not self._priority_overflow
                    and self._regular_item is None
                    and not self._history_batches
                    and not self._stop_requested
                ):
                    self._cond.wait()
                if self._priority_item is not None:
                    item = self._priority_item
                    self._priority_item = self._priority_overflow.popleft() if self._priority_overflow else None
                    is_priority = True
                elif self._priority_overflow:
                    item = self._priority_overflow.popleft()
                    is_priority = True
                elif self._regular_item is not None:
                    item = self._regular_item
                    self._regular_item = None
                    is_priority = False
                elif self._history_batches:
                    history_batch = self._history_batches.popleft()
                    item = None
                    is_priority = False
                else:
                    return
            if history_batch is not None:
                try:
                    self._write_history_batch(history_batch)
                except Exception as error:
                    if self.on_error is not None:
                        try:
                            self.on_error(error)
                        except Exception as callback_error:
                            log_suppressed(_LOG, 'account_cache.history_batch_error_callback', callback_error)
                continue
            snapshot = item['snapshot']
            observed = item['observed']
            tokens = item['tokens']
            seq = item['seq']
            try:
                raw = _validate_snapshot(snapshot, self.account_key)
                with self._cond:
                    last_seq = self._last_committed_seq
                    last_complete_seq = self._last_committed_complete_seq
                if seq < last_seq or (not snapshot['complete'] and seq < last_complete_seq):
                    if tokens or is_priority:
                        self._record_sync_outcome(tokens, status='STALE_SKIPPED')
                    continue
                business_hash = _snapshot_business_hash(snapshot)
                if business_hash == self._last_business_hash:
                    with self._cond:
                        self._last_committed_seq = max(self._last_committed_seq, seq)
                        if snapshot['complete']:
                            self._last_committed_complete_seq = max(self._last_committed_complete_seq, seq)
                        if self._regular_item is not None and self._regular_item['seq'] <= self._last_committed_seq:
                            stale_reg = self._regular_item
                            self._regular_item = None
                            for tok in stale_reg['tokens']:
                                self._set_token_outcome_locked(tok, status='STALE_SKIPPED')
                    if tokens:
                        self._record_sync_outcome(tokens, status='DEDUPED')
                    continue
                coverage = 'COMPLETE' if snapshot['complete'] else 'PARTIAL'
                with closing(_open(self.path)) as db:
                    db.execute('PRAGMA synchronous=NORMAL')
                    db.execute('''INSERT OR IGNORE INTO broker_snapshots
                        (snapshot_id,trading_day,gateway_identity,source_epoch,observed_at_utc,complete,payload_json,payload_hash)
                        VALUES(?,?,?,?,?,?,?,?)''', (
                        snapshot['snapshot_id'], snapshot['trading_day'], snapshot['gateway_identity'],
                        snapshot['source_epoch'], observed, int(snapshot['complete']), raw.decode('utf-8'),
                        content_hash(snapshot)))
                    db.execute('''INSERT INTO history_coverage
                        (trading_day,category,coverage_state,source_epoch,updated_at_utc)
                        VALUES(?,?,?,?,?)
                        ON CONFLICT(trading_day,category) DO UPDATE SET
                            coverage_state=CASE
                                WHEN history_coverage.coverage_state='COMPLETE' THEN 'COMPLETE'
                                ELSE excluded.coverage_state
                            END,
                            source_epoch=excluded.source_epoch,
                            updated_at_utc=excluded.updated_at_utc''', (
                        snapshot['trading_day'], 'ACCOUNT_SNAPSHOT', coverage,
                        snapshot['source_epoch'], observed))
                    self._upsert_changed_observed_orders(db, snapshot, observed)
                    db.commit()
                self._last_business_hash = business_hash
                with self._cond:
                    self._last_committed_seq = max(self._last_committed_seq, seq)
                    if snapshot['complete']:
                        self._last_committed_complete_seq = max(self._last_committed_complete_seq, seq)
                    if self._regular_item is not None and self._regular_item['seq'] <= self._last_committed_seq:
                        stale_reg = self._regular_item
                        self._regular_item = None
                        for tok in stale_reg['tokens']:
                            self._set_token_outcome_locked(tok, status='STALE_SKIPPED')
                if tokens:
                    self._record_sync_outcome(tokens, status='COMMITTED')
            except Exception as error:
                if is_priority or tokens:
                    self._record_sync_outcome(
                        tokens,
                        status='FAILED',
                        error_code=getattr(error, 'code', None),
                    )
                if _is_sqlite_corruption(error):
                    try:
                        quarantined = quarantine_corrupt_cache(self.path)
                        initialize_cache(self.path, self.account_key, self.provider, rebuild_on_corrupt=False)
                        self._last_business_hash = None
                        with self._cond:
                            self._last_committed_seq = 0
                            self._last_committed_complete_seq = 0
                        self.rebuilt_from_corrupt = quarantined
                    except Exception as rebuild_error:
                        log_suppressed(_LOG, 'account_cache.corrupt_rebuild', rebuild_error)
                if self.on_error is not None:
                    try:
                        self.on_error(error)
                    except Exception as callback_error:
                        log_suppressed(_LOG, 'account_cache.on_error_callback', callback_error)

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


def recent_history(path, account_key, *, before=None, limit=5):
    if type(limit) is not int or not 1 <= limit <= 20:
        raise TraderError('E_SCHEMA', 'History page size must be between 1 and 20')
    threshold = sequence(before, positive=True) - 1 if before is not None else 9_223_372_036_854_775_807
    target = Path(path).resolve()
    if not target.is_file():
        return {'account_key': account_key, 'read_at_event_seq': '0', 'next_before': None,
                'coverage': 'NOT_SYNCHRONIZED', 'observations': []}
    try:
        with closing(_open_readonly(target)) as db:
            _scope(db, account_key)
            checkpoint = db.execute('SELECT coalesce(max(snapshot_seq),0) FROM broker_snapshots').fetchone()[0]
            rows = db.execute('''SELECT * FROM broker_snapshots WHERE snapshot_seq<=?
                ORDER BY snapshot_seq DESC LIMIT ?''', (min(threshold, checkpoint), limit + 1)).fetchall()
    except sqlite3.Error:
        raise TraderError('E_STORAGE', 'Cannot read the broker history cache') from None
    observations = []
    for row in rows[:limit]:
        value = strict_loads(row['payload_json'])
        observations.append({key: value.get(key) for key in ('trading_day', 'gateway_identity', 'source_epoch',
            'complete', 'funds', 'positions', 'orders', 'trades')} | {
            'event_seq': str(row['snapshot_seq']), 'observed_at_utc': row['observed_at_utc']})
    return {'account_key': account_key, 'read_at_event_seq': str(checkpoint),
            'next_before': observations[-1]['event_seq'] if len(rows) > limit and observations else None,
            'coverage': 'OBSERVED_BROKER_SNAPSHOTS' if observations else 'NOT_SYNCHRONIZED',
            'observations': observations}


def _day(value):
    try:
        if type(value) is str and date.fromisoformat(value).isoformat() == value:
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise TraderError('E_HISTORY_DATE', 'Use a calendar date in YYYY-MM-DD form')


def _material_row(day, row, section, identity, material):
    fields = _FIELDS.get(section)
    fact = material if fields is None else {key: material.get(key) for key in fields}
    return {'trading_day': day, 'gateway_identity': row['gateway_identity'], 'source_epoch': row['source_epoch'],
            'trading_day_basis': 'BROKER_OBSERVATION_DAY', 'record_id': identity,
            'event_type': 'BROKER_ACCOUNT_SNAPSHOT', 'event_seq': str(row['snapshot_seq']),
            'first_event_seq': str(row['snapshot_seq']), 'observed_at_utc': row['observed_at_utc'],
            'status': 'OBSERVED', 'fact': fact}


def _existing_tables(db) -> set[str]:
    return {
        row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _read_sync_status_map(db, tables: set[str]) -> dict[str, dict]:
    if 'history_sync_status' not in tables:
        return {}
    result = {}
    for row in db.execute(
        'SELECT category, status, from_day, to_day, source_name, record_count, reason, updated_at_utc '
        'FROM history_sync_status'
    ):
        result[row['category']] = {
            'category': row['category'],
            'status': row['status'],
            'from_day': row['from_day'],
            'to_day': row['to_day'],
            'source_name': row['source_name'],
            'record_count': int(row['record_count'] or 0),
            'reason': row['reason'],
            'updated_at_utc': row['updated_at_utc'],
        }
    return result


def read_history_sync_status(path, account_key):
    """Return the latest per-category (TRADES/POSITIONS/FUNDS) backfill sync statuses."""
    target = Path(path).resolve()
    if not target.is_file():
        return {}
    try:
        with closing(_open_readonly(target)) as db:
            _scope(db, account_key)
            return _read_sync_status_map(db, _existing_tables(db))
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
    by_day = {}
    records = []
    sync_status = {}
    try:
        with closing(_open_readonly(target)) as db:
            scope = _scope(db, account_key)
            tables = _existing_tables(db)
            sync_status = _read_sync_status_map(db, tables)
            checkpoint = db.execute('SELECT coalesce(max(snapshot_seq),0) FROM broker_snapshots').fetchone()[0]
            offset, expected = 0, None
            if cursor is not None:
                match = _CURSOR.fullmatch(cursor) if type(cursor) is str else None
                if match is None:
                    raise TraderError('E_HISTORY_CURSOR', 'The history cursor is invalid')
                requested, offset, expected = int(match[1]), int(match[2]), match[3]
                if requested > checkpoint:
                    raise TraderError('E_HISTORY_CURSOR', 'The history cursor exceeds this cache checkpoint')
                checkpoint = requested
            digest = content_hash({key: base[key] for key in ('account_key','from_day','to_day','section','contract')}
                                  | {'created_at_utc': scope['created_at_utc'], 'checkpoint': str(checkpoint)})
            if expected is not None and expected != digest:
                raise TraderError('E_HISTORY_CURSOR', 'The history cursor belongs to another query')
            summary_rows = db.execute('''SELECT
                    trading_day,
                    COUNT(*) AS observations,
                    SUM(CASE WHEN complete != 0 THEN 1 ELSE 0 END) AS complete_observations,
                    MAX(snapshot_seq) AS observation_seq,
                    MAX(CASE WHEN complete != 0 THEN snapshot_seq ELSE NULL END) AS complete_seq
                FROM broker_snapshots
                WHERE snapshot_seq <= ? AND trading_day BETWEEN ? AND ?
                GROUP BY trading_day''', (checkpoint, from_day, to_day)).fetchall()
            complete_seqs = []
            for row in summary_rows:
                by_day[row['trading_day']] = {
                    'observations': row['observations'],
                    'complete_observations': row['complete_observations'],
                    'observation_seq': row['observation_seq'],
                    'complete_seq': row['complete_seq'],
                }
                if row['complete_seq'] is not None:
                    complete_seqs.append(row['complete_seq'])
            if section != 'coverage' and section != 'owned-trades':
                selected = {}
                if complete_seqs:
                    if section == 'funds':
                        placeholders = ','.join('?' for _ in complete_seqs)
                        for row in db.execute(f'''SELECT snapshot_seq, trading_day, gateway_identity,
                                source_epoch, observed_at_utc,
                                json_extract(payload_json, '$.funds') AS section_json
                            FROM broker_snapshots
                            WHERE snapshot_seq IN ({placeholders})
                            ORDER BY snapshot_seq''', complete_seqs):
                            day = row['trading_day']
                            funds = _loads_cached_section(row['section_json'], dict)
                            selected[(day, 'FUNDS')] = _material_row(day, row, section, 'FUNDS', funds)
                    else:
                        identity_key = 'order_id' if section == 'orders' else 'trade_id' if section == 'trades' else 'contract_id'
                        json_path = _SECTION_JSON_PATHS[section]
                        last_run_key = None
                        last_row = None

                        def _flush_section_run(item_row):
                            day = item_row['trading_day']
                            gateway = item_row['gateway_identity']
                            materials = _loads_cached_section(item_row['section_json'], list)
                            for material in materials:
                                if type(material) is not dict:
                                    continue
                                identity = material.get(identity_key)
                                if type(identity) is not str or not identity:
                                    continue
                                if contract is not None and material.get('contract_id') != contract:
                                    continue
                                selected[(day, gateway, identity)] = _material_row(
                                    day, item_row, section, identity, material)

                        for row in db.execute('''SELECT snapshot_seq, trading_day, gateway_identity,
                                source_epoch, observed_at_utc,
                                json_extract(payload_json, ?) AS section_json
                            FROM broker_snapshots
                            WHERE snapshot_seq <= ? AND trading_day BETWEEN ? AND ? AND complete != 0
                            ORDER BY snapshot_seq''', (json_path, checkpoint, from_day, to_day)):
                            run_key = (row['trading_day'], row['gateway_identity'], row['section_json'])
                            if run_key != last_run_key:
                                if last_row is not None:
                                    _flush_section_run(last_row)
                                last_run_key = run_key
                            last_row = row
                        if last_row is not None:
                            _flush_section_run(last_row)
                # Merge historical backfill records without overwriting live broker_snapshots.
                if section == 'funds' and 'historical_funds' in tables:
                    for row in db.execute(
                        'SELECT trading_day, source_name, payload_json, observed_at_utc '
                        'FROM historical_funds WHERE trading_day BETWEEN ? AND ? ORDER BY trading_day',
                        (from_day, to_day),
                    ):
                        key = (row['trading_day'], 'FUNDS')
                        if key in selected:
                            continue
                        material = _loads_cached_section(row['payload_json'], dict)
                        selected[key] = {
                            'trading_day': row['trading_day'], 'gateway_identity': row['source_name'],
                            'source_epoch': 0, 'trading_day_basis': 'BROKER_HISTORY_SYNC',
                            'record_id': 'FUNDS', 'event_type': 'BROKER_HISTORY_SYNC',
                            'event_seq': '0', 'first_event_seq': '0',
                            'observed_at_utc': row['observed_at_utc'], 'status': 'SYNCED',
                            'fact': {f: material.get(f) for f in _FIELDS['funds']},
                        }
                elif section == 'trades' and 'historical_trades' in tables:
                    for row in db.execute(
                        'SELECT trading_day, source_name, trade_id, payload_json, observed_at_utc '
                        'FROM historical_trades WHERE trading_day BETWEEN ? AND ? ORDER BY trading_day, trade_id',
                        (from_day, to_day),
                    ):
                        material = _loads_cached_section(row['payload_json'], dict)
                        if contract is not None and material.get('contract_id') != contract:
                            continue
                        key = (row['trading_day'], row['source_name'], row['trade_id'])
                        if key in selected:
                            continue
                        selected[key] = {
                            'trading_day': row['trading_day'], 'gateway_identity': row['source_name'],
                            'source_epoch': 0, 'trading_day_basis': 'BROKER_HISTORY_SYNC',
                            'record_id': row['trade_id'], 'event_type': 'BROKER_HISTORY_SYNC',
                            'event_seq': '0', 'first_event_seq': '0',
                            'observed_at_utc': row['observed_at_utc'], 'status': 'SYNCED',
                            'fact': {f: material.get(f) for f in _FIELDS['trades']},
                        }
                elif section == 'positions' and 'historical_positions' in tables:
                    for row in db.execute(
                        'SELECT trading_day, source_name, contract_id, payload_json, observed_at_utc '
                        'FROM historical_positions WHERE trading_day BETWEEN ? AND ? ORDER BY trading_day, contract_id',
                        (from_day, to_day),
                    ):
                        if contract is not None and row['contract_id'] != contract:
                            continue
                        material = _loads_cached_section(row['payload_json'], dict)
                        key = (row['trading_day'], row['source_name'], row['contract_id'])
                        if key in selected:
                            continue
                        selected[key] = {
                            'trading_day': row['trading_day'], 'gateway_identity': row['source_name'],
                            'source_epoch': 0, 'trading_day_basis': 'BROKER_HISTORY_SYNC',
                            'record_id': row['contract_id'], 'event_type': 'BROKER_HISTORY_SYNC',
                            'event_seq': '0', 'first_event_seq': '0',
                            'observed_at_utc': row['observed_at_utc'], 'status': 'SYNCED',
                            'fact': {f: material.get(f) for f in _FIELDS['positions']},
                        }
                elif section == 'orders' and 'observed_orders' in tables:
                    for row in db.execute(
                        'SELECT trading_day, gateway_identity, order_id, payload_json, observed_at_utc '
                        'FROM observed_orders WHERE trading_day BETWEEN ? AND ? ORDER BY trading_day, order_id',
                        (from_day, to_day),
                    ):
                        material = _loads_cached_section(row['payload_json'], dict)
                        if contract is not None and material.get('contract_id') != contract:
                            continue
                        key = (row['trading_day'], row['gateway_identity'], row['order_id'])
                        if key in selected:
                            continue
                        selected[key] = {
                            'trading_day': row['trading_day'], 'gateway_identity': row['gateway_identity'],
                            'source_epoch': 0, 'trading_day_basis': 'BROKER_OBSERVATION_DAY',
                            'record_id': row['order_id'], 'event_type': 'OBSERVED_ORDER',
                            'event_seq': '0', 'first_event_seq': '0',
                            'observed_at_utc': row['observed_at_utc'], 'status': 'OBSERVED',
                            'fact': {f: material.get(f) for f in _FIELDS['orders']},
                        }
                records = [selected[key] for key in sorted(selected)]
    except sqlite3.Error:
        raise TraderError('E_STORAGE', 'Cannot read the broker history cache') from None
    coverage = []
    for day_offset in range((last - first).days + 1):
        day = (first + timedelta(days=day_offset)).isoformat()
        stats = by_day.get(day, {'observations': 0, 'complete_observations': 0,
                                 'observation_seq': None, 'complete_seq': None})
        observed, complete = stats['observations'], stats['complete_observations']
        coverage.append({'trading_day': day,
                         'status': 'OBSERVED_PARTIAL' if complete else
                                   'OBSERVED_INCOMPLETE' if observed else 'NOT_OBSERVED',
                         'complete_day': False,
                         'observation_count': observed,
                         'complete_observation_count': complete,
                         'latest_observation_event_seq': (str(stats['observation_seq'])
                                                          if stats['observation_seq'] is not None else None),
                         'latest_complete_event_seq': (str(stats['complete_seq'])
                                                       if stats['complete_seq'] is not None else None),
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
        _scope(db, account_key)
        checkpoint = db.execute('SELECT coalesce(max(snapshot_seq),0) FROM broker_snapshots').fetchone()[0]
        has_rows = checkpoint > 0
        if has_rows:
            latest_complete_seqs = [
                row[0] for row in db.execute('''SELECT MAX(snapshot_seq)
                    FROM broker_snapshots
                    WHERE snapshot_seq <= ? AND complete != 0
                    GROUP BY trading_day''', (checkpoint,)).fetchall()
                if row[0] is not None
            ]
            for start in range(0, len(latest_complete_seqs), 500):
                batch = latest_complete_seqs[start:start + 500]
                placeholders = ','.join('?' for _ in batch)
                for row in db.execute(f'''SELECT trading_day, observed_at_utc,
                        json_extract(payload_json, '$.funds') AS funds_json
                    FROM broker_snapshots
                    WHERE snapshot_seq IN ({placeholders})
                    ORDER BY snapshot_seq''', batch):
                    funds = _loads_cached_section(row['funds_json'], dict)
                    daily[row['trading_day']] = {
                        'trading_day': row['trading_day'], 'observed_at_utc': row['observed_at_utc'],
                        **{key: funds.get(key) for key in ('balance', 'pre_balance', 'available', 'margin',
                                                           'close_profit', 'position_profit', 'float_profit',
                                                           'commission', 'deposit', 'withdraw')},
                    }
            last_run_key = None
            last_row = None

            def _flush_trades_run(item_row):
                day = item_row['trading_day']
                gateway = item_row['gateway_identity']
                for trade in _loads_cached_section(item_row['trades_json'], list):
                    if type(trade) is not dict:
                        continue
                    identity = trade.get('trade_id')
                    if type(identity) is str and identity:
                        trades[(day, gateway, identity)] = trade

            for row in db.execute('''SELECT trading_day, gateway_identity,
                    json_extract(payload_json, '$.trades') AS trades_json
                FROM broker_snapshots
                WHERE snapshot_seq <= ? AND complete != 0
                ORDER BY snapshot_seq''', (checkpoint,)):
                run_key = (row['trading_day'], row['gateway_identity'], row['trades_json'])
                if run_key != last_run_key:
                    if last_row is not None:
                        _flush_trades_run(last_row)
                    last_run_key = run_key
                last_row = row
            if last_row is not None:
                _flush_trades_run(last_row)
        tables = _existing_tables(db)
        if 'historical_funds' in tables:
            for row in db.execute(
                'SELECT trading_day, payload_json, observed_at_utc FROM historical_funds ORDER BY trading_day'
            ):
                if row['trading_day'] not in daily:
                    funds = _loads_cached_section(row['payload_json'], dict)
                    daily[row['trading_day']] = {
                        'trading_day': row['trading_day'], 'observed_at_utc': row['observed_at_utc'],
                        **{key: funds.get(key) for key in ('balance', 'pre_balance', 'available', 'margin',
                                                           'close_profit', 'position_profit', 'float_profit',
                                                           'commission', 'deposit', 'withdraw')},
                    }
        if 'historical_trades' in tables:
            for row in db.execute(
                'SELECT trading_day, source_name, trade_id, payload_json FROM historical_trades '
                'ORDER BY trading_day, trade_id'
            ):
                key = (row['trading_day'], row['source_name'], row['trade_id'])
                if key not in trades:
                    trades[key] = _loads_cached_section(row['payload_json'], dict)
    return {'schema_version': 'BROKER_ACCOUNT_REPORT/1', 'account_key': account_key,
            'read_at_snapshot_seq': str(checkpoint),
            'coverage': 'OBSERVED_BROKER_SNAPSHOTS' if (has_rows or daily or trades) else 'NOT_SYNCHRONIZED',
            'daily': [daily[key] for key in sorted(daily)],
            'trades': [trades[key] for key in sorted(trades)]}
