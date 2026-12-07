"""A local, read-only pipe serving the last complete owner publication."""

from datetime import datetime, timezone
import logging
from threading import Event, Lock, Thread
import time

from online_trader.contracts.codec import encode_frame
from online_trader.errors import TraderError
from online_trader.runtime.processes import TrustedClientGuard
from online_trader.transport.named_pipe import PipeListener, connect


PROTOCOL = 'ONLINE_TRADER_WORKBENCH_SNAPSHOT/1'
MAX_AGE_NS = 5_000_000_000
PUBLICATION_INTERVAL_NS = 2_500_000_000


def _validate(message):
    if type(message) is not dict or message.get('protocol') != PROTOCOL:
        raise TraderError('E_SNAPSHOT', 'Invalid workbench publication')
    kind = message.get('kind')
    if kind == 'read':
        if message.keys() != {'protocol', 'kind', 'known_published_ns'}:
            raise TraderError('E_SNAPSHOT', 'Invalid workbench snapshot request')
        known = message['known_published_ns']
        if known is not None and (type(known) is not str or not known.isdigit() or len(known) > 20):
            raise TraderError('E_SNAPSHOT', 'Invalid known snapshot timestamp')
        return
    if kind == 'CURRENT':
        if (
            message.keys() != {'protocol', 'kind', 'published_ns'}
            or type(message['published_ns']) is not str
            or not message['published_ns'].isdigit()
            or len(message['published_ns']) > 20
        ):
            raise TraderError('E_SNAPSHOT', 'Invalid current workbench publication notice')
        return
    if kind == 'UNAVAILABLE':
        if message.keys() != {'protocol', 'kind'}:
            raise TraderError('E_SNAPSHOT', 'Invalid unavailable workbench publication notice')
        return
    if (
        message.keys() != {'protocol', 'published_ns', 'published_utc', 'base', 'view'}
        or not isinstance(message['base'], dict)
        or not isinstance(message['view'], dict)
        or not isinstance(message['published_ns'], str)
        or not message['published_ns'].isdigit()
        or len(message['published_ns']) > 20
        or not isinstance(message['published_utc'], str)
    ):
        raise TraderError('E_SNAPSHOT', 'Invalid workbench publication')


