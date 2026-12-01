"""Normalized immutable market-quote contract and forward-compatible feed config.

Zero Qt or trading SDK dependencies. Designed so ``market_data`` configuration
can start as an optional standalone ``market-data.json`` file and later embed
directly into ``runtime.json`` without changing the section parser or schema.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
from typing import Any, Mapping


MARKET_QUOTE_SCHEMA = 'MARKET_QUOTE/1'
MARKET_DATA_CONFIG_SCHEMA = 'ONLINE_TRADER_MARKET_DATA/1'
MARKET_DATA_CONFIG_FILENAME = 'market-data.json'
_MAX_CONFIG_BYTES = 131_072

FEED_MODES = frozenset({'TQ_ONLY', 'DUAL_OBSERVE', 'DUAL_SELECTED'})
FEED_SOURCES = frozenset({'TQ', 'CTP'})
CTP_ISOLATION_MODES = frozenset({'SUBPROCESS', 'IN_PROCESS_EXPERIMENTAL'})
CTP_SENTINEL_THRESHOLD = 1e100


def clean_decimal_price(value: Any, *, allow_zero: bool = False) -> str | None:
    """Normalize a numeric/string price, filtering NaN/Inf/CTP DBL_MAX sentinels."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or abs(value) >= CTP_SENTINEL_THRESHOLD:
            return None
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, ValueError):
        return None
    if not dec.is_finite() or abs(dec) >= Decimal('1e100'):
        return None
    if allow_zero:
        if dec < 0:
            return None
    elif dec <= 0:
        return None
    text = format(dec.normalize(), 'f')
    return '0' if text in {'-0', '-0.0'} else text


