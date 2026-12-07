"""Bounded, same-owner Windows control endpoint for Standalone Trading Runtime."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import queue
import threading
import time
from typing import Any
import uuid

from online_trader.contracts.codec import content_hash, encode_frame
from online_trader.dsv_runtime.standalone_projection import projection_batch
from online_trader.errors import TraderError
from online_trader.runtime.processes import TrustedClientGuard
from online_trader.runtime.streams import StreamHub
from online_trader.transport.named_pipe import PipeListener


OPERATIONS = frozenset({
    'PAUSE_NEW_ENTRIES',
    'STOP_DSV_STRATEGY',
    'ARM_ENTRIES',
    'FLATTEN_THEN_STOP',
    'BEGIN_TAKEOVER',
    'CONFIRM_TAKEOVER',
    'ENTER_MAINTENANCE',
    'MANUAL_OPEN',
    'MANUAL_CLOSE',
    'MANUAL_CLOSE_ALL',
    'CANCEL_SELECTED',
    'CANCEL_OWNED',
    'CANCEL_ACCOUNT_CONFIRMED',
    'REQUEST_RECONCILIATION',
    'RESUME_ORIGINAL_EXITS',
    'ADOPT_EXTERNAL_POSITION',
    'CANCEL_NATIVE_ACCOUNT',
    'SAFE_STOP_FOR_MAINTENANCE',
    'SAVE_DSV_PARAMETERS',
    'SET_ENTRY_POLICY',
})

WORKBENCH_PROTOCOL = 'ONLINE_TRADER_RUNTIME_WORKBENCH_COMMAND/1'

# Closed set of operations exposed by the local Workbench channel.
WORKBENCH_OPERATIONS = frozenset({
    'ADOPT_EXTERNAL_POSITION',
    'ARM_ENTRIES',
    'CANCEL_NATIVE_ACCOUNT',
    'CANCEL_OWNED',
    'CANCEL_SELECTED',
    'FLATTEN_THEN_STOP',
    'MANUAL_CLOSE',
    'MANUAL_CLOSE_ALL',
    'MANUAL_OPEN',
    'PAUSE_NEW_ENTRIES',
    'REQUEST_RECONCILIATION',
    'SAFE_STOP_FOR_MAINTENANCE',
    'SAVE_DSV_PARAMETERS',
    'SET_ENTRY_POLICY',
    'STOP_DSV_STRATEGY',
})

_STANDALONE_WORKBENCH_PUBLICATION_INTERVAL_NS = 750_000_000
_STANDALONE_ACCOUNT_PUBLICATION_INTERVAL_NS = 2_500_000_000


def _id() -> str:
    return uuid.uuid4().hex


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


@dataclass(eq=False)
class _Peer:
    connection: object
    connection_id: str = field(default_factory=_id)
    peer_id: str = field(default_factory=_id)
    outgoing: queue.Queue = field(default_factory=lambda: queue.Queue(256))
    closed: threading.Event = field(default_factory=threading.Event)
    ready: bool = False
    role: str | None = None
    instance_id: str | None = None
    stream_key: tuple | None = None
    stream_ready: bool = False
    last_seen: float = field(default_factory=time.monotonic)
    last_heartbeat: float = field(default_factory=time.monotonic)
    queued_bytes: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def enqueue(self, message: dict[str, Any]) -> None:
        size = len(encode_frame(message))
        with self.lock:
            if self.queued_bytes + size > 16 * 1024 * 1024:
                raise TraderError('E_QUEUE_OVERFLOW', 'Peer output queue is full')
            self.outgoing.put_nowait((message, size))
            self.queued_bytes += size

    def close(self) -> None:
        self.closed.set()
        self.connection.close()


class ControlServer:
    def __init__(
        self,
        owner: Any,
        pipe_name: str,
        *,
        trusted_client_pid=None,
        diagnostic_sink=None,
        direct_workbench: bool = False,
    ):
        self.kernel = owner
        self.listener = PipeListener(pipe_name)
        self._diagnostic_sink = diagnostic_sink
        self._target_owner = True
        self._trusted_client_pid = trusted_client_pid
        self._trusted_guard = TrustedClientGuard(trusted_client_pid)
        self._direct_workbench = bool(direct_workbench)
        self._wb_inbound: queue.Queue = queue.Queue(64)
        self._wb_waiting: list[tuple[Any, str, dict[str, Any], Any, threading.Event]] = []
        self._wb_slots = threading.Semaphore(16)
        self._wb_handlers: list[threading.Thread] = []
        self._wb_handlers_lock = threading.Lock()
        self._inbound: queue.Queue = queue.Queue(256)
        self._stop = threading.Event()
        self._peers: set[_Peer] = set()
        self._workers: list[threading.Thread] = []
        self._waiting: list[tuple[_Peer, dict[str, Any], Any]] = []
        self._peers_lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._inbound_bytes = 0
        self._registered: dict[str, tuple[int, str]] = {}
        self.streams = StreamHub(owner.boot_id, owner.account_key)
        snap = owner.snapshot()
        boundary = self._boundary(snap)
        self.streams.update(self._projection(snap), boundary, boundary)
        owner.take_committed_views()
        if hasattr(owner, 'set_stream_tracking'):
            owner.set_stream_tracking(False)
        self._sync_streams_force = False
        self._stream_peers: dict[tuple, _Peer] = {}
        self._last_progress_utc = _utc()
        self._last_progress_seq = int(boundary)

    def _diagnose_command(self, event_type: str, body=None, *, error_code=None, status=None) -> None:
        if self._diagnostic_sink is None:
            return
        body = body if isinstance(body, dict) else {}
        command_id = body.get('command_id')
        correlation = {'command_id': command_id} if isinstance(command_id, str) else {}
        payload: dict[str, Any] = {}
        operation = body.get('operation')
        if isinstance(operation, str):
            payload['operation'] = operation
        if isinstance(status, str):
            payload['status'] = status
        self._diagnostic_sink.record(
            event_type,
            component='COMMAND',
            priority='HIGH',
            severity='ERROR' if error_code else 'INFO',
            error_code=error_code,
            correlation=correlation,
            payload=payload,
        )

    def _projection(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        return projection_batch(snapshot)

    def _boundary(self, snapshot=None) -> str:
        if snapshot is None:
            reader = getattr(self.kernel, 'projection_sequence', None)
            if callable(reader):
                return str(reader())
            state = self.kernel.snapshot()
        else:
            state = snapshot
        return str(max(1, int(state.get('projection_seq') or state.get('sequence') or state.get('durable_seq') or 0)))

    def _peer_snapshot(self) -> tuple[_Peer, ...]:
        with self._peers_lock:
            return tuple(self._peers)

    def _publish_workbench(self, publication, *, standalone: bool = False, native_snapshot=None) -> None:
        del standalone, native_snapshot
        publication.publish(self.kernel.prepare_workbench_publication)
        self.kernel.publication_status = dict(publication.status)

    def _reply(self, peer: _Peer, request: dict[str, Any] | None, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        return {
            'protocol_version': '1.0',
            'type': kind,
            'message_id': _id(),
            'connection_id': peer.connection_id,
            'correlation_id': None if request is None else request['message_id'],
            'sent_at_utc': _utc(),
            'kernel_boot_id': self.kernel.boot_id,
            'account_key': self.kernel.account_key,
            'body': body,
        }

    def _reader(self, peer: _Peer) -> None:
        deadline = time.monotonic() + 5
        try:
            while not self._stop.is_set() and not peer.closed.is_set():
                if not peer.ready and time.monotonic() > deadline:
                    break
                try:
                    message = peer.connection.recv(timeout=5)
                except TraderError as exc:
                    if exc.code in {'E_TIMEOUT', 'E_PIPE_TIMEOUT'}:
                        continue
                    break
                size = len(encode_frame(message))
                with self._queue_lock:
                    if self._inbound_bytes + size > 8 * 1024 * 1024:
                        break
                    try:
                        self._inbound.put_nowait((peer, message, size))
                    except queue.Full:
                        break
                    self._inbound_bytes += size
        finally:
            peer.close()

    def _writer(self, peer: _Peer) -> None:
        try:
            while not self._stop.is_set() and not peer.closed.is_set():
                try:
                    message, size = peer.outgoing.get(timeout=0.1)
                except queue.Empty:
                    continue
                try:
                    peer.connection.send(message, timeout=5)
                finally:
                    with peer.lock:
                        peer.queued_bytes -= size
        except (TraderError, OSError):
            pass
        finally:
            peer.close()

    def _is_trusted_peer(self, peer_pid: int) -> bool:
        return self._trusted_guard.allows(peer_pid)

    def _handle_wb_connection(self, connection) -> None:
        """Serve one direct .workbench-control request without blocking the accept loop."""
        try:
            if not self._is_trusted_peer(connection.peer_pid):
                return
            request = connection.recv(timeout=2)
            done = threading.Event()
            holder: dict[str, Any] = {}
            try:
                self._wb_inbound.put_nowait((request, holder, done))
            except queue.Full:
                connection.send(
                    {
                        'protocol': WORKBENCH_PROTOCOL,
                        'request_id': request['request_id'],
                        'error': {'code': 'E_BUSY', 'message': 'Runtime Workbench command queue is full'},
                    },
                    timeout=2,
                )
                return
            if not done.wait(timeout=7.5):
                return
            connection.send(holder['response'], timeout=2)
        except (TraderError, OSError):
            pass
        finally:
            try:
                connection.close()
            except Exception:
                pass
            self._wb_slots.release()

    def _wb_acceptor(self, wb_listener: PipeListener) -> None:
        """Accept direct Workbench connections and hand each off to a bounded worker thread."""
        while not self._stop.is_set():
            try:
                connection = wb_listener.accept(timeout=0.2)
            except TraderError as exc:
                if exc.code in {'E_TIMEOUT', 'E_PIPE_TIMEOUT'}:
                    continue
                if self._stop.is_set():
                    break
                continue
            except OSError:
                if self._stop.is_set():
                    break
                continue
            if not self._wb_slots.acquire(blocking=False):
                try:
                    connection.close()
                except Exception:
                    pass
                continue
            worker = threading.Thread(target=self._handle_wb_connection, args=(connection,), daemon=True)
            worker.start()
            with self._wb_handlers_lock:
                self._wb_handlers = [t for t in self._wb_handlers if t.is_alive()]
                self._wb_handlers.append(worker)

    def _service_workbench_inbound(self, *, closing: bool = False) -> None:
        for _ in range(16):
            try:
                request, holder, done = self._wb_inbound.get_nowait()
            except queue.Empty:
                break
            req_id = request['request_id']
            op = request['operation']
            body = request['body']
            try:
                if closing and op != 'receipt':
                    raise TraderError('E_NOT_READY', 'Execution owner is closing; no new command is accepted')
                if op == 'preview-config':
                    result = self.kernel.preview_workbench_config(body)
                    holder['response'] = {'protocol': WORKBENCH_PROTOCOL, 'request_id': req_id, 'result': result}
                    done.set()
                elif op == 'receipt':
                    if body.keys() != {'command_id'}:
                        raise TraderError('E_SCHEMA', 'Provide only the original command ID to query its receipt')
                    result = self.kernel.query_workbench_receipt(
                        body['command_id'],
                        allowed_operations=WORKBENCH_OPERATIONS,
                    )
                    holder['response'] = {'protocol': WORKBENCH_PROTOCOL, 'request_id': req_id, 'result': result}
                    done.set()
                elif op == 'submit':
                    self._diagnose_command('RUNTIME_COMMAND_RECEIVED', body)
                    fut = self.kernel.submit_workbench_command(
                        body,
                        allowed_operations=WORKBENCH_OPERATIONS,
                    )
                    self._wb_waiting.append((holder, req_id, body, fut, done))
                else:
                    raise TraderError('E_SCHEMA', 'Unknown Runtime Workbench command operation')
            except TraderError as error:
                if op == 'submit':
                    self._diagnose_command('RUNTIME_COMMAND_REJECTED', body, error_code=error.code)
                holder['response'] = {
                    'protocol': WORKBENCH_PROTOCOL,
                    'request_id': req_id,
                    'error': {'code': error.code, 'message': str(error)},
                }
                done.set()
            except Exception as error:
                if op == 'submit':
                    self._diagnose_command('RUNTIME_COMMAND_REJECTED', body, error_code='E_INTERNAL')
                holder['response'] = {
                    'protocol': WORKBENCH_PROTOCOL,
                    'request_id': req_id,
                    'error': {'code': 'E_INTERNAL', 'message': str(error) or 'Request failed'},
                }
                done.set()

    def _flush_workbench_receipts(self) -> None:
        remaining = []
        for holder, req_id, body, fut, done in self._wb_waiting:
            if not fut.done():
                remaining.append((holder, req_id, body, fut, done))
                continue
            try:
                receipt = fut.result()
                holder['response'] = {'protocol': WORKBENCH_PROTOCOL, 'request_id': req_id, 'result': receipt}
                self._diagnose_command(
                    'RUNTIME_COMMAND_RECEIPT',
                    body,
                    status=receipt.get('status') if isinstance(receipt, dict) else None,
                )
            except TraderError as error:
                self._diagnose_command('RUNTIME_COMMAND_REJECTED', body, error_code=error.code)
                holder['response'] = {
                    'protocol': WORKBENCH_PROTOCOL,
                    'request_id': req_id,
                    'error': {'code': error.code, 'message': str(error)},
                }
            except Exception as error:
                self._diagnose_command('RUNTIME_COMMAND_REJECTED', body, error_code='E_INTERNAL')
                holder['response'] = {
                    'protocol': WORKBENCH_PROTOCOL,
                    'request_id': req_id,
                    'error': {'code': 'E_INTERNAL', 'message': str(error) or 'Request failed'},
                }
            finally:
                done.set()
        self._wb_waiting = remaining

    def _acceptor(self) -> None:
        while not self._stop.is_set():
            try:
                connection = self.listener.accept(timeout=0.25)
            except TraderError as exc:
                if exc.code in {'E_TIMEOUT', 'E_PIPE_TIMEOUT'}:
                    continue
                if self._stop.is_set():
                    break
                continue
            except OSError:
                if self._stop.is_set():
                    break
                continue
            if not self._is_trusted_peer(connection.peer_pid):
                connection.close()
                continue
            peer = _Peer(connection)
            with self._peers_lock:
                if len(self._peers) >= 16:
                    peer.close()
                    continue
                self._peers.add(peer)
            for target in (self._reader, self._writer):
                worker = threading.Thread(target=target, args=(peer,), daemon=True)
                worker.start()
                with self._peers_lock:
                    self._workers.append(worker)

    def _handle(self, peer: _Peer, message: dict[str, Any]) -> None:
        kind, body = message['type'], message['body']
        if not peer.ready:
            if kind != 'Hello':
                raise TraderError('E_AUTH', 'Handshake is required')
            if body['requested_role'] != 'DESKTOP':
                raise TraderError('E_AUTH', 'Role is not enabled on this endpoint')
            peer.role = 'DESKTOP'
            if body['requested_account_key'] not in {None, self.kernel.account_key}:
                raise TraderError('E_SCOPE', 'Account is not bound to this endpoint')
            if '1.0' not in body['supported_versions']:
                raise TraderError('E_VERSION', 'No supported protocol')
            peer.instance_id = body['client_instance_id']
            peer.ready = True
            peer.last_seen = time.monotonic()
            capabilities = ['READ_STATUS', 'READ_STREAM', 'REQUEST_CONTEXT', 'OPERATOR_COMMAND']
            peer.enqueue(
                self._reply(
                    peer,
                    message,
                    'Welcome',
                    {
                        'negotiated_version': '1.0',
                        'peer_id': peer.peer_id,
                        'granted_role': peer.role,
                        'kernel_epoch': str(self.kernel.kernel_epoch),
                        'capabilities': capabilities,
                        'max_frame_bytes': 1048576,
                        'heartbeat_interval_ms': 5000,
                        'peer_liveness_timeout_ms': 15000,
                        'server_build_id': 'online-trader-standalone',
                    },
                ),
            )
            return
        if (message['connection_id'], message['account_key'], message['kernel_boot_id']) != (
            peer.connection_id,
            self.kernel.account_key,
            self.kernel.boot_id,
        ):
            raise TraderError('E_SCOPE', 'Connection scope changed')
        peer.last_seen = time.monotonic()
        if kind == 'SnapshotRequest':
            if hasattr(self.kernel, 'set_stream_tracking'):
                self.kernel.set_stream_tracking(True)
            self._sync_streams_force = True
            try:
                self._sync_streams()
            finally:
                self._sync_streams_force = False
            key, messages = self.streams.request(peer.instance_id or peer.peer_id, body)
            if peer.stream_key is not None and peer.stream_key != key:
                self._detach(peer)
            previous = self._stream_peers.get(key)
            if previous is not None and previous is not peer:
                previous.close()
            peer.stream_key = key
            self._stream_peers[key] = peer
            peer.stream_ready = not any(msg_kind == 'Gap' for msg_kind, _ in messages)
            for response_type, response_body in messages:
                peer.enqueue(self._reply(peer, message, response_type, response_body))
            self._heartbeat(peer)
        elif kind == 'WorkbenchRequest':
            value = self.kernel.workbench()
            peer.enqueue(
                self._reply(
                    peer,
                    message,
                    'WorkbenchSnapshot',
                    {'payload': value, 'content_hash': content_hash(value)},
                ),
            )
        elif kind == 'WorkbenchPositionsRequest':
            value = self.kernel.positions(body['after'])
            value = dict(
                value,
                positions=[
                    {key: row[key] for key in ('position_cycle_id', 'contract_id', 'direction', 'remaining_quantity')}
                    for row in value.get('positions', ())
                ],
            )
            peer.enqueue(
                self._reply(
                    peer,
                    message,
                    'WorkbenchPositionsSnapshot',
                    {'payload': value, 'content_hash': content_hash(value)},
                ),
            )
        elif kind == 'ContextRequest':
            if body['purpose'] != 'OPERATOR_COMMAND' or body['operation'] not in OPERATIONS:
                raise TraderError('E_AUTH', 'Context purpose is not an enabled control capability')
            context = self.kernel.contexts.issue(
                peer.peer_id,
                body['purpose'],
                body['operation'],
                body['scope_id'],
                kernel_epoch=str(self.kernel.kernel_epoch),
                revisions=self.kernel.revisions,
                issued_event_seq=self._boundary(),
            )
            peer.enqueue(self._reply(peer, message, 'RequestContext', context))
        elif kind == 'OperatorCommand':
            if len(self._waiting) >= 256:
                raise TraderError('E_QUEUE_OVERFLOW', 'Pending control capacity reached')
            self._diagnose_command('RUNTIME_COMMAND_RECEIVED', body)
            if self._trusted_client_pid is None:
                result = self.kernel.execute_command(message, peer.peer_id)
            else:
                result = self.kernel.execute_command(message, peer.peer_id, operator_actor=peer.instance_id)
            self._waiting.append((peer, message, result))
        elif kind == 'GetCommandStatus':
            if len(self._waiting) >= 256:
                raise TraderError('E_QUEUE_OVERFLOW', 'Pending control capacity reached')
            result = self.kernel.control.get_status(body['command_id'], body['payload_hash'])
            self._waiting.append((peer, message, result))
        elif kind == 'HeartbeatAck':
            high = self.streams.last_stream_seq(peer.stream_key) if peer.stream_key else 0
            event_high = int(self._boundary())
            if int(body['last_seen_stream_seq']) > high or int(body['last_seen_event_seq']) > event_high:
                raise TraderError('E_SCHEMA', 'Acknowledgement exceeds the emitted boundary')
        else:
            raise TraderError('E_AUTH', 'Message is not an enabled desktop capability')

    def _detach(self, peer: _Peer) -> None:
        key = peer.stream_key
        if key is not None:
            if self._stream_peers.get(key) is peer:
                self._stream_peers.pop(key, None)
                self.streams.detach(key)
            peer.stream_key = None
            peer.stream_ready = False
        if not self._stream_peers and not self.streams._streams and hasattr(self.kernel, 'set_stream_tracking'):
            self.kernel.set_stream_tracking(False)

    def _heartbeat(self, peer: _Peer) -> None:
        if peer.stream_key is None or not peer.stream_ready or peer.closed.is_set():
            return
        boundary = self._boundary()
        high = self.streams.last_stream_seq(peer.stream_key)
        health_reader = getattr(self.kernel, 'health_summary', None)
        if callable(health_reader):
            kernel_state = health_reader()['kernel_state']
        else:
            kernel_state = self._projection(self.kernel.snapshot())['records'][0]['kernel_state']
        peer.enqueue(
            self._reply(
                peer,
                None,
                'Heartbeat',
                {
                    'kernel_epoch': str(self.kernel.kernel_epoch),
                    'business_advance_seq': str(self._last_progress_seq),
                    'last_event_seq': boundary,
                    'durable_seq': boundary,
                    'last_stream_seq': str(high),
                    'pending_transactions': len(self.kernel._pending),
                    'critical_queue_depth': self._inbound.qsize(),
                    'kernel_state': kernel_state,
                    'last_progress_utc': self._last_progress_utc,
                },
            ),
        )
        peer.last_heartbeat = time.monotonic()

    def _sync_streams(self) -> None:
        force = getattr(self, '_sync_streams_force', False)
        if not force and not self._stream_peers and not self.streams._streams:
            self.kernel.take_committed_views()
            return
        overflow, views = self.kernel.take_committed_views()
        if force and not views:
            current_boundary = int(self._boundary())
            if current_boundary > self.streams.durable_seq:
                views = [self.kernel.snapshot()]
        if overflow:
            for key, peer in tuple(self._stream_peers.items()):
                kind, body = self.streams.invalidate(key, 'QUEUE_OVERFLOW')
                peer.stream_ready = False
                try:
                    peer.enqueue(self._reply(peer, None, kind, body))
                except (TraderError, queue.Full):
                    peer.close()
        for view in views:
            boundary = self._boundary(view)
            updates = self.streams.update(self._projection(view), boundary, boundary)
            self._last_progress_seq = int(boundary)
            self._last_progress_utc = _utc()
            for key, messages in updates.items():
                peer = self._stream_peers.get(key)
                if peer is None or peer.closed.is_set():
                    continue
                for kind, body in messages:
                    if kind == 'Gap':
                        peer.stream_ready = False
                    try:
                        peer.enqueue(self._reply(peer, None, kind, body))
                    except (TraderError, queue.Full):
                        self.streams.invalidate(key, 'QUEUE_OVERFLOW')
                        peer.close()
                        break

    def _error(self, peer: _Peer, message: dict[str, Any], error: Exception, *, action: str = 'KEEP') -> None:
        known = {
            'E_AUTH',
            'E_SCOPE',
            'E_VERSION',
            'E_SCHEMA',
            'E_CONTEXT_EXPIRED',
            'E_BOOT_MISMATCH',
            'E_EPOCH_REVOKED',
            'E_REVISION_CONFLICT',
            'E_DUPLICATE_CONFLICT',
            'E_NOT_READY',
            'E_RULE_UNAPPROVED',
            'E_STORAGE',
            'E_UNSUPPORTED',
            'E_OWNERSHIP',
            'E_QUEUE_OVERFLOW',
            'E_FACT_BARRIER',
            'E_RISK',
        }
        mapped = {
            'E_DSV_COMMAND': 'E_SCHEMA',
            'E_DSV_SCOPE': 'E_SCOPE',
            'E_DSV_SDK_CLOCK': 'E_NOT_READY',
            'E_DSV_SDK_SYNC': 'E_NOT_READY',
            'E_DSV_SDK_SCOPE': 'E_SCOPE',
            'E_DSV_SYNC': 'E_NOT_READY',
            'E_DSV_DUPLICATE_CONFLICT': 'E_DUPLICATE_CONFLICT',
            'E_DSV_NATIVE_ID': 'E_OWNERSHIP',
            'E_DSV_OWNERSHIP': 'E_REVISION_CONFLICT',
            'E_CAPABILITY': 'E_NOT_READY',
            'E_CONFIG_EDIT': 'E_REVISION_CONFLICT',
            'E_CONFIG_FILE': 'E_STORAGE',
            'E_INVALID_CONTRACT': 'E_NOT_READY',
            'E_STARTUP_METADATA': 'E_NOT_READY',
            'E_CALENDAR_INCOMPLETE': 'E_NOT_READY',
            'E_ONLINE_SCOPE': 'E_SCOPE',
        }
        raw_code = getattr(error, 'code', 'E_INTERNAL')
        code = mapped.get(raw_code, raw_code)
        code = code if code in known else 'E_INTERNAL'
        reason = (
            str(error)[:512]
            if isinstance(error, TraderError) and str(error)
            else 'Request refused; inspect current status and operation scope'
        )
        peer.enqueue(
            self._reply(
                peer,
                message,
                'ProtocolError',
                {
                    'error_code': code,
                    'safe_reason': reason,
                    'related_message_id': message['message_id'],
                    'connection_action': action,
                },
            ),
        )

    def _fail_closed_owner(self, error: Exception) -> None:
        session = getattr(self.kernel, 'session', None)
        if session is not None:
            session._failed = True
        elif hasattr(self.kernel, '_failed'):
            self.kernel._failed = True
            if hasattr(self.kernel, '_armed'):
                self.kernel._armed = False
        try:
            self.kernel.contexts.revoke_all(reason='OWNER_INVARIANT_FAILED')
        except Exception:
            pass
        if hasattr(self.kernel, 'stop_event'):
            self.kernel.stop_event.set()
        self._stop.set()
        logging.getLogger(__name__).error(
            'Owner invariant failure in ControlServer: %s',
            getattr(error, 'code', type(error).__name__),
        )

    def _drain_outgoing(self, timeout: float = 1.5) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.kernel.poll()
            self._sync_streams()
            self._service_inbound(closing=True)
            self._flush_receipts()
            if self._direct_workbench:
                self._service_workbench_inbound(closing=True)
                self._flush_workbench_receipts()
            pending = bool(
                self._waiting
                or self._wb_waiting
                or self.kernel._pending
                or not self._inbound.empty()
                or not self._wb_inbound.empty()
            )
            for peer in self._peer_snapshot():
                with peer.lock:
                    pending = pending or (
                        not peer.closed.is_set() and (peer.queued_bytes > 0 or peer.stream_key is None)
                    )
            if not pending:
                return
            time.sleep(0.005)

    def _service_inbound(self, *, closing: bool = False, budget_ns: int | None = 25_000_000) -> None:
        # Bounded batch count and time budget keep control-plane bursts from starving P0 risk ticks.
        invariant_codes = {'E_DSV_STORE', 'E_DSV_OWNER', 'E_DSV_SDK_OWNER', 'E_STORAGE', 'E_OWNER', 'E_CLOSED'}
        started_ns = time.monotonic_ns()
        for index in range(32):
            if index > 0 and budget_ns is not None and (time.monotonic_ns() - started_ns) >= budget_ns:
                break
            try:
                peer, message, size = self._inbound.get_nowait()
            except queue.Empty:
                break
            with self._queue_lock:
                self._inbound_bytes -= size
            if peer.closed.is_set():
                continue
            try:
                if closing and message['type'] not in {'Hello', 'SnapshotRequest', 'GetCommandStatus', 'HeartbeatAck'}:
                    raise TraderError('E_NOT_READY', 'Execution owner is closing; no new command is accepted')
                self._handle(peer, message)
            except TraderError as error:
                fatal = error.code in invariant_codes
                if message.get('type') == 'OperatorCommand':
                    code = error.code if isinstance(error.code, str) and error.code.startswith('E_') else 'E_INTERNAL'
                    self._diagnose_command('RUNTIME_COMMAND_REJECTED', message.get('body'), error_code=code)
                try:
                    self._error(peer, message, error, action='CLOSE' if fatal else 'KEEP')
                except Exception:
                    peer.close()
                if fatal:
                    peer.close()
                    self._fail_closed_owner(error)
                    break
            except Exception as error:
                if message.get('type') == 'OperatorCommand':
                    self._diagnose_command('RUNTIME_COMMAND_REJECTED', message.get('body'), error_code='E_INTERNAL')
                try:
                    self._error(peer, message, error, action='CLOSE')
                except Exception:
                    pass
                peer.close()

    def _flush_receipts(self) -> None:
        invariant_codes = {'E_DSV_STORE', 'E_DSV_OWNER', 'E_DSV_SDK_OWNER', 'E_STORAGE', 'E_OWNER', 'E_CLOSED'}
        remaining = []
        for peer, message, result in self._waiting:
            if peer.closed.is_set():
                continue
            if not result.done():
                remaining.append((peer, message, result))
                continue
            try:
                receipt = result.result()
                peer.enqueue(self._reply(peer, message, 'CommandReceipt', receipt))
                if message.get('type') == 'OperatorCommand':
                    self._diagnose_command(
                        'RUNTIME_COMMAND_RECEIPT',
                        message.get('body'),
                        status=receipt.get('status') if isinstance(receipt, dict) else None,
                    )
            except TraderError as error:
                fatal = error.code in invariant_codes
                try:
                    self._error(peer, message, error, action='CLOSE' if fatal else 'KEEP')
                except Exception:
                    peer.close()
                if fatal:
                    peer.close()
                    self._fail_closed_owner(error)
            except Exception as error:
                try:
                    self._error(peer, message, error, action='CLOSE')
                except Exception:
                    pass
                peer.close()
        self._waiting = remaining

    def serve(self, stop_event=None, *, owner_tick=None, publish_workbench: bool = False) -> None:
        acceptor = threading.Thread(target=self._acceptor, daemon=True)
        acceptor.start()
        publication = accounts = wb_listener = wb_thread = None
        standalone = self._trusted_client_pid is not None or self._direct_workbench
        next_workbench_publication_ns = next_account_publication_ns = 0
        native_snapshot = None
        try:
            if self._direct_workbench:
                from online_trader.runtime.operator_api import validate_workbench_wire

                wb_listener = PipeListener(self.listener.name + '.workbench-control', validator=validate_workbench_wire)
                wb_thread = threading.Thread(target=self._wb_acceptor, args=(wb_listener,), daemon=True)
                wb_thread.start()
            if standalone:
                from online_trader.runtime.account_publication import AccountPublication

                try:
                    accounts = AccountPublication(self.listener.name, self.kernel.account_key, self._trusted_client_pid)
                except (OSError, TraderError) as error:
                    logging.getLogger(__name__).warning('E_ACCOUNT_SOURCE_BIND: %s', getattr(error, 'code', 'OSError'))
            if publish_workbench:
                from online_trader.transport.workbench_snapshot import WorkbenchPublication

                try:
                    if standalone:
                        publication = WorkbenchPublication(
                            self.listener.name,
                            interval_ns=0,
                            deferred=True,
                            trusted_client_pid=self._trusted_client_pid,
                        )
                    else:
                        publication = WorkbenchPublication(
                            self.listener.name,
                            trusted_client_pid=self._trusted_client_pid,
                        )
                except (OSError, TraderError):
                    pass
            while not self._stop.is_set() and not (stop_event and stop_event.is_set()):
                self.kernel.poll()
                self._sync_streams()
                # P0/P1/P2: run risk protection, convergence, and entries on schedule first.
                if owner_tick is not None:
                    tick_started_ns = time.monotonic_ns()
                    owner_tick()
                    metrics = getattr(self.kernel, 'metrics', None)
                    if isinstance(metrics, dict):
                        metrics['owner_round_duration_ms'] = round(
                            (time.monotonic_ns() - tick_started_ns) / 1_000_000,
                            3,
                        )
                # Bounded control-plane inbound admission and receipt flushing.
                inbound_started_ns = time.monotonic_ns()
                self._service_inbound(budget_ns=25_000_000)
                self._flush_receipts()
                if self._direct_workbench:
                    self._service_workbench_inbound()
                    self._flush_workbench_receipts()
                metrics = getattr(self.kernel, 'metrics', None)
                if isinstance(metrics, dict):
                    metrics['command_inbound_duration_ms'] = round(
                        (time.monotonic_ns() - inbound_started_ns) / 1_000_000,
                        3,
                    )
                # P3: bounded asynchronous control-plane preparation (e.g. hot-add metadata).
                advancer = getattr(self.kernel, 'advance_pending_control_tasks', None)
                if callable(advancer) and not self._stop.is_set():
                    advancer(budget_ms=15.0)
                if publication is not None and not standalone:
                    self._publish_workbench(publication)
                if standalone:
                    now_ns = time.monotonic_ns()
                    if accounts is not None and now_ns >= next_account_publication_ns:
                        native_snapshot = accounts.capture(self.kernel)
                        next_account_publication_ns = now_ns + _STANDALONE_ACCOUNT_PUBLICATION_INTERVAL_NS
                    if publication is not None and now_ns >= next_workbench_publication_ns:
                        self._publish_workbench(publication, standalone=True, native_snapshot=native_snapshot)
                        next_workbench_publication_ns = now_ns + _STANDALONE_WORKBENCH_PUBLICATION_INTERVAL_NS
                self._sync_streams()
                self._service_inbound(
                    closing=bool(self._stop.is_set() or (stop_event and stop_event.is_set())),
                    budget_ns=25_000_000,
                )
                self._flush_receipts()
                if self._direct_workbench:
                    self._service_workbench_inbound(
                        closing=bool(self._stop.is_set() or (stop_event and stop_event.is_set())),
                    )
                    self._flush_workbench_receipts()
                for peer in self._peer_snapshot():
                    if peer.closed.is_set():
                        self._detach(peer)
                        self.kernel.contexts.revoke_peer(peer.peer_id)
                        with self._peers_lock:
                            self._peers.discard(peer)
                    elif peer.ready:
                        now = time.monotonic()
                        if now - peer.last_seen > 15:
                            peer.close()
                        elif now - peer.last_heartbeat >= 5:
                            try:
                                self._heartbeat(peer)
                            except (TraderError, queue.Full):
                                peer.close()
                with self._peers_lock:
                    self._workers = [worker for worker in self._workers if worker.is_alive()]
                self._stop.wait(0.01)
        finally:
            if accounts is not None:
                accounts.close()
            if publication is not None:
                publication.close()
            try:
                # Drain in-flight ControlServer & direct Workbench receipts (e.g. FLATTEN_THEN_STOP)
                # BEFORE closing wb_listener so callers receive their terminal receipt.
                self._drain_outgoing()
            finally:
                self._stop.set()
                if wb_listener is not None:
                    wb_listener.close()
                self.listener.close()
                for peer in self._peer_snapshot():
                    peer.close()
                acceptor.join(timeout=2)
                if wb_thread is not None:
                    wb_thread.join(timeout=1.5)
                with self._wb_handlers_lock:
                    handlers = list(self._wb_handlers)
                for handler in handlers:
                    handler.join(timeout=1.0)
                for worker in self._workers:
                    worker.join(timeout=1)
