"""Owner-side dual market-feed observation manager (P1/P2: TQ authoritative, CTP read-only shadow).

Strict P1/P2 invariants:
- The selected/authoritative source is always ``TQ``; auxiliary CTP quotes,
  disconnects, floods, or crashes never alter strategy signals, order intents,
  Journal state, or existing ``feed_entry_blocked`` gates.
- Every drain call on the Owner thread is non-blocking and bounded by both
  item count and monotonic time budget.
- P2 comparison maintains symmetric bounded pending windows on both TQ and CTP
  sides, settles unmatched candidates only after a symmetric match-wait horizon
  (preventing arrival-order bias when CTP arrives before TQ), consumes matched
  samples so they are never double-counted, distinguishes source time vs
  first-observed host monotonic time vs Owner consumption time, and resets
  per-source real-time windows cleanly on source_epoch or subscription changes.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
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
    clean_decimal_price,
    load_market_data_config,
    normalize_tq_tick,
)
from online_trader.gateway.market_feed_recorder import BoundedDualFeedRecorder


_WINDOW_SIZE = 32
_LATENCY_SAMPLE_CAPACITY = 512
_DIVERGENCE_ALERT_STREAK = 3
_AUX_INACTIVE_STATES = frozenset({'DISCONNECTED', 'RECONNECTING', 'DEGRADED', 'STOPPED'})
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _parse_utc_ns(text: str | None) -> int | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    delta = dt.astimezone(timezone.utc) - _EPOCH_UTC
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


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


def _compatible_session(tq: MarketQuoteSnapshot, aux: MarketQuoteSnapshot) -> bool:
    if aux.trading_day and tq.trading_day and aux.trading_day != tq.trading_day:
        return False
    if aux.session_id and tq.session_id and aux.session_id != tq.session_id:
        return False
    return True


@dataclass
class _PendingQuoteEntry:
    snapshot: MarketQuoteSnapshot
    source_utc_ns: int | None
    ingested_mono_ns: int
    matched: bool = False


@dataclass
class _ContractComparisonStats:
    matched_count: int = 0
    unmatched_count: int = 0
    tq_unmatched_count: int = 0
    ambiguous_count: int = 0
    not_comparable_count: int = 0
    invalid_aux_count: int = 0
    stale_epoch_ignored: int = 0
    aux_coalesced_count: int = 0
    window_evicted_count: int = 0
    ctp_lead_count: int = 0
    consecutive_price_diff: int = 0
    price_divergence_alerts: int = 0
    max_abs_price_diff_ticks: Decimal | None = None
    last_price_diff_ticks: str | None = None
    last_recv_delta_ms: str | None = None
    last_owner_consume_delta_ms: str | None = None
    last_match_status: str = 'UNOBSERVED'
    recv_deltas_ms: deque[Decimal] = field(default_factory=lambda: deque(maxlen=_LATENCY_SAMPLE_CAPACITY))

    def to_summary_dict(self, *, pending_tq_count: int = 0, pending_aux_count: int = 0) -> dict[str, Any]:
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
            'tq_unmatched_count': self.tq_unmatched_count,
            'ambiguous_count': self.ambiguous_count,
            'not_comparable_count': self.not_comparable_count,
            'invalid_aux_count': self.invalid_aux_count,
            'stale_epoch_ignored': self.stale_epoch_ignored,
            'aux_coalesced_count': self.aux_coalesced_count,
            'window_evicted_count': self.window_evicted_count,
            'pending_tq_count': pending_tq_count,
            'pending_aux_count': pending_aux_count,
            'match_rate': match_rate,
            'ctp_lead_rate': lead_rate,
            'sample_window_size': len(deltas),
            'recv_delta_p50_ms': _percentile(deltas, 50.0),
            'recv_delta_p95_ms': _percentile(deltas, 95.0),
            'recv_delta_p99_ms': _percentile(deltas, 99.0),
            'last_recv_delta_ms': self.last_recv_delta_ms,
            'last_owner_consume_delta_ms': self.last_owner_consume_delta_ms,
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
        clock_mono_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self.config = config
        self.boot_id = str(boot_id)
        self.config_meta = dict(config_meta or {})
        self._aux_client: ReadOnlyMarketFeedClient | None = aux_client
        self._diagnostic_callback = diagnostic_callback
        self._clock_mono_ns = clock_mono_ns
        self._started = False
        self._match_wait_ms = max(int(config.compare_tolerance_ms) * 2, 1000)
        self._match_wait_ns = self._match_wait_ms * 1_000_000
        self._tq_seq: dict[str, int] = {}
        self._tq_epoch: int | None = None
        self._tq_seen_in_epoch: set[str] = set()
        self._latest_tq: dict[str, MarketQuoteSnapshot] = {}
        self._pending_tq: dict[str, deque[_PendingQuoteEntry]] = {}
        self._latest_aux: dict[str, MarketQuoteSnapshot] = {}
        self._pending_aux: dict[str, deque[_PendingQuoteEntry]] = {}
        self._aux_max_epoch: dict[str, int] = {}
        self._aux_max_seq: dict[tuple[str, int], int] = {}
        self._last_observed_aux_epoch: int | None = None
        self._compare: dict[str, _ContractComparisonStats] = {}
        self._last_drain_ns: int | None = None
        self._drain_count: int = 0
        self._last_summary_emit_mono_ns: int = 0
        self._last_aux_state: str | None = None
        self._binding_probe = probe_ctp_md_binding() if self.effective_mode == 'DUAL_OBSERVE' else None

        if self._aux_client is None and self.effective_mode == 'DUAL_OBSERVE':
            self._aux_client = SubprocessCtpMarketClient(
                config.ctp, boot_id=self.boot_id, clock_mono_ns=self._clock_mono_ns,
            )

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
        clock_mono_ns: Callable[[], int] = time.monotonic_ns,
    ) -> DualMarketFeedManager:
        cfg, meta = load_market_data_config(runtime_root, embedded_section=embedded_section)
        return cls(
            cfg,
            boot_id=boot_id,
            runtime_root=runtime_root,
            config_meta=meta,
            aux_client=aux_client,
            diagnostic_callback=diagnostic_callback,
            clock_mono_ns=clock_mono_ns,
        )

    @classmethod
    def degraded_fallback(
        cls,
        *,
        boot_id: str,
        reason_code: str,
        detail: str | None = None,
        diagnostic_callback: Callable[[str, dict[str, Any]], None] | None = None,
        clock_mono_ns: Callable[[], int] = time.monotonic_ns,
    ) -> DualMarketFeedManager:
        """Build a zero-side-effect TQ_ONLY manager when auxiliary startup fails."""
        meta = {
            'source': 'STARTUP_ISOLATED',
            'status': 'DEGRADED_FALLBACK_TQ_ONLY',
            'reason_code': reason_code,
        }
        if detail:
            meta['detail'] = str(detail)[:240]
        return cls(
            MarketDataConfig(mode='TQ_ONLY'),
            boot_id=boot_id,
            config_meta=meta,
            diagnostic_callback=diagnostic_callback,
            clock_mono_ns=clock_mono_ns,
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
        keep = {str(c) for c in contracts}
        if self.observe_active and self._aux_client is not None:
            self._aux_client.update_subscriptions(keep)
        for mapping in (
            self._latest_tq,
            self._latest_aux,
            self._pending_tq,
            self._pending_aux,
            self._compare,
            self._tq_seq,
            self._aux_max_epoch,
        ):
            for code in list(mapping):
                if code not in keep:
                    mapping.pop(code, None)
        self._tq_seen_in_epoch.intersection_update(keep)
        for seq_key in list(self._aux_max_seq):
            if seq_key[0] not in keep:
                self._aux_max_seq.pop(seq_key, None)

    def _on_tq_epoch_changed(self, new_epoch: int) -> None:
        self._tq_epoch = new_epoch
        self._tq_seen_in_epoch.clear()
        self._latest_tq.clear()
        self._pending_tq.clear()
        for stats in self._compare.values():
            stats.consecutive_price_diff = 0

    def _on_aux_epoch_changed(self, new_epoch: int) -> None:
        self._last_observed_aux_epoch = new_epoch
        self._latest_aux.clear()
        self._pending_aux.clear()
        for stats in self._compare.values():
            stats.consecutive_price_diff = 0

    def _sync_aux_lifecycle(self, aux_status: Mapping[str, Any]) -> None:
        raw_epoch = aux_status.get('source_epoch')
        if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) and raw_epoch > 0:
            if self._last_observed_aux_epoch is None:
                self._last_observed_aux_epoch = raw_epoch
            elif raw_epoch != self._last_observed_aux_epoch:
                self._on_aux_epoch_changed(raw_epoch)
        state = aux_status.get('state')
        if state in _AUX_INACTIVE_STATES:
            self._latest_aux.clear()
            for q in self._pending_aux.values():
                q.clear()
        coalesced_reader = getattr(self._aux_client, 'coalesced_for', None)
        if callable(coalesced_reader):
            for code, stats in self._compare.items():
                stats.aux_coalesced_count = int(coalesced_reader(code))

    def _append_pending(
        self,
        buckets: dict[str, deque[_PendingQuoteEntry]],
        contract_id: str,
        entry: _PendingQuoteEntry,
        *,
        is_aux: bool,
    ) -> None:
        q = buckets.setdefault(contract_id, deque())
        while len(q) >= _WINDOW_SIZE:
            evicted = q.popleft()
            if not evicted.matched and is_aux:
                stats = self._compare.setdefault(contract_id, _ContractComparisonStats())
                stats.window_evicted_count += 1
        q.append(entry)

    def _purge_matched(self, contract_id: str) -> None:
        for buckets in (self._pending_tq, self._pending_aux):
            q = buckets.get(contract_id)
            if not q:
                continue
            kept = deque(item for item in q if not item.matched)
            if kept:
                buckets[contract_id] = kept
            else:
                buckets.pop(contract_id, None)

    def _record_matched_pair(
        self,
        stats: _ContractComparisonStats,
        *,
        matched_tq: MarketQuoteSnapshot,
        aux: MarketQuoteSnapshot,
    ) -> None:
        stats.matched_count += 1
        stats.last_match_status = 'MATCHED'
        with localcontext() as ctx:
            ctx.prec = 40
            recv_delta_dec = Decimal(aux.received_mono_ns - matched_tq.received_mono_ns) / Decimal(1_000_000)
            if aux.owner_consumed_mono_ns is not None and matched_tq.owner_consumed_mono_ns is not None:
                consume_delta_dec = Decimal(
                    aux.owner_consumed_mono_ns - matched_tq.owner_consumed_mono_ns
                ) / Decimal(1_000_000)
                stats.last_owner_consume_delta_ms = _fmt_dec(consume_delta_dec, places=3)
            else:
                stats.last_owner_consume_delta_ms = None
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

    def _try_immediate_exact_for_tq(self, contract_id: str, tq_entry: _PendingQuoteEntry) -> None:
        if tq_entry.source_utc_ns is None:
            return
        aux_q = self._pending_aux.get(contract_id)
        if not aux_q:
            return
        exact_aux = [
            entry for entry in aux_q
            if not entry.matched
            and entry.source_utc_ns is not None
            and entry.source_utc_ns == tq_entry.source_utc_ns
            and _compatible_session(tq_entry.snapshot, entry.snapshot)
        ]
        if not exact_aux:
            return
        stats = self._compare.setdefault(contract_id, _ContractComparisonStats())
        if len(exact_aux) == 1:
            aux_entry = exact_aux[0]
            # Verify no other unmatched TQ has the exact same timestamp before consuming.
            same_tq = [
                entry for entry in (self._pending_tq.get(contract_id) or ())
                if not entry.matched
                and entry.source_utc_ns == tq_entry.source_utc_ns
                and _compatible_session(entry.snapshot, aux_entry.snapshot)
            ]
            if len(same_tq) > 1:
                tq_entry.matched = True
                aux_entry.matched = True
                stats.ambiguous_count += 1
                stats.last_match_status = 'AMBIGUOUS_EXACT_TIME'
            else:
                tq_entry.matched = True
                aux_entry.matched = True
                self._record_matched_pair(stats, matched_tq=tq_entry.snapshot, aux=aux_entry.snapshot)
            self._purge_matched(contract_id)
            return
        tq_entry.matched = True
        for entry in exact_aux:
            entry.matched = True
            stats.ambiguous_count += 1
        stats.last_match_status = 'AMBIGUOUS_EXACT_TIME'
        self._purge_matched(contract_id)

    def _try_immediate_exact_for_aux(
        self,
        contract_id: str,
        aux_entry: _PendingQuoteEntry,
        stats: _ContractComparisonStats,
    ) -> bool:
        if aux_entry.source_utc_ns is None:
            return False
        tq_q = self._pending_tq.get(contract_id)
        if not tq_q:
            return False
        exact_tq = [
            entry for entry in tq_q
            if not entry.matched
            and entry.source_utc_ns is not None
            and entry.source_utc_ns == aux_entry.source_utc_ns
            and _compatible_session(entry.snapshot, aux_entry.snapshot)
        ]
        if not exact_tq:
            return False
        if len(exact_tq) == 1:
            tq_entry = exact_tq[0]
            same_aux = [
                entry for entry in (self._pending_aux.get(contract_id) or ())
                if not entry.matched
                and entry.source_utc_ns == aux_entry.source_utc_ns
                and _compatible_session(tq_entry.snapshot, entry.snapshot)
            ]
            if same_aux:
                tq_entry.matched = True
                for entry in same_aux:
                    entry.matched = True
                aux_entry.matched = True
                stats.ambiguous_count += 1 + len(same_aux)
                stats.last_match_status = 'AMBIGUOUS_EXACT_TIME'
            else:
                tq_entry.matched = True
                aux_entry.matched = True
                self._record_matched_pair(stats, matched_tq=tq_entry.snapshot, aux=aux_entry.snapshot)
            self._purge_matched(contract_id)
            return True
        aux_entry.matched = True
        stats.ambiguous_count += 1
        stats.last_match_status = 'AMBIGUOUS_EXACT_TIME'
        self._purge_matched(contract_id)
        return True

    def _settle_expired(self, contract_id: str, now_ns: int, *, force: bool = False) -> None:
        self._purge_matched(contract_id)
        aux_q = self._pending_aux.get(contract_id)
        tol_ns = self.config.compare_tolerance_ms * 1_000_000
        if aux_q:
            stats = self._compare.setdefault(contract_id, _ContractComparisonStats())
            for aux_entry in list(aux_q):
                if aux_entry.matched:
                    continue
                if not force and (now_ns - aux_entry.ingested_mono_ns) < self._match_wait_ns:
                    continue
                tq_candidates = [
                    entry for entry in (self._pending_tq.get(contract_id) or ())
                    if not entry.matched
                    and entry.source_utc_ns is not None
                    and _compatible_session(entry.snapshot, aux_entry.snapshot)
                ]
                if not tq_candidates:
                    aux_entry.matched = True
                    if contract_id not in self._tq_seen_in_epoch:
                        stats.not_comparable_count += 1
                        stats.last_match_status = 'NOT_COMPARABLE_TQ_ABSENT'
                    else:
                        stats.unmatched_count += 1
                        stats.last_match_status = 'UNMATCHED_TIME_WINDOW'
                    continue
                exact = [
                    entry for entry in tq_candidates
                    if aux_entry.source_utc_ns is not None and entry.source_utc_ns == aux_entry.source_utc_ns
                ]
                if len(exact) == 1:
                    exact[0].matched = True
                    aux_entry.matched = True
                    self._record_matched_pair(stats, matched_tq=exact[0].snapshot, aux=aux_entry.snapshot)
                    continue
                if len(exact) > 1:
                    aux_entry.matched = True
                    stats.ambiguous_count += 1
                    stats.last_match_status = 'AMBIGUOUS_EXACT_TIME'
                    continue
                comparable = [
                    (abs(entry.source_utc_ns - aux_entry.source_utc_ns), entry)
                    for entry in tq_candidates
                    if aux_entry.source_utc_ns is not None
                    and entry.source_utc_ns is not None
                    and abs(entry.source_utc_ns - aux_entry.source_utc_ns) <= tol_ns
                ]
                if not comparable:
                    aux_entry.matched = True
                    stats.unmatched_count += 1
                    stats.last_match_status = 'UNMATCHED_TIME_WINDOW'
                    continue
                comparable.sort(key=lambda pair: pair[0])
                best_dt = comparable[0][0]
                tied = [entry for dt, entry in comparable if dt == best_dt]
                if len(tied) > 1:
                    aux_entry.matched = True
                    stats.ambiguous_count += 1
                    stats.last_match_status = 'AMBIGUOUS_TOLERANCE_TIE'
                    continue
                tied[0].matched = True
                aux_entry.matched = True
                self._record_matched_pair(stats, matched_tq=tied[0].snapshot, aux=aux_entry.snapshot)
            self._purge_matched(contract_id)

        tq_q = self._pending_tq.get(contract_id)
        if tq_q:
            tq_expire_ns = max(self._match_wait_ns, tol_ns * 2)
            remaining_aux = self._pending_aux.get(contract_id) or ()
            stats = self._compare.setdefault(contract_id, _ContractComparisonStats())
            for tq_entry in list(tq_q):
                if tq_entry.matched:
                    continue
                if not force and (now_ns - tq_entry.ingested_mono_ns) < tq_expire_ns:
                    continue
                still_waiting = any(
                    not aux_entry.matched
                    and aux_entry.source_utc_ns is not None
                    and tq_entry.source_utc_ns is not None
                    and abs(aux_entry.source_utc_ns - tq_entry.source_utc_ns) <= tol_ns
                    for aux_entry in remaining_aux
                )
                if not still_waiting:
                    tq_entry.matched = True
                    stats.tq_unmatched_count += 1
            self._purge_matched(contract_id)

    def _settle_all_expired(self, now_ns: int, *, force: bool = False) -> None:
        contracts = set(self._pending_tq) | set(self._pending_aux)
        for contract_id in contracts:
            self._settle_expired(contract_id, now_ns, force=force)

    def observe_tq_tick(
        self,
        contract_id: str,
        tick: Mapping[str, Any],
        *,
        observation: Mapping[str, Any] | None,
        source_epoch: int,
        received_mono_ns: int,
        owner_consumed_mono_ns: int | None = None,
        trading_day: str | None = None,
        session_id: str | None = None,
        quote_obj: Any = None,
    ) -> MarketQuoteSnapshot:
        epoch_int = int(source_epoch)
        if self._tq_epoch is None:
            self._tq_epoch = epoch_int
        elif epoch_int != self._tq_epoch:
            self._on_tq_epoch_changed(epoch_int)

        now_ns = self._clock_mono_ns()
        obs = observation or {}
        obs_raw = obs.get('source_time_raw') or tick.get('native_quote_stamp')
        last_px = clean_decimal_price(tick.get('last'))
        bid1_px = clean_decimal_price(tick.get('bid1'))
        ask1_px = clean_decimal_price(tick.get('ask1'))
        vol = None if quote_obj is None else getattr(quote_obj, 'volume', None)
        prev = self._latest_tq.get(contract_id)
        if (
            prev is not None
            and prev.source_epoch == epoch_int
            and prev.source_time_raw == obs_raw
            and prev.last == last_px
            and prev.bid1 == bid1_px
            and prev.ask1 == ask1_px
            and prev.volume == vol
        ):
            self._settle_expired(contract_id, now_ns)
            return prev

        seq = self._tq_seq.get(contract_id, 0) + 1
        self._tq_seq[contract_id] = seq
        snap = normalize_tq_tick(
            contract_id,
            tick,
            observation=observation,
            source_epoch=epoch_int,
            recv_seq=seq,
            received_mono_ns=received_mono_ns,
            owner_consumed_mono_ns=owner_consumed_mono_ns,
            trading_day=trading_day,
            session_id=session_id,
            volume=vol,
            open_interest=None if quote_obj is None else getattr(quote_obj, 'open_interest', None),
            bid_volume1=None if quote_obj is None else getattr(quote_obj, 'bid_volume1', None),
            ask_volume1=None if quote_obj is None else getattr(quote_obj, 'ask_volume1', None),
        )
        self._latest_tq[contract_id] = snap
        if self._recorder is not None:
            self._recorder.record_snapshot(snap)
        if snap.quality == 'VALID':
            self._tq_seen_in_epoch.add(contract_id)
            tq_entry = _PendingQuoteEntry(
                snapshot=snap,
                source_utc_ns=_parse_utc_ns(snap.source_time_utc),
                ingested_mono_ns=now_ns,
            )
            self._append_pending(self._pending_tq, contract_id, tq_entry, is_aux=False)
            self._try_immediate_exact_for_tq(contract_id, tq_entry)
        self._settle_expired(contract_id, now_ns)
        return snap

    def drain_auxiliary(self, *, max_items: int = 64, budget_ns: int = 2_000_000) -> int:
        """Non-blocking bounded drain of auxiliary snapshots on the Owner thread."""
        if not self.observe_active or self._aux_client is None:
            return 0
        started = self._clock_mono_ns()
        aux_status = self._aux_client.status()
        self._sync_aux_lifecycle(aux_status)
        batch = self._aux_client.drain_snapshots(max_items=max_items)
        processed = 0
        for snap in batch:
            now_item_ns = self._clock_mono_ns()
            consumed = replace(snap, owner_consumed_mono_ns=now_item_ns)
            self._ingest_aux_snapshot(consumed, now_item_ns)
            processed += 1
            if (now_item_ns - started) >= budget_ns:
                break
        now_ns = self._clock_mono_ns()
        self._settle_all_expired(now_ns)
        self._last_drain_ns = max(0, now_ns - started)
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

    def _ingest_aux_snapshot(self, snap: MarketQuoteSnapshot, now_ns: int) -> None:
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
        aux_utc_ns = _parse_utc_ns(snap.source_time_utc)
        if aux_utc_ns is None:
            stats.not_comparable_count += 1
            stats.last_match_status = 'NOT_COMPARABLE_TIME_UNKNOWN'
            return

        aux_entry = _PendingQuoteEntry(
            snapshot=snap,
            source_utc_ns=aux_utc_ns,
            ingested_mono_ns=now_ns,
        )
        if not self._try_immediate_exact_for_aux(snap.contract_id, aux_entry, stats):
            self._append_pending(self._pending_aux, snap.contract_id, aux_entry, is_aux=True)

    def projection_summary(self) -> dict[str, Any]:
        aux_status = self._aux_client.status() if self._aux_client is not None else {
            'source': 'CTP',
            'state': 'STOPPED',
            'reason': self.config_meta.get('reason_code') or 'DISABLED_IN_TQ_ONLY',
        }
        per_contract = {}
        all_codes = sorted(
            set(self._latest_tq) | set(self._latest_aux) | set(self._compare)
            | set(self._pending_tq) | set(self._pending_aux)
        )
        for code in all_codes:
            tq = self._latest_tq.get(code)
            aux = self._latest_aux.get(code)
            comp = self._compare.get(code)
            pending_tq_cnt = len(self._pending_tq.get(code) or ())
            pending_aux_cnt = len(self._pending_aux.get(code) or ())
            per_contract[code] = {
                'selected_source': 'TQ',
                'tq_source_epoch': None if tq is None else tq.source_epoch,
                'tq_last': None if tq is None else tq.last,
                'tq_source_time_utc': None if tq is None else tq.source_time_utc,
                'aux_source_epoch': None if aux is None else aux.source_epoch,
                'aux_last': None if aux is None else aux.last,
                'aux_source_time_raw': None if aux is None else aux.source_time_raw,
                'aux_source_time_utc': None if aux is None else aux.source_time_utc,
                'aux_quality': None if aux is None else aux.quality,
                'comparison': (
                    None if comp is None else comp.to_summary_dict(
                        pending_tq_count=pending_tq_cnt,
                        pending_aux_count=pending_aux_cnt,
                    )
                ),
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
            'config_detail': self.config_meta.get('detail'),
            'compare_tolerance_ms': self.config.compare_tolerance_ms,
            'match_wait_ms': self._match_wait_ms,
            'tq_source_epoch': self._tq_epoch,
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

    def close(self, *, timeout_seconds: float = 1.0) -> None:
        deadline = time.monotonic() + max(0.1, float(timeout_seconds))
        if self._aux_client is not None:
            try:
                self._aux_client.close(timeout_seconds=max(0.05, deadline - time.monotonic()))
            except Exception as exc:
                self._emit_diag('MD_AUX_CLOSE_FAILED', {
                    'boot_id': self.boot_id,
                    'component': 'aux_client',
                    'exception_type': type(exc).__name__,
                })
        if self._recorder is not None:
            try:
                self._recorder.close(timeout_seconds=max(0.05, deadline - time.monotonic()))
            except Exception as exc:
                self._emit_diag('MD_AUX_CLOSE_FAILED', {
                    'boot_id': self.boot_id,
                    'component': 'recorder',
                    'exception_type': type(exc).__name__,
                })
