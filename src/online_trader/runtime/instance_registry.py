"""Same-user discovery hint for the one host-wide Standalone Runtime.

The Windows mutex remains the ownership authority.  This record only tells the
desktop which attributable Runtime endpoint it should verify before attaching.
"""

import os
from pathlib import Path
from uuid import uuid4

from online_trader.configuration.files import publish_replace_bytes
from online_trader.contracts.codec import canonical_bytes, strict_loads
from online_trader.errors import TraderError
from online_trader.runtime.process_identity import process_creation_time


_SCHEMA = 'ONLINE_TRADER_RUNTIME_INSTANCE/1'
_REQUIRED_FIELDS = {
    'schema_version', 'instance_id', 'pid', 'pipe', 'account_key',
    'account_alias', 'masked_login', 'runtime_root',
}
_OPTIONAL_FIELDS = {'process_started_ns', 'boot_id', 'startup_phase'}
_ALLOWED_PHASES = {'STARTING', 'RUNNING', 'STOPPING'}
_MAX_BYTES = 16_384


def registry_path():
    base = os.environ.get('LOCALAPPDATA')
    if not base:
        raise TraderError('E_STORAGE', 'LOCALAPPDATA is required for Runtime discovery')
    return Path(base).resolve() / 'OnlineTrader' / 'runtime-instance.json'


def read_runtime_instance():
    """Read a bounded discovery hint; callers must verify its Runtime endpoint."""
    try:
        path = registry_path()
        with path.open('rb') as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            return None
        value = strict_loads(raw.decode('utf-8-sig'))
        if (type(value) is not dict
                or not (_REQUIRED_FIELDS <= value.keys() <= (_REQUIRED_FIELDS | _OPTIONAL_FIELDS))
                or value['schema_version'] != _SCHEMA
                or type(value['instance_id']) is not str or not value['instance_id']
                or type(value['pid']) is not int or value['pid'] <= 0
                or any(type(value[key]) is not str or not value[key]
                       for key in ('pipe', 'account_key', 'account_alias', 'masked_login', 'runtime_root'))):
            return None
        started = value.get('process_started_ns')
        if started is not None:
            if type(started) is str and started.isascii() and started.isdigit() and int(started) > 0:
                value['process_started_ns'] = int(started)
            elif type(started) is int and started > 0:
                pass
            else:
                return None
        boot_id = value.get('boot_id')
        if boot_id is not None and (type(boot_id) is not str or not boot_id):
            return None
        phase = value.get('startup_phase')
        if phase is not None and (type(phase) is not str or phase not in _ALLOWED_PHASES):
            return None
        return value
    except (OSError, TraderError, ValueError, UnicodeError):
        return None


class RuntimeInstanceRegistration:
    """Publish and conditionally remove the current Runtime discovery hint."""

    def __init__(
        self,
        store,
        selected,
        pipe,
        *,
        boot_id: str | None = None,
        startup_phase: str = 'STARTING',
    ) -> None:
        self.path = registry_path()
        self.instance_id = uuid4().hex
        pid = os.getpid()
        started = process_creation_time(pid)
        phase = startup_phase if startup_phase in _ALLOWED_PHASES else 'STARTING'
        self.value = {
            'schema_version': _SCHEMA,
            'instance_id': self.instance_id,
            'pid': pid,
            # Store 64-bit Windows FILETIME ticks as a canonical decimal string for JSON safety.
            'process_started_ns': str(started) if started is not None else None,
            'boot_id': boot_id,
            'startup_phase': phase,
            'pipe': pipe,
            'account_key': selected['account_key'],
            'account_alias': selected['alias'],
            'masked_login': selected['masked_login'],
            'runtime_root': str(store.directory.resolve()),
        }

    def update_phase(self, phase: str) -> None:
        if phase not in _ALLOWED_PHASES:
            return
        self.value['startup_phase'] = phase
        try:
            publish_replace_bytes(canonical_bytes(self.value), self.path)
        except TraderError:
            pass

    def __enter__(self):
        try:
            publish_replace_bytes(canonical_bytes(self.value), self.path)
        except TraderError as error:
            raise TraderError('E_STORAGE', 'Cannot publish the host Runtime discovery record') from error
        return self

    def __exit__(self, *_):
        current = read_runtime_instance()
        if current is None or current['instance_id'] != self.instance_id:
            return
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # A stale hint is harmless: the desktop verifies the endpoint and
            # the next owner atomically replaces the record.
            pass
