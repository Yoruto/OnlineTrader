"""Low-frequency, bounded execution quality & slippage statistics for algorithmic plans.

Implements section 11 of the algorithmic execution design:
- Fixes reference prices (original theory price & initial opponent price) at
  plan creation; never shifts the reference price when repricing.
- Computes directional adverse slippage in price and in ticks using Decimal
  arithmetic against real ``tick_size``; records ``None`` (not ``0``) whenever
  reference price or tick size is unavailable.
- Reports fill rate, unfilled quantity, reprice count, and elapsed time
  alongside slippage so passive non-fills never appear artificially good.
- Maintains a bounded in-memory ring (no per-tick disk I/O or network upload).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any


def _dec(value: Any, *, positive: bool = False) -> Decimal | None:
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
    return parsed


def _fmt(value: Decimal | None, *, places: int = 4) -> str | None:
    if value is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 40
        quant = Decimal(1).scaleb(-places)
        rounded = value.quantize(quant)
        text = format(rounded.normalize(), 'f')
        return '0' if text in {'-0', '-0.0'} else text


@dataclass
class AlgoPlanMetricsRecord:
    """Mutable in-memory execution record owned by the core supervisor."""

    target_id: str
    target_revision: int
    contract_id: str
    direction: str  # 'BUY' | 'SELL'
    execution_category: str
    algorithm: str
    adaptive_enabled: bool
    aggressive_offset_ticks: int
    package_version: str | None
    api_version: int | None
    theory_reference_price: str | None
    initial_opponent_price: str | None
    tick_size: str | None
    target_qty: int
    started_mono_ns: int
    baseline_filled_qty: int = 0
    baseline_entry_notional: str = '0'
    max_released_qty: int = 0
    child_order_count: int = 0
    reprice_cancel_count: int = 0
    rejected_proposal_count: int = 0
    filled_qty: int = 0
    pending_qty: int = 0
    entry_notional: str = '0'
    last_candidate_price: str | None = None
    last_accepted_price: str | None = None
    last_urgency: str | None = None
    last_reason_code: str | None = None
    status: str = 'ACTIVE'  # ACTIVE | FILLED | STOPPED_PARTIAL | STOPPED_UNFILLED | FAULTED
    completed_mono_ns: int | None = None
    completion_emitted: bool = False

    def avg_fill_price(self) -> Decimal | None:
        if self.filled_qty <= 0:
            return None
        notional = _dec(self.entry_notional)
        if notional is None or notional <= 0:
            return None
        with localcontext() as ctx:
            ctx.prec = 40
            return notional / Decimal(self.filled_qty)

    def directional_slippage(self) -> tuple[Decimal | None, Decimal | None]:
        """Return ``(adverse_slippage_price, adverse_slippage_ticks)``.

        Positive values represent adverse slippage (worse than original theory
        reference price); negative values represent price improvement. Returns
        ``None`` when not computable (never coerces missing inputs to 0).
        """
        avg_fill = self.avg_fill_price()
        ref = _dec(self.theory_reference_price, positive=True)
        if avg_fill is None or ref is None:
            return None, None
        with localcontext() as ctx:
            ctx.prec = 40
            slip_price = (avg_fill - ref) if self.direction == 'BUY' else (ref - avg_fill)
            tick = _dec(self.tick_size, positive=True)
            slip_ticks = (slip_price / tick) if tick is not None else None
            return slip_price, slip_ticks

    def to_summary_dict(self) -> dict[str, Any]:
        avg_fill = self.avg_fill_price()
        slip_price, slip_ticks = self.directional_slippage()
        unfilled = max(0, self.target_qty - self.filled_qty)
        if self.target_qty > 0:
            with localcontext() as ctx:
                ctx.prec = 40
                fill_rate = _fmt(Decimal(self.filled_qty) / Decimal(self.target_qty), places=4)
        else:
            fill_rate = '0'
        duration_ms = (
            max(0, (self.completed_mono_ns - self.started_mono_ns) // 1_000_000)
            if self.completed_mono_ns is not None
            else None
        )
        return {
            'target_id': self.target_id,
            'target_revision': self.target_revision,
            'contract_id': self.contract_id,
            'direction': self.direction,
            'execution_category': self.execution_category,
            'algorithm': self.algorithm,
            'adaptive_enabled': self.adaptive_enabled,
            'aggressive_offset_ticks': self.aggressive_offset_ticks,
            'package_version': self.package_version,
            'api_version': self.api_version,
            'theory_reference_price': self.theory_reference_price,
            'initial_opponent_price': self.initial_opponent_price,
            'tick_size': self.tick_size,
            'avg_fill_price': _fmt(avg_fill, places=6),
            'slippage_price': _fmt(slip_price, places=6),
            'slippage_ticks': _fmt(slip_ticks, places=3),
            'target_qty': self.target_qty,
            'max_released_qty': self.max_released_qty,
            'filled_qty': self.filled_qty,
            'pending_qty': self.pending_qty,
            'unfilled_qty': unfilled,
            'fill_rate': fill_rate,
            'child_order_count': self.child_order_count,
            'reprice_cancel_count': self.reprice_cancel_count,
            'rejected_proposal_count': self.rejected_proposal_count,
            'last_candidate_price': self.last_candidate_price,
            'last_accepted_price': self.last_accepted_price,
            'last_urgency': self.last_urgency,
            'last_reason_code': self.last_reason_code,
            'status': self.status,
            'duration_ms': duration_ms,
        }


class AlgorithmExecutionMetricsTracker:
    """Bounded in-memory tracker for algorithmic execution plans."""

    def __init__(self, *, max_plans: int = 64) -> None:
        self._max_plans = max(8, int(max_plans))
        self._plans: OrderedDict[tuple[str, int], AlgoPlanMetricsRecord] = OrderedDict()

    def ensure_plan(
        self,
        *,
        target_id: str,
        target_revision: int,
        contract_id: str,
        direction: str,
        execution_category: str,
        algorithm: str,
        adaptive_enabled: bool,
        aggressive_offset_ticks: int,
        package_version: str | None,
        api_version: int | None,
        theory_reference_price: str | None,
        initial_opponent_price: str | None,
        tick_size: str | None,
        target_qty: int,
        started_mono_ns: int,
        baseline_filled_qty: int = 0,
        baseline_entry_notional: Any = '0',
    ) -> tuple[AlgoPlanMetricsRecord, bool]:
        key = (target_id, int(target_revision))
        existing = self._plans.get(key)
        if existing is not None:
            return existing, False
        base_notional = _dec(baseline_entry_notional)
        if base_notional is None or base_notional < 0:
            base_notional_str = '0'
        else:
            text = format(base_notional.normalize(), 'f')
            base_notional_str = '0' if text in {'-0', '-0.0'} else text
        record = AlgoPlanMetricsRecord(
            target_id=target_id,
            target_revision=int(target_revision),
            contract_id=contract_id,
            direction=direction,
            execution_category=execution_category,
            algorithm=algorithm,
            adaptive_enabled=bool(adaptive_enabled),
            aggressive_offset_ticks=int(aggressive_offset_ticks),
            package_version=package_version,
            api_version=api_version,
            theory_reference_price=theory_reference_price,
            initial_opponent_price=initial_opponent_price,
            tick_size=tick_size,
            target_qty=max(0, int(target_qty)),
            started_mono_ns=int(started_mono_ns),
            baseline_filled_qty=max(0, int(baseline_filled_qty)),
            baseline_entry_notional=base_notional_str,
        )
        self._plans[key] = record
        while len(self._plans) > self._max_plans:
            self._plans.popitem(last=False)
        return record, True

    def get(self, target_id: str, target_revision: int) -> AlgoPlanMetricsRecord | None:
        return self._plans.get((target_id, int(target_revision)))

    def record_proposal(
        self,
        target_id: str,
        target_revision: int,
        *,
        accepted: bool,
        candidate_price: Any,
        accepted_price: str | None,
        cumulative_release_qty: Any,
        urgency: Any,
        reason_code: Any,
    ) -> None:
        rec = self.get(target_id, target_revision)
        if rec is None:
            return
        rec.last_candidate_price = (
            candidate_price if isinstance(candidate_price, str) else None
        )
        rec.last_urgency = urgency if isinstance(urgency, str) else None
        rec.last_reason_code = reason_code if isinstance(reason_code, str) else str(reason_code)
        if accepted:
            rec.last_accepted_price = accepted_price
            safe_qty = (
                max(0, cumulative_release_qty)
                if isinstance(cumulative_release_qty, int) and not isinstance(cumulative_release_qty, bool)
                else 0
            )
            rec.max_released_qty = max(rec.max_released_qty, safe_qty)
        else:
            rec.rejected_proposal_count += 1

    def record_child_order(self, target_id: str, target_revision: int) -> None:
        rec = self.get(target_id, target_revision)
        if rec is not None:
            rec.child_order_count += 1

    def record_reprice_cancel(self, target_id: str, target_revision: int) -> None:
        rec = self.get(target_id, target_revision)
        if rec is not None:
            rec.reprice_cancel_count += 1

    def mark_faulted(self, target_id: str, target_revision: int, *, now_mono_ns: int, reason_code: str) -> None:
        rec = self.get(target_id, target_revision)
        if rec is None:
            return
        rec.status = 'FAULTED'
        rec.last_reason_code = reason_code
        if rec.completed_mono_ns is None:
            rec.completed_mono_ns = int(now_mono_ns)

    def sync_progress(
        self,
        target_id: str,
        target_revision: int,
        *,
        filled_qty: int,
        pending_qty: int,
        entry_notional: Any,
        stopped: bool,
        now_mono_ns: int,
    ) -> tuple[AlgoPlanMetricsRecord | None, bool]:
        """Update confirmed fill/pending state and detect one-shot completion.

        If ``target_revision`` has advanced (for example, a protective exit
        incremented ``target_revision``), also finalize the latest earlier
        ``ACTIVE`` revision for the same ``target_id`` so plans never remain
        stuck in ``ACTIVE``.
        """
        rev = int(target_revision)
        rec = self.get(target_id, rev)
        if rec is None:
            for (tid, prior_rev), candidate in reversed(self._plans.items()):
                if tid == target_id and prior_rev < rev and candidate.status == 'ACTIVE':
                    rec = candidate
                    stopped = True
                    break
        if rec is None:
            return None, False
        rec.filled_qty = max(0, int(filled_qty) - rec.baseline_filled_qty)
        rec.pending_qty = max(0, int(pending_qty))
        if entry_notional is not None:
            cur_notional = _dec(entry_notional)
            base_notional = _dec(rec.baseline_entry_notional) or Decimal(0)
            if cur_notional is not None:
                with localcontext() as ctx:
                    ctx.prec = 40
                    net_notional = max(Decimal(0), cur_notional - base_notional)
                text = format(net_notional.normalize(), 'f')
                rec.entry_notional = '0' if text in {'-0', '-0.0'} else text

        if rec.status == 'ACTIVE':
            if rec.target_qty > 0 and rec.filled_qty >= rec.target_qty and rec.pending_qty == 0:
                rec.status = 'FILLED'
                rec.completed_mono_ns = int(now_mono_ns)
            elif stopped and rec.pending_qty == 0:
                rec.status = 'STOPPED_PARTIAL' if rec.filled_qty > 0 else 'STOPPED_UNFILLED'
                rec.completed_mono_ns = int(now_mono_ns)

        newly_completed = rec.status != 'ACTIVE' and not rec.completion_emitted
        if newly_completed:
            rec.completion_emitted = True
        return rec, newly_completed

    def aggregate_summary(self, *, recent_limit: int = 20) -> dict[str, Any]:
        records = list(self._plans.values())
        total = len(records)
        completed = [r for r in records if r.status != 'ACTIVE']
        total_target_qty = sum(r.target_qty for r in records)
        total_filled_qty = sum(r.filled_qty for r in records)
        total_reprices = sum(r.reprice_cancel_count for r in records)
        total_children = sum(r.child_order_count for r in records)

        slip_ticks_values: list[Decimal] = []
        for rec in records:
            _, st = rec.directional_slippage()
            if st is not None:
                slip_ticks_values.append(st)
        avg_slip_ticks: Decimal | None = None
        if slip_ticks_values:
            with localcontext() as ctx:
                ctx.prec = 40
                avg_slip_ticks = sum(slip_ticks_values, Decimal(0)) / Decimal(len(slip_ticks_values))

        if total_target_qty > 0:
            with localcontext() as ctx:
                ctx.prec = 40
                overall_fill_rate = _fmt(Decimal(total_filled_qty) / Decimal(total_target_qty), places=4)
        else:
            overall_fill_rate = None
        recent = [r.to_summary_dict() for r in reversed(records[-max(1, int(recent_limit)):])]
        return {
            'total_plans': total,
            'active_plans': total - len(completed),
            'completed_plans': len(completed),
            'total_target_qty': total_target_qty,
            'total_filled_qty': total_filled_qty,
            'total_unfilled_qty': max(0, total_target_qty - total_filled_qty),
            'overall_fill_rate': overall_fill_rate,
            'avg_slippage_ticks': _fmt(avg_slip_ticks, places=3),
            'slippage_sample_count': len(slip_ticks_values),
            'total_child_orders': total_children,
            'total_reprice_cancels': total_reprices,
            'recent_plans': recent,
        }
