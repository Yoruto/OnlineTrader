"""Owner-side dual market-feed observation manager (P1: TQ authoritative, CTP read-only shadow).

Strict P1 invariants:
- The selected/authoritative source is always ``TQ``; auxiliary CTP quotes,
  disconnects, floods, or crashes never alter strategy signals, order intents,
  Journal state, or existing ``feed_entry_blocked`` gates.
- Every drain call on the Owner thread is non-blocking and bounded by both
  item count and monotonic time budget.
- Comparison stats never claim causality or treat auxiliary observations as
  broker/exchange execution proof.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import time
from typing import Any, Iterable, Mapping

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


def _parse_utc_ns(text: str | None) -> int | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    return int(dt.timestamp() * 1_000_000_000)


@dataclass
class _ContractComparisonStats:
    matched_count: int = 0
    unmatched_count: int = 0
    not_comparable_count: int = 0
    invalid_aux_count: int = 0
    stale_epoch_ignored: int = 0
    last_price_diff_ticks: str | None = None
    last_recv_delta_ms: float | None = None
    last_match_status: str = 'UNOBSERVED'


class DualMarketFeedManager:
    """Owner-owned shadow observer coordinating TQ snapshots and optional CTP feed."""

    def __init__(
        self,
        config: MarketDataConfig,
        *,
        boot_id: str,
        config_meta: dict[str, Any] | None = None,
        aux_client: ReadOnlyMarketFeedClient | None = None,
    ) -> None:
        self.config = config
        self.boot_id = str(boot_id)
        self.config_meta = dict(config_meta or {})
        self._aux_client: ReadOnlyMarketFeedClient | None = aux_client
        self._started = False
        self._tq_seq: dict[str, int] = {}
        self._latest_tq: dict[str, MarketQuoteSnapshot] = {}
        self._latest_aux: dict[str, MarketQuoteSnapshot] = {}
        self._aux_max_epoch: dict[str, int] = {}
        self._compare: dict[str, _ContractComparisonStats] = {}
        self._last_drain_ns: int | None = None
        self._drain_count: int = 0

        if self._aux_client is None and self.effective_mode == 'DUAL_OBSERVE':
            self._aux_client = SubprocessCtpMarketClient(config.ctp, boot_id=self.boot_id)

    @classmethod
    def from_runtime_root(
        cls,
        runtime_root: Path | str | None,
        *,
        boot_id: str,
        embedded_section: Mapping[str, Any] | None = None,
        aux_client: ReadOnlyMarketFeedClient | None = None,
    ) -> DualMarketFeedManager:
        cfg, meta = load_market_data_config(runtime_root, embedded_section=embedded_section)
        return cls(cfg, boot_id=boot_id, config_meta=meta, aux_client=aux_client)

    @property
    def effective_mode(self) -> str:
        return self.config.effective_mode_p1

    @property
    def observe_active(self) -> bool:
        return self.effective_mode == 'DUAL_OBSERVE' and self._aux_client is not None

    def start(self, contracts: Iterable[str]) -> None:
        if self._started:
            self.update_subscriptions(contracts)
            return
        self._started = True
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
        self._last_drain_ns = time.monotonic_ns() - started
        self._drain_count += 1
        return processed

    def _ingest_aux_snapshot(self, snap: MarketQuoteSnapshot) -> None:
        stats = self._compare.setdefault(snap.contract_id, _ContractComparisonStats())
        prior_epoch = self._aux_max_epoch.get(snap.contract_id, 0)
        if snap.source_epoch < prior_epoch:
            stats.stale_epoch_ignored += 1
            return
        self._aux_max_epoch[snap.contract_id] = snap.source_epoch
        if snap.quality != 'VALID':
            stats.invalid_aux_count += 1
            stats.last_match_status = snap.reject_reason or 'AUX_INVALID'
            return
        self._latest_aux[snap.contract_id] = snap
        self._compare_latest(snap.contract_id, snap, stats)

    def _compare_latest(
        self,
        contract_id: str,
        aux: MarketQuoteSnapshot,
        stats: _ContractComparisonStats,
    ) -> None:
        tq = self._latest_tq.get(contract_id)
        if tq is None or tq.quality != 'VALID':
            stats.not_comparable_count += 1
            stats.last_match_status = 'NOT_COMPARABLE_TQ_ABSENT'
            return
        if aux.trading_day and tq.trading_day and aux.trading_day != tq.trading_day:
            stats.not_comparable_count += 1
            stats.last_match_status = 'NOT_COMPARABLE_TRADING_DAY'
            return
        if aux.session_id and tq.session_id and aux.session_id != tq.session_id:
            stats.not_comparable_count += 1
            stats.last_match_status = 'NOT_COMPARABLE_SESSION'
            return

        tq_utc_ns = _parse_utc_ns(tq.source_time_utc)
        aux_utc_ns = _parse_utc_ns(aux.source_time_utc)
        tol_ns = self.config.compare_tolerance_ms * 1_000_000
        if tq_utc_ns is None or aux_utc_ns is None:
            stats.not_comparable_count += 1
            stats.last_match_status = 'NOT_COMPARABLE_TIME_UNKNOWN'
            return
        if abs(tq_utc_ns - aux_utc_ns) > tol_ns:
            stats.unmatched_count += 1
            stats.last_match_status = 'UNMATCHED_TIME_WINDOW'
            return

        stats.matched_count += 1
        stats.last_match_status = 'MATCHED'
        stats.last_recv_delta_ms = round((aux.received_mono_ns - tq.received_mono_ns) / 1_000_000.0, 3)
        if aux.last is not None and tq.last is not None and tq.tick_size is not None:
            tick = Decimal(tq.tick_size)
            if tick > 0:
                diff_ticks = (Decimal(aux.last) - Decimal(tq.last)) / tick
                stats.last_price_diff_ticks = format(diff_ticks.normalize(), 'f')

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
                'aux_quality': None if aux is None else aux.quality,
                'comparison': None if comp is None else {
                    'matched_count': comp.matched_count,
                    'unmatched_count': comp.unmatched_count,
                    'not_comparable_count': comp.not_comparable_count,
                    'invalid_aux_count': comp.invalid_aux_count,
                    'stale_epoch_ignored': comp.stale_epoch_ignored,
                    'last_price_diff_ticks': comp.last_price_diff_ticks,
                    'last_recv_delta_ms': comp.last_recv_delta_ms,
                    'last_match_status': comp.last_match_status,
                },
            }
        probe = probe_ctp_md_binding() if self.effective_mode == 'DUAL_OBSERVE' else None
        return {
            'configured_mode': self.config.mode,
            'effective_mode': self.effective_mode,
            'selected_source': 'TQ',
            'config_source': self.config_meta.get('source', 'DEFAULT'),
            'config_status': self.config_meta.get('status', 'TQ_ONLY'),
            'ctp_binding': None if probe is None else {
                'available': probe.available,
                'module_name': probe.module_name,
                'python_version': probe.python_version,
                'reason_code': probe.reason_code,
            },
            'auxiliary': aux_status,
            'contracts': per_contract,
            'last_drain_ns': self._last_drain_ns,
            'drain_count': self._drain_count,
        }

    def close(self, *, timeout_seconds: float = 2.0) -> None:
        if self._aux_client is not None:
            self._aux_client.close(timeout_seconds=timeout_seconds)
