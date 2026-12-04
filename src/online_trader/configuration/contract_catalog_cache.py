"""Rebuildable on-disk cache of the last successfully read futures contract catalog.

The cache only carries public contract codes (no credentials, no account facts). It is a convenience for the
symbol editor when the live catalog read is slow or fails; it is never a trading authority and every load
re-filters expired contracts.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import tempfile

from online_trader.configuration.instrument_identity import filter_active_contracts

CATALOG_CACHE_SCHEMA = 'ONLINE_TRADER_CONTRACT_CATALOG_CACHE/1'
CATALOG_CACHE_RELATIVE_PATH = Path('cache') / 'contract-catalog.json'
_MAX_CACHE_BYTES = 4 * 1024 * 1024
_MAX_CACHE_CONTRACTS = 20_000

_LOG = logging.getLogger(__name__)


def catalog_cache_path(runtime_root: Path) -> Path:
    return Path(runtime_root) / CATALOG_CACHE_RELATIVE_PATH


def save_catalog_cache(path: Path, contracts: object, *, saved_at_utc: datetime | None = None) -> bool:
    """Atomically persist active contracts; return False when there is nothing valid to store."""
    active = filter_active_contracts(contracts)
    if not active or len(active) > _MAX_CACHE_CONTRACTS:
        return False
    stamp = (saved_at_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    payload = {
        'schema': CATALOG_CACHE_SCHEMA,
        'saved_at_utc': stamp.isoformat(timespec='seconds'),
        'contracts': active,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode='w', encoding='utf-8', dir=path.parent, prefix='.contract-catalog-', suffix='.tmp', delete=False,
    ) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
    return True


def load_catalog_cache(path: Path) -> tuple[tuple[str, ...], datetime] | None:
    """Return (non-expired contracts, saved_at_utc) or None when the cache is missing, invalid or all expired.

    A damaged cache is treated as absent (it is rebuilt by the next successful live read); the reason is logged.
    """
    try:
        if not path.is_file() or path.stat().st_size > _MAX_CACHE_BYTES:
            return None
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        _LOG.warning('contract catalog cache unreadable: %s', type(error).__name__)
        return None
    if not isinstance(payload, dict) or payload.get('schema') != CATALOG_CACHE_SCHEMA:
        return None
    raw_contracts = payload.get('contracts')
    saved_text = payload.get('saved_at_utc')
    if not isinstance(raw_contracts, list) or not isinstance(saved_text, str):
        return None
    try:
        saved_at = datetime.fromisoformat(saved_text)
    except ValueError:
        return None
    if saved_at.tzinfo is None:
        return None
    contracts = filter_active_contracts(raw_contracts[:_MAX_CACHE_CONTRACTS])
    if not contracts:
        return None
    return tuple(contracts), saved_at.astimezone(timezone.utc)
