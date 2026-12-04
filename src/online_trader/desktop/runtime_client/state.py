"""Versioned Runtime state and local UI state."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

from PySide6.QtCore import QObject, Signal


OWNER_RECHECK_OPERATIONS = frozenset({
    'STOP_DSV_STRATEGY', 'PAUSE_NEW_ENTRIES', 'CANCEL_SELECTED', 'CANCEL_OWNED',
    'MANUAL_CLOSE', 'MANUAL_CLOSE_ALL', 'FLATTEN_THEN_STOP', 'REQUEST_RECONCILIATION',
})

ALL_VIEW_DOMAINS: frozenset[str] = frozenset({
    'markets',
    'orders',
    'trades',
    'cycles',
    'blocks',
    'commands',
    'connection',
    'configuration',
    'config_profile',
    'config_schedule',
    'config_clock_health',
    'config_market_health',
    'config_strategy_monitor',
    'account_metrics',
    'entry_authority',
    'entry_policies',
    'capabilities',
    'diagnostics',
    'algorithm_execution',
    'market_feed',
    'minute_bars',
    'external_positions',
    'truncated',
    'runtime_mode',
    'strategy_intent',
    'base',
})

_CONFIG_SCHEDULE_KEYS = frozenset({'schedule_display'})
_CONFIG_CLOCK_HEALTH_KEYS = frozenset({'clock_health', 'strategy_diagnostics'})
_CONFIG_MARKET_HEALTH_KEYS = frozenset({'market_health', 'age_filter_enabled', 'age_filter_disabled'})
_CONFIG_STRATEGY_MONITOR_KEYS = frozenset({
    'strategy_monitor',
    'native_minute_bars',
    'native_cancel_review',
    'strategy_stop_requested',
    'stop_cancel_pending',
    'strategy_stop_wait',
})
_ALL_CONFIG_SUBDOMAINS = frozenset({
    'config_profile',
    'config_schedule',
    'config_clock_health',
    'config_market_health',
    'config_strategy_monitor',
})


def _capabilities_business_equal(old_cap, new_cap) -> bool:
    if old_cap == new_cap:
        return True
    if not isinstance(old_cap, Mapping) or not isinstance(new_cap, Mapping):
        return False
    old_business = {key: value for key, value in old_cap.items() if key != 'observed_at_utc'}
    new_business = {key: value for key, value in new_cap.items() if key != 'observed_at_utc'}
    return old_business == new_business


def _configuration_changed_subdomains(old_cfg, new_cfg) -> set[str]:
    if old_cfg == new_cfg:
        return set()
    if not isinstance(old_cfg, Mapping) or not isinstance(new_cfg, Mapping):
        return set(_ALL_CONFIG_SUBDOMAINS)
    changed: set[str] = set()
    for key in old_cfg.keys() | new_cfg.keys():
        if old_cfg.get(key) == new_cfg.get(key):
            continue
        if key in _CONFIG_SCHEDULE_KEYS:
            changed.add('config_schedule')
        elif key in _CONFIG_CLOCK_HEALTH_KEYS:
            changed.add('config_clock_health')
        elif key in _CONFIG_MARKET_HEALTH_KEYS:
            changed.add('config_market_health')
        elif key in _CONFIG_STRATEGY_MONITOR_KEYS:
            changed.add('config_strategy_monitor')
        else:
            changed.add('config_profile')
    return changed



class ClientConnectionState(StrEnum):
    DISCONNECTED = 'DISCONNECTED'
    CONNECTING = 'CONNECTING'
    HANDSHAKING = 'HANDSHAKING'
    SYNCHRONIZING = 'SYNCHRONIZING'
    READY = 'READY'
    STALE = 'STALE'
    RESYNC_REQUIRED = 'RESYNC_REQUIRED'
    INCOMPATIBLE = 'INCOMPATIBLE'


class PendingCommandStatus(StrEnum):
    LOCAL_DRAFT = 'LOCAL_DRAFT'
    LOCAL_NOT_ENQUEUED = 'LOCAL_NOT_ENQUEUED'
    SUBMITTING = 'SUBMITTING'
    SUBMISSION_UNKNOWN = 'SUBMISSION_UNKNOWN'
    REJECTED = 'REJECTED'
    ACCEPTED = 'ACCEPTED'
    PROCESSING = 'PROCESSING'
    COMPLETED = 'COMPLETED'
    OUTCOME_UNKNOWN = 'OUTCOME_UNKNOWN'


@dataclass(frozen=True)
class PendingCommandState:
    command_id: str
    account_key: str
    operation: str
    status: PendingCommandStatus
    reason: str | None = None
    receipt: MappingProxyType | None = None
    scope_hash: str | None = None


@dataclass
class UiState:
    selected_account_key: str | None = None
    selection_generation: int = 0
    filters: dict = field(default_factory=dict)
    selected_ids: dict = field(default_factory=dict)

    def select_account(self, account_key):
        if account_key != self.selected_account_key:
            self.selected_account_key = account_key
            self.selection_generation += 1
            self.selected_ids.clear()


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


class ClientStateStore(QObject):
    connection_changed = Signal(str, str)
    runtime_changed = Signal(object)
    markets_changed = Signal(object)
    orders_changed = Signal(object)
    trades_changed = Signal(object)
    positions_changed = Signal(object)
    authority_changed = Signal(object)
    configuration_changed = Signal(object)
    diagnostics_changed = Signal(object)
    receipts_changed = Signal(object)
    owner_boot_changed = Signal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.connection_state = ClientConnectionState.DISCONNECTED
        self.connection_reason = ''
        self.runtime = None
        self.cursor = None
        self.published_ns = None
        self.ui = UiState()
        self.pending = {}
        self.last_changed_domains: frozenset[str] = frozenset()

    def set_connection(self, state, reason=''):
        state = ClientConnectionState(state)
        if state != self.connection_state or reason != self.connection_reason:
            self.connection_state, self.connection_reason = state, reason
            self.connection_changed.emit(state.value, reason)

    def mark_stale(self, reason):
        target = ClientConnectionState.STALE if self.runtime is not None else ClientConnectionState.SYNCHRONIZING
        if target == self.connection_state and reason == self.connection_reason:
            self.connection_changed.emit(target.value, reason)
            return
        self.set_connection(target, reason)

    def apply(self, state, cursor, published_ns):
        view = state['view']
        account_key = view['account_key']
        boot_id = view['kernel_boot_id']
        previous_boot = None
        if self.runtime is not None:
            previous = self.runtime['view']
            if previous['account_key'] != account_key:
                self.set_connection(ClientConnectionState.RESYNC_REQUIRED, 'E_ACCOUNT_CHANGED')
                return False
            if previous['kernel_boot_id'] != boot_id:
                previous_boot = previous['kernel_boot_id']
        old = self.runtime
        prev_connection = self.connection_state
        self.runtime = _freeze(state)
        self.cursor = _freeze(cursor)
        self.published_ns = published_ns
        if old is None or prev_connection != ClientConnectionState.READY or previous_boot is not None:
            self.last_changed_domains = ALL_VIEW_DOMAINS
        else:
            old_view = old['view']
            new_view = self.runtime['view']
            changed_keys: set[str] = set()
            for key in ALL_VIEW_DOMAINS:
                if key == 'base' or key == 'configuration' or key in _ALL_CONFIG_SUBDOMAINS:
                    continue
                if key == 'capabilities':
                    if not _capabilities_business_equal(old_view.get('capabilities'), new_view.get('capabilities')):
                        changed_keys.add('capabilities')
                elif old_view.get(key) != new_view.get(key):
                    changed_keys.add(key)
            config_subdomains = _configuration_changed_subdomains(
                old_view.get('configuration'), new_view.get('configuration'),
            )
            if config_subdomains:
                changed_keys.add('configuration')
                changed_keys.update(config_subdomains)
            if old.get('base') != self.runtime.get('base'):
                changed_keys.add('base')
            self.last_changed_domains = frozenset(changed_keys)
        self.ui.select_account(account_key)
        self.set_connection(ClientConnectionState.READY)
        if previous_boot is not None:
            self.owner_boot_changed.emit(previous_boot, boot_id)
        self.runtime_changed.emit(self.runtime)
        changed = lambda key: old is None or old['view'].get(key) != self.runtime['view'].get(key)
        for key, signal in (
                ('markets', self.markets_changed), ('orders', self.orders_changed),
                ('trades', self.trades_changed), ('cycles', self.positions_changed),
                ('diagnostics', self.diagnostics_changed), ('commands', self.receipts_changed)):
            if changed(key):
                signal.emit(self.runtime['view'].get(key, ()))
        if (
            old is None
            or changed('entry_authority')
            or changed('entry_policies')
            or not _capabilities_business_equal(
                old['view'].get('capabilities'), self.runtime['view'].get('capabilities'),
            )
        ):
            self.authority_changed.emit(self.runtime['view'])
        if changed('configuration'):
            self.configuration_changed.emit(self.runtime['view']['configuration'])
        return True

    @property
    def view(self):
        return None if self.runtime is None else self.runtime['view']

    def allows_owner_recheck_submission(self, operation):
        if self.view is None:
            return False
        if self.connection_state == ClientConnectionState.READY:
            return True
        return (
            operation in OWNER_RECHECK_OPERATIONS
            and self.connection_state in {ClientConnectionState.STALE, ClientConnectionState.SYNCHRONIZING}
        )

    def capability(self, operation):
        view = self.view
        if view is None:
            return False, self.connection_reason or 'RUNTIME_NOT_READY'
        recheck_when_stale = (
            self.connection_state in {ClientConnectionState.STALE, ClientConnectionState.SYNCHRONIZING}
            and operation in OWNER_RECHECK_OPERATIONS
        )
        if self.connection_state != ClientConnectionState.READY and not recheck_when_stale:
            return False, self.connection_reason or 'RUNTIME_NOT_READY'
        for row in view.get('capabilities', {}).get('operations', ()):
            if row.get('operation') == operation:
                allowed = bool(row.get('allowed'))
                reason = row.get('reason')
                if not allowed and recheck_when_stale and reason != 'E_STORAGE':
                    return True, None
                return allowed, reason
        return False, 'CAPABILITY_UNAVAILABLE'
