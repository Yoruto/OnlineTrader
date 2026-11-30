"""Adaptive pricing engine (PATIENT / NORMAL / AGGRESSIVE + N-tick offset) with DIRECT/TWAP scheduling.

Strict invariants:
- Pure deterministic computation using runtime-injected monotonic timestamps.
- Always uses the real contract ``tick_size`` in Decimal arithmetic; never
  guesses ``Decimal(1)`` when ``tick_size`` is missing or non-positive.
- Respects ``strategy_price_cap`` and exchange price limits; never widens the
  original strategy intent boundary.
- Supports DIRECT and TWAP quantity release; reserved VWAP/POV schedules
  explicitly return an unimplemented rejection reason rather than silently
  faking execution.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from online_trader.execution.algorithm_port import (
    ExecutionProposal,
    ExecutionSnapshot,
    TickObservation,
)
from online_trader_algo_execution.twap import compute_twap_cumulative_release


def _dec(value: Any, *, positive: bool = True) -> Decimal | None:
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


def _fmt(value: Decimal) -> str:
    text = format(value.normalize(), 'f')
    return '0' if text in {'-0', '-0.0'} else text


def _align_to_tick(value: Decimal, tick: Decimal, *, side: str) -> Decimal:
    """Align price to tick_size conservatively without widening the cap."""
    with localcontext() as ctx:
        ctx.prec = 80
        remainder = value % tick
        if remainder == 0:
            return value
        quotient = value // tick
        return quotient * tick if side == 'BUY' else (quotient + 1) * tick


def _adverse_move_ticks(
    recent_ticks: tuple[TickObservation, ...],
    *,
    side: str,
    tick_size: Decimal,
    now_mono_ns: int,
    window_ms: int,
) -> Decimal:
    """Compute adverse price movement in ticks strictly within the active window.

    Never falls back to samples outside ``[now_mono_ns - window_ms, now_mono_ns]``,
    so a price jump across a feed gap or market pause cannot be misclassified as
    short-window adverse velocity.
    """
    if len(recent_ticks) < 2:
        return Decimal(0)
    cutoff_ns = now_mono_ns - max(1, window_ms) * 1_000_000
    window = [
        obs for obs in recent_ticks
        if cutoff_ns <= obs.mono_ns <= now_mono_ns
    ]
    if len(window) < 2:
        return Decimal(0)

    def _ref(obs: TickObservation) -> Decimal | None:
        return _dec(obs.ask1 if side == 'BUY' else obs.bid1) or _dec(obs.last)

    prices = [p for obs in window if (p := _ref(obs)) is not None]
    if len(prices) < 2:
        return Decimal(0)
    start_price = prices[0]
    end_price = prices[-1]
    with localcontext() as ctx:
        ctx.prec = 80
        delta = (end_price - start_price) if side == 'BUY' else (start_price - end_price)
        return delta / tick_size


class AdaptiveExecutionEngine:
    """Adaptive pricing engine with DIRECT and TWAP quantity scheduling."""

    def __init__(self, *, api_version: int = 1, package_version: str = '0.2.0') -> None:
        self.api_version = api_version
        self.package_version = package_version

    def _select_urgency(
        self,
        snapshot: ExecutionSnapshot,
        *,
        tick_size: Decimal,
        bid1: Decimal | None,
        ask1: Decimal | None,
    ) -> tuple[str, str]:
        cfg = snapshot.config
        if cfg.algorithm == 'TWAP':
            elapsed_ms = max(0, int(snapshot.active_elapsed_ms))
        else:
            elapsed_ms = max(0, (snapshot.now_mono_ns - snapshot.plan_started_mono_ns) // 1_000_000)

        if cfg.deadline_seconds is not None:
            deadline_ms = cfg.deadline_seconds * 1_000
            if elapsed_ms >= int(deadline_ms * 0.8):
                return 'AGGRESSIVE', 'ADAPTIVE_DEADLINE_URGENT'

        if snapshot.velocity_data_incomplete:
            adverse_ticks = Decimal(0)
        else:
            adverse_ticks = _adverse_move_ticks(
                snapshot.recent_ticks,
                side=snapshot.direction,
                tick_size=tick_size,
                now_mono_ns=snapshot.now_mono_ns,
                window_ms=cfg.price_velocity_window_ms,
            )
        if adverse_ticks >= Decimal(cfg.velocity_aggressive_ticks):
            return 'AGGRESSIVE', 'ADAPTIVE_VELOCITY_AGGRESSIVE'

        # Without both sides of the book, avoid passive queueing blindly.
        if bid1 is None or ask1 is None:
            return 'NORMAL', 'ADAPTIVE_ONE_SIDED_BOOK'

        if elapsed_ms >= cfg.patience_timeout_ms:
            if adverse_ticks >= Decimal(1):
                return 'AGGRESSIVE', 'ADAPTIVE_WAIT_AND_ADVERSE_MOVE'
            return 'NORMAL', 'ADAPTIVE_PATIENCE_ELAPSED'

        if adverse_ticks >= Decimal(1):
            return 'NORMAL', 'ADAPTIVE_MILD_ADVERSE_MOVE'

        return 'PATIENT', 'ADAPTIVE_PASSIVE_QUEUE'

    def _compute_price(
        self,
        snapshot: ExecutionSnapshot,
        *,
        urgency: str,
        tick_size: Decimal,
        bid1: Decimal | None,
        ask1: Decimal | None,
        last: Decimal | None,
        lower: Decimal,
        upper: Decimal,
    ) -> tuple[Decimal | None, str, str]:
        buy = snapshot.direction == 'BUY'
        passive = bid1 if buy else ask1
        opponent = ask1 if buy else bid1
        offset_ticks = Decimal(snapshot.config.aggressive_offset_ticks)

        with localcontext() as ctx:
            ctx.prec = 80
            if urgency == 'PATIENT':
                if passive is not None:
                    raw = passive
                    intent = 'PASSIVE'
                    reason = 'ADAPTIVE_PATIENT_BOOK'
                elif opponent is not None:
                    raw = opponent
                    intent = 'ACTIVE'
                    reason = 'ADAPTIVE_PATIENT_FALLBACK_OPPONENT'
                else:
                    return None, 'ACTIVE', 'ADAPTIVE_NO_QUOTE'
            elif urgency == 'NORMAL':
                base = opponent if opponent is not None else last
                if base is None:
                    return None, 'ACTIVE', 'ADAPTIVE_NO_QUOTE'
                raw = base
                intent = 'ACTIVE'
                reason = 'ADAPTIVE_NORMAL_OPPONENT'
            else:
                base = opponent if opponent is not None else last
                if base is None:
                    return None, 'AGGRESSIVE', 'ADAPTIVE_NO_QUOTE'
                sign = Decimal(1) if buy else Decimal(-1)
                raw = base + sign * offset_ticks * tick_size
                intent = 'ACTIVE' if offset_ticks == 0 else 'AGGRESSIVE'
                reason = f'ADAPTIVE_AGGRESSIVE_{int(offset_ticks)}T'

            # Clamp to exchange limits first.
            if raw < lower:
                raw = lower
            elif raw > upper:
                raw = upper

            # Never cross the original strategy price cap on OPEN orders.
            if snapshot.effect == 'OPEN':
                cap = _dec(snapshot.strategy_price_cap)
                if cap is not None:
                    if buy and raw > cap:
                        raw = cap
                    elif not buy and raw < cap:
                        raw = cap

            aligned = _align_to_tick(raw, tick_size, side=snapshot.direction)
            if not (lower <= aligned <= upper):
                return None, intent, 'ADAPTIVE_ALIGNED_OUT_OF_LIMITS'
            if snapshot.effect == 'OPEN':
                cap = _dec(snapshot.strategy_price_cap)
                if cap is not None and ((buy and aligned > cap) or (not buy and aligned < cap)):
                    return None, intent, 'ADAPTIVE_ALIGNED_EXCEEDS_CAP'
            return aligned, intent, reason

    def _compute_quantity_release(self, snapshot: ExecutionSnapshot) -> tuple[int | None, str]:
        cfg = snapshot.config
        if cfg.algorithm == 'DIRECT':
            return snapshot.plan_initial_remaining_qty, 'DIRECT_ALL'
        if cfg.algorithm == 'TWAP':
            effective_min_slice = max(cfg.twap_min_slice_qty, max(1, int(snapshot.min_order_qty)))
            return compute_twap_cumulative_release(
                snapshot.plan_initial_remaining_qty,
                active_elapsed_ms=snapshot.active_elapsed_ms,
                duration_seconds=cfg.twap_duration_seconds,
                slices=cfg.twap_slices,
                min_slice_qty=effective_min_slice,
            )
        return None, f'ALGO_SCHEDULE_NOT_IMPLEMENTED_{cfg.algorithm}'

    def propose(self, snapshot: ExecutionSnapshot) -> ExecutionProposal:
        cfg = snapshot.config
        cumulative_qty, schedule_reason = self._compute_quantity_release(snapshot)
        if cumulative_qty is None:
            return ExecutionProposal(
                cumulative_release_qty=0,
                candidate_limit_price=None,
                urgency='NORMAL',
                algorithm=cfg.algorithm,
                reason_code=schedule_reason,
                plan_revision=snapshot.target_revision,
                price_intent='ACTIVE',
            )

        tick_size = _dec(snapshot.tick_size)
        lower = _dec(snapshot.lower_limit)
        upper = _dec(snapshot.upper_limit)
        if tick_size is None or lower is None or upper is None or lower > upper:
            return ExecutionProposal(
                cumulative_release_qty=0,
                candidate_limit_price=None,
                urgency='NORMAL',
                algorithm=cfg.algorithm,
                reason_code='ADAPTIVE_TICK_OR_LIMIT_INVALID',
                plan_revision=snapshot.target_revision,
                price_intent='ACTIVE',
            )

        bid1 = _dec(snapshot.bid1)
        ask1 = _dec(snapshot.ask1)
        last = _dec(snapshot.last)

        if cfg.adaptive_enabled:
            urgency, urgency_reason = self._select_urgency(
                snapshot, tick_size=tick_size, bid1=bid1, ask1=ask1,
            )
        else:
            urgency, urgency_reason = 'NORMAL', 'DIRECT_OPPONENT'

        price, price_intent, price_reason = self._compute_price(
            snapshot,
            urgency=urgency,
            tick_size=tick_size,
            bid1=bid1,
            ask1=ask1,
            last=last,
            lower=lower,
            upper=upper,
        )
        if price is None:
            return ExecutionProposal(
                cumulative_release_qty=0,
                candidate_limit_price=None,
                urgency=urgency,
                algorithm=cfg.algorithm,
                reason_code=price_reason,
                plan_revision=snapshot.target_revision,
                price_intent=price_intent,
            )

        return ExecutionProposal(
            cumulative_release_qty=cumulative_qty,
            candidate_limit_price=_fmt(price),
            urgency=urgency,
            algorithm=cfg.algorithm,
            reason_code=f'{schedule_reason}:{urgency_reason}:{price_reason}',
            plan_revision=snapshot.target_revision,
            price_intent=price_intent,
        )
