"""Unified unconfirmed-order tracking and 8s short-TTL absence reconciliation (M06).

Mixed into ``DsvSdkAdapter``. Holds no background threads, no probe connections,
and no send/cancel authority.
"""

from __future__ import annotations

import logging
import time

from online_trader.dsv_runtime.order_risk import is_unconfirmed_local_order
from online_trader.scheduling.clock import NS_PER_SECOND


class SdkReconciliationMixin:
    """Single-cache unconfirmed order tracking and short-TTL reconciliation."""

    _STANDALONE_UNCONFIRMED_TTL_SECONDS = 8.0
    _STANDALONE_CALL_RETURNED_OPEN_TTL_SECONDS = 30.0

    def _unconfirmed_cache(self) -> dict[str, dict]:
        cache = getattr(self, '_unconfirmed_first_seen', None)
        if cache is None:
            cache = {}
            self._unconfirmed_first_seen = cache
        return cache

    def _current_source_epoch(self):
        if getattr(self, 'connection', None) is None:
            return None
        return getattr(self.connection, 'source_epoch', None)

    def _current_trade_epoch(self):
        conn = getattr(self, 'connection', None)
        if conn is None:
            return None
        td_epoch = getattr(conn, 'td_source_epoch', None)
        if td_epoch is not None:
            return td_epoch
        return getattr(conn, 'source_epoch', None)

    @staticmethod
    def _is_synthetic_local_order(order) -> bool:
        if order is None:
            return False
        status = getattr(order, 'status', None)
        stamp = getattr(order, 'insert_date_time', None)
        try:
            vol_orig = getattr(order, 'volume_orign', None)
            vol_left = getattr(order, 'volume_left', None)
            filled = 0 if vol_orig is None or vol_left is None else int(vol_orig) - int(vol_left)
        except (TypeError, ValueError):
            filled = -1
        return (
            status == 'ALIVE'
            and filled == 0
            and (stamp is None or (type(stamp) is int and stamp == 0))
            and getattr(order, '_this_session', False) is True
            and not getattr(order, 'exchange_order_id', None)
            and getattr(order, 'is_error', None) is not True
        )

    def _reconcile_unconfirmed_orders(
        self,
        state: dict,
        orders,
        trades,
        native: list[dict],
        *,
        day: str,
        day_held: bool,
        snapshot_complete: bool,
        reconcile: bool,
    ) -> list[str]:
        """Track unconfirmed local orders in one cache and release absent ones after fresh reconnect or 8s TTL."""
        cache = self._unconfirmed_cache()
        now_ns = time.monotonic_ns()
        current_td_epoch = self._current_trade_epoch()
        adapter_epoch = getattr(self, 'epoch', None)
        seen_children = {
            fact['child_order_id'] for fact in native if fact.get('kind') in {'ORDER', 'TRADE'}
        }
        trade_orders = {
            str(getattr(trade, 'order_id', ''))
            for trade in (trades or {}).values()
            if getattr(trade, 'order_id', None)
        }
        raw_orders = orders or {}
        real_orders = {
            str(oid) for oid, obj in raw_orders.items() if not self._is_synthetic_local_order(obj)
        }

        active_ids: set[str] = set()
        absent: list[str] = []
        unknown_ttl_ns = int(getattr(self, '_STANDALONE_UNCONFIRMED_TTL_SECONDS', 8.0) * NS_PER_SECOND)
        call_returned_open_ttl_ns = int(
            getattr(self, '_STANDALONE_CALL_RETURNED_OPEN_TTL_SECONDS', 30.0) * NS_PER_SECOND
        )
        can_release = bool(snapshot_complete and not day_held)

        for child_id, order in sorted((state.get('orders') or {}).items()):
            if child_id in seen_children or not is_unconfirmed_local_order(order):
                continue
            active_ids.add(child_id)
            order_day = order.get('native_trading_day') or day
            entry = cache.get(child_id)
            if entry is None:
                init_ns = now_ns
                err = order.get('last_dispatch_error')
                if isinstance(err, dict):
                    raw_ret = err.get('returned_monotonic_ns') or err.get('dispatch_monotonic_ns')
                    if isinstance(raw_ret, str) and raw_ret.isdecimal():
                        init_ns = min(now_ns, int(raw_ret))
                entry = {
                    'first_seen_ns': init_ns,
                    'source_epoch': current_td_epoch,
                    'adapter_epoch': adapter_epoch,
                    'trading_day': order_day,
                }
                cache[child_id] = entry

            if not can_release or order_day != day:
                continue
            native_id = self.order_id(child_id)
            if native_id in trade_orders or native_id in real_orders:
                continue

            # Release path 1: reconnect fresh snapshot confirms UNKNOWN order is absent from broker.
            if reconcile and order.get('send_state') == 'UNKNOWN' and native_id not in raw_orders:
                if getattr(self, 'connection', None) is not None and entry.get('source_epoch') is not None:
                    fresh_snapshot = current_td_epoch is not None and current_td_epoch > entry['source_epoch']
                else:
                    fresh_snapshot = adapter_epoch is not None and adapter_epoch != entry.get('adapter_epoch')
                if fresh_snapshot:
                    absent.append(child_id)
                    continue

            # Release path 2: short-TTL absence auto-release on complete broker snapshot
            # (30s for CALL_RETURNED OPEN orders queued during open spikes; 8s for UNKNOWN/SEND_POSSIBLE or REDUCE).
            is_call_returned_open = (
                order.get('send_state') == 'CALL_RETURNED' and order.get('effect') == 'OPEN'
            )
            order_ttl_ns = call_returned_open_ttl_ns if is_call_returned_open else unknown_ttl_ns
            if now_ns - entry['first_seen_ns'] >= order_ttl_ns:
                absent.append(child_id)
                self._emit_throttled_diag(
                    ('local_order_ttl_release', child_id),
                    'LOCAL_ORDER_TTL_AUTO_RELEASED',
                    level=logging.WARNING,
                    contract_id=order['contract_id'],
                    position_id=order.get('position_id'),
                    child_order_id=child_id,
                    native_order_id=native_id,
                    ttl_seconds=round(order_ttl_ns / NS_PER_SECOND, 1),
                    reason='STANDALONE_SHORT_TTL_ABSENT_ON_BROKER',
                )

        for child_id in list(cache):
            if child_id not in active_ids or child_id in absent:
                cache.pop(child_id, None)
        for child_id in absent:
            self._local_returns.discard(child_id)
        return absent
