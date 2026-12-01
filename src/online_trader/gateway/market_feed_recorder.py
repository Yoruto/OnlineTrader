"""Bounded, opt-in rotating JSONL recorder for P2 dual-feed research windows.

Design guarantees (proposal section 9):
- Disabled by default; never writes into ``account-history.db`` or the temporary
  execution Journal.
- Non-blocking on the Owner thread: ``record()`` pushes to a bounded queue and
  drops with an explicit counter when full rather than stalling trading.
- Enforces file size rotation, total byte quota, file count cap, and time window
  limit; strips credentials and never persists raw unredacted secrets.
"""

from __future__ import annotations

from collections import deque
import json
from pathlib import Path
import queue
import threading
import time
from typing import Any

from online_trader.gateway.market_data import DualFeedRecordingConfig, MarketQuoteSnapshot


class BoundedDualFeedRecorder:
    """Async rotating JSONL recorder with strict disk-quota and duration caps."""

    def __init__(
        self,
        config: DualFeedRecordingConfig,
        *,
        base_directory: Path | str | None,
        boot_id: str,
    ) -> None:
        self.config = config
        self.boot_id = str(boot_id)
        self._dir: Path | None = None
        if config.enabled:
            if config.directory:
                self._dir = Path(config.directory).resolve()
            elif base_directory is not None:
                self._dir = (Path(base_directory).resolve() / 'diagnostics' / 'dual-feed-recordings').resolve()

        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=max(64, int(config.max_buffer_items)))
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state = 'DISABLED' if not config.enabled else 'INIT'
        self._reason: str | None = None if config.enabled else 'RECORDING_DISABLED'
        self._started_mono_ns: int | None = None
        self._enqueued_count = 0
        self._written_count = 0
        self._dropped_count = 0
        self._bytes_written = 0
        self._file_index = 0
        self._files: deque[tuple[Path, int]] = deque()
        self._stopped = not config.enabled

    @property
    def active(self) -> bool:
        return self._state == 'RECORDING'

    def start(self) -> None:
        with self._lock:
            if not self.config.enabled or self._stopped:
                return
            if self._dir is None:
                self._state = 'DEGRADED'
                self._reason = 'RECORDING_DIRECTORY_UNAVAILABLE'
                return
            try:
                self._dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self._state = 'DEGRADED'
                self._reason = f'RECORDING_MKDIR_FAILED:{type(exc).__name__}'
                return
            self._started_mono_ns = time.monotonic_ns()
            self._state = 'RECORDING'
            self._reason = None
            self._thread = threading.Thread(
                target=self._writer_loop,
                name=f'dual-feed-recorder-{self.boot_id[:8]}',
                daemon=True,
            )
            self._thread.start()

    def record_snapshot(self, snapshot: MarketQuoteSnapshot) -> None:
        if not self.active:
            return
        if self._window_expired():
            self._stop_for_limit('STOPPED_WINDOW_EXPIRED')
            return
        payload = snapshot.to_summary_dict()
        payload['boot_id'] = self.boot_id
        payload['record_kind'] = 'QUOTE'
        try:
            self._queue.put_nowait(payload)
            with self._lock:
                self._enqueued_count += 1
        except queue.Full:
            with self._lock:
                self._dropped_count += 1

    def record_summary(self, summary: dict[str, Any]) -> None:
        if not self.active:
            return
        if self._window_expired():
            self._stop_for_limit('STOPPED_WINDOW_EXPIRED')
            return
        payload = {'record_kind': 'COMPARE_SUMMARY', 'boot_id': self.boot_id, 'summary': summary}
        try:
            self._queue.put_nowait(payload)
            with self._lock:
                self._enqueued_count += 1
        except queue.Full:
            with self._lock:
                self._dropped_count += 1

    def _window_expired(self) -> bool:
        started = self._started_mono_ns
        if started is None:
            return False
        elapsed_sec = (time.monotonic_ns() - started) / 1_000_000_000.0
        return elapsed_sec >= float(self.config.max_duration_seconds)

    def _stop_for_limit(self, reason: str) -> None:
        with self._lock:
            if self._state == 'RECORDING':
                self._state = reason
                self._reason = reason
                self._stopped = True

    def _open_next_file(self):
        assert self._dir is not None
        self._file_index += 1
        safe_boot = ''.join(ch for ch in self.boot_id if ch.isalnum() or ch in {'-', '_'})[:24] or 'boot'
        path = self._dir / f'dual-feed-{safe_boot}-{self._file_index:04d}.jsonl'
        handle = path.open('wb')
        self._files.append((path, 0))
        while len(self._files) > self.config.max_files:
            old_path, old_size = self._files.popleft()
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass
        return path, handle

    def _writer_loop(self) -> None:
        current_handle = None
        current_size = 0
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                if self._window_expired():
                    self._stop_for_limit('STOPPED_WINDOW_EXPIRED')
                    continue
                with self._lock:
                    if self._bytes_written >= self.config.max_total_bytes:
                        self._state = 'STOPPED_QUOTA'
                        self._reason = 'MAX_TOTAL_BYTES_REACHED'
                        self._stopped = True
                        continue
                line = (json.dumps(item, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
                if current_handle is None or (current_size + len(line)) > self.config.max_file_bytes:
                    if current_handle is not None:
                        current_handle.flush()
                        current_handle.close()
                    _, current_handle = self._open_next_file()
                    current_size = 0
                current_handle.write(line)
                current_size += len(line)
                with self._lock:
                    self._written_count += 1
                    self._bytes_written += len(line)
                    if self._files:
                        p, _ = self._files[-1]
                        self._files[-1] = (p, current_size)
        except OSError as exc:
            with self._lock:
                self._state = 'DEGRADED'
                self._reason = f'RECORDING_IO_ERROR:{type(exc).__name__}'
                self._stopped = True
        finally:
            if current_handle is not None:
                try:
                    current_handle.flush()
                    current_handle.close()
                except OSError:
                    pass

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                'enabled': self.config.enabled,
                'state': self._state,
                'reason': self._reason,
                'directory': None if self._dir is None else str(self._dir),
                'enqueued_count': self._enqueued_count,
                'written_count': self._written_count,
                'dropped_count': self._dropped_count,
                'bytes_written': self._bytes_written,
                'max_total_bytes': self.config.max_total_bytes,
                'file_count': len(self._files),
            }

    def close(self, *, timeout_seconds: float = 1.5) -> None:
        with self._lock:
            self._stopped = True
            if self._state == 'RECORDING':
                self._state = 'STOPPED'
                self._reason = 'CLOSED'
            thread = self._thread
        if thread is not None and thread.is_alive():
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                try:
                    self._queue.get_nowait()
                    self._queue.put_nowait(None)
                except queue.Empty:
                    pass
            thread.join(timeout=max(0.2, float(timeout_seconds)))
