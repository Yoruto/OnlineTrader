"""Optional algorithmic ORDINARY_OPEN coordination mixin (M03).

Mixed into ``ExplicitOrderController``. Preserves zero core static imports
of ``optional/algo_execution`` and strictly restricts algorithmic proposals
to ``ORDINARY_OPEN`` (never reduces, stops, protective exits, or cancels).
"""

from __future__ import annotations

import logging
import time
from typing import NamedTuple

from online_trader.execution.algorithm_port import (
    ActiveOrderSummary,
    ExecutionSnapshot,
    TickObservation,
)


_ALGO_STOP_REMAINING_REASONS = frozenset({
    'ALGO_MAX_CHILD_BELOW_MIN_ORDER',
    'ALGO_REMAINDER_BELOW_MIN_ORDER',
})
_ALGO_FAULT_REASONS = frozenset({
    'ALGO_RUNTIME_EXCEPTION',
    'ALGO_INVALID_RETURN_TYPE',
    'ALGO_PLAN_FAULTED',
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


class _AlgoOpenDecision(NamedTuple):
    outcome: str  # 'NATIVE' | 'PROPOSAL' | 'WAIT' | 'STOP_REMAINING'
    proposal: object = None
    config: object = None
    now_mono_ns: int | None = None
    reason: str | None = None
    detail: str | None = None


class ControllerAlgoMixin:
    """Optional algorithmic open-order slicing coordination for ExplicitOrderController."""

    @staticmethod
    def _is_quote_fresh_for_open(market):
        if 'quote_fresh_for_open' in market:
            return bool(market['quote_fresh_for_open'])
        quote_obs = market.get('quote_observation') or {}
        quality = quote_obs.get('age_quality', 'VALID')
        if quality == 'VALID':
            return True
        return quality == 'CLOCK_UNVERIFIED' and quote_obs.get('reason') == 'QUOTE_LEADS_LOCAL_UTC'

    @staticmethod
    def _quote_version_key(market, tick):
        quote_obs = market.get('quote_observation') or {}
        quote_identity = quote_obs.get('quote_identity')
        last_distinct = quote_obs.get('last_distinct_quote_mono_ns')
        if quote_identity is not None or last_distinct is not None:
            return (quote_obs.get('source_epoch'), quote_identity, last_distinct)
        if tick is not None:
            stamp = tick.get('native_quote_stamp') or tick.get('native_time')
            if stamp is not None:
                return (stamp,)
        return None

    def _observe_algo_market_pause(self, state, position, market):
        supervisor = getattr(self, '_algo_supervisor', None)
        if supervisor is None or not supervisor.active or position is None:
            return
        if position.get('exit_target') is not None or position.get('entry_stopped'):
            return
        contract_id = market['contract_id']
        now_mono_ns = (
            int(state['monotonic_ms']) * 1_000_000
            if state.get('monotonic_ms') is not None
            else time.monotonic_ns()
        )
        perm = market.get('market_permission') or {}
        continuous_matching = bool(perm.get('continuous_matching', True))
        quote_fresh = market.get('tick') is not None and self._is_quote_fresh_for_open(market)
        feed_blocked = bool(market.get('feed_entry_blocked', False))
        if not quote_fresh or not continuous_matching or feed_blocked:
            supervisor.mark_quote_stale(contract_id)
        target_id = position.get('target_id', position['id'])
        target_revision = int(position.get('target_revision', 1))
        supervisor.pause_plan_clock(target_id, target_revision, now_mono_ns=now_mono_ns)

    def _decide_algo_open(self, state, position, market, accounting, outstanding, wall_time) -> _AlgoOpenDecision:
        """Consult the optional algorithm supervisor for ordinary NORMAL_ENTRY OPEN targets only.

        Returns an ``_AlgoOpenDecision`` whose ``outcome`` is one of:
        - ``NATIVE``: algorithm is absent/disabled/inapplicable (or DIRECT safely fell back);
          stay on the native execution path.
        - ``PROPOSAL``: validated proposal accepted; execute with ``proposal``/``config``.
        - ``WAIT``: temporary market/quote/order-state hold; do not fall back to native
          pricing or native reprice cancellation.
        - ``STOP_REMAINING``: stop further opening (``entry_stopped=True, preserve_open_on_stop=False``)
          while keeping core order management and protective exits active.
        """
        supervisor = getattr(self, '_algo_supervisor', None)
        if supervisor is None or not supervisor.active:
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('NATIVE')
        if position.get('exit_target') is not None or position.get('entry_stopped'):
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('NATIVE')
        if position.get('entry_kind') != 'NORMAL_ENTRY':
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('NATIVE')
        contract_id = market['contract_id']
        resolved_cfg = supervisor.config.resolve_for_contract(contract_id)
        if not resolved_cfg.enabled:
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('NATIVE')
        is_slicing_plan = bool(resolved_cfg.algorithm == 'TWAP' or resolved_cfg.max_child_qty is not None)
        min_order_qty = max(int(market.get('min_order_qty', 1)), int(market.get('open_min_order_qty', 1)))
        max_order_qty = min(int(market.get('max_order_qty', 2_147_483_647)),
                            int(market.get('open_max_order_qty', 2_147_483_647)))
        target_id = position.get('target_id', position['id'])
        target_revision = int(position.get('target_revision', 1))
        if accounting.uncertain_children:
            return _AlgoOpenDecision(
                'WAIT',
                reason='SEND_RESULT_UNKNOWN',
                detail=','.join(accounting.uncertain_children),
            )
        if accounting.cancel_pending_children:
            return _AlgoOpenDecision(
                'WAIT',
                reason='CANCEL_PENDING',
                detail=','.join(accounting.cancel_pending_children),
            )
        if resolved_cfg.max_child_qty is not None and resolved_cfg.max_child_qty < min_order_qty:
            position['algo_execution_active'] = False
            position['algo_execution_reason'] = 'ALGO_MAX_CHILD_BELOW_MIN_ORDER'
            return _AlgoOpenDecision(
                'STOP_REMAINING',
                reason='ALGO_MAX_CHILD_BELOW_MIN_ORDER',
                detail=f'max_child_qty={resolved_cfg.max_child_qty},min_order_qty={min_order_qty}',
            )
        if accounting.pending_qty == 0 and 0 < accounting.needed_qty < min_order_qty:
            position['algo_execution_active'] = False
            position['algo_execution_reason'] = 'ALGO_REMAINDER_BELOW_MIN_ORDER'
            return _AlgoOpenDecision(
                'STOP_REMAINING',
                reason='ALGO_REMAINDER_BELOW_MIN_ORDER',
                detail=f'needed_qty={accounting.needed_qty},min_order_qty={min_order_qty}',
            )
        prior_fault = supervisor.is_plan_faulted(target_id, target_revision)
        if prior_fault is not None:
            position['algo_execution_active'] = False
            position['algo_execution_reason'] = 'ALGO_PLAN_FAULTED'
            if is_slicing_plan:
                return _AlgoOpenDecision('STOP_REMAINING', reason='ALGO_PLAN_FAULTED', detail=prior_fault)
            return _AlgoOpenDecision('NATIVE')
        tick = market.get('tick')
        if tick is None:
            position['algo_execution_reason'] = 'ALGO_MARKET_WAIT'
            return _AlgoOpenDecision('WAIT', reason='ALGO_MARKET_WAIT', detail='TICK_UNAVAILABLE')

        now_mono_ns = (
            int(state['monotonic_ms']) * 1_000_000
            if state.get('monotonic_ms') is not None
            else time.monotonic_ns()
        )
        perm = market.get('market_permission') or {}
        quote_fresh = self._is_quote_fresh_for_open(market)
        continuous_matching = bool(perm.get('continuous_matching', True))
        allow_new_order = bool(market.get('allow_new_entry', market.get('allow_new_order', True)))
        obs = TickObservation(
            mono_ns=now_mono_ns,
            last=None if tick.get('last') is None else str(tick.get('last')),
            bid1=None if tick.get('bid1') is None else str(tick.get('bid1')),
            ask1=None if tick.get('ask1') is None else str(tick.get('ask1')),
        )
        feed_blocked = bool(market.get('feed_entry_blocked', False))
        if not quote_fresh or not continuous_matching or feed_blocked:
            supervisor.mark_quote_stale(contract_id)
        if (
            quote_fresh
            and continuous_matching
            and not feed_blocked
            and (obs.last is not None or obs.bid1 is not None or obs.ask1 is not None)
        ):
            recent = supervisor.record_tick(
                contract_id,
                obs,
                window_ms=resolved_cfg.price_velocity_window_ms,
                quote_version=self._quote_version_key(market, tick),
                source_epoch=(market.get('quote_observation') or {}).get('source_epoch'),
            )
        else:
            recent = supervisor.recent_ticks(
                contract_id,
                now_mono_ns=now_mono_ns,
                window_ms=resolved_cfg.price_velocity_window_ms,
            )
        velocity_incomplete = supervisor.is_velocity_window_incomplete(
            contract_id,
            now_mono_ns=now_mono_ns,
            window_ms=resolved_cfg.price_velocity_window_ms,
        )
        started_mono_ns, initial_remaining = supervisor.ensure_plan_tracking(
            target_id,
            target_revision,
            now_mono_ns=now_mono_ns,
            initial_remaining_qty=accounting.needed_qty + accounting.pending_qty,
        )
        slice_ms = max(
            1_000,
            (resolved_cfg.twap_duration_seconds * 1_000) // max(1, resolved_cfg.twap_slices),
        )
        active_elapsed_ms = supervisor.advance_active_elapsed_ms(
            target_id,
            target_revision,
            now_mono_ns=now_mono_ns,
            can_advance=(allow_new_order and continuous_matching and quote_fresh),
            max_step_ms=min(5_000, max(500, slice_ms // 2)),
        )
        side = 'BUY' if position['direction'] == 'LONG' else 'SELL'
        active_summaries = tuple(
            ActiveOrderSummary(
                child_order_id=order['child_order_id'],
                direction=order['direction'],
                limit_price=str(order['limit_price']),
                original_qty=int(order['original_qty']),
                filled_qty=int(order['filled_qty']),
                send_state=str(order['send_state']),
                cancel_pending=bool(order.get('cancel_status')),
            )
            for order in outstanding
        )
        uncertain_ids = set(accounting.uncertain_children)
        uncertain_qty = sum(
            max(0, int(order['original_qty']) - int(order['filled_qty']))
            for order in outstanding
            if order['child_order_id'] in uncertain_ids
        )
        snapshot = ExecutionSnapshot(
            target_id=target_id,
            target_revision=target_revision,
            contract_id=contract_id,
            direction=side,
            effect='OPEN',
            execution_category='ORDINARY_OPEN',
            target_qty=accounting.target_qty,
            confirmed_qty=accounting.confirmed_qty,
            pending_qty=accounting.pending_qty,
            needed_qty=accounting.needed_qty,
            uncertain_qty=uncertain_qty,
            has_cancel_pending=bool(accounting.cancel_pending_children),
            active_orders=active_summaries,
            tick_size=None if tick.get('tick_size') is None else str(tick.get('tick_size')),
            bid1=obs.bid1,
            ask1=obs.ask1,
            last=obs.last,
            lower_limit=None if tick.get('lower_limit') is None else str(tick.get('lower_limit')),
            upper_limit=None if tick.get('upper_limit') is None else str(tick.get('upper_limit')),
            quote_fresh=quote_fresh,
            quote_revision=tick.get('native_quote_stamp'),
            continuous_matching=continuous_matching,
            allow_new_order=allow_new_order,
            theory_price=None if position.get('theory') is None else str(position.get('theory')),
            strategy_price_cap=None if position.get('cap') is None else str(position.get('cap')),
            plan_initial_remaining_qty=initial_remaining,
            plan_started_mono_ns=started_mono_ns,
            now_mono_ns=now_mono_ns,
            min_order_qty=min_order_qty,
            max_order_qty=max_order_qty,
            config=resolved_cfg,
            plan_baseline_filled_qty=max(0, int(position.get('entry_filled', 0))),
            plan_baseline_entry_notional=str(position.get('entry_notional', '0')),
            active_elapsed_ms=active_elapsed_ms,
            recent_ticks=recent,
            velocity_data_incomplete=velocity_incomplete,
            trading_day=state.get('trading_day'),
            session_id=state.get('session_id'),
        )
        validated = supervisor.evaluate(snapshot)
        if validated.accepted:
            position['algo_execution_active'] = True
            position['algo_execution_reason'] = validated.reason_code
            return _AlgoOpenDecision('PROPOSAL', validated, resolved_cfg, now_mono_ns, validated.reason_code)

        reason_code = validated.reason_code or 'ALGO_REJECTED'
        position['algo_execution_reason'] = reason_code
        if reason_code in _ALGO_STOP_REMAINING_REASONS:
            position['algo_execution_active'] = False
            return _AlgoOpenDecision('STOP_REMAINING', reason=reason_code, detail=validated.detail)
        if (
            reason_code in _ALGO_FAULT_REASONS
            or reason_code.startswith('ALGO_SCHEDULE_NOT_IMPLEMENTED_')
            or supervisor.is_plan_faulted(target_id, target_revision) is not None
        ):
            position['algo_execution_active'] = False
            if is_slicing_plan:
                return _AlgoOpenDecision('STOP_REMAINING', reason=reason_code, detail=validated.detail)
            return _AlgoOpenDecision('NATIVE', reason=reason_code, detail=validated.detail)
        # Temporary market/quote/price rejection: hold without falling back to native
        # pricing or triggering native reprice cancellations.
        return _AlgoOpenDecision(
            'WAIT',
            reason='ALGO_MARKET_WAIT',
            detail=f'{reason_code}:{validated.detail}' if validated.detail else reason_code,
        )

    def _evaluate_algo_open(self, state, position, market, accounting, outstanding, wall_time):
        """Backward-compatible wrapper returning ``(proposal, config, now_mono_ns)``."""
        decision = self._decide_algo_open(state, position, market, accounting, outstanding, wall_time)
        if decision.outcome == 'PROPOSAL':
            return decision.proposal, decision.config, decision.now_mono_ns
        return None, None, None

    def _sync_algo_open_progress(self, state, position, contract_id, accounting, diag):
        supervisor = getattr(self, '_algo_supervisor', None)
        if supervisor is None:
            return
        now_ns = (
            int(state['monotonic_ms']) * 1_000_000
            if state.get('monotonic_ms') is not None
            else time.monotonic_ns()
        )
        rec, newly_completed = supervisor.sync_plan_progress(
            position.get('target_id', position['id']),
            int(position.get('target_revision', 1)),
            filled_qty=int(position.get('entry_filled', 0)),
            pending_qty=accounting.pending_qty,
            entry_notional=position.get('entry_notional', '0'),
            stopped=bool(position.get('entry_stopped') or position.get('exit_target') is not None),
            now_mono_ns=now_ns,
        )
        if newly_completed and rec is not None:
            summary = rec.to_summary_dict()
            diag.emit(
                'ALGO_PLAN_COMPLETED',
                level=logging.INFO,
                component='EXECUTION',
                priority='NORMAL',
                log_to_logger=False,
                contract_id=contract_id,
                position_id=position['id'],
                algorithm=summary['algorithm'],
                status=summary['status'],
                target_qty=summary['target_qty'],
                filled_qty=summary['filled_qty'],
                unfilled_qty=summary['unfilled_qty'],
                fill_rate=summary['fill_rate'],
                slippage_ticks=summary['slippage_ticks'],
                reprice_cancels=summary['reprice_cancel_count'],
                duration_ms=summary['duration_ms'],
            )
