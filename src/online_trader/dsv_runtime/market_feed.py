"""Owner-side dual market-feed observation manager (P1/P2: TQ authoritative, CTP read-only shadow).

Strict P1/P2 invariants:
- The selected/authoritative source is always ``TQ``; auxiliary CTP quotes,
  disconnects, floods, or crashes never alter strategy signals, order intents,
  Journal state, or existing ``feed_entry_blocked`` gates.
- Every drain call on the Owner thread is non-blocking and bounded by both
  item count and monotonic time budget.
- P2 comparison uses bounded per-contract sliding windows, prefers exact unique
  source-time matches, marks multi-candidate matches as ``AMBIGUOUS`` (never
  coerced into error), computes lead-rate and P50/P95/P99 strictly on matched
  samples, and emits throttled ``MD_COMPARE_SUMMARY`` diagnostics.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, localcontext
import math
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Mapping

from online_trader.gateway.ctp_market import (
    ReadOnlyMarketFeedClient,
    SubprocessCtpMarketClient,
    probe_ctp_md_binding,
)
from online_trader.gateway.market_data import (
    MarketDataConfig,
    MarketQuoteSnapshot,
    load_market_data_config,
    normalize_tq_tick,
)
from online_trader.gateway.market_feed_recorder import BoundedDualFeedRecorder


_WINDOW_SIZE = 32
_LATENCY_SAMPLE_CAPACITY = 512
_DIVERGENCE_ALERT_STREAK = 3


def _parse_utc_ns(text: str | None) -> int | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    return int(dt.timestamp() * 1_000_000_000)


def _fmt_dec(value: Decimal | None, *, places: int = 3) -> str | None:
    if value is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 40
        quant = Decimal(1).scaleb(-places)
        rounded = value.quantize(quant)
        text = format(rounded.normalize(), 'f')
        return '0' if text in {'-0', '-0.0'} else text


def _percentile(samples: list[Decimal], pct: float) -> str | None:
    if not samples:
        return None
    ordered = sorted(samples)
    if len(ordered) == 1:
        return _fmt_dec(ordered[0], places=3)
    rank = max(0.0, min(1.0, pct / 100.0)) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return _fmt_dec(ordered[lo], places=3)
    weight = Decimal(str(rank - lo))
    with localcontext() as ctx:
        ctx.prec = 40
        interp = ordered[lo] + (ordered[hi] - ordered[lo]) * weight
    return _fmt_dec(interp, places=3)


@dataclass
class _ContractComparisonStats:
    matched_count: int = 0
    unmatched_count: int = 0
    ambiguous_count: int = 0
    not_comparable_count: int = 0
    invalid_aux_count: int = 0
    stale_epoch_ignored: int = 0
    ctp_lead_count: int = 0
    consecutive_price_diff: int = 0
    price_divergence_alerts: int = 0
    max_abs_price_diff_ticks: Decimal | None = None
    last_price_diff_ticks: str | None = None
    last_recv_delta_ms: str | None = None
    last_match_status: str = 'UNOBSERVED'
    recv_deltas_ms: deque[Decimal] = field(default_factory=lambda: deque(maxlen=_LATENCY_SAMPLE_CAPACITY))

    def to_summary_dict(self) -> dict[str, Any]:
        total_attempts = (
            self.matched_count + self.unmatched_count + self.ambiguous_count + self.not_comparable_count
        )
        with localcontext() as ctx:
            ctx.prec = 40
            match_rate = (
                _fmt_dec(Decimal(self.matched_count) / Decimal(total_attempts), places=4)
                if total_attempts > 0 else None
            )
            lead_rate = (
                _fmt_dec(Decimal(self.ctp_lead_count) / Decimal(self.matched_count), places=4)
                if self.matched_count > 0 else None
            )
        deltas = list(self.recv_deltas_ms)
        return {
            'matched_count': self.matched_count,
            'unmatched_count': self.unmatched_count,
            'ambiguous_count': self.ambiguous_count,
            'not_comparable_count': self.not_comparable_count,
            'invalid_aux_count': self.invalid_aux_count,
            'stale_epoch_ignored': self.stale_epoch_ignored,
            'match_rate': match_rate,
            'ctp_lead_rate': lead_rate,
            'sample_window_size': len(deltas),
            'recv_delta_p50_ms': _percentile(deltas, 50.0),
            'recv_delta_p95_ms': _percentile(deltas, 95.0),
            'recv_delta_p99_ms': _percentile(deltas, 99.0),
            'last_recv_delta_ms': self.last_recv_delta_ms,
            'last_price_diff_ticks': self.last_price_diff_ticks,
            'max_abs_price_diff_ticks': (
                None if self.max_abs_price_diff_ticks is None
                else format(self.max_abs_price_diff_ticks.normalize(), 'f')
            ),
            'consecutive_price_diff': self.consecutive_price_diff,
            'price_divergence_alerts': self.price_divergence_alerts,
            'last_match_status': self.last_match_status,
        }


class DualMarketFeedManager:
    """Owner-owned P1/P2 shadow observer coordinating TQ snapshots and optional CTP feed."""

    def __init__(
        self,
        config: MarketDataConfig,
        *,
        boot_id: str,
        runtime_root: Path | str | None = None,
        config_meta: dict[str, Any] | None = None,
        aux_client: ReadOnlyMarketFeedClient | None = None,
        diagnostic_callback: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.config = config
        self.boot_id = str(boot_id)
        self.config_meta = dict(config_meta or {})
        self._aux_client: ReadOnlyMarketFeedClient | None = aux_client
        self._diagnostic_callback = diagnostic_callback
        self._started = False
        self._tq_seq: dict[str, int] = {}
        self._latest_tq: dict[str, MarketQuoteSnapshot] = {}
        self._tq_window: dict[str, deque[MarketQuoteSnapshot]] = {}
        self._latest_aux: dict[str, MarketQuoteSnapshot] = {}
        self._aux_max_epoch: dict[str, int] = {}
        self._aux_max_seq: dict[tuple[str, int], int] = {}
        self._compare: dict[str, _ContractComparisonStats] = {}
        self._last_drain_ns: int | None = None
        self._drain_count: int = 0
        self._last_summary_emit_mono_ns: int = 0
        self._last_aux_state: str | None = None
        self._binding_probe = probe_ctp_md_binding() if self.effective_mode == 'DUAL_OBSERVE' else None

        if self._aux_client is None and self.effective_mode == 'DUAL_OBSERVE':
            self._aux_client = SubprocessCtpMarketClient(config.ctp, boot_id=self.boot_id)

        self._recorder: BoundedDualFeedRecorder | None = None
        if self.effective_mode == 'DUAL_OBSERVE' and config.recording.enabled:
            self._recorder = BoundedDualFeedRecorder(
                config.recording,
                base_directory=runtime_root,
                boot_id=self.boot_id,
            )

    @classmethod
    def from_runtime_root(
        cls,
        runtime_root: Path | str | None,
        *,
        boot_id: str,
        embedded_section: Mapping[str, Any] | None = None,
        aux_client: ReadOnlyMarketFeedClient | None = None,
        diagnostic_callback: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> DualMarketFeedManager:
        cfg, meta = load_market_data_config(runtime_root, embedded_section=embedded_section)
        return cls(
            cfg,
            boot_id=boot_id,
            runtime_root=runtime_root,
            config_meta=meta,
            aux_client=aux_client,
            diagnostic_callback=diagnostic_callback,
        )

    @property
    def effective_mode(self) -> str:
        return self.config.effective_mode_p1

    @property
    def observe_active(self) -> bool:
        return self.effective_mode == 'DUAL_OBSERVE' and self._aux_client is not None

    def _emit_diag(self, event_name: str, payload: dict[str, Any]) -> None:
        cb = self._diagnostic_callback
        if callable(cb):
            try:
                cb(event_name, payload)
            except Exception:
                pass

    def start(self, contracts: Iterable[str]) -> None:
        if self._started:
            self.update_subscriptions(contracts)
            return
        self._started = True
        if self._recorder is not None:
            self._recorder.start()
        if self.observe_active and self._aux_client is not None:
            self._aux_client.start(contracts)

    def update_subscriptions(self, contracts: Iterable[str]) -> None:
        if self.observe_active and self._aux_client is not None:
            self._aux_client.update_subscriptions(contracts)

    def observe_tq_tick(
        self,
        contract_id: str,
        tick: Mapping[str, Any],
        *,
        observation: Mapping[str, Any] | None,
        source_epoch: int,
        received_mono_ns: int,
        trading_day: str | None = None,
        session_id: str | None = None,
        quote_obj: Any = None,
    ) -> MarketQuoteSnapshot:
        seq = self._tq_seq.get(contract_id, 0) + 1
        self._tq_seq[contract_id] = seq
        snap = normalize_tq_tick(
            contract_id,
            tick,
            observation=observation,
            source_epoch=source_epoch,
            recv_seq=seq,
            received_mono_ns=received_mono_ns,
            trading_day=trading_day,
            session_id=session_id,
            volume=None if quote_obj is None else getattr(quote_obj, 'volume', None),
            open_interest=None if quote_obj is None else getattr(quote_obj, 'open_interest', None),
            bid_volume1=None if quote_obj is None else getattr(quote_obj, 'bid_volume1', None),
            ask_volume1=None if quote_obj is None else getattr(quote_obj, 'ask_volume1', None),
        )
        self._latest_tq[contract_id] = snap
        win = self._tq_window.setdefault(contract_id, deque(maxlen=_WINDOW_SIZE))
        if not win or win[-1].source_time_raw != snap.source_time_raw or win[-1].last != snap.last:
            win.append(snap)
        if self._recorder is not None:
            self._recorder.record_snapshot(snap)
        return snap

    def drain_auxiliary(self, *, max_items: int = 64, budget_ns: int = 2_000_000) -> int:
        """Non-blocking bounded drain of auxiliary snapshots on the Owner thread."""
        if not self.observe_active or self._aux_client is None:
            return 0
        started = time.monotonic_ns()
        batch = self._aux_client.drain_snapshots(max_items=max_items)
        processed = 0
        for snap in batch:
            self._ingest_aux_snapshot(snap)
            processed += 1
            if (time.monotonic_ns() - started) >= budget_ns:
                break
        now_ns = time.monotonic_ns()
        self._last_drain_ns = now_ns - started
        self._drain_count += 1
        self._maybe_emit_throttled_diagnostics(now_ns)
        return processed

    def _maybe_emit_throttled_diagnostics(self, now_ns: int) -> None:
        if self._aux_client is None:
            return
        aux_status = self._aux_client.status()
        aux_state = aux_status.get('state')
        if aux_state != self._last_aux_state:
            self._last_aux_state = aux_state
            self._emit_diag('MD_SOURCE_STATE_CHANGED', {
                'boot_id': self.boot_id,
                'source': 'CTP',
                'state': aux_state,
                'reason': aux_status.get('reason'),
                'source_epoch': aux_status.get('source_epoch'),
            })
        interval_ns = max(1, int(self.config.summary_interval_seconds)) * 1_000_000_000
        if now_ns - self._last_summary_emit_mono_ns >= interval_ns:
            self._last_summary_emit_mono_ns = now_ns
            summary = self.projection_summary()
            self._emit_diag('MD_COMPARE_SUMMARY', summary)
            if self._recorder is not None:
                self._recorder.record_summary(summary)

    def _ingest_aux_snapshot(self, snap: MarketQuoteSnapshot) -> None:
        if self._recorder is not None:
            self._recorder.record_snapshot(snap)
        stats = self._compare.setdefault(snap.contract_id, _ContractComparisonStats())
        prior_epoch = self._aux_max_epoch.get(snap.contract_id, 0)
        if snap.source_epoch < prior_epoch:
            stats.stale_epoch_ignored += 1
            return
        seq_key = (snap.contract_id, snap.source_epoch)
        prior_seq = self._aux_max_seq.get(seq_key, 0)
        if snap.source_epoch == prior_epoch and snap.recv_seq < prior_seq:
            stats.stale_epoch_ignored += 1
            return
        self._aux_max_epoch[snap.contract_id] = snap.source_epoch
        self._aux_max_seq[seq_key] = max(prior_seq, snap.recv_seq)
        if snap.quality != 'VALID':
            stats.invalid_aux_count += 1
            stats.last_match_status = snap.reject_reason or 'AUX_INVALID'
            return
        self._latest_aux[snap.contract_id] = snap
        self._compare_against_window(snap.contract_id, snap, stats)

    def _compare_against_window(
        self,
        contract_id: str,
        aux: MarketQuoteSnapshot,
        stats: _ContractComparisonStats,
    ) -> None:
        window = list(self._tq_window.get(contract_id) or ())
        if not window:
            stats.not_comparable_count += 1
            stats.last_match_status = 'NOT_COMPARABLE_TQ_ABSENT'
            return

        aux_utc_ns = _parse_utc_ns(aux.source_time_utc)
        if aux_utc_ns is None:
            stats.not_comparable_count += 1
            stats.last_match_status = 'NOT_COMPARABLE_TIME_UNKNOWN'
            return

        comparable: list[tuple[int, MarketQuoteSnapshot]] = []
        exact_matches: list[MarketQuoteSnapshot] = []
        tol_ns = self.config.compare_tolerance_ms * 1_000_000
        for tq in window:
            if tq.quality != 'VALID':
                continue
            if aux.trading_day and tq.trading_day and aux.trading_day != tq.trading_day:
                continue
            if aux.session_id and tq.session_id and aux.session_id != tq.session_id:
                continue
            tq_utc_ns = _parse_utc_ns(tq.source_time_utc)
            if tq_utc_ns is None:
                continue
            dt_ns = abs(tq_utc_ns - aux_utc_ns)
            if dt_ns == 0:
                exact_matches.append(tq)
            if dt_ns <= tol_ns:
                comparable.append((dt_ns, tq))

        if len(exact_matches) == 1:
            matched_tq = exact_matches[0]
        elif len(exact_matches) > 1:
            stats.ambiguous_count += 1
            stats.last_match_status = 'AMBIGUOUS_EXACT_TIME'
            return
        elif not comparable:
            stats.unmatched_count += 1
            stats.last_match_status = 'UNMATCHED_TIME_WINDOW'
            return
        else:
            comparable.sort(key=lambda pair: pair[0])
            best_dt = comparable[0][0]
            tied = [snap for dt, snap in comparable if dt == best_dt]
            if len(tied) > 1:
                stats.ambiguous_count += 1
                stats.last_match_status = 'AMBIGUOUS_TOLERANCE_TIE'
                return
            matched_tq = tied[0]

        stats.matched_count += 1
        stats.last_match_status = 'MATCHED'
        with localcontext() as ctx:
            ctx.prec = 40
            recv_delta_dec = Decimal(aux.received_mono_ns - matched_tq.received_mono_ns) / Decimal(1_000_000)
        stats.last_recv_delta_ms = _fmt_dec(recv_delta_dec, places=3)
        stats.recv_deltas_ms.append(recv_delta_dec)
        if recv_delta_dec < 0:
            stats.ctp_lead_count += 1

        if aux.last is not None and matched_tq.last is not None and matched_tq.tick_size is not None:
            tick = Decimal(matched_tq.tick_size)
            if tick > 0:
                diff_ticks = (Decimal(aux.last) - Decimal(matched_tq.last)) / tick
                abs_diff = abs(diff_ticks)
                stats.last_price_diff_ticks = format(diff_ticks.normalize(), 'f')
                if stats.max_abs_price_diff_ticks is None or abs_diff > stats.max_abs_price_diff_ticks:
                    stats.max_abs_price_diff_ticks = abs_diff
                if abs_diff >= Decimal(1):
                    stats.consecutive_price_diff += 1
                    if stats.consecutive_price_diff == _DIVERGENCE_ALERT_STREAK:
                        stats.price_divergence_alerts += 1
                else:
                    stats.consecutive_price_diff = 0

    def projection_summary(self) -> dict[str, Any]:
        aux_status = self._aux_client.status() if self._aux_client is not None else {
            'source': 'CTP',
            'state': 'STOPPED',
            'reason': 'DISABLED_IN_TQ_ONLY',
        }
        per_contract = {}
        all_codes = sorted(set(self._latest_tq) | set(self._latest_aux) | set(self._compare))
        for code in all_codes:
            tq = self._latest_tq.get(code)
            aux = self._latest_aux.get(code)
            comp = self._compare.get(code)
            per_contract[code] = {
                'selected_source': 'TQ',
                'tq_last': None if tq is None else tq.last,
                'tq_source_time_utc': None if tq is None else tq.source_time_utc,
                'aux_last': None if aux is None else aux.last,
                'aux_source_time_raw': None if aux is None else aux.source_time_raw,
                'aux_source_time_utc': None if aux is None else aux.source_time_utc,
                'aux_quality': None if aux is None else aux.quality,
                'comparison': None if comp is None else comp.to_summary_dict(),
            }
        probe = self._binding_probe
        recording_stats = (
            self._recorder.stats()
            if self._recorder is not None
            else {'enabled': False, 'state': 'DISABLED', 'reason': 'RECORDING_DISABLED'}
        )
        return {
            'configured_mode': self.config.mode,
            'effective_mode': self.effective_mode,
            'selected_source': 'TQ',
            'config_source': self.config_meta.get('source', 'DEFAULT'),
            'config_status': self.config_meta.get('status', 'TQ_ONLY'),
            'compare_tolerance_ms': self.config.compare_tolerance_ms,
            'ctp_binding': None if probe is None else {
                'available': probe.available,
                'module_name': probe.module_name,
                'python_version': probe.python_version,
                'reason_code': probe.reason_code,
            },
            'auxiliary': aux_status,
            'recording': recording_stats,
            'contracts': per_contract,
            'last_drain_ns': self._last_drain_ns,
            'drain_count': self._drain_count,
        }

    def close(self, *, timeout_seconds: float = 2.0) -> None:
        if self._aux_client is not None:
            self._aux_client.close(timeout_seconds=timeout_seconds)
        if self._recorder is not None:
            self._recorder.close(timeout_seconds=min(1.5, timeout_seconds))