def normalize_utc_z(value: Any) -> str | None:
    """Normalize an ISO-8601 timestamp with offset to canonical UTC ending in 'Z'."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def clean_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or abs(value) >= CTP_SENTINEL_THRESHOLD:
            return None
        if value != int(value):
            return None
        value = int(value)
    if not isinstance(value, int):
        try:
            value = int(str(value).strip())
        except (TypeError, ValueError):
            return None
    return value if value >= 0 else None


@dataclass(frozen=True)
class CtpFeedConfig:
    """Optional read-only CTP MdApi configuration (never configures TraderApi)."""

    enabled: bool = False
    front_profile_id: str | None = None
    front_url: str | None = None
    broker_id: str | None = None
    credential_reference: str | None = None
    isolation_mode: str = 'SUBPROCESS'
    reconnect_backoff_seconds: tuple[int, ...] = (1, 2, 5, 10, 30)
    max_queue_size: int = 512


@dataclass(frozen=True)
class DualFeedRecordingConfig:
    """Optional bounded local raw-comparison recording config (disabled by default)."""

    enabled: bool = False
    directory: str | None = None
    max_file_bytes: int = 8 * 1024 * 1024
    max_total_bytes: int = 64 * 1024 * 1024
    max_files: int = 8
    max_duration_seconds: int = 14_400
    max_buffer_items: int = 2_048


@dataclass(frozen=True)
class MarketDataConfig:
    """Normalized dual market-feed settings decoupled from file placement."""

    mode: str = 'TQ_ONLY'
    preferred_source: str = 'TQ'
    auto_failover_enabled: bool = False
    compare_tolerance_ms: int = 500
    summary_interval_seconds: int = 10
    ctp: CtpFeedConfig = field(default_factory=CtpFeedConfig)
    recording: DualFeedRecordingConfig = field(default_factory=DualFeedRecordingConfig)

    @property
    def effective_mode_p1(self) -> str:
        """P1/P2 only enables TQ_ONLY or DUAL_OBSERVE; TQ stays authoritative."""
        if self.mode == 'TQ_ONLY' or not self.ctp.enabled:
            return 'TQ_ONLY'
        return 'DUAL_OBSERVE'


def _parse_ctp_section(raw: Mapping[str, Any] | None) -> CtpFeedConfig:
    if raw is None:
        return CtpFeedConfig()
    if not isinstance(raw, Mapping):
        raise ValueError('market_data.ctp must be an object')
    allowed = {
        'enabled', 'front_profile_id', 'front_url', 'broker_id',
        'credential_reference', 'isolation_mode', 'reconnect_backoff_seconds',
        'max_queue_size',
    }
    unknown = set(raw.keys()) - allowed
    if unknown:
        raise ValueError(f'Unsupported market_data.ctp fields: {sorted(unknown)}')
    enabled = raw.get('enabled', False)
    if not isinstance(enabled, bool):
        raise ValueError('market_data.ctp.enabled must be boolean')
    isolation = raw.get('isolation_mode', 'SUBPROCESS')
    if isolation not in CTP_ISOLATION_MODES:
        raise ValueError(f'Unsupported isolation_mode: {isolation!r}')
    raw_backoff = raw.get('reconnect_backoff_seconds', (1, 2, 5, 10, 30))
    if not isinstance(raw_backoff, (list, tuple)) or not raw_backoff:
        raise ValueError('reconnect_backoff_seconds must be a non-empty integer list')
    backoff: list[int] = []
    for item in raw_backoff:
        if isinstance(item, bool) or not isinstance(item, int) or not (1 <= item <= 300):
            raise ValueError('reconnect_backoff_seconds entries must be integers in [1, 300]')
        backoff.append(item)
    max_queue = raw.get('max_queue_size', 512)
    if isinstance(max_queue, bool) or not isinstance(max_queue, int) or not (16 <= max_queue <= 16_384):
        raise ValueError('max_queue_size must be an integer in [16, 16384]')

    def _opt_str(key: str) -> str | None:
        val = raw.get(key)
        if val is None:
            return None
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f'market_data.ctp.{key} must be a non-empty string or null')
        return val.strip()

    front_url = _opt_str('front_url')
    if front_url is not None and not (front_url.startswith('tcp://') or front_url.startswith('ssl://')):
        raise ValueError('market_data.ctp.front_url must start with tcp:// or ssl://')

    return CtpFeedConfig(
        enabled=enabled,
        front_profile_id=_opt_str('front_profile_id'),
        front_url=front_url,
        broker_id=_opt_str('broker_id'),
        credential_reference=_opt_str('credential_reference'),
        isolation_mode=isolation,
        reconnect_backoff_seconds=tuple(backoff),
        max_queue_size=max_queue,
    )


def _parse_recording_section(raw: Mapping[str, Any] | None) -> DualFeedRecordingConfig:
    if raw is None:
        return DualFeedRecordingConfig()
    if not isinstance(raw, Mapping):
        raise ValueError('market_data.recording must be an object')
    allowed = {
        'enabled', 'directory', 'max_file_bytes', 'max_total_bytes',
        'max_files', 'max_duration_seconds', 'max_buffer_items',
    }
    unknown = set(raw.keys()) - allowed
    if unknown:
        raise ValueError(f'Unsupported market_data.recording fields: {sorted(unknown)}')
    enabled = raw.get('enabled', False)
    if not isinstance(enabled, bool):
        raise ValueError('market_data.recording.enabled must be boolean')
    directory = raw.get('directory')
    if directory is not None and (not isinstance(directory, str) or not directory.strip()):
        raise ValueError('market_data.recording.directory must be a non-empty string or null')

    def _int_bound(key: str, default: int, lo: int, hi: int) -> int:
        val = raw.get(key, default)
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(f'market_data.recording.{key} must be an integer in [{lo}, {hi}]')
        return val

    max_file = _int_bound('max_file_bytes', 8 * 1024 * 1024, 65_536, 128 * 1024 * 1024)
    max_total = _int_bound('max_total_bytes', 64 * 1024 * 1024, max_file, 1024 * 1024 * 1024)
    return DualFeedRecordingConfig(
        enabled=enabled,
        directory=None if directory is None else directory.strip(),
        max_file_bytes=max_file,
        max_total_bytes=max_total,
        max_files=_int_bound('max_files', 8, 1, 64),
        max_duration_seconds=_int_bound('max_duration_seconds', 14_400, 60, 86_400),
        max_buffer_items=_int_bound('max_buffer_items', 2_048, 64, 32_768),
    )


def parse_market_data_section(raw: Mapping[str, Any] | None) -> MarketDataConfig:
    """Parse a ``market_data`` dict from either a standalone or unified config."""
    if raw is None:
        return MarketDataConfig()
    if not isinstance(raw, Mapping):
        raise ValueError('market_data section must be an object')
    allowed = {
        'mode', 'preferred_source', 'auto_failover_enabled',
        'compare_tolerance_ms', 'summary_interval_seconds', 'ctp', 'recording',
    }
    unknown = set(raw.keys()) - allowed
    if unknown:
        raise ValueError(f'Unsupported market_data fields: {sorted(unknown)}')
    mode = raw.get('mode', 'TQ_ONLY')
    if mode not in FEED_MODES:
        raise ValueError(f'Unsupported market_data.mode: {mode!r}')
    preferred = raw.get('preferred_source', 'TQ')
    if preferred not in FEED_SOURCES:
        raise ValueError(f'Unsupported market_data.preferred_source: {preferred!r}')
    auto_failover = raw.get('auto_failover_enabled', False)
    if not isinstance(auto_failover, bool):
        raise ValueError('auto_failover_enabled must be boolean')
    tol = raw.get('compare_tolerance_ms', 500)
    if isinstance(tol, bool) or not isinstance(tol, int) or not (0 <= tol <= 5_000):
        raise ValueError('compare_tolerance_ms must be an integer in [0, 5000]')
    summary_sec = raw.get('summary_interval_seconds', 10)
    if isinstance(summary_sec, bool) or not isinstance(summary_sec, int) or not (1 <= summary_sec <= 300):
        raise ValueError('summary_interval_seconds must be an integer in [1, 300]')
    ctp = _parse_ctp_section(raw.get('ctp'))
    recording = _parse_recording_section(raw.get('recording'))
    return MarketDataConfig(
        mode=mode,
        preferred_source=preferred,
        auto_failover_enabled=auto_failover,
        compare_tolerance_ms=tol,
        summary_interval_seconds=summary_sec,
        ctp=ctp,
        recording=recording,
    )


def load_market_data_config(
    runtime_root: Path | str | None = None,
    *,
    embedded_section: Mapping[str, Any] | None = None,
) -> tuple[MarketDataConfig, dict[str, Any]]:
    """Load optional dual market-feed settings with fail-safe TQ_ONLY fallback.

    Precedence (for future main-config integration):
    1. ``embedded_section`` (e.g. ``runtime.json["market_data"]``)
    2. Optional standalone ``<runtime_root>/market-data.json``
    3. Default ``TQ_ONLY``
    """
    if embedded_section is not None:
        try:
            cfg = parse_market_data_section(embedded_section)
            return cfg, {'source': 'EMBEDDED', 'status': 'LOADED', 'reason_code': 'OK'}
        except (ValueError, TypeError) as exc:
            return MarketDataConfig(), {
                'source': 'EMBEDDED',
                'status': 'INVALID_FALLBACK_TQ_ONLY',
                'reason_code': 'MARKET_DATA_CONFIG_INVALID',
                'detail': str(exc),
            }
    if runtime_root is None:
        return MarketDataConfig(), {'source': 'DEFAULT', 'status': 'TQ_ONLY', 'reason_code': 'NO_CONFIG'}
    root = Path(runtime_root).resolve()
    candidate = (root / MARKET_DATA_CONFIG_FILENAME).resolve()
    if not candidate.is_relative_to(root):
        return MarketDataConfig(), {
            'source': 'STANDALONE_FILE',
            'status': 'INVALID_FALLBACK_TQ_ONLY',
            'reason_code': 'MARKET_DATA_CONFIG_PATH_INVALID',
        }
    if not candidate.is_file():
        return MarketDataConfig(), {
            'source': 'DEFAULT',
            'status': 'TQ_ONLY',
            'reason_code': 'MARKET_DATA_CONFIG_ABSENT',
        }
    try:
        raw_bytes = candidate.read_bytes()
        if len(raw_bytes) > _MAX_CONFIG_BYTES:
            raise ValueError('Config file exceeds size limit')
        payload = json.loads(raw_bytes.decode('utf-8-sig'))
        if not isinstance(payload, Mapping):
            raise ValueError('Root JSON must be an object')
        schema = payload.get('schema_version')
        if schema is not None and schema != MARKET_DATA_CONFIG_SCHEMA:
            raise ValueError(f'Unsupported schema_version: {schema!r}')
        section = payload.get('market_data') if 'market_data' in payload else {
            k: v for k, v in payload.items() if k != 'schema_version'
        }
        cfg = parse_market_data_section(section)
        meta: dict[str, Any] = {
            'source': 'STANDALONE_FILE',
            'path': str(candidate),
            'status': 'LOADED',
            'reason_code': 'OK',
        }
        if cfg.mode == 'DUAL_SELECTED':
            meta['notice'] = 'DUAL_SELECTED_NOT_ENABLED_IN_P1'
        return cfg, meta
    except (OSError, ValueError, TypeError) as exc:
        return MarketDataConfig(), {
            'source': 'STANDALONE_FILE',
            'path': str(candidate),
            'status': 'INVALID_FALLBACK_TQ_ONLY',
            'reason_code': 'MARKET_DATA_CONFIG_INVALID',
            'detail': str(exc),
        }


@dataclass(frozen=True)
class MarketQuoteSnapshot:
    """Immutable internal snapshot (MARKET_QUOTE/1) from one market data source.

    Timestamp semantics:
    - ``source_time_raw`` / ``source_time_utc``: exchange/market timestamp carried by the quote.
    - ``received_mono_ns``: monotonic host timestamp when the program first observed this quote.
    - ``owner_consumed_mono_ns``: monotonic host timestamp when the Owner loop consumed it.
    """

    contract_id: str
    source: str  # 'TQ' | 'CTP'
    source_instance: str
    source_epoch: int
    recv_seq: int
    trading_day: str | None
    session_id: str | None
    source_time_raw: str | None
    source_time_utc: str | None
    source_precision_ns: int | None
    received_mono_ns: int
    received_utc_ns: int | None
    last: str | None
    day_high: str | None
    day_low: str | None
    bid1: str | None
    ask1: str | None
    tick_size: str | None
    lower_limit: str | None
    upper_limit: str | None
    bid_volume1: int | None = None
    ask_volume1: int | None = None
    volume: int | None = None
    turnover: str | None = None
    open_interest: int | None = None
    candle_id: str | None = None
    native_candle_ns: str | None = None
    quality: str = 'VALID'
    reject_reason: str | None = None
    meta_revision: str | None = None
    owner_consumed_mono_ns: int | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            'schema_version': MARKET_QUOTE_SCHEMA,
            'contract_id': self.contract_id,
            'source': self.source,
            'source_instance': self.source_instance,
            'source_epoch': self.source_epoch,
            'recv_seq': self.recv_seq,
            'trading_day': self.trading_day,
            'session_id': self.session_id,
            'source_time_raw': self.source_time_raw,
            'source_time_utc': self.source_time_utc,
            'received_mono_ns': self.received_mono_ns,
            'owner_consumed_mono_ns': self.owner_consumed_mono_ns,
            'last': self.last,
            'bid1': self.bid1,
            'ask1': self.ask1,
            'volume': self.volume,
            'quality': self.quality,
            'reject_reason': self.reject_reason,
        }


def normalize_tq_tick(
    contract_id: str,
    tick: Mapping[str, Any],
    *,
    observation: Mapping[str, Any] | None,
    source_epoch: int,
    recv_seq: int,
    received_mono_ns: int,
    received_utc_ns: int | None = None,
    owner_consumed_mono_ns: int | None = None,
    trading_day: str | None = None,
    session_id: str | None = None,
    volume: int | None = None,
    open_interest: int | None = None,
    bid_volume1: int | None = None,
    ask_volume1: int | None = None,
    meta_revision: str | None = None,
) -> MarketQuoteSnapshot:
    """Losslessly wrap an existing TqSdk adapter tick into ``MarketQuoteSnapshot``."""
    obs = observation or {}
    return MarketQuoteSnapshot(
        contract_id=contract_id,
        source='TQ',
        source_instance='tqsdk',
        source_epoch=int(source_epoch),
        recv_seq=int(recv_seq),
        trading_day=trading_day,
        session_id=session_id or obs.get('quote_session'),
        source_time_raw=obs.get('source_time_raw') or tick.get('native_quote_stamp'),
        source_time_utc=normalize_utc_z(obs.get('source_time_utc') or tick.get('native_time')),
        source_precision_ns=1_000_000,
        received_mono_ns=int(received_mono_ns),
        received_utc_ns=received_utc_ns,
        last=clean_decimal_price(tick.get('last')),
        day_high=clean_decimal_price(tick.get('day_high')),
        day_low=clean_decimal_price(tick.get('day_low')),
        bid1=clean_decimal_price(tick.get('bid1')),
        ask1=clean_decimal_price(tick.get('ask1')),
        tick_size=clean_decimal_price(tick.get('tick_size')),
        lower_limit=clean_decimal_price(tick.get('lower_limit')),
        upper_limit=clean_decimal_price(tick.get('upper_limit')),
        bid_volume1=clean_nonneg_int(bid_volume1),
        ask_volume1=clean_nonneg_int(ask_volume1),
        volume=clean_nonneg_int(volume),
        open_interest=clean_nonneg_int(open_interest),
        candle_id=tick.get('candle_id'),
        native_candle_ns=tick.get('native_candle_ns'),
        quality=str(obs.get('age_quality') or 'VALID'),
        reject_reason=obs.get('reason'),
        meta_revision=meta_revision,
        owner_consumed_mono_ns=owner_consumed_mono_ns,
    )


def normalize_ctp_depth(
    raw: Mapping[str, Any],
    *,
    contract_id: str,
    source_epoch: int,
    recv_seq: int,
    received_mono_ns: int,
    received_utc_ns: int | None = None,
    owner_consumed_mono_ns: int | None = None,
    tick_size: str | None = None,
    trading_day: str | None = None,
    session_id: str | None = None,
    source_time_utc: str | None = None,
    source_instance: str = 'ctp-md',
    meta_revision: str | None = None,
) -> MarketQuoteSnapshot:
    """Normalize a copied CTP DepthMarketData payload with strict sentinel filtering.

    Never fabricates missing fields from another source or local wall dates.
    """
    action_day = str(raw.get('ActionDay') or '').strip()
    raw_trading_day = str(raw.get('TradingDay') or '').strip()
    update_time = str(raw.get('UpdateTime') or '').strip()
    update_ms = clean_nonneg_int(raw.get('UpdateMillisec'))
    source_time_raw = (
        f'{action_day}|{raw_trading_day}|{update_time}.{update_ms:03d}'
        if update_time and update_ms is not None
        else f'{action_day}|{raw_trading_day}|{update_time}' if update_time else None
    )

    last = clean_decimal_price(raw.get('LastPrice'))
    day_high = clean_decimal_price(raw.get('HighestPrice'))
    day_low = clean_decimal_price(raw.get('LowestPrice'))
    bid1 = clean_decimal_price(raw.get('BidPrice1'))
    ask1 = clean_decimal_price(raw.get('AskPrice1'))
    lower_limit = clean_decimal_price(raw.get('LowerLimitPrice'))
    upper_limit = clean_decimal_price(raw.get('UpperLimitPrice'))

    quality = 'VALID'
    reject_reason = None
    if last is None and bid1 is None and ask1 is None:
        quality = 'INVALID'
        reject_reason = 'CTP_NO_VALID_PRICE'
    elif not update_time:
        quality = 'INVALID'
        reject_reason = 'CTP_UPDATE_TIME_MISSING'
    elif lower_limit is not None and upper_limit is not None and Decimal(lower_limit) > Decimal(upper_limit):
        quality = 'INVALID'
        reject_reason = 'CTP_LIMITS_INVERTED'
    elif day_high is not None and day_low is not None and Decimal(day_low) > Decimal(day_high):
        quality = 'INVALID'
        reject_reason = 'CTP_HIGH_LOW_INVERTED'

    normalized_raw_day = (
        f'{raw_trading_day[:4]}-{raw_trading_day[4:6]}-{raw_trading_day[6:8]}'
        if len(raw_trading_day) == 8 and raw_trading_day.isdigit()
        else (raw_trading_day or None)
    )

    return MarketQuoteSnapshot(
        contract_id=contract_id,
        source='CTP',
        source_instance=source_instance,
        source_epoch=int(source_epoch),
        recv_seq=int(recv_seq),
        trading_day=trading_day or normalized_raw_day,
        session_id=session_id,
        source_time_raw=source_time_raw,
        source_time_utc=normalize_utc_z(source_time_utc),
        source_precision_ns=1_000_000 if update_ms is not None else 1_000_000_000,
        received_mono_ns=int(received_mono_ns),
        received_utc_ns=received_utc_ns,
        last=last,
        day_high=day_high,
        day_low=day_low,
        bid1=bid1,
        ask1=ask1,
        tick_size=clean_decimal_price(tick_size),
        lower_limit=lower_limit,
        upper_limit=upper_limit,
        bid_volume1=clean_nonneg_int(raw.get('BidVolume1')),
        ask_volume1=clean_nonneg_int(raw.get('AskVolume1')),
        volume=clean_nonneg_int(raw.get('Volume')),
        turnover=clean_decimal_price(raw.get('Turnover'), allow_zero=True),
        open_interest=clean_nonneg_int(raw.get('OpenInterest')),
        candle_id=None,
        native_candle_ns=None,
        quality=quality,
        reject_reason=reject_reason,
        meta_revision=meta_revision,
        owner_consumed_mono_ns=owner_consumed_mono_ns,
    )
