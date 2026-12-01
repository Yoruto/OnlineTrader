"""Lazy optional loader and runtime supervisor for algorithmic execution.

Core modules must never statically import ``online_trader_algo_execution``.
When algorithmic execution is disabled, this loader performs no import at all.
When enabled, it lazily loads the fixed optional package, verifies API
compatibility, and isolates load or runtime exceptions so core trading and
protective exits continue uninterrupted.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any

from online_trader.execution.algorithm_metrics import AlgorithmExecutionMetricsTracker
from online_trader.execution.algorithm_port import (
    ALGORITHM_API_VERSION,
    AlgorithmEngineProtocol,
    AlgorithmExecutionConfig,
    ExecutionProposal,
    ExecutionSnapshot,
    ValidatedProposal,
    load_algo_execution_config,
    validate_execution_proposal,
)


_OPTIONAL_MODULE_NAME = 'online_trader_algo_execution'
_MAX_PROPOSE_BUDGET_MS = 20.0
_LOGGER = logging.getLogger(__name__)
_PROTOCOL_FAULT_REASONS = frozenset({
    'PROPOSAL_TYPE_INVALID',
    'EXECUTION_CATEGORY_DISALLOWED',
    'PLAN_REVISION_MISMATCH',
    'INVALID_URGENCY',
    'INVALID_ALGORITHM',
    'INVALID_PRICE_INTENT',
    'INVALID_REASON_CODE',
    'INVALID_RELEASE_QTY',
    'NEGATIVE_RELEASE_QTY',
    'CANDIDATE_PRICE_INVALID',
})


def _is_protocol_fault_reason(reason_code: str) -> bool:
    return (
        reason_code in _PROTOCOL_FAULT_REASONS
        or reason_code.startswith('ALGO_SCHEDULE_NOT_IMPLEMENTED_')
    )


@dataclass(frozen=True)
class AlgorithmLoadResult:
    """Outcome of attempting to resolve the optional algorithm package."""

    engine: AlgorithmEngineProtocol | None
    status: str  # 'DISABLED' | 'READY' | 'MISSING' | 'INCOMPATIBLE' | 'LOAD_ERROR'
    reason_code: str
    api_version: int | None = None
    package_version: str | None = None
    detail: str | None = None


def _discover_dev_optional_src() -> Path | None:
    """Locate ``optional/algo_execution/src`` in a source checkout if present."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / 'optional' / 'algo_execution' / 'src'
        if (candidate / _OPTIONAL_MODULE_NAME / '__init__.py').is_file():
            return candidate
    return None