class WorkbenchPublication:
    def __init__(self, pipe, *, interval_ns=PUBLICATION_INTERVAL_NS, deferred=False, trusted_client_pid=None):
        self._listener = PipeListener(pipe + '.snapshot', validator=_validate)
        self._trusted_guard = TrustedClientGuard(trusted_client_pid)
        self._stop = Event()
        self._current = None
        self._current_hits = 0
        self._full_sends = 0
        self._next_publication = 0
        self._interval_ns = interval_ns
        self.status = {
            'error_code': None,
            'last_success_monotonic_ns': None,
            'last_prepare_ns': None,
            'last_encode_ns': None,
            'current_hits': 0,
            'full_sends': 0,
        }
        self._encoder = None
        if deferred:
            self._pending = None
            self._pending_lock = Lock()
            self._ready = Event()
            self._encoder = Thread(target=self._encode_pending, daemon=True)
            self._encoder.start()
        self._thread = Thread(target=self._serve, daemon=True)
        self._thread.start()

    def publish(self, project):
        now = time.monotonic_ns()
        if now < self._next_publication:
            return False
        if self._encoder is not None:
            with self._pending_lock:
                if self._pending is not None:
                    self._next_publication = now + self._interval_ns
                    return False
        stamp = datetime.now(timezone.utc).isoformat()
        try:
            prepare_started = time.monotonic_ns()
            value = project()
            prepare_ns = str(time.monotonic_ns() - prepare_started)
            self.status = self.status | {
                'last_prepare_ns': prepare_ns,
                'current_hits': self._current_hits,
                'full_sends': self._full_sends,
            }
            if self._encoder is None:
                encode_started = time.monotonic_ns()
                self._encode(*value, now, stamp, encode_started=encode_started)
            else:
                with self._pending_lock:
                    if self._pending is not None:
                        return False
                    self._pending = (value, now, stamp)
                    self._ready.set()
            return True
        except Exception as error:
            self._failure(error)
            return False
        finally:
            self._next_publication = time.monotonic_ns() + self._interval_ns

    def _failure(self, error):
        code = ('PUBLICATION_OVERSIZE' if getattr(error, 'code', None) in
                {'E_FRAME', 'E_WORKBENCH_CAPACITY'} else 'PUBLICATION_FAILED')
        if self.status['error_code'] != code:
            logging.getLogger(__name__).warning('%s', code)
        self.status = self.status | {
            'error_code': code,
            'current_hits': self._current_hits,
            'full_sends': self._full_sends,
        }

    def _encode_pending(self):
        while not self._stop.is_set():
            if not self._ready.wait(.25):
                continue
            with self._pending_lock:
                value, self._pending = self._pending, None
                self._ready.clear()
            if value is not None:
                complete, now, stamp = value
                try:
                    encode_started = time.monotonic_ns()
                    self._encode(*complete(), now, stamp, encode_started=encode_started)
                except Exception as error:
                    self._failure(error)

    def _encode(self, base, view, now, stamp, *, encode_started=None):
        published_ns = str(now)
        payload = {
            'protocol': PROTOCOL,
            'published_ns': published_ns,
            'published_utc': stamp,
            'base': base,
            'view': view,
        }
        _validate(payload)
        frame = encode_frame(payload)
        self._current = (published_ns, frame)
        encode_ns = None if encode_started is None else str(time.monotonic_ns() - encode_started)
        code = 'PUBLICATION_OVERSIZE' if view.get('detail_unavailable') == 'CURRENT_STATE_OVERSIZE' else None
        if code and self.status['error_code'] != code:
            logging.getLogger(__name__).warning('%s', code)
        self.status = self.status | {
            'error_code': code,
            'last_success_monotonic_ns': published_ns,
            'last_encode_ns': encode_ns,
            'current_hits': self._current_hits,
            'full_sends': self._full_sends,
        }

    def _serve(self):
        while not self._stop.is_set():
            try:
                with self._listener.accept(timeout=.2) as connection:
                    if not self._trusted_guard.allows(connection.peer_pid):
                        continue
                    request = connection.recv(timeout=.25)
                    if request.get('kind') != 'read':
                        continue
                    current = self._current
                    if current is None:
                        connection.send({'protocol': PROTOCOL, 'kind': 'UNAVAILABLE'}, timeout=.25)
                        continue
                    published_ns, frame = current
                    if not 0 <= time.monotonic_ns() - int(published_ns) < MAX_AGE_NS:
                        connection.send({'protocol': PROTOCOL, 'kind': 'UNAVAILABLE'}, timeout=.25)
                    elif request['known_published_ns'] == published_ns:
                        connection.send(
                            {'protocol': PROTOCOL, 'kind': 'CURRENT', 'published_ns': published_ns},
                            timeout=.25,
                        )
                        self._current_hits += 1
                    else:
                        connection.send_preencoded(frame, timeout=.25)
                        self._full_sends += 1
            except (OSError, TraderError):
                if self._stop.wait(.01):
                    break

    def close(self):
        self._stop.set()
        if self._encoder is not None:
            self._ready.set()
            self._encoder.join(timeout=1)
        self._thread.join(timeout=1)
        self._listener.close()


def read_workbench_publication(pipe, account_key, *, known_published_ns=None):
    try:
        known = None if known_published_ns is None else str(known_published_ns)
        with connect(pipe + '.snapshot', timeout=.2, validator=_validate) as connection:
            connection.send({'protocol': PROTOCOL, 'kind': 'read', 'known_published_ns': known}, timeout=.2)
            message = connection.recv(timeout=.4)
        kind = message.get('kind')
        if kind == 'UNAVAILABLE':
            return None
        if kind == 'CURRENT':
            published_ns = int(message['published_ns'])
            if (
                known is None
                or message['published_ns'] != known
                or not 0 <= time.monotonic_ns() - published_ns < MAX_AGE_NS
            ):
                return None
            return {'unchanged': True, 'published_ns': published_ns}
        view = message['view']
        records = message['base']['records']
        accounts = [row for row in records if row['record_type'] == 'ACCOUNT']
        published_ns = int(message['published_ns'])
        if (view['view_schema'] != 'workbench/1' or not 0 <= time.monotonic_ns() - published_ns < MAX_AGE_NS
                or len(accounts) != 1 or accounts[0]['record_id'] != view['account_key']
                or accounts[0]['record_revision'] != view['checkpoint_event_seq']
                or account_key is not None and view['account_key'] != account_key):
            return None
        return {'base': message['base'], 'view': view, 'published_ns': published_ns,
                'metadata': {'kernel_boot_id': view['kernel_boot_id'], 'received_at_utc': message['published_utc']}}
    except (OSError, TraderError, KeyError, TypeError, ValueError):
        return None
