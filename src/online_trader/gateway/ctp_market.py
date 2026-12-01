"""Read-only CTP MdApi client abstraction, bounded mailbox, and isolated subprocess host.

Architecture boundary (approved read-only exception):
- Only MdApi market-data subscription is permitted; never creates TraderApi,
  never touches the temporary execution Journal, and has no trading control
  pipe access.
- ``TQ_ONLY`` never imports any CTP DLL or starts a worker subprocess.
- Default isolation runs the native CTP MdApi receiver in a dedicated read-only
  child process communicating over bounded newline-delimited JSON IPC.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Iterable, Protocol

from online_trader.gateway.market_data import (
    CtpFeedConfig,
    MarketQuoteSnapshot,
    normalize_ctp_depth,
)


_LOGGER = logging.getLogger(__name__)
_IPC_PROTOCOL_VERSION = 'CTP_MD_WORKER/1'
_MAX_IPC_LINE_BYTES = 16_384
_KNOWN_CTP_MD_MODULES = ('openctp_ctp', 'ctp_md', 'ctp')

SOURCE_STATES = frozenset({
    'INIT',
    'CONNECTING',
    'LOGGING_IN',
    'SUBSCRIBING',
    'WAITING_FIRST_QUOTE',
    'READY',
    'DEGRADED',
    'RECONNECTING',
    'DISCONNECTED',
    'STOPPED',
})


@dataclass(frozen=True)
class CtpBindingProbe:
    """P0 dependency capability report for native CTP MdApi bindings."""

    available: bool
    module_name: str | None
    python_version: str
    reason_code: str


def probe_ctp_md_binding() -> CtpBindingProbe:
    """Check whether a supported read-only CTP MdApi binding is importable.

    Does not import legacy vnpy/V7/DSV runtimes and never loads DLLs during
    discovery (uses ``importlib.util.find_spec`` only).
    """
    py_ver = f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'
    for name in _KNOWN_CTP_MD_MODULES:
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            spec = None
        if spec is not None:
            return CtpBindingProbe(
                available=True,
                module_name=name,
                python_version=py_ver,
                reason_code='OK',
            )
    return CtpBindingProbe(
        available=False,
        module_name=None,
        python_version=py_ver,
        reason_code='CTP_BINDING_UNAVAILABLE',
    )


class LatestSlotMailbox:
    """Bounded per-contract latest-slot mailbox with coalescing & overflow counters.

    Thread-safe, non-blocking for both callback producers and the Owner consumer.
    """

    def __init__(self, *, max_contracts: int = 256) -> None:
        self._lock = threading.Lock()
        self._max_contracts = max(1, int(max_contracts))
        self._slots: dict[str, MarketQuoteSnapshot] = {}
        self.received_count: int = 0
        self.coalesced_count: int = 0
        self.dropped_overflow_count: int = 0

    def publish(self, snapshot: MarketQuoteSnapshot) -> None:
        with self._lock:
            self.received_count += 1
            contract_id = snapshot.contract_id
            if contract_id in self._slots:
                self.coalesced_count += 1
                self._slots[contract_id] = snapshot
                return
            if len(self._slots) >= self._max_contracts:
                self.dropped_overflow_count += 1
                return
            self._slots[contract_id] = snapshot

    def drain(self, *, max_items: int = 64) -> list[MarketQuoteSnapshot]:
        with self._lock:
            if not self._slots:
                return []
            items: list[MarketQuoteSnapshot] = []
            for key in list(self._slots.keys())[:max(1, int(max_items))]:
                items.append(self._slots.pop(key))
            return items

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                'pending_slots': len(self._slots),
                'received_count': self.received_count,
                'coalesced_count': self.coalesced_count,
                'dropped_overflow_count': self.dropped_overflow_count,
            }


class ReadOnlyMarketFeedClient(Protocol):
    """Non-blocking interface consumed on the Owner thread."""

    def start(self, contracts: Iterable[str]) -> None:
        ...

    def update_subscriptions(self, contracts: Iterable[str]) -> None:
        ...

    def drain_snapshots(self, *, max_items: int = 64) -> list[MarketQuoteSnapshot]:
        ...

    def status(self) -> dict[str, Any]:
        ...

    def close(self, *, timeout_seconds: float = 2.0) -> None:
        ...


class InMemoryAuxMarketFeedClient:
    """Injectable pure-Python auxiliary feed client for P1/P2 offline replay & fault tests."""

    def __init__(self, *, source: str = 'CTP', source_instance: str = 'ctp-injected', max_contracts: int = 256) -> None:
        self.source = source
        self.source_instance = source_instance
        self._mailbox = LatestSlotMailbox(max_contracts=max_contracts)
        self._state = 'INIT'
        self._reason: str | None = None
        self._epoch = 1
        self._recv_seq = 0
        self._contracts: set[str] = set()

    def start(self, contracts: Iterable[str]) -> None:
        self._contracts = {str(c) for c in contracts}
        self._state = 'WAITING_FIRST_QUOTE'
        self._reason = None

    def update_subscriptions(self, contracts: Iterable[str]) -> None:
        self._contracts = {str(c) for c in contracts}

    def set_state(self, state: str, *, reason: str | None = None, bump_epoch: bool = False) -> None:
        if state not in SOURCE_STATES:
            raise ValueError(f'Unknown source state: {state!r}')
        if bump_epoch:
            self._epoch += 1
        self._state = state
        self._reason = reason

    def inject_snapshot(self, snapshot: MarketQuoteSnapshot) -> None:
        if self._state == 'STOPPED':
            return
        if self._contracts and snapshot.contract_id not in self._contracts:
            return
        if self._state == 'WAITING_FIRST_QUOTE' and snapshot.quality == 'VALID':
            self._state = 'READY'
        self._mailbox.publish(snapshot)

    def inject_ctp_raw(
        self,
        contract_id: str,
        raw_depth: dict[str, Any],
        *,
        tick_size: str | None = None,
        trading_day: str | None = None,
        session_id: str | None = None,
        source_time_utc: str | None = None,
        received_mono_ns: int | None = None,
    ) -> MarketQuoteSnapshot:
        self._recv_seq += 1
        snap = normalize_ctp_depth(
            raw_depth,
            contract_id=contract_id,
            source_epoch=self._epoch,
            recv_seq=self._recv_seq,
            received_mono_ns=time.monotonic_ns() if received_mono_ns is None else int(received_mono_ns),
            tick_size=tick_size,
            trading_day=trading_day,
            session_id=session_id,
            source_time_utc=source_time_utc,
            source_instance=self.source_instance,
        )
        self.inject_snapshot(snap)
        return snap

    def drain_snapshots(self, *, max_items: int = 64) -> list[MarketQuoteSnapshot]:
        return self._mailbox.drain(max_items=max_items)

    def status(self) -> dict[str, Any]:
        return {
            'source': self.source,
            'source_instance': self.source_instance,
            'isolation_mode': 'IN_MEMORY',
            'state': self._state,
            'reason': self._reason,
            'source_epoch': self._epoch,
            'subscribed_contracts': sorted(self._contracts),
            'mailbox': self._mailbox.stats(),
        }

    def close(self, *, timeout_seconds: float = 2.0) -> None:
        self._state = 'STOPPED'
        self._reason = 'CLOSED'


def resolve_ctp_worker_command(python_executable: str | None = None) -> list[str]:
    """Build the read-only CTP worker launch command for source and frozen EXE builds."""
    if python_executable is not None:
        return [python_executable, '-m', 'online_trader.gateway.ctp_worker']
    if getattr(sys, 'frozen', False):
        exe = Path(sys.executable).resolve()
        cli_candidate = exe.with_name('OnlineTraderCLI.exe')
        launcher = cli_candidate if cli_candidate.is_file() else exe
        return [str(launcher), '--ctp-md-worker']
    return [sys.executable, '-m', 'online_trader.gateway.ctp_worker']


class SubprocessCtpMarketClient:
    """Isolated read-only subprocess host for native CTP MdApi reception.

    The child process has no trading control pipe access and no Journal access.
    All I/O happens on a daemon reader thread that writes only to a bounded
    ``LatestSlotMailbox``; the Owner thread never blocks on subprocess calls.
    """

    def __init__(
        self,
        config: CtpFeedConfig,
        *,
        boot_id: str,
        python_executable: str | None = None,
    ) -> None:
        self.config = config
        self.boot_id = str(boot_id)
        self._python_override = python_executable
        self._mailbox = LatestSlotMailbox(max_contracts=min(512, max(64, config.max_queue_size)))
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._state = 'INIT'
        self._reason: str | None = None
        self._worker_epoch = 0
        self._recv_seq = 0
        self._contracts: set[str] = set()
        self._dropped_ipc_lines = 0
        self._stopped = False

    def start(self, contracts: Iterable[str]) -> None:
        with self._lock:
            self._contracts = {str(c) for c in contracts}
            if self._stopped or not self.config.enabled:
                self._state = 'STOPPED'
                return
            probe = probe_ctp_md_binding()
            if not probe.available:
                self._state = 'DEGRADED'
                self._reason = probe.reason_code
                return
            self._worker_epoch += 1
            self._state = 'CONNECTING'
            self._reason = None
            try:
                self._proc = subprocess.Popen(
                    resolve_ctp_worker_command(self._python_override),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding='utf-8',
                    bufsize=1,
                )
            except OSError as exc:
                self._proc = None
                self._state = 'DEGRADED'
                self._reason = f'WORKER_SPAWN_FAILED:{type(exc).__name__}'
                return
            epoch = self._worker_epoch
            self._send_control_locked({
                'protocol': _IPC_PROTOCOL_VERSION,
                'kind': 'INIT',
                'boot_id': self.boot_id,
                'worker_epoch': epoch,
                'front_profile_id': self.config.front_profile_id,
                'front_url': self.config.front_url,
                'broker_id': self.config.broker_id,
                'contracts': sorted(self._contracts),
            })
            self._reader_thread = threading.Thread(
                target=self._reader_loop,
                args=(self._proc, epoch),
                name=f'ctp-md-reader-{epoch}',
                daemon=True,
            )
            self._reader_thread.start()

    def update_subscriptions(self, contracts: Iterable[str]) -> None:
        with self._lock:
            new_set = {str(c) for c in contracts}
            if new_set == self._contracts:
                return
            self._contracts = new_set
            if self._proc is not None and self._proc.poll() is None:
                self._send_control_locked({
                    'protocol': _IPC_PROTOCOL_VERSION,
                    'kind': 'SUBSCRIBE',
                    'boot_id': self.boot_id,
                    'worker_epoch': self._worker_epoch,
                    'contracts': sorted(self._contracts),
                })

    def _send_control_locked(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        try:
            proc.stdin.write(json.dumps(payload, separators=(',', ':')) + '\n')
            proc.stdin.flush()
        except OSError:
            self._state = 'DEGRADED'
            self._reason = 'WORKER_IPC_WRITE_FAILED'

    def _reader_loop(self, proc: subprocess.Popen[str], epoch: int) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            while True:
                line = stdout.readline(_MAX_IPC_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > _MAX_IPC_LINE_BYTES:
                    with self._lock:
                        self._dropped_ipc_lines += 1
                    continue
                self._handle_worker_line(line, epoch)
        except Exception as exc:
            _LOGGER.warning('CTP read-only worker reader terminated: %s', exc)
        finally:
            with self._lock:
                if epoch == self._worker_epoch and not self._stopped and self._state != 'STOPPED':
                    self._state = 'DISCONNECTED'
                    self._reason = f'WORKER_EXITED:{proc.poll()}'

    def _handle_worker_line(self, line: str, epoch: int) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            with self._lock:
                self._dropped_ipc_lines += 1
            return
        if not isinstance(msg, dict) or msg.get('protocol') != _IPC_PROTOCOL_VERSION:
            with self._lock:
                self._dropped_ipc_lines += 1
            return
        if msg.get('boot_id') != self.boot_id or msg.get('worker_epoch') != epoch:
            with self._lock:
                self._dropped_ipc_lines += 1
            return
        kind = msg.get('kind')
        if kind == 'STATE':
            next_state = msg.get('state')
            with self._lock:
                if epoch == self._worker_epoch and next_state in SOURCE_STATES:
                    self._state = next_state
                    self._reason = msg.get('reason')
            return
        if kind == 'QUOTE':
            contract_id = msg.get('contract_id')
            raw = msg.get('raw')
            if not isinstance(contract_id, str) or not isinstance(raw, dict):
                return
            with self._lock:
                if epoch != self._worker_epoch or contract_id not in self._contracts:
                    return
                self._recv_seq += 1
                seq = self._recv_seq
            snap = normalize_ctp_depth(
                raw,
                contract_id=contract_id,
                source_epoch=epoch,
                recv_seq=seq,
                received_mono_ns=int(msg.get('received_mono_ns') or time.monotonic_ns()),
                received_utc_ns=msg.get('received_utc_ns'),
                tick_size=msg.get('tick_size'),
                trading_day=msg.get('trading_day'),
                session_id=msg.get('session_id'),
                source_time_utc=msg.get('source_time_utc'),
                source_instance=str(msg.get('source_instance') or 'ctp-md-subprocess'),
            )
            if snap.quality == 'VALID':
                with self._lock:
                    if epoch == self._worker_epoch and self._state == 'WAITING_FIRST_QUOTE':
                        self._state = 'READY'
            self._mailbox.publish(snap)

    def drain_snapshots(self, *, max_items: int = 64) -> list[MarketQuoteSnapshot]:
        return self._mailbox.drain(max_items=max_items)

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = bool(self._proc is not None and self._proc.poll() is None)
            return {
                'source': 'CTP',
                'source_instance': self.config.front_profile_id or 'ctp-md-subprocess',
                'isolation_mode': self.config.isolation_mode,
                'state': self._state,
                'reason': self._reason,
                'source_epoch': self._worker_epoch,
                'worker_alive': alive,
                'subscribed_contracts': sorted(self._contracts),
                'dropped_ipc_lines': self._dropped_ipc_lines,
                'mailbox': self._mailbox.stats(),
            }

    def close(self, *, timeout_seconds: float = 2.0) -> None:
        with self._lock:
            self._stopped = True
            self._state = 'STOPPED'
            self._reason = 'CLOSED'
            proc = self._proc
            self._proc = None
            if proc is not None and proc.poll() is None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.write(json.dumps({
                            'protocol': _IPC_PROTOCOL_VERSION,
                            'kind': 'STOP',
                            'boot_id': self.boot_id,
                            'worker_epoch': self._worker_epoch,
                        }) + '\n')
                        proc.stdin.flush()
                        proc.stdin.close()
                except OSError:
                    pass
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=max(0.2, float(timeout_seconds)))
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