def load_optional_algorithm_engine(*, enabled: bool, allow_dev_src: bool = True) -> AlgorithmLoadResult:
    """Lazily import and validate the fixed optional algorithm package."""
    if not enabled:
        return AlgorithmLoadResult(
            engine=None,
            status='DISABLED',
            reason_code='ALGO_DISABLED',
        )

    dev_discovery_disabled = os.environ.get('ONLINE_TRADER_DISABLE_DEV_ALGO_DISCOVERY', '').strip().lower() in {
        '1', 'true', 'yes', 'on',
    }
    dev_src = _discover_dev_optional_src() if (allow_dev_src and not dev_discovery_disabled) else None
    added_path = False
    if dev_src is not None and str(dev_src) not in sys.path:
        sys.path.append(str(dev_src))
        added_path = True

    try:
        module = importlib.import_module(_OPTIONAL_MODULE_NAME)
    except ModuleNotFoundError as exc:
        if added_path and dev_src is not None:
            try:
                sys.path.remove(str(dev_src))
            except ValueError:
                pass
        if exc.name == _OPTIONAL_MODULE_NAME:
            return AlgorithmLoadResult(
                engine=None,
                status='MISSING',
                reason_code='ALGO_PACKAGE_NOT_INSTALLED',
                detail=str(exc),
            )
        return AlgorithmLoadResult(
            engine=None,
            status='LOAD_ERROR',
            reason_code='ALGO_DEPENDENCY_MISSING',
            detail=f'{type(exc).__name__}: {exc}',
        )
    except Exception as exc:
        return AlgorithmLoadResult(
            engine=None,
            status='LOAD_ERROR',
            reason_code='ALGO_IMPORT_FAILED',
            detail=f'{type(exc).__name__}: {exc}',
        )

    module_api = getattr(module, 'API_VERSION', None)
    pkg_version = getattr(module, 'PACKAGE_VERSION', None)
    if module_api != ALGORITHM_API_VERSION:
        return AlgorithmLoadResult(
            engine=None,
            status='INCOMPATIBLE',
            reason_code='ALGO_API_VERSION_MISMATCH',
            api_version=module_api if isinstance(module_api, int) else None,
            package_version=str(pkg_version) if pkg_version is not None else None,
            detail=f'expected={ALGORITHM_API_VERSION},actual={module_api!r}',
        )

    factory = getattr(module, 'create_engine', None)
    if not callable(factory):
        return AlgorithmLoadResult(
            engine=None,
            status='INCOMPATIBLE',
            reason_code='ALGO_FACTORY_MISSING',
            api_version=module_api,
            package_version=str(pkg_version) if pkg_version is not None else None,
        )

    try:
        engine = factory()
    except Exception as exc:
        return AlgorithmLoadResult(
            engine=None,
            status='LOAD_ERROR',
            reason_code='ALGO_INIT_FAILED',
            api_version=module_api,
            package_version=str(pkg_version) if pkg_version is not None else None,
            detail=f'{type(exc).__name__}: {exc}',
        )

    if not isinstance(engine, AlgorithmEngineProtocol) or engine.api_version != ALGORITHM_API_VERSION:
        return AlgorithmLoadResult(
            engine=None,
            status='INCOMPATIBLE',
            reason_code='ALGO_PROTOCOL_INVALID',
            api_version=getattr(engine, 'api_version', None),
            package_version=getattr(engine, 'package_version', None),
        )

    return AlgorithmLoadResult(
        engine=engine,
        status='READY',
        reason_code='OK',
        api_version=engine.api_version,
        package_version=engine.package_version,
    )


