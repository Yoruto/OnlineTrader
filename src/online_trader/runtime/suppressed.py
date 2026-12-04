"""Rate-limited visibility for deliberately suppressed, non-trading errors.

Some best-effort paths (status publication, view polling, cache queues) must not raise into the trading or UI loop,
but a permanently failing path must not stay invisible either. ``log_suppressed`` logs one WARNING per
(site, exception type) per interval, with the exception type and error code only (no message text, which can carry
paths or other sensitive detail).
"""

from __future__ import annotations

import logging
import threading
import time

_DEFAULT_INTERVAL_SECONDS = 60.0
_last_logged_monotonic: dict[tuple[str, str], float] = {}
_lock = threading.Lock()


def log_suppressed(
    logger: logging.Logger,
    site: str,
    error: BaseException,
    *,
    interval_seconds: float = _DEFAULT_INTERVAL_SECONDS,
) -> bool:
    """Log the suppressed error unless the same (site, type) was logged within ``interval_seconds``."""
    key = (site, type(error).__name__)
    now_seconds = time.monotonic()
    with _lock:
        last_seconds = _last_logged_monotonic.get(key)
        if last_seconds is not None and now_seconds - last_seconds < interval_seconds:
            return False
        _last_logged_monotonic[key] = now_seconds
    logger.warning(
        'suppressed error at %s: type=%s code=%s', site, type(error).__name__, getattr(error, 'code', None),
    )
    return True
