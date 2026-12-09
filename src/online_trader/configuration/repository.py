"""Parameter configuration repository and atomic hot-save apply marker."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from online_trader.configuration.dsv import DsvProfile, OPTIONAL_TRADE_KEYS
from online_trader.configuration.files import load_profile, publish_replace_bytes
from online_trader.contracts.codec import canonical_bytes, strict_loads
from online_trader.errors import TraderError


_MAX_CONFIG_BYTES = 262_144
_OVERRIDES_FILE = 'OnlineTrader-overrides.json'
_OVERRIDES_BACKUP_FILE = 'OnlineTrader-overrides.bak.json'
_OVERRIDES_SCHEMA = 'ONLINE_TRADER_PARAMETER_OVERRIDES/1'
_APPLY_MARKER_FILE = 'OnlineTrader-parameters-pending.json'
_APPLY_MARKER_SCHEMA = 'ONLINE_TRADER_CONFIG_APPLY_MARKER/1'


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _read_bounded_json(root: Path, name: str):
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise TraderError('E_RUNTIME_CONFIG', f'{name} must resolve inside the runtime directory')
    try:
        with path.open('rb') as stream:
            raw = stream.read(_MAX_CONFIG_BYTES + 1)
        if len(raw) > _MAX_CONFIG_BYTES:
            raise ValueError()
        return strict_loads(raw.decode('utf-8-sig'))
    except (OSError, ValueError):
        raise TraderError('E_RUNTIME_CONFIG', f'Cannot read a valid {name}') from None


def merge_settings(defaults, overrides, *, _path: tuple[str, ...] = ()):
    if type(defaults) is not dict or type(overrides) is not dict:
        raise ValueError()
    allowed_optional = OPTIONAL_TRADE_KEYS if _path == ('trade',) else frozenset()
    result = copy.deepcopy(defaults)
    for key, value in overrides.items():
        if key not in defaults and key not in allowed_optional:
            raise ValueError()
        if key in defaults and type(defaults[key]) is dict and type(value) is dict:
            result[key] = merge_settings(defaults[key], value, _path=(*_path, key))
        else:
            result[key] = copy.deepcopy(value)
    return result


def settings_diff(defaults, desired, *, _path: tuple[str, ...] = ()):
    if type(defaults) is not dict or type(desired) is not dict:
        raise TraderError('E_RUNTIME_CONFIG', 'The saved parameters differ from the version configuration schema')
    allowed_optional = OPTIONAL_TRADE_KEYS if _path == ('trade',) else frozenset()
    extra_in_desired = desired.keys() - defaults.keys()
    missing_in_desired = defaults.keys() - desired.keys()
    if missing_in_desired or not (extra_in_desired <= allowed_optional):
        raise TraderError('E_RUNTIME_CONFIG', 'The saved parameters differ from the version configuration schema')
    result = {}
    for key in defaults:
        before, after = defaults[key], desired[key]
        if type(before) is dict and type(after) is dict:
            nested = settings_diff(before, after, _path=(*_path, key))
            if nested:
                result[key] = nested
        elif before != after:
            result[key] = copy.deepcopy(after)
    for key in sorted(extra_in_desired):
        result[key] = copy.deepcopy(desired[key])
    return result


class ParameterConfigRepository:
    """Manage version defaults + user overrides merging and hot-save apply markers."""

    def __init__(self, directory: Path, *, defaults_name: str = 'OnlineTrader-parameters.json'):
        self.directory = Path(directory).resolve()
        self.defaults_name = defaults_name

    def defaults_path(self) -> Path:
        path = (self.directory / self.defaults_name).resolve()
        if not path.is_relative_to(self.directory):
            raise TraderError('E_RUNTIME_CONFIG', 'The parameter file must resolve inside the runtime directory')
        return path

    def overrides_path(self) -> Path:
        return self.directory / _OVERRIDES_FILE

    def backup_overrides_path(self) -> Path:
        return self.directory / _OVERRIDES_BACKUP_FILE

    def _validate_overrides_file(self, name: str, *, baseline: DsvProfile | None = None) -> DsvProfile:
        base = load_profile(self.defaults_path(), dsv=True) if baseline is None else baseline
        value = _read_bounded_json(self.directory, name)
        if (type(value) is not dict or value.keys() != {'schema_version', 'overrides'}
                or value['schema_version'] != _OVERRIDES_SCHEMA or type(value['overrides']) is not dict):
            raise TraderError('E_RUNTIME_CONFIG', 'The Runtime parameter overrides are invalid')
        try:
            settings = merge_settings(base.to_record()['settings'], value['overrides'])
            return DsvProfile.from_record({'schema_version': 'DSV_SETTINGS/1', 'settings': settings})
        except (KeyError, TypeError, ValueError, TraderError):
            raise TraderError(
                'E_RUNTIME_CONFIG',
                'The saved parameter overrides do not apply to this version defaults',
            ) from None

    def _backup_current_overrides_if_valid(self, baseline: DsvProfile) -> None:
        current = self.overrides_path()
        if not current.is_file():
            return
        try:
            self._validate_overrides_file(_OVERRIDES_FILE, baseline=baseline)
            raw = current.read_bytes()
        except (OSError, TraderError):
            return
        try:
            publish_replace_bytes(raw, self.backup_overrides_path())
        except (OSError, TraderError):
            return

    def _copy_corrupt_overrides(self) -> Path | None:
        current = self.overrides_path()
        if not current.is_file():
            return None
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        dest = current.with_name(f'{_OVERRIDES_FILE}.corrupt-{stamp}')
        try:
            dest.write_bytes(current.read_bytes())
        except OSError as error:
            raise TraderError('E_CONFIG_FILE', 'Cannot quarantine the corrupted parameter overrides') from error
        return dest

    def _publish_overrides_with_quarantine(self, raw: bytes, quarantined: Path | None) -> None:
        try:
            publish_replace_bytes(raw, self.overrides_path())
        except BaseException:
            if quarantined is not None:
                try:
                    quarantined.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    def has_valid_backup(self) -> bool:
        if not self.backup_overrides_path().is_file() or not self.defaults_path().is_file():
            return False
        try:
            self._validate_overrides_file(_OVERRIDES_BACKUP_FILE)
            return True
        except TraderError:
            return False

    def overrides_missing_with_backup(self) -> bool:
        return not self.overrides_path().exists() and self.has_valid_backup()

    def restore_overrides_from_backup(self) -> DsvProfile:
        backup = self.backup_overrides_path()
        if not backup.is_file():
            raise TraderError('E_CONFIG_FILE', '未找到可用的本地配置备份（OnlineTrader-overrides.bak.json）。')
        profile = self._validate_overrides_file(_OVERRIDES_BACKUP_FILE)
        try:
            raw = backup.read_bytes()
        except OSError as error:
            raise TraderError('E_CONFIG_FILE', '无法读取本地配置备份。') from error
        quarantined = self._copy_corrupt_overrides()
        self._publish_overrides_with_quarantine(raw, quarantined)
        return profile

    def reset_overrides_to_defaults(self) -> DsvProfile:
        baseline = load_profile(self.defaults_path(), dsv=True)
        quarantined: Path | None = None
        if self.overrides_path().is_file():
            try:
                self._validate_overrides_file(_OVERRIDES_FILE, baseline=baseline)
            except TraderError:
                quarantined = self._copy_corrupt_overrides()
            else:
                self._backup_current_overrides_if_valid(baseline)
        empty_raw = canonical_bytes({'schema_version': _OVERRIDES_SCHEMA, 'overrides': {}})
        self._publish_overrides_with_quarantine(empty_raw, quarantined)
        return baseline

    def load_effective(self, defaults_path: Path | None = None) -> DsvProfile:
        path = self.defaults_path() if defaults_path is None else Path(defaults_path).resolve()
        baseline = load_profile(path, dsv=True)
        overrides = self.directory / _OVERRIDES_FILE
        if not overrides.exists():
            return baseline
        return self._validate_overrides_file(_OVERRIDES_FILE, baseline=baseline)

    def save_overrides(self, profile: DsvProfile) -> dict:
        if not isinstance(profile, DsvProfile):
            raise TraderError('E_RUNTIME_CONFIG', 'Expected validated Runtime parameters')
        baseline = load_profile(self.defaults_path(), dsv=True)
        overrides = settings_diff(baseline.to_record()['settings'], profile.to_record()['settings'])
        value = {'schema_version': _OVERRIDES_SCHEMA, 'overrides': overrides}
        self._backup_current_overrides_if_valid(baseline)
        publish_replace_bytes(canonical_bytes(value), self.directory / _OVERRIDES_FILE)
        return value

    def replace_overrides(self, profile: DsvProfile) -> bytes | None:
        path = self.directory / _OVERRIDES_FILE
        try:
            previous = path.read_bytes() if path.exists() else None
        except OSError as error:
            raise TraderError('E_CONFIG_FILE', 'Cannot read the current parameter overrides') from error
        self.save_overrides(profile)
        return previous

    def restore_overrides(self, previous: bytes | None) -> None:
        path = self.directory / _OVERRIDES_FILE
        if previous is None:
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                raise TraderError('E_CONFIG_FILE', 'Cannot restore the parameter overrides') from error
            return
        publish_replace_bytes(previous, path)

    def marker_path(self) -> Path:
        return self.directory / _APPLY_MARKER_FILE

    def write_pending_apply_marker(
        self,
        *,
        account_key: str,
        boot_id: str,
        old_hash: str,
        new_hash: str,
        boundary: str = 'HOT_SAVE',
        apply_id: str | None = None,
    ) -> dict:
        marker = {
            'schema_version': _APPLY_MARKER_SCHEMA,
            'apply_id': apply_id or ('apply-' + uuid4().hex),
            'account_key': account_key,
            'boot_id': boot_id,
            'old_hash': old_hash,
            'new_hash': new_hash,
            'boundary': boundary,
            'created_at_utc': _utc_now(),
        }
        try:
            publish_replace_bytes(canonical_bytes(marker), self.marker_path())
        except (OSError, TraderError) as error:
            raise TraderError('E_CONFIG_FILE', 'Cannot write the parameter apply marker') from error
        return marker

    def read_pending_apply_marker(self) -> dict | None:
        path = self.marker_path()
        if not path.exists():
            return None
        try:
            raw = path.read_bytes()
            if len(raw) > 16_384:
                raise ValueError()
            value = strict_loads(raw.decode('utf-8-sig'))
            if (type(value) is not dict
                    or value.get('schema_version') != _APPLY_MARKER_SCHEMA
                    or not isinstance(value.get('old_hash'), str)
                    or not isinstance(value.get('new_hash'), str)):
                raise ValueError()
            return value
        except (OSError, ValueError) as error:
            raise TraderError('E_CONFIG_FILE', 'The parameter apply marker is corrupted') from error

    def clear_pending_apply_marker(self) -> None:
        try:
            self.marker_path().unlink(missing_ok=True)
        except OSError as error:
            raise TraderError('E_CONFIG_FILE', 'Cannot clear the parameter apply marker') from error

    def evaluate_pending_apply_state(self, profile_hash: str) -> dict:
        """Inspect any leftover hot-save apply marker without raising on corruption."""
        try:
            marker = self.read_pending_apply_marker()
        except TraderError:
            return {
                'state': 'CORRUPTED',
                'apply_id': None,
                'old_hash': None,
                'new_hash': None,
                'current_hash': profile_hash,
            }
        if marker is None:
            return {
                'state': 'NONE',
                'apply_id': None,
                'old_hash': None,
                'new_hash': None,
                'current_hash': profile_hash,
            }
        old_hash = marker.get('old_hash')
        new_hash = marker.get('new_hash')
        if new_hash == profile_hash:
            state = 'MATCHES_NEW'
        elif old_hash == profile_hash:
            state = 'MATCHES_OLD'
        else:
            state = 'HASH_CONFLICT'
        return {
            'state': state,
            'apply_id': marker.get('apply_id'),
            'old_hash': old_hash,
            'new_hash': new_hash,
            'current_hash': profile_hash,
        }