class AlgorithmExecutionSupervisor:
    """Core-owned isolation boundary around the optional algorithm engine.

    Tracks per-plan runtime fault isolation, short tick windows, and reprice
    debounce timestamps in memory without maintaining a second order ledger.
    """

    def __init__(
        self,
        config: AlgorithmExecutionConfig,
        *,
        config_meta: dict[str, Any] | None = None,
        engine: AlgorithmEngineProtocol | None = None,
        load_result: AlgorithmLoadResult | None = None,
    ) -> None:
        self.config = config
        self.config_meta = dict(config_meta or {})
        if load_result is not None:
            self.load_result = load_result
        elif engine is not None:
            self.load_result = AlgorithmLoadResult(
                engine=engine,
                status='READY' if config.enabled else 'DISABLED',
                reason_code='OK' if config.enabled else 'ALGO_DISABLED',
                api_version=engine.api_version,
                package_version=engine.package_version,
            )
        else:
            self.load_result = load_optional_algorithm_engine(enabled=config.enabled)
        self._faulted_plans: dict[tuple[str, int], str] = {}
        self._last_reprice_mono_ns: dict[tuple[str, int], int] = {}
        self._plan_started_mono_ns: dict[tuple[str, int], int] = {}
        self._plan_initial_remaining: dict[tuple[str, int], int] = {}
        self._plan_active_elapsed_ms: dict[tuple[str, int], int] = {}
        self._plan_last_clock_mono_ns: dict[tuple[str, int], int] = {}
        self._recent_ticks: dict[str, list] = {}
        self._last_quote_version: dict[str, Any] = {}
        self._last_source_epoch: dict[str, Any] = {}
        self._stale_reset_pending: dict[str, bool] = {}
        self._velocity_overflow_ns: dict[str, int] = {}
        self._last_eval_summary: dict[str, dict[str, Any]] = {}
        self.metrics = AlgorithmExecutionMetricsTracker()

    @classmethod
    def from_runtime_root(
        cls,
        runtime_root: Path | str | None = None,
        *,
        embedded_section: dict[str, Any] | None = None,
    ) -> AlgorithmExecutionSupervisor:
        config, meta = load_algo_execution_config(runtime_root, embedded_section=embedded_section)
        return cls(config, config_meta=meta)

    @property
    def active(self) -> bool:
        return bool(self.config.enabled and self.load_result.status == 'READY' and self.load_result.engine is not None)

    def status_summary(self) -> dict[str, Any]:
        return {
            'enabled_in_config': self.config.enabled,
            'active': self.active,
            'load_status': self.load_result.status,
            'reason_code': self.load_result.reason_code,
            'api_version': self.load_result.api_version,
            'package_version': self.load_result.package_version,
            'algorithm': self.config.algorithm,
            'adaptive_enabled': self.config.adaptive_enabled,
            'aggressive_offset_ticks': self.config.aggressive_offset_ticks,
            'twap_duration_seconds': self.config.twap_duration_seconds,
            'twap_slices': self.config.twap_slices,
            'twap_min_slice_qty': self.config.twap_min_slice_qty,
            'contract_override_count': len(self.config.contracts),
            'config_source': self.config_meta.get('source', 'DEFAULT'),
            'config_status': self.config_meta.get('status', 'DISABLED'),
            'config_detail': self.config_meta.get('detail'),
            'faulted_plan_count': len(self._faulted_plans),
            'metrics': self.metrics.aggregate_summary(recent_limit=20),
        }

    def is_plan_faulted(self, target_id: str, target_revision: int) -> str | None:
        return self._faulted_plans.get((target_id, target_revision))

    def invalidate_plan(self, target_id: str, target_revision: int, reason: str = 'PLAN_INVALIDATED') -> None:
        self._faulted_plans[(target_id, target_revision)] = reason

    @staticmethod
    def _tick_price_key(observation: Any) -> tuple[Any, Any, Any]:
        return (
            getattr(observation, 'last', None),
            getattr(observation, 'bid1', None),
            getattr(observation, 'ask1', None),
        )

    def _velocity_window_ms(self, contract_id: str, window_ms: int | None) -> int:
        if window_ms is not None:
            return max(1, int(window_ms))
        return max(1, int(self.config.resolve_for_contract(contract_id).price_velocity_window_ms))

    def mark_quote_stale(self, contract_id: str) -> None:
        """Mark a contract's feed as stale/non-continuous so recovery resets baseline."""
        self._stale_reset_pending[contract_id] = True

    def reset_velocity_baselines(self, contract_id: str | None = None) -> None:
        """Clear retained velocity tick samples after disconnect, resync, or clock fault."""
        if contract_id is None:
            self._recent_ticks.clear()
            self._last_quote_version.clear()
            self._last_source_epoch.clear()
            self._stale_reset_pending.clear()
            self._velocity_overflow_ns.clear()
            return
        self._recent_ticks.pop(contract_id, None)
        self._last_quote_version.pop(contract_id, None)
        self._last_source_epoch.pop(contract_id, None)
        self._stale_reset_pending.pop(contract_id, None)
        self._velocity_overflow_ns.pop(contract_id, None)

    def is_velocity_window_incomplete(
        self,
        contract_id: str,
        *,
        now_mono_ns: int,
        window_ms: int | None = None,
    ) -> bool:
        """Return True while the active velocity window still overlaps a buffer overflow."""
        ovf_ns = self._velocity_overflow_ns.get(contract_id)
        if ovf_ns is None:
            return False
        effective_window_ms = self._velocity_window_ms(contract_id, window_ms)
        cutoff_ns = int(now_mono_ns) - effective_window_ms * 1_000_000
        if cutoff_ns > ovf_ns:
            self._velocity_overflow_ns.pop(contract_id, None)
            return False
        return True

    def record_tick(
        self,
        contract_id: str,
        observation: Any,
        *,
        window_ms: int | None = None,
        max_items: int = 1024,
        quote_version: Any = None,
        source_epoch: Any = None,
    ) -> tuple:
        """Maintain a time-windowed tick sample buffer with flat-run compression.

        Prunes samples older than ``window_ms`` relative to ``observation.mono_ns``
        and compresses consecutive identical ``(last, bid1, ask1)`` quotes into at
        most two endpoints ``[first_seen, last_seen]`` so repeated multi-contract
        evaluations never evict earlier price changes within the velocity window,
        while preserving the pre-jump anchor across window boundaries.

        When ``quote_version`` is provided, repeated observations of the same
        underlying quote version with unchanged prices are ignored so stale or
        un-updated quotes never refresh sampling timestamps.  After a stale or
        non-continuous period (``mark_quote_stale``) or a ``source_epoch``
        change, the first fresh new quote clears pre-gap samples and
        establishes a clean 1-point baseline.
        """
        bucket = self._recent_ticks.setdefault(contract_id, [])
        obs_ns = int(observation.mono_ns)
        sig = self._tick_price_key(observation)

        if source_epoch is not None:
            prev_epoch = self._last_source_epoch.get(contract_id)
            if prev_epoch is not None and prev_epoch != source_epoch:
                bucket.clear()
                self._velocity_overflow_ns.pop(contract_id, None)
                self._last_quote_version.pop(contract_id, None)
                self._stale_reset_pending.pop(contract_id, None)

        if (
            quote_version is not None
            and bucket
            and self._last_quote_version.get(contract_id) == quote_version
            and self._tick_price_key(bucket[-1]) == sig
        ):
            if self._stale_reset_pending.get(contract_id):
                return ()
            return self.recent_ticks(contract_id, now_mono_ns=obs_ns, window_ms=window_ms)

        if self._stale_reset_pending.pop(contract_id, False):
            bucket.clear()
            self._velocity_overflow_ns.pop(contract_id, None)

        if bucket and obs_ns < int(bucket[-1].mono_ns):
            return tuple(bucket)

        effective_window_ms = self._velocity_window_ms(contract_id, window_ms)
        cutoff_ns = obs_ns - effective_window_ms * 1_000_000
        if bucket and int(bucket[0].mono_ns) < cutoff_ns:
            first_valid = 0
            while first_valid < len(bucket) and int(bucket[first_valid].mono_ns) < cutoff_ns:
                first_valid += 1
            if first_valid:
                del bucket[:first_valid]

        ovf_ns = self._velocity_overflow_ns.get(contract_id)
        if ovf_ns is not None and cutoff_ns > ovf_ns:
            self._velocity_overflow_ns.pop(contract_id, None)

        if not bucket:
            bucket.append(observation)
        elif self._tick_price_key(bucket[-1]) == sig:
            if obs_ns > int(bucket[-1].mono_ns):
                if len(bucket) >= 2 and self._tick_price_key(bucket[-2]) == sig:
                    bucket[-1] = observation
                else:
                    bucket.append(observation)
        else:
            bucket.append(observation)

        if quote_version is not None:
            self._last_quote_version[contract_id] = quote_version
        if source_epoch is not None:
            self._last_source_epoch[contract_id] = source_epoch

        limit = max(2, int(max_items))
        if len(bucket) > limit:
            del bucket[:-limit]
            self._velocity_overflow_ns[contract_id] = obs_ns
        return tuple(bucket)

    def recent_ticks(
        self,
        contract_id: str,
        *,
        now_mono_ns: int | None = None,
        window_ms: int | None = None,
    ) -> tuple:
        """Return currently retained tick observations without recording stale data."""
        if self._stale_reset_pending.get(contract_id):
            return ()
        bucket = self._recent_ticks.get(contract_id)
        if not bucket:
            return ()
        if now_mono_ns is None:
            return tuple(bucket)
        now_ns = int(now_mono_ns)
        effective_window_ms = self._velocity_window_ms(contract_id, window_ms)
        cutoff_ns = now_ns - effective_window_ms * 1_000_000
        return tuple(obs for obs in bucket if cutoff_ns <= int(obs.mono_ns) <= now_ns)

    def ensure_plan_tracking(
        self,
        target_id: str,
        target_revision: int,
        *,
        now_mono_ns: int,
        initial_remaining_qty: int,
    ) -> tuple[int, int]:
        key = (target_id, target_revision)
        started = self._plan_started_mono_ns.setdefault(key, now_mono_ns)
        initial = self._plan_initial_remaining.setdefault(key, max(0, int(initial_remaining_qty)))
        self._plan_active_elapsed_ms.setdefault(key, 0)
        self._plan_last_clock_mono_ns.setdefault(key, now_mono_ns)
        return started, initial

    def advance_active_elapsed_ms(
        self,
        target_id: str,
        target_revision: int,
        *,
        now_mono_ns: int,
        can_advance: bool,
        max_step_ms: int = 5_000,
    ) -> int:
        """Advance TWAP active execution time only while trading/matching/fresh.

        Pauses during market close, auction, halt, stale quote, or revoked entry
        authority, and caps any single step after a resume so paused duration
        never dumps all remaining slices in one burst.
        """
        key = (target_id, target_revision)
        elapsed = self._plan_active_elapsed_ms.get(key, 0)
        last_ns = self._plan_last_clock_mono_ns.get(key)
        self._plan_last_clock_mono_ns[key] = now_mono_ns
        if last_ns is None or not can_advance or now_mono_ns <= last_ns:
            return elapsed
        delta_ms = (now_mono_ns - last_ns) // 1_000_000
        if delta_ms > 0:
            step = min(delta_ms, max(100, int(max_step_ms)))
            elapsed += step
            self._plan_active_elapsed_ms[key] = elapsed
        return elapsed

    def pause_plan_clock(
        self,
        target_id: str,
        target_revision: int,
        *,
        now_mono_ns: int,
    ) -> None:
        """Keep the TWAP clock anchor current while paused so resume never bursts."""
        key = (target_id, target_revision)
        if key in self._plan_last_clock_mono_ns:
            self._plan_last_clock_mono_ns[key] = now_mono_ns

    def pause_all_plan_clocks(self) -> None:
        """Clear all TWAP clock anchors on disconnect so resume re-anchors cleanly."""
        self._plan_last_clock_mono_ns.clear()

    def can_reprice_now(self, target_id: str, target_revision: int, *, now_mono_ns: int, min_interval_ms: int) -> bool:
        if min_interval_ms <= 0:
            return True
        last = self._last_reprice_mono_ns.get((target_id, target_revision))
        if last is None:
            return True
        return (now_mono_ns - last) >= min_interval_ms * 1_000_000

    def mark_repriced(self, target_id: str, target_revision: int, *, now_mono_ns: int) -> None:
        self._last_reprice_mono_ns[(target_id, target_revision)] = now_mono_ns
        self.metrics.record_reprice_cancel(target_id, target_revision)

    def record_child_order(self, target_id: str, target_revision: int) -> None:
        self.metrics.record_child_order(target_id, target_revision)

    def sync_plan_progress(
        self,
        target_id: str,
        target_revision: int,
        *,
        filled_qty: int,
        pending_qty: int,
        entry_notional: Any,
        stopped: bool,
        now_mono_ns: int,
    ):
        return self.metrics.sync_progress(
            target_id,
            target_revision,
            filled_qty=filled_qty,
            pending_qty=pending_qty,
            entry_notional=entry_notional,
            stopped=stopped,
            now_mono_ns=now_mono_ns,
        )

    def evaluate(self, snapshot: ExecutionSnapshot) -> ValidatedProposal:
        """Run optional engine with strict error isolation and core final validation."""
        plan_key = (snapshot.target_id, snapshot.target_revision)
        if not self.active or self.load_result.engine is None:
            return ValidatedProposal(False, self.load_result.reason_code or 'ALGO_UNAVAILABLE')
        prior_fault = self._faulted_plans.get(plan_key)
        if prior_fault is not None:
            return ValidatedProposal(False, 'ALGO_PLAN_FAULTED', detail=prior_fault)

        initial_opp = snapshot.ask1 if snapshot.direction == 'BUY' else snapshot.bid1
        t0 = time.perf_counter()
        try:
            self.metrics.ensure_plan(
                target_id=snapshot.target_id,
                target_revision=snapshot.target_revision,
                contract_id=snapshot.contract_id,
                direction=snapshot.direction,
                execution_category=snapshot.execution_category,
                algorithm=snapshot.config.algorithm,
                adaptive_enabled=snapshot.config.adaptive_enabled,
                aggressive_offset_ticks=snapshot.config.aggressive_offset_ticks,
                package_version=self.load_result.package_version,
                api_version=self.load_result.api_version,
                theory_reference_price=snapshot.theory_price,
                initial_opponent_price=initial_opp or snapshot.last,
                tick_size=snapshot.tick_size,
                target_qty=snapshot.plan_initial_remaining_qty,
                started_mono_ns=snapshot.plan_started_mono_ns,
                baseline_filled_qty=snapshot.plan_baseline_filled_qty,
                baseline_entry_notional=snapshot.plan_baseline_entry_notional,
            )

            t0 = time.perf_counter()
            proposal = self.load_result.engine.propose(snapshot)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if elapsed_ms > _MAX_PROPOSE_BUDGET_MS:
                _LOGGER.warning(
                    'Algorithm propose() took %.2fms for %s (budget %.1fms)',
                    elapsed_ms, snapshot.contract_id, _MAX_PROPOSE_BUDGET_MS,
                )

            if not isinstance(proposal, ExecutionProposal):
                self._faulted_plans[plan_key] = f'Unexpected return type {type(proposal).__name__}'
                self.metrics.mark_faulted(
                    snapshot.target_id, snapshot.target_revision,
                    now_mono_ns=snapshot.now_mono_ns, reason_code='ALGO_INVALID_RETURN_TYPE',
                )
                return ValidatedProposal(False, 'ALGO_INVALID_RETURN_TYPE', detail=type(proposal).__name__)

            validated = validate_execution_proposal(snapshot, proposal)
            self.metrics.record_proposal(
                snapshot.target_id,
                snapshot.target_revision,
                accepted=validated.accepted,
                candidate_price=proposal.candidate_limit_price,
                accepted_price=validated.limit_price,
                cumulative_release_qty=proposal.cumulative_release_qty,
                urgency=proposal.urgency,
                reason_code=validated.reason_code,
            )
            if not validated.accepted and _is_protocol_fault_reason(validated.reason_code):
                fault_detail = f'{validated.reason_code}: {validated.detail or ""}'.strip(': ')
                self._faulted_plans[plan_key] = fault_detail
                self.metrics.mark_faulted(
                    snapshot.target_id, snapshot.target_revision,
                    now_mono_ns=snapshot.now_mono_ns, reason_code=validated.reason_code,
                )
                _LOGGER.warning(
                    'Algorithm execution engine returned malformed proposal for %s (%s rev %s): %s',
                    snapshot.contract_id, snapshot.target_id, snapshot.target_revision, fault_detail,
                )
            self._last_eval_summary[snapshot.contract_id] = {
                'target_id': snapshot.target_id,
                'target_revision': snapshot.target_revision,
                'accepted': validated.accepted,
                'reason_code': validated.reason_code,
                'urgency': validated.urgency,
                'price_intent': validated.price_intent,
                'limit_price': validated.limit_price,
                'release_qty': validated.release_qty,
                'elapsed_ms': round(elapsed_ms, 3),
            }
            return validated
        except Exception as exc:
            detail = f'{type(exc).__name__}: {exc}'
            self._faulted_plans[plan_key] = detail
            try:
                self.metrics.mark_faulted(
                    snapshot.target_id, snapshot.target_revision,
                    now_mono_ns=snapshot.now_mono_ns, reason_code='ALGO_RUNTIME_EXCEPTION',
                )
            except Exception:
                pass
            _LOGGER.warning(
                'Algorithm execution engine raised an exception for %s (%s rev %s): %s',
                snapshot.contract_id, snapshot.target_id, snapshot.target_revision, detail,
            )
            return ValidatedProposal(False, 'ALGO_RUNTIME_EXCEPTION', detail=detail)
