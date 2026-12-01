"""Core stable port, config schema, and final safety gate for optional algorithmic execution.

This module belongs to the core ``online-trader`` package. It has zero static
dependency on ``online_trader_algo_execution``, no SDK/Qt imports, and never
sends or cancels orders. All proposals returned by an optional algorithm engine
must pass ``validate_execution_proposal`` inside the core controller before any
child order can be prepared.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
import json
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable


ALGORITHM_API_VERSION = 1
ALGO_EXECUTION_CONFIG_SCHEMA = 'ONLINE_TRADER_ALGO_EXECUTION/1'
ALGO_EXECUTION_CONFIG_FILENAME = 'algo-execution.json'
_MAX_CONFIG_BYTES = 131_072

EXECUTION_CATEGORIES = frozenset({
    'ORDINARY_OPEN',
    'ORDINARY_REDUCE',
    'PROTECTIVE_EXIT',
    'SCHEDULED_CLOSE',
    'GAP_EXIT',
    'MANUAL_CLOSE',
    'CONVERGENCE',
})
ALLOWED_ALGO_CATEGORIES = frozenset({'ORDINARY_OPEN'})
QUANTITY_ALGORITHMS = frozenset({'DIRECT', 'TWAP', 'VWAP', 'POV'})
IMPLEMENTED_QUANTITY_ALGORITHMS = frozenset({'DIRECT', 'TWAP'})
URGENCY_LEVELS = frozenset({'PATIENT', 'NORMAL', 'AGGRESSIVE'})
PRICE_INTENTS = frozenset({'PASSIVE', 'ACTIVE', 'AGGRESSIVE'})
_REJECTION_REASON_PREFIXES = (
    'ALGO_SCHEDULE_NOT_IMPLEMENTED',
    'ADAPTIVE_TICK_OR_LIMIT_INVALID',
    'ADAPTIVE_NO_QUOTE',
    'ADAPTIVE_ALIGNED_',
)

_DEFAULT_AGGRESSIVE_OFFSET_TICKS = 3
_MAX_AGGRESSIVE_OFFSET_TICKS = 50
_DEFAULT_MIN_REPRICE_INTERVAL_MS = 1_000
_DEFAULT_VELOCITY_WINDOW_MS = 3_000
_DEFAULT_VELOCITY_AGGRESSIVE_TICKS = 2
_DEFAULT_PATIENCE_TIMEOUT_MS = 3_000
_DEFAULT_TWAP_DURATION_SECONDS = 120
_DEFAULT_TWAP_SLICES = 4
_DEFAULT_TWAP_MIN_SLICE_QTY = 1


def _parse_decimal(value: Any, *, positive: bool = False) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, ValueError):
        return None
    if not parsed.is_finite():
        return None
    if positive and parsed <= 0:
        return None
    if not positive and parsed < 0:
        return None
    return parsed


def _parse_int(value: Any, *, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'Expected integer, got {type(value).__name__}')
    if value < minimum:
        raise ValueError(f'Integer {value} is below minimum {minimum}')
    if maximum is not None and value > maximum:
        raise ValueError(f'Integer {value} exceeds maximum {maximum}')
    return value


def _parse_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f'Expected boolean, got {type(value).__name__}')
    return value


@dataclass(frozen=True)
class AlgorithmContractOverride:
    """Optional per-contract parameter overrides (contract > global > defaults)."""

    enabled: bool | None = None
    algorithm: str | None = None
    adaptive_enabled: bool | None = None
    aggressive_offset_ticks: int | None = None
    max_child_qty: int | None = None
    deadline_seconds: int | None = None
    min_reprice_interval_ms: int | None = None
    price_velocity_window_ms: int | None = None
    velocity_aggressive_ticks: int | None = None
    patience_timeout_ms: int | None = None
    twap_duration_seconds: int | None = None
    twap_slices: int | None = None
    twap_min_slice_qty: int | None = None


@dataclass(frozen=True)
class ResolvedContractAlgorithmConfig:
    """Effective merged parameters for a single contract."""

    enabled: bool
    algorithm: str
    adaptive_enabled: bool
    aggressive_offset_ticks: int
    max_child_qty: int | None
    deadline_seconds: int | None
    min_reprice_interval_ms: int
    price_velocity_window_ms: int
    velocity_aggressive_ticks: int
    patience_timeout_ms: int
    twap_duration_seconds: int
    twap_slices: int
    twap_min_slice_qty: int
    source: str  # 'DEFAULT' | 'GLOBAL' | 'CONTRACT_OVERRIDE'


@dataclass(frozen=True)
class AlgorithmExecutionConfig:
    """Normalized algorithmic execution settings, decoupled from file layout.

    Designed so the same section dict can live in a standalone optional file
    (``algo-execution.json``) now and later be embedded directly inside a main
    runtime/parameter configuration file without changing parsing semantics.
    """

    enabled: bool = False
    algorithm: str = 'DIRECT'
    adaptive_enabled: bool = False
    aggressive_offset_ticks: int = _DEFAULT_AGGRESSIVE_OFFSET_TICKS
    max_child_qty: int | None = None
    deadline_seconds: int | None = None
    min_reprice_interval_ms: int = _DEFAULT_MIN_REPRICE_INTERVAL_MS
    price_velocity_window_ms: int = _DEFAULT_VELOCITY_WINDOW_MS
    velocity_aggressive_ticks: int = _DEFAULT_VELOCITY_AGGRESSIVE_TICKS
    patience_timeout_ms: int = _DEFAULT_PATIENCE_TIMEOUT_MS
    twap_duration_seconds: int = _DEFAULT_TWAP_DURATION_SECONDS
    twap_slices: int = _DEFAULT_TWAP_SLICES
    twap_min_slice_qty: int = _DEFAULT_TWAP_MIN_SLICE_QTY
    contracts: Mapping[str, AlgorithmContractOverride] = field(default_factory=dict)

    def resolve_for_contract(self, contract_id: str) -> ResolvedContractAlgorithmConfig:
        override = self.contracts.get(contract_id)
        if override is None:
            source = 'GLOBAL' if self.enabled else 'DEFAULT'
            return ResolvedContractAlgorithmConfig(
                enabled=self.enabled,
                algorithm=self.algorithm,
                adaptive_enabled=self.adaptive_enabled,
                aggressive_offset_ticks=self.aggressive_offset_ticks,
                max_child_qty=self.max_child_qty,
                deadline_seconds=self.deadline_seconds,
                min_reprice_interval_ms=self.min_reprice_interval_ms,
                price_velocity_window_ms=self.price_velocity_window_ms,
                velocity_aggressive_ticks=self.velocity_aggressive_ticks,
                patience_timeout_ms=self.patience_timeout_ms,
                twap_duration_seconds=self.twap_duration_seconds,
                twap_slices=self.twap_slices,
                twap_min_slice_qty=self.twap_min_slice_qty,
                source=source,
            )
        effective_enabled = self.enabled if override.enabled is None else (self.enabled and override.enabled)
        return ResolvedContractAlgorithmConfig(
            enabled=effective_enabled,
            algorithm=self.algorithm if override.algorithm is None else override.algorithm,
            adaptive_enabled=(
                self.adaptive_enabled if override.adaptive_enabled is None else override.adaptive_enabled
            ),
            aggressive_offset_ticks=(
                self.aggressive_offset_ticks
                if override.aggressive_offset_ticks is None
                else override.aggressive_offset_ticks
            ),
            max_child_qty=self.max_child_qty if override.max_child_qty is None else override.max_child_qty,
            deadline_seconds=(
                self.deadline_seconds if override.deadline_seconds is None else override.deadline_seconds
            ),
            min_reprice_interval_ms=(
                self.min_reprice_interval_ms
                if override.min_reprice_interval_ms is None
                else override.min_reprice_interval_ms
            ),
            price_velocity_window_ms=(
                self.price_velocity_window_ms
                if override.price_velocity_window_ms is None
                else override.price_velocity_window_ms
            ),
            velocity_aggressive_ticks=(
                self.velocity_aggressive_ticks
                if override.velocity_aggressive_ticks is None
                else override.velocity_aggressive_ticks
            ),
            patience_timeout_ms=(
                self.patience_timeout_ms
                if override.patience_timeout_ms is None
                else override.patience_timeout_ms
            ),
            twap_duration_seconds=(
                self.twap_duration_seconds
                if override.twap_duration_seconds is None
                else override.twap_duration_seconds
            ),
            twap_slices=(
                self.twap_slices if override.twap_slices is None else override.twap_slices
            ),
            twap_min_slice_qty=(
                self.twap_min_slice_qty
                if override.twap_min_slice_qty is None
                else override.twap_min_slice_qty
            ),
            source='CONTRACT_OVERRIDE',
        )


def _validate_algo_name(value: Any) -> str:
    if not isinstance(value, str) or value not in QUANTITY_ALGORITHMS:
        raise ValueError(f'Unsupported algorithm: {value!r}')
    if value not in IMPLEMENTED_QUANTITY_ALGORITHMS:
        raise ValueError(
            f'Algorithm {value!r} is reserved for Phase 3/4 after market-data acceptance and is not enabled yet'
        )
    return value


def _parse_contract_override(raw: Mapping[str, Any]) -> AlgorithmContractOverride:
    if not isinstance(raw, Mapping):
        raise ValueError('Contract override must be a mapping')
    allowed_keys = {
        'enabled', 'algorithm', 'adaptive_enabled', 'aggressive_offset_ticks',
        'max_child_qty', 'deadline_seconds', 'min_reprice_interval_ms',
        'price_velocity_window_ms', 'velocity_aggressive_ticks', 'patience_timeout_ms',
        'twap_duration_seconds', 'twap_slices', 'twap_min_slice_qty',
    }
    unknown = set(raw.keys()) - allowed_keys
    if unknown:
        raise ValueError(f'Unsupported contract override fields: {sorted(unknown)}')
    return AlgorithmContractOverride(
        enabled=None if raw.get('enabled') is None else _parse_bool(raw.get('enabled'), default=True),
        algorithm=None if raw.get('algorithm') is None else _validate_algo_name(raw.get('algorithm')),
        adaptive_enabled=(
            None if raw.get('adaptive_enabled') is None
            else _parse_bool(raw.get('adaptive_enabled'), default=False)
        ),
        aggressive_offset_ticks=(
            None if raw.get('aggressive_offset_ticks') is None
            else _parse_int(raw.get('aggressive_offset_ticks'), minimum=0, maximum=_MAX_AGGRESSIVE_OFFSET_TICKS)
        ),
        max_child_qty=(
            None if raw.get('max_child_qty') is None
            else _parse_int(raw.get('max_child_qty'), minimum=1, maximum=10_000)
        ),
        deadline_seconds=(
            None if raw.get('deadline_seconds') is None
            else _parse_int(raw.get('deadline_seconds'), minimum=1, maximum=86_400)
        ),
        min_reprice_interval_ms=(
            None if raw.get('min_reprice_interval_ms') is None
            else _parse_int(raw.get('min_reprice_interval_ms'), minimum=0, maximum=60_000)
        ),
        price_velocity_window_ms=(
            None if raw.get('price_velocity_window_ms') is None
            else _parse_int(raw.get('price_velocity_window_ms'), minimum=100, maximum=60_000)
        ),
        velocity_aggressive_ticks=(
            None if raw.get('velocity_aggressive_ticks') is None
            else _parse_int(raw.get('velocity_aggressive_ticks'), minimum=1, maximum=100)
        ),
        patience_timeout_ms=(
            None if raw.get('patience_timeout_ms') is None
            else _parse_int(raw.get('patience_timeout_ms'), minimum=0, maximum=300_000)
        ),
        twap_duration_seconds=(
            None if raw.get('twap_duration_seconds') is None
            else _parse_int(raw.get('twap_duration_seconds'), minimum=5, maximum=14_400)
        ),
        twap_slices=(
            None if raw.get('twap_slices') is None
            else _parse_int(raw.get('twap_slices'), minimum=1, maximum=240)
        ),
        twap_min_slice_qty=(
            None if raw.get('twap_min_slice_qty') is None
            else _parse_int(raw.get('twap_min_slice_qty'), minimum=1, maximum=1_000)
        ),
    )


def parse_algo_execution_section(raw: Mapping[str, Any] | None) -> AlgorithmExecutionConfig:
    """Parse an algorithmic execution section dict into an immutable config.

    Works identically whether the dict came from a standalone
    ``algo-execution.json`` file or an embedded ``algo_execution`` section in a
    unified config file.
    """
    if raw is None:
        return AlgorithmExecutionConfig()
    if not isinstance(raw, Mapping):
        raise ValueError('algo_execution section must be a JSON object')
    allowed_keys = {
        'enabled', 'algorithm', 'adaptive_enabled', 'aggressive_offset_ticks',
        'max_child_qty', 'deadline_seconds', 'min_reprice_interval_ms',
        'price_velocity_window_ms', 'velocity_aggressive_ticks', 'patience_timeout_ms',
        'twap_duration_seconds', 'twap_slices', 'twap_min_slice_qty',
        'contracts',
    }
    unknown = set(raw.keys()) - allowed_keys
    if unknown:
        raise ValueError(f'Unsupported algo_execution fields: {sorted(unknown)}')
    raw_contracts = raw.get('contracts') or {}
    if not isinstance(raw_contracts, Mapping):
        raise ValueError('contracts must be a mapping of contract_id -> overrides')
    parsed_contracts: dict[str, AlgorithmContractOverride] = {}
    for contract_id, item in raw_contracts.items():
        if not isinstance(contract_id, str) or not contract_id.strip():
            raise ValueError('Contract override key must be a non-empty string')
        parsed_contracts[contract_id.strip()] = _parse_contract_override(item)
    return AlgorithmExecutionConfig(
        enabled=_parse_bool(raw.get('enabled'), default=False),
        algorithm=_validate_algo_name(raw.get('algorithm', 'DIRECT')),
        adaptive_enabled=_parse_bool(raw.get('adaptive_enabled'), default=False),
        aggressive_offset_ticks=_parse_int(
            raw.get('aggressive_offset_ticks', _DEFAULT_AGGRESSIVE_OFFSET_TICKS),
            minimum=0,
            maximum=_MAX_AGGRESSIVE_OFFSET_TICKS,
        ),
        max_child_qty=(
            None if raw.get('max_child_qty') is None
            else _parse_int(raw.get('max_child_qty'), minimum=1, maximum=10_000)
        ),
        deadline_seconds=(
            None if raw.get('deadline_seconds') is None
            else _parse_int(raw.get('deadline_seconds'), minimum=1, maximum=86_400)
        ),
        min_reprice_interval_ms=_parse_int(
            raw.get('min_reprice_interval_ms', _DEFAULT_MIN_REPRICE_INTERVAL_MS),
            minimum=0,
            maximum=60_000,
        ),
        price_velocity_window_ms=_parse_int(
            raw.get('price_velocity_window_ms', _DEFAULT_VELOCITY_WINDOW_MS),
            minimum=100,
            maximum=60_000,
        ),
        velocity_aggressive_ticks=_parse_int(
            raw.get('velocity_aggressive_ticks', _DEFAULT_VELOCITY_AGGRESSIVE_TICKS),
            minimum=1,
            maximum=100,
        ),
        patience_timeout_ms=_parse_int(
            raw.get('patience_timeout_ms', _DEFAULT_PATIENCE_TIMEOUT_MS),
            minimum=0,
            maximum=300_000,
        ),
        twap_duration_seconds=_parse_int(
            raw.get('twap_duration_seconds', _DEFAULT_TWAP_DURATION_SECONDS),
            minimum=5,
            maximum=14_400,
        ),
        twap_slices=_parse_int(
            raw.get('twap_slices', _DEFAULT_TWAP_SLICES),
            minimum=1,
            maximum=240,
        ),
        twap_min_slice_qty=_parse_int(
            raw.get('twap_min_slice_qty', _DEFAULT_TWAP_MIN_SLICE_QTY),
            minimum=1,
            maximum=1_000,
        ),
        contracts=parsed_contracts,
    )


def serialize_algo_execution_section(config: AlgorithmExecutionConfig) -> dict[str, Any]:
    """Serialize config into the canonical section dict shared by standalone/embedded files."""
    contracts_out: dict[str, dict[str, Any]] = {}
    for cid, override in sorted(config.contracts.items()):
        row: dict[str, Any] = {}
        for field_name in (
            'enabled', 'algorithm', 'adaptive_enabled', 'aggressive_offset_ticks',
            'max_child_qty', 'deadline_seconds', 'min_reprice_interval_ms',
            'price_velocity_window_ms', 'velocity_aggressive_ticks', 'patience_timeout_ms',
            'twap_duration_seconds', 'twap_slices', 'twap_min_slice_qty',
        ):
            val = getattr(override, field_name)
            if val is not None:
                row[field_name] = val
        if row:
            contracts_out[cid] = row
    section: dict[str, Any] = {
        'enabled': bool(config.enabled),
        'algorithm': str(config.algorithm),
        'adaptive_enabled': bool(config.adaptive_enabled),
        'aggressive_offset_ticks': int(config.aggressive_offset_ticks),
        'max_child_qty': config.max_child_qty,
        'deadline_seconds': config.deadline_seconds,
        'min_reprice_interval_ms': int(config.min_reprice_interval_ms),
        'price_velocity_window_ms': int(config.price_velocity_window_ms),
        'velocity_aggressive_ticks': int(config.velocity_aggressive_ticks),
        'patience_timeout_ms': int(config.patience_timeout_ms),
        'twap_duration_seconds': int(config.twap_duration_seconds),
        'twap_slices': int(config.twap_slices),
        'twap_min_slice_qty': int(config.twap_min_slice_qty),
        'contracts': contracts_out,
    }
    # Re-validate before returning to guarantee persisted output always round-trips.
    parse_algo_execution_section(section)
    return section


def save_algo_execution_config(runtime_root: Path | str, config: AlgorithmExecutionConfig) -> Path:
    """Atomically write ``algo-execution.json`` inside ``runtime_root``.

    Preserves forward compatibility by storing the normalized section under the
    ``algo_execution`` key with ``schema_version``.
    """
    root = Path(runtime_root).resolve()
    target = (root / ALGO_EXECUTION_CONFIG_FILENAME).resolve()
    if not target.is_relative_to(root):
        raise ValueError('algo-execution.json must resolve inside runtime_root')
    payload = {
        'schema_version': ALGO_EXECUTION_CONFIG_SCHEMA,
        'algo_execution': serialize_algo_execution_section(config),
    }
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')
    if len(encoded) > _MAX_CONFIG_BYTES:
        raise ValueError('Serialized algo-execution config exceeds size limit')
    root.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f'.{target.name}.tmp')
    tmp.write_bytes(encoded)
    tmp.replace(target)
    return target


def load_algo_execution_config(
    runtime_root: Path | str | None = None,
    *,
    embedded_section: Mapping[str, Any] | None = None,
) -> tuple[AlgorithmExecutionConfig, dict[str, Any]]:
    """Load optional algorithmic execution config without blocking core startup.

    Precedence (for forward compatibility with future main-config integration):
    1. ``embedded_section`` (when main config integrates ``algo_execution``)
    2. Standalone optional ``<runtime_root>/algo-execution.json``
    3. Disabled default configuration

    Invalid configuration never blocks core startup; it fails closed to a
    disabled configuration and returns structured diagnostics.
    """
    if embedded_section is not None:
        try:
            config = parse_algo_execution_section(embedded_section)
            return config, {'source': 'EMBEDDED', 'status': 'LOADED', 'reason_code': 'OK'}
        except (ValueError, TypeError) as exc:
            return AlgorithmExecutionConfig(), {
                'source': 'EMBEDDED',
                'status': 'INVALID_DISABLED',
                'reason_code': 'ALGO_CONFIG_INVALID',
                'detail': str(exc),
            }
    if runtime_root is None:
        return AlgorithmExecutionConfig(), {'source': 'DEFAULT', 'status': 'DISABLED', 'reason_code': 'NO_CONFIG'}
    root = Path(runtime_root).resolve()
    candidate = (root / ALGO_EXECUTION_CONFIG_FILENAME).resolve()
    if not candidate.is_relative_to(root):
        return AlgorithmExecutionConfig(), {
            'source': 'STANDALONE_FILE',
            'status': 'INVALID_DISABLED',
            'reason_code': 'ALGO_CONFIG_PATH_INVALID',
        }
    if not candidate.is_file():
        return AlgorithmExecutionConfig(), {
            'source': 'DEFAULT',
            'status': 'DISABLED',
            'reason_code': 'ALGO_CONFIG_ABSENT',
        }
    try:
        raw_bytes = candidate.read_bytes()
        if len(raw_bytes) > _MAX_CONFIG_BYTES:
            raise ValueError('Config file exceeds size limit')
        payload = json.loads(raw_bytes.decode('utf-8-sig'))
        if not isinstance(payload, Mapping):
            raise ValueError('Root JSON must be an object')
        schema = payload.get('schema_version')
        if schema is not None and schema != ALGO_EXECUTION_CONFIG_SCHEMA:
            raise ValueError(f'Unsupported schema_version: {schema!r}')
        section = payload.get('algo_execution') if 'algo_execution' in payload else {
            k: v for k, v in payload.items() if k != 'schema_version'
        }
        config = parse_algo_execution_section(section)
        return config, {
            'source': 'STANDALONE_FILE',
            'path': str(candidate),
            'status': 'LOADED',
            'reason_code': 'OK',
        }
    except (OSError, ValueError, TypeError) as exc:
        return AlgorithmExecutionConfig(), {
            'source': 'STANDALONE_FILE',
            'path': str(candidate),
            'status': 'INVALID_DISABLED',
            'reason_code': 'ALGO_CONFIG_INVALID',
            'detail': str(exc),
        }


@dataclass(frozen=True)
class TickObservation:
    """Compact immutable price observation for short-window velocity checks."""

    mono_ns: int
    last: str | None
    bid1: str | None
    ask1: str | None


@dataclass(frozen=True)
class ActiveOrderSummary:
    """Read-only summary of a non-terminal child order."""

    child_order_id: str
    direction: str
    limit_price: str
    original_qty: int
    filled_qty: int
    send_state: str
    cancel_pending: bool


@dataclass(frozen=True)
class ExecutionSnapshot:
    """Immutable, read-only snapshot passed from core controller to algorithm engine."""

    target_id: str
    target_revision: int
    contract_id: str
    direction: str  # 'BUY' | 'SELL'
    effect: str  # 'OPEN' | 'REDUCE'
    execution_category: str
    target_qty: int
    confirmed_qty: int
    pending_qty: int
    needed_qty: int
    uncertain_qty: int
    has_cancel_pending: bool
    active_orders: tuple[ActiveOrderSummary, ...]
    tick_size: str | None
    bid1: str | None
    ask1: str | None
    last: str | None
    lower_limit: str | None
    upper_limit: str | None
    quote_fresh: bool
    quote_revision: str | None
    continuous_matching: bool
    allow_new_order: bool
    theory_price: str | None
    strategy_price_cap: str | None
    plan_initial_remaining_qty: int
    plan_started_mono_ns: int
    now_mono_ns: int
    min_order_qty: int
    max_order_qty: int
    config: ResolvedContractAlgorithmConfig
    plan_baseline_filled_qty: int = 0
    plan_baseline_entry_notional: str = '0'
    active_elapsed_ms: int = 0
    recent_ticks: tuple[TickObservation, ...] = ()
    velocity_data_incomplete: bool = False
    cumulative_market_volume: int | None = None
    volume_baseline: int | None = None
    trading_day: str | None = None
    session_id: str | None = None
    vwap_curve_version: str | None = None


@dataclass(frozen=True)
class ExecutionProposal:
    """Pure execution advice returned by the optional algorithm engine."""

    cumulative_release_qty: int
    candidate_limit_price: str | None
    urgency: str
    algorithm: str
    reason_code: str
    plan_revision: int
    price_intent: str = 'ACTIVE'  # 'PASSIVE' | 'ACTIVE' | 'AGGRESSIVE'


@dataclass(frozen=True)
class ValidatedProposal:
    """Result of the core final safety gate on an ``ExecutionProposal``."""

    accepted: bool
    reason_code: str
    limit_price: str | None = None
    release_qty: int = 0
    urgency: str | None = None
    price_intent: str | None = None
    detail: str | None = None


@runtime_checkable
class AlgorithmEngineProtocol(Protocol):
    """Minimal contract implemented by the optional algorithm execution package."""

    api_version: int
    package_version: str

    def propose(self, snapshot: ExecutionSnapshot) -> ExecutionProposal:
        ...


def _format_decimal(value: Decimal) -> str:
    text = format(value.normalize(), 'f')
    return '0' if text in {'-0', '-0.0'} else text


def validate_execution_proposal(
    snapshot: ExecutionSnapshot,
    proposal: ExecutionProposal,
) -> ValidatedProposal:
    """Enforce core trading invariants before any algorithm proposal is used.

    The algorithm module can never bypass target accounting, UNKNOWN locking,
    exchange price limits, tick alignment, or original strategy price caps.
    """
    if not isinstance(proposal, ExecutionProposal):
        return ValidatedProposal(False, 'PROPOSAL_TYPE_INVALID', detail=type(proposal).__name__)
    if snapshot.execution_category not in ALLOWED_ALGO_CATEGORIES:
        return ValidatedProposal(
            False,
            'EXECUTION_CATEGORY_DISALLOWED',
            detail=snapshot.execution_category,
        )
    if isinstance(proposal.plan_revision, bool) or not isinstance(proposal.plan_revision, int) or proposal.plan_revision != snapshot.target_revision:
        return ValidatedProposal(
            False,
            'PLAN_REVISION_MISMATCH',
            detail=f'{proposal.plan_revision!r}!={snapshot.target_revision}',
        )
    if snapshot.uncertain_qty > 0 or snapshot.has_cancel_pending:
        return ValidatedProposal(False, 'PENDING_RECONCILIATION_ACTIVE')
    if not snapshot.allow_new_order or not snapshot.continuous_matching or not snapshot.quote_fresh:
        return ValidatedProposal(False, 'MARKET_OR_PERMISSION_BLOCKED')
    if not isinstance(proposal.urgency, str) or proposal.urgency not in URGENCY_LEVELS:
        return ValidatedProposal(False, 'INVALID_URGENCY', detail=repr(proposal.urgency))
    if not isinstance(proposal.algorithm, str) or proposal.algorithm not in QUANTITY_ALGORITHMS:
        return ValidatedProposal(False, 'INVALID_ALGORITHM', detail=repr(proposal.algorithm))
    if proposal.algorithm not in IMPLEMENTED_QUANTITY_ALGORITHMS:
        return ValidatedProposal(
            False,
            f'ALGO_SCHEDULE_NOT_IMPLEMENTED_{proposal.algorithm}',
            detail=proposal.algorithm,
        )
    if not isinstance(proposal.price_intent, str) or proposal.price_intent not in PRICE_INTENTS:
        return ValidatedProposal(False, 'INVALID_PRICE_INTENT', detail=repr(proposal.price_intent))
    if not isinstance(proposal.reason_code, str):
        return ValidatedProposal(False, 'INVALID_REASON_CODE', detail=type(proposal.reason_code).__name__)
    if isinstance(proposal.cumulative_release_qty, bool) or not isinstance(proposal.cumulative_release_qty, int):
        return ValidatedProposal(False, 'INVALID_RELEASE_QTY')
    if proposal.cumulative_release_qty < 0:
        return ValidatedProposal(False, 'NEGATIVE_RELEASE_QTY')

    if snapshot.config.max_child_qty is not None and snapshot.config.max_child_qty < snapshot.min_order_qty:
        return ValidatedProposal(
            False,
            'ALGO_MAX_CHILD_BELOW_MIN_ORDER',
            detail=f'max_child_qty={snapshot.config.max_child_qty},min_order_qty={snapshot.min_order_qty}',
        )
    if snapshot.pending_qty == 0 and 0 < snapshot.needed_qty < snapshot.min_order_qty:
        return ValidatedProposal(
            False,
            'ALGO_REMAINDER_BELOW_MIN_ORDER',
            detail=f'needed_qty={snapshot.needed_qty},min_order_qty={snapshot.min_order_qty}',
        )

    committed_qty = max(0, snapshot.plan_initial_remaining_qty - snapshot.needed_qty)
    delta_allowed = max(0, proposal.cumulative_release_qty - committed_qty)
    release_qty = min(snapshot.needed_qty, delta_allowed, snapshot.max_order_qty)
    if snapshot.config.max_child_qty is not None:
        release_qty = min(release_qty, snapshot.config.max_child_qty)

    if proposal.candidate_limit_price is None:
        reason = proposal.reason_code or 'ALGO_WAIT'
        if delta_allowed > 0 or reason.startswith(_REJECTION_REASON_PREFIXES):
            return ValidatedProposal(False, reason, detail='NO_VALID_CANDIDATE_PRICE')
        return ValidatedProposal(
            True,
            reason,
            limit_price=None,
            release_qty=0,
            urgency=proposal.urgency,
            price_intent=proposal.price_intent,
        )

    if not isinstance(proposal.candidate_limit_price, (str, Decimal)):
        return ValidatedProposal(
            False,
            'CANDIDATE_PRICE_INVALID',
            detail=type(proposal.candidate_limit_price).__name__,
        )

    tick_size = _parse_decimal(snapshot.tick_size, positive=True)
    lower = _parse_decimal(snapshot.lower_limit, positive=True)
    upper = _parse_decimal(snapshot.upper_limit, positive=True)
    price = _parse_decimal(proposal.candidate_limit_price, positive=True)
    if tick_size is None:
        return ValidatedProposal(False, 'TICK_SIZE_INVALID')
    if lower is None or upper is None or lower > upper:
        return ValidatedProposal(False, 'EXCHANGE_LIMITS_INVALID')
    if price is None:
        return ValidatedProposal(False, 'CANDIDATE_PRICE_INVALID')

    with localcontext() as ctx:
        ctx.prec = 80
        if not (lower <= price <= upper):
            return ValidatedProposal(
                False,
                'PRICE_OUTSIDE_EXCHANGE_LIMITS',
                detail=f'price={price},limits=[{lower},{upper}]',
            )
        if price % tick_size != 0:
            return ValidatedProposal(
                False,
                'PRICE_NOT_TICK_ALIGNED',
                detail=f'price={price},tick={tick_size}',
            )
        if snapshot.effect == 'OPEN':
            cap = _parse_decimal(snapshot.strategy_price_cap, positive=True)
            if cap is not None:
                exceeds = price > cap if snapshot.direction == 'BUY' else price < cap
                if exceeds:
                    return ValidatedProposal(
                        False,
                        'PRICE_EXCEEDS_STRATEGY_CAP',
                        detail=f'price={price},cap={cap},direction={snapshot.direction}',
                    )

    if release_qty > 0 and release_qty < snapshot.min_order_qty:
        release_qty = 0

    return ValidatedProposal(
        True,
        proposal.reason_code or 'ALGO_ACCEPTED',
        limit_price=_format_decimal(price),
        release_qty=release_qty,
        urgency=proposal.urgency,
        price_intent=proposal.price_intent,
    )
