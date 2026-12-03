"""Reconciliation probe state machine and absent-order verification mixin (M01).

Provides the single-live probe coordination and broker-presence tracking mixed
into ``DsvSdkAdapter``. Holds no standalone SDK lifecycle or send/cancel authority.
"""

from __future__ import annotations

import logging
from threading import Event, Lock, Thread
import time
from uuid import uuid4

from online_trader.contracts.codec import content_hash
from online_trader.dsv_runtime.order_risk import execution_resolved
from online_trader.dsv_runtime.sdk_native_facts import phase_query as _phase_query
from online_trader.errors import TraderError
from online_trader.scheduling.clock import NS_PER_SECOND


class SdkReconciliationMixin:
    """Reconciliation and single-live probe methods mixed into DsvSdkAdapter."""

    def _unknown_cache(self):
        cache = getattr(self, '_unknown_snapshots', None)
        if cache is None:
            cache = {}
            self._unknown_snapshots = cache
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

    def _probe_lock_obj(self) -> Lock:
        lock = getattr(self, '_local_probe_lock', None)
        if lock is None:
            lock = Lock()
            self._local_probe_lock = lock
        return lock

    def _broker_presence_map(self) -> dict[str, dict]:
        presence = getattr(self, '_broker_presence', None)
        if presence is None:
            presence = {}
            self._broker_presence = presence
        return presence

    def _record_pending_presence(
        self,
        child_id: str,
        native_id: str,
        *,
        source: str,
        trading_day: str | None = None,
    ) -> None:
        with self._probe_lock_obj():
            presence = self._broker_presence_map()
            if child_id not in presence:
                presence[child_id] = {
                    'child_order_id': child_id,
                    'native_order_id': str(native_id),
                    'source': source,
                    'trading_day': trading_day,
                    'committed': False,
                }

    def _collect_pending_broker_presence(self, state) -> list[dict]:
        orders = state.get('orders') or {}
        with self._probe_lock_obj():
            presence = {cid: dict(val) for cid, val in self._broker_presence_map().items()}
        observations = []
        for child_id in sorted(presence):
            item = presence[child_id]
            order = orders.get(child_id)
            if order is None:
                continue
            if item.get('committed') and order.get('broker_presence_observed') and order.get('send_state') != 'DEFINITELY_NOT_SENT':
                continue
            if order.get('broker_presence_observed') and order.get('send_state') != 'DEFINITELY_NOT_SENT':
                continue
            obs = {
                'child_order_id': child_id,
                'native_order_id': item['native_order_id'],
                'source': item['source'],
                'trading_day': item.get('trading_day') or order.get('native_trading_day') or state.get('trading_day'),
            }
            observations.append(obs)
        return observations

    def _clear_committed_pending_presence(self, committed: list[dict]) -> None:
        if not committed:
            return
        with self._probe_lock_obj():
            presence = self._broker_presence_map()
            for item in committed:
                entry = presence.get(item['child_order_id'])
                if entry is not None:
                    entry['committed'] = True

    def _has_uncommitted_broker_presence(self) -> bool:
        with self._probe_lock_obj():
            return any(not entry.get('committed') for entry in self._broker_presence_map().values())

    def _is_broker_presence_known(self, child_id: str, order: dict | None) -> bool:
        if isinstance(order, dict) and bool(order.get('broker_presence_observed')):
            return True
        with self._probe_lock_obj():
            return child_id in self._broker_presence_map()

    def _order_first_observed_ns(self, child_id: str, order: dict | None) -> int | None:
        candidates = []
        first_seen = getattr(self, '_local_order_first_seen', None) or {}
        entry = first_seen.get(child_id)
        if isinstance(entry, dict) and type(entry.get('first_seen_ns')) is int:
            candidates.append(entry['first_seen_ns'])
        elif type(entry) is int:
            candidates.append(entry)
        unk_entry = self._unknown_cache().get(child_id)
        if isinstance(unk_entry, dict) and type(unk_entry.get('first_seen_ns')) is int:
            candidates.append(unk_entry['first_seen_ns'])
        if isinstance(order, dict):
            err = order.get('last_dispatch_error')
            if isinstance(err, dict):
                raw_ret = err.get('returned_monotonic_ns') or err.get('dispatch_monotonic_ns')
                if isinstance(raw_ret, str) and raw_ret.isdecimal():
                    candidates.append(int(raw_ret))
        return max(candidates) if candidates else None

    def probe_status_summary(self) -> dict:
        """Return a thread-safe read-only summary of background broker probe state."""
        timed_out_info = None
        with self._probe_lock_obj():
            timed_out_info = self._refresh_probe_state_locked(time.monotonic_ns())
            state_name = getattr(self, '_probe_state', 'IDLE')
            task = getattr(self, '_probe_task', None)
            last_outcome = getattr(self, '_last_reconcile_outcome', None)
            summary = {
                'state': state_name,
                'in_flight': state_name in {'RUNNING', 'TIMED_OUT'},
                'timed_out_waiting_exit': state_name == 'TIMED_OUT',
                'task_id': None if task is None else task.get('task_id'),
                'mode': None if task is None else task.get('mode'),
                'generation': int(getattr(self, '_local_probe_generation', 0)),
                'pending_operator_reconcile': bool(
                    task is not None
                    and state_name in {'RUNNING', 'COMPLETED'}
                    and (task.get('mode') == 'OPERATOR_RECONCILE' or task.get('reprobe_requested'))
                ),
                'last_outcome': dict(last_outcome) if isinstance(last_outcome, dict) else None,
            }
        if timed_out_info is not None:
            self._emit_probe_timed_out_diag(timed_out_info)
        return summary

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

    def _record_unknown_snapshots(self, state, *, trading_day=None):
        cache = self._unknown_cache()
        current_epoch = self._current_trade_epoch()
        adapter_epoch = getattr(self, 'epoch', None)
        now_ns = time.monotonic_ns()
        active_unknown = set()
        for child_id, order in state.get('orders', {}).items():
            if order.get('send_state') == 'UNKNOWN' and not execution_resolved(order):
                active_unknown.add(child_id)
                if child_id not in cache:
                    err = order.get('last_dispatch_error') if isinstance(order.get('last_dispatch_error'), dict) else {}
                    raw_ret = err.get('returned_monotonic_ns') or err.get('dispatch_monotonic_ns')
                    first_ns = min(now_ns, int(raw_ret)) if isinstance(raw_ret, str) and raw_ret.isdecimal() else now_ns
                    cache[child_id] = {
                        'source_epoch': current_epoch,
                        'adapter_epoch': adapter_epoch,
                        'trading_day': order.get('native_trading_day') or trading_day or state.get('trading_day'),
                        'first_seen_ns': first_ns,
                    }
        for child_id in list(cache):
            if child_id not in active_unknown:
                cache.pop(child_id, None)

    def _validate_reconcile_evidence_at_commit(
        self,
        evidence: dict | None,
        *,
        current_day: str | None,
        current_epoch,
        adapter_epoch,
        day_held: bool,
        snapshot_complete: bool,
    ) -> bool:
        if not isinstance(evidence, dict):
            return False
        if not snapshot_complete or day_held:
            return False
        if not self._protection_clock_ready() or bool((self._health or {}).get('reason')):
            return False
        if evidence.get('mode') != 'OPERATOR_RECONCILE':
            return False
        if evidence.get('generation') != int(getattr(self, '_local_probe_generation', 0)):
            return False
        if evidence.get('source_epoch') != current_epoch:
            return False
        if evidence.get('adapter_epoch') != adapter_epoch:
            return False
        if evidence.get('account_key') != self.account_key:
            return False
        if current_day is None or evidence.get('expected_day') != current_day or evidence.get('probe_trading_day') != current_day:
            return False
        started_ns = evidence.get('started_ns')
        captured_ns = evidence.get('captured_ns')
        if type(started_ns) is not int or type(captured_ns) is not int or captured_ns < started_ns:
            return False
        return True

    def _absent_unknown_orders(
        self,
        state,
        orders,
        trades,
        native,
        *,
        reconcile,
        snapshot_complete,
        trading_day=None,
        day_held=False,
        reconcile_evidence=None,
        explicit_absent=None,
    ):
        if not reconcile or not snapshot_complete or day_held:
            return []
        cache = self._unknown_cache()
        current_epoch = self._current_trade_epoch()
        adapter_epoch = getattr(self, 'epoch', None)
        current_day = trading_day or state.get('trading_day')
        seen_children = {
            fact['child_order_id'] for fact in native if fact.get('kind') in {'ORDER', 'TRADE'}
        }
        trade_orders = {
            str(getattr(trade, 'order_id', ''))
            for trade in (trades or {}).values()
            if getattr(trade, 'order_id', None)
        }
        raw_orders = orders or {}
        raw_real_orders = {
            str(oid) for oid, obj in raw_orders.items() if not self._is_synthetic_local_order(obj)
        }
        absent = []
        for child_id, order in state.get('orders', {}).items():
            if (order.get('send_state') != 'UNKNOWN' or execution_resolved(order)
                    or order.get('native_id') is not None or order.get('filled_qty')
                    or order.get('broker_state') not in {None, 'NOT_SEEN'}):
                continue
            if self._is_broker_presence_known(child_id, order) or child_id in seen_children:
                continue
            recorded = cache.get(child_id)
            if recorded is None:
                continue
            order_day = order.get('native_trading_day')
            if current_day is None or order_day != current_day:
                continue
            if recorded.get('trading_day') is not None and recorded.get('trading_day') != current_day:
                continue
            if getattr(self, 'connection', None) is not None and recorded.get('source_epoch') is not None:
                fresh_snapshot = current_epoch is not None and current_epoch > recorded['source_epoch']
            else:
                fresh_snapshot = adapter_epoch is not None and adapter_epoch != recorded.get('adapter_epoch')
            if not fresh_snapshot:
                continue
            native_id = self.order_id(child_id)
            if native_id in trade_orders:
                self._record_pending_presence(child_id, native_id, source='MAIN_TRADE', trading_day=order_day)
                continue
            if native_id in raw_real_orders:
                self._record_pending_presence(child_id, native_id, source='MAIN_ORDER', trading_day=order_day)
                continue
            if native_id not in raw_orders and native_id not in trade_orders:
                absent.append(child_id)
        if reconcile_evidence is not None:
            if not self._validate_reconcile_evidence_at_commit(
                reconcile_evidence,
                current_day=current_day,
                current_epoch=current_epoch,
                adapter_epoch=adapter_epoch,
                day_held=day_held,
                snapshot_complete=snapshot_complete,
            ):
                self._emit_throttled_diag(
                    ('local_order_probe', 'evidence_invalidated'),
                    'LOCAL_ORDER_PROBE_EVIDENCE_INVALIDATED',
                    level=logging.WARNING,
                    task_id=reconcile_evidence.get('task_id'),
                    reason='PROVENANCE_MISMATCH_AT_COMMIT',
                )
                return absent
            started_ns = reconcile_evidence['started_ns']
            candidates = reconcile_evidence.get('candidate_child_ids') or ()
            for child_id in sorted(candidates):
                if child_id in absent or child_id in seen_children:
                    continue
                order = state.get('orders', {}).get(child_id)
                if order is None or self._is_broker_presence_known(child_id, order):
                    continue
                if (order.get('send_state') not in {'UNKNOWN', 'CALL_RETURNED'}
                        or execution_resolved(order)
                        or order.get('native_id') is not None
                        or order.get('filled_qty')
                        or order.get('broker_state') not in {None, 'NOT_SEEN'}):
                    continue
                order_day = order.get('native_trading_day')
                if current_day is None or order_day != current_day:
                    continue
                first_obs_ns = self._order_first_observed_ns(child_id, order)
                if first_obs_ns is not None and started_ns < first_obs_ns:
                    continue
                native_id = self.order_id(child_id)
                if native_id in trade_orders:
                    self._record_pending_presence(child_id, native_id, source='MAIN_TRADE', trading_day=order_day)
                    continue
                if native_id in raw_real_orders:
                    self._record_pending_presence(child_id, native_id, source='MAIN_ORDER', trading_day=order_day)
                    continue
                absent.append(child_id)
                self._local_returns.discard(child_id)
                first_seen = getattr(self, '_local_order_first_seen', None)
                if isinstance(first_seen, dict):
                    first_seen.pop(child_id, None)
        elif explicit_absent:
            # Bare child-ID sets lack provenance (generation/epoch/day/capture time) and are
            # rejected fail-closed so unverified absence evidence can never release reservations.
            self._emit_throttled_diag(
                ('local_order_probe', 'bare_absent_rejected'),
                'LOCAL_ORDER_PROBE_EVIDENCE_INVALIDATED',
                level=logging.WARNING,
                reason='MISSING_EVIDENCE_PROVENANCE',
            )
        return absent

    def _normalize_probe_result(
        self,
        raw,
        *,
        started_ns: int,
        source_epoch,
        adapter_epoch,
        generation: int,
        expected_day: str | None,
        target_child_ids: frozenset[str],
        task_id: str | None = None,
        mode: str = 'AUTO_DIAGNOSTIC',
    ) -> dict:
        result = {
            'task_id': task_id,
            'mode': mode,
            'started_ns': started_ns,
            'captured_ns': None,
            'completed_ns': None,
            'source_epoch': source_epoch,
            'adapter_epoch': adapter_epoch,
            'generation': generation,
            'expected_day': expected_day,
            'trading_day': None,
            'account_key': None,
            'complete': False,
            'target_child_ids': target_child_ids,
            'order_ids': None,
            'trade_order_ids': None,
            'error': None,
        }
        if isinstance(raw, dict):
            order_ids = raw.get('order_ids')
            trade_order_ids = raw.get('trade_order_ids')
            if order_ids is None or trade_order_ids is None:
                result['error'] = 'E_PROBE_SCHEMA: probe snapshot missing order_ids or trade_order_ids'
                return result
            result['order_ids'] = frozenset(str(oid) for oid in order_ids)
            result['trade_order_ids'] = frozenset(str(oid) for oid in trade_order_ids)
            result['trading_day'] = raw.get('trading_day')
            result['account_key'] = raw.get('account_key')
            result['complete'] = raw.get('complete') is True
            captured_ns = raw.get('captured_ns')
            result['captured_ns'] = captured_ns if type(captured_ns) is int else None
            return result
        if isinstance(raw, tuple) and len(raw) == 2:
            # Legacy 2-tuple probes can report FOUND_ON_BROKER diagnostics but lack
            # trading_day / completeness / capture timestamp proof for absence.
            order_ids, trade_order_ids = raw
            result['order_ids'] = frozenset(str(oid) for oid in order_ids)
            result['trade_order_ids'] = frozenset(str(oid) for oid in trade_order_ids)
            return result
        result['error'] = f'E_PROBE_SCHEMA: unsupported probe return type {type(raw).__name__}'
        return result

    def _probe_evidence_sufficient(self, probe_result: dict, *, expected_day: str | None) -> bool:
        if probe_result.get('error') is not None:
            return False
        if probe_result.get('complete') is not True:
            return False
        if probe_result.get('order_ids') is None or probe_result.get('trade_order_ids') is None:
            return False
        if probe_result.get('account_key') != self.account_key:
            return False
        if expected_day is None or probe_result.get('trading_day') != expected_day:
            return False
        started_ns = probe_result.get('started_ns')
        captured_ns = probe_result.get('captured_ns')
        if type(started_ns) is not int or type(captured_ns) is not int or captured_ns < started_ns:
            return False
        return True

    def _emit_probe_timed_out_diag(self, timed_out_info: tuple) -> None:
        self._diag().emit(
            'LOCAL_ORDER_PROBE_TIMED_OUT',
            level=logging.WARNING,
            component='SDK',
            task_id=timed_out_info[0],
            mode=timed_out_info[1],
            timeout_ms=timed_out_info[2] // 1_000_000,
            reason='PROBE_TASK_TIMED_OUT_WAITING_EXIT',
        )

    def _refresh_probe_state_locked(self, now_ns: int) -> tuple | None:
        """Advance probe state transitions under ``_local_probe_lock``.

        Enforces at most one live probe thread at all times: a timed-out probe
        transitions to ``TIMED_OUT``, immediately revokes its result permission,
        and keeps blocking new probes until the live worker thread actually exits.
        """
        state_name = getattr(self, '_probe_state', 'IDLE')
        if state_name == 'CLOSED':
            return None
        task = getattr(self, '_probe_task', None)
        if task is None:
            if state_name != 'IDLE':
                self._probe_state = 'IDLE'
            return None
        thread = task.get('thread')
        if state_name == 'TIMED_OUT':
            if thread is None or not thread.is_alive():
                self._probe_task = None
                self._probe_state = 'IDLE'
            return None
        if state_name == 'RUNNING':
            if thread is not None and not thread.is_alive() and task.get('result') is None:
                self._probe_task = None
                self._probe_state = 'IDLE'
                return None
            if now_ns - task['started_ns'] >= task['timeout_ns']:
                task['timed_out'] = True
                task['reprobe_requested'] = False
                cancel_ev = task.get('cancel_event')
                if cancel_ev is not None:
                    cancel_ev.set()
                self._probe_state = 'TIMED_OUT'
                self._local_probe_generation = int(getattr(self, '_local_probe_generation', 0)) + 1
                if task.get('mode') == 'OPERATOR_RECONCILE':
                    self._last_reconcile_outcome = {
                        'status': 'TIMED_OUT',
                        'task_id': task.get('task_id'),
                        'reason': 'LOCAL_ORDER_PROBE_TIMED_OUT',
                        'at_ns': str(now_ns),
                    }
                timed_out_info = (task.get('task_id'), task.get('mode'), task.get('timeout_ns'))
                if thread is None or not thread.is_alive():
                    self._probe_task = None
                    self._probe_state = 'IDLE'
                return timed_out_info
        return None

    def _reap_timed_out_probe(self, now_ns: int) -> bool:
        with self._probe_lock_obj():
            timed_out_info = self._refresh_probe_state_locked(now_ns)
        if timed_out_info is not None:
            self._emit_probe_timed_out_diag(timed_out_info)
            return True
        return False

    def _start_or_reuse_probe(
        self,
        probe_fn,
        *,
        mode: str,
        target_child_ids: list[str],
        expected_day: str,
        now_ns: int,
        current_td_epoch,
        adapter_epoch,
        enforce_cooldown: bool,
    ) -> tuple[str, str | None]:
        self._reap_timed_out_probe(now_ns)
        targets = frozenset(target_child_ids)
        if not targets:
            return 'EMPTY', None
        task = None
        status = 'UNAVAILABLE'
        task_id = None
        with self._probe_lock_obj():
            state_name = getattr(self, '_probe_state', 'IDLE')
            if state_name == 'CLOSED':
                return 'CLOSED', None
            current_gen = int(getattr(self, '_local_probe_generation', 0))
            active = getattr(self, '_probe_task', None)
            if state_name == 'TIMED_OUT' and active is not None:
                return 'TIMED_OUT', active.get('task_id')
            if state_name in {'RUNNING', 'COMPLETED'} and active is not None:
                task_id = active.get('task_id')
                if mode == 'OPERATOR_RECONCILE':
                    compatible = (
                        not active.get('timed_out')
                        and active.get('generation') == current_gen
                        and active.get('source_epoch') == current_td_epoch
                        and active.get('adapter_epoch') == adapter_epoch
                        and active.get('expected_day') == expected_day
                        and targets <= active.get('target_child_ids', frozenset())
                        and (
                            state_name == 'RUNNING'
                            or (
                                isinstance(active.get('result'), dict)
                                and active['result'].get('error') is None
                            )
                        )
                    )
                    if compatible:
                        active['mode'] = 'OPERATOR_RECONCILE'
                        if isinstance(active.get('result'), dict):
                            active['result']['mode'] = 'OPERATOR_RECONCILE'
                        active['reprobe_requested'] = False
                        status = 'PROMOTED'
                    else:
                        active['reprobe_requested'] = True
                        status = 'IN_FLIGHT'
                else:
                    status = 'IN_FLIGHT'
            else:
                cooldown_ns = int(self._LOCAL_ORDER_PROBE_COOLDOWN_SECONDS * NS_PER_SECOND)
                last_started = getattr(self, '_local_probe_last_started_ns', None)
                if enforce_cooldown and last_started is not None and now_ns - last_started < cooldown_ns:
                    return 'COOLDOWN', None
                task_id = 'probe-' + uuid4().hex[:16]
                task = {
                    'task_id': task_id,
                    'mode': mode,
                    'generation': current_gen,
                    'started_ns': now_ns,
                    'timeout_ns': int(self._LOCAL_ORDER_PROBE_TIMEOUT_SECONDS * NS_PER_SECOND),
                    'source_epoch': current_td_epoch,
                    'adapter_epoch': adapter_epoch,
                    'expected_day': expected_day,
                    'target_child_ids': targets,
                    'cancel_event': Event(),
                    'timed_out': False,
                    'reprobe_requested': False,
                    'result': None,
                    'thread': None,
                }
                self._probe_task = task
                self._probe_state = 'RUNNING'
                self._local_probe_last_started_ns = now_ns
                thread = Thread(
                    target=self._run_local_order_probe,
                    args=(probe_fn,),
                    kwargs={'task': task},
                    name='OnlineTrader-BrokerOrderProbe',
                    daemon=True,
                )
                task['thread'] = thread
                status = 'STARTED'
        if task is not None:
            self._diag().emit(
                'LOCAL_ORDER_PROBE_STARTED',
                level=logging.INFO,
                component='SDK',
                task_id=task_id,
                mode=mode,
                count=len(target_child_ids),
                child_order_ids=list(target_child_ids)[:5],
                reason='OPERATOR_RECONCILE_PROBE' if mode == 'OPERATOR_RECONCILE' else 'STALE_LOCAL_ORDER_TIMEOUT',
            )
            task['thread'].start()
        return status, task_id

    def _run_local_order_probe(
        self,
        probe,
        *,
        task: dict | None = None,
        started_ns: int | None = None,
        source_epoch=None,
        adapter_epoch=None,
        generation: int | None = None,
        expected_day: str | None = None,
        target_child_ids: frozenset[str] | None = None,
    ) -> None:
        if task is not None:
            started_ns = task['started_ns']
            source_epoch = task['source_epoch']
            adapter_epoch = task['adapter_epoch']
            generation = task['generation']
            expected_day = task['expected_day']
            target_child_ids = task['target_child_ids']
            task_id = task['task_id']
            mode = task['mode']
        else:
            task_id = None
            mode = 'AUTO_DIAGNOSTIC'
            target_child_ids = target_child_ids or frozenset()
            generation = 0 if generation is None else generation
            started_ns = time.monotonic_ns() if started_ns is None else started_ns
        result = None
        try:
            raw = probe()
            result = self._normalize_probe_result(
                raw,
                started_ns=started_ns,
                source_epoch=source_epoch,
                adapter_epoch=adapter_epoch,
                generation=generation,
                expected_day=expected_day,
                target_child_ids=target_child_ids,
                task_id=task_id,
                mode=mode,
            )
        except Exception as error:
            result = {
                'task_id': task_id,
                'mode': mode,
                'started_ns': started_ns,
                'captured_ns': None,
                'completed_ns': None,
                'source_epoch': source_epoch,
                'adapter_epoch': adapter_epoch,
                'generation': generation,
                'expected_day': expected_day,
                'trading_day': None,
                'account_key': None,
                'complete': False,
                'target_child_ids': target_child_ids,
                'order_ids': None,
                'trade_order_ids': None,
                'error': f'{getattr(error, "code", type(error).__name__)}: {error}'[:240],
            }
        finally:
            if result is None:
                result = {
                    'task_id': task_id,
                    'mode': mode,
                    'started_ns': started_ns,
                    'captured_ns': None,
                    'completed_ns': None,
                    'source_epoch': source_epoch,
                    'adapter_epoch': adapter_epoch,
                    'generation': generation,
                    'expected_day': expected_day,
                    'trading_day': None,
                    'account_key': None,
                    'complete': False,
                    'target_child_ids': target_child_ids,
                    'order_ids': None,
                    'trade_order_ids': None,
                    'error': 'E_PROBE_ABORTED: probe exited unexpectedly',
                }
            result['completed_ns'] = time.monotonic_ns()
            # Positive broker existence evidence always wins, even if a disconnect
            # or timeout bumped generation while the probe was running.
            if (
                result.get('error') is None
                and result.get('account_key') in {None, self.account_key}
                and (result.get('order_ids') or result.get('trade_order_ids'))
            ):
                p_orders = result.get('order_ids') or frozenset()
                p_trades = result.get('trade_order_ids') or frozenset()
                obs_day = result.get('trading_day') or expected_day
                for cid in target_child_ids:
                    nid = self.order_id(cid)
                    if nid in p_trades:
                        self._record_pending_presence(cid, nid, source='PROBE_TRADE', trading_day=obs_day)
                    elif nid in p_orders:
                        self._record_pending_presence(cid, nid, source='PROBE_ORDER', trading_day=obs_day)
            with self._probe_lock_obj():
                if task is not None:
                    if getattr(self, '_probe_task', None) is task:
                        state_name = getattr(self, '_probe_state', 'IDLE')
                        if state_name == 'CLOSED':
                            self._probe_task = None
                        elif (
                            state_name == 'TIMED_OUT'
                            or task.get('timed_out')
                            or int(getattr(self, '_local_probe_generation', 0)) != generation
                        ):
                            self._probe_task = None
                            self._probe_state = 'IDLE'
                        else:
                            result['mode'] = task['mode']
                            task['result'] = result
                            self._probe_state = 'COMPLETED'
                elif (
                    getattr(self, '_probe_state', 'IDLE') != 'CLOSED'
                    and int(getattr(self, '_local_probe_generation', 0)) == generation
                ):
                    self._probe_task = {
                        'task_id': task_id,
                        'mode': mode,
                        'generation': generation,
                        'started_ns': started_ns,
                        'timeout_ns': int(self._LOCAL_ORDER_PROBE_TIMEOUT_SECONDS * NS_PER_SECOND),
                        'source_epoch': source_epoch,
                        'adapter_epoch': adapter_epoch,
                        'expected_day': expected_day,
                        'target_child_ids': target_child_ids,
                        'cancel_event': Event(),
                        'timed_out': False,
                        'reprobe_requested': False,
                        'result': result,
                        'thread': None,
                    }
                    self._probe_state = 'COMPLETED'

    def _observe_stale_local_orders(
        self,
        state,
        orders,
        trades,
        native,
        *,
        day: str,
        day_held: bool,
        snapshot_complete: bool,
    ) -> tuple[list[str], dict | None]:
        """Isolate stale CALL_RETURNED and unconfirmed UNKNOWN orders per contract and manage probes.

        AUTO_DIAGNOSTIC probes NEVER terminate orders or release risk reservations.
        Only an OPERATOR_RECONCILE probe carrying full provenance can produce absence
        evidence, which is re-verified at commit time inside ``_absent_unknown_orders``.
        """
        if getattr(self, 'owner_mode', None) != 'STANDALONE':
            return [], None
        now_ns = time.monotonic_ns()
        self._reap_timed_out_probe(now_ns)
        first_seen = getattr(self, '_local_order_first_seen', None)
        if first_seen is None:
            first_seen = {}
            self._local_order_first_seen = first_seen
        real_seen = {fact['child_order_id'] for fact in native if fact.get('kind') in {'ORDER', 'TRADE'}}
        main_trade_orders = {
            str(getattr(trade, 'order_id', ''))
            for trade in (trades or {}).values()
            if getattr(trade, 'order_id', None)
        }
        main_real_orders = {
            str(oid) for oid, obj in (orders or {}).items() if not self._is_synthetic_local_order(obj)
        }
        current_td_epoch = self._current_trade_epoch()
        adapter_epoch = getattr(self, 'epoch', None)
        current_gen = int(getattr(self, '_local_probe_generation', 0))
        pending_local = []
        main_evidence_children = set()
        for child_id, order in state.get('orders', {}).items():
            if (
                child_id in real_seen
                or order.get('send_state') not in {'CALL_RETURNED', 'UNKNOWN'}
                or order.get('native_id') is not None
                or order.get('broker_state') not in {None, 'NOT_SEEN'}
                or order.get('filled_qty')
                or execution_resolved(order)
            ):
                continue
            order_day = order.get('native_trading_day') or day
            native_id = self.order_id(child_id)
            if native_id in main_trade_orders or native_id in main_real_orders:
                src = 'MAIN_TRADE' if native_id in main_trade_orders else 'MAIN_ORDER'
                self._record_pending_presence(child_id, native_id, source=src, trading_day=order_day)
                main_evidence_children.add(child_id)
                self._emit_throttled_diag(
                    ('local_order_main_evidence', child_id),
                    'LOCAL_ORDER_MAIN_EVIDENCE_SEEN',
                    contract_id=order['contract_id'],
                    child_order_id=child_id,
                    native_order_id=native_id,
                    reason='MAIN_CONNECTION_TRADE_OR_ORDER_EVIDENCE_PRESENT',
                )
            pending_local.append(child_id)
            entry = first_seen.get(child_id)
            if isinstance(entry, int):
                first_seen[child_id] = {
                    'first_seen_ns': entry,
                    'source_epoch': current_td_epoch,
                    'adapter_epoch': adapter_epoch,
                    'trading_day': order_day,
                }
            elif entry is None:
                init_ns = now_ns
                if order.get('send_state') == 'UNKNOWN':
                    err = order.get('last_dispatch_error') if isinstance(order.get('last_dispatch_error'), dict) else {}
                    raw_ret = err.get('returned_monotonic_ns') or err.get('dispatch_monotonic_ns')
                    if isinstance(raw_ret, str) and raw_ret.isdecimal():
                        init_ns = min(now_ns, int(raw_ret))
                first_seen[child_id] = {
                    'first_seen_ns': init_ns,
                    'source_epoch': current_td_epoch,
                    'adapter_epoch': adapter_epoch,
                    'trading_day': order_day,
                }
        pending_set = set(pending_local)
        for child_id in list(first_seen):
            if child_id not in pending_set:
                first_seen.pop(child_id, None)
        stale_ns = int(self._LOCAL_ORDER_STALE_SECONDS * NS_PER_SECOND)
        timed_out = [
            cid for cid in pending_local
            if (
                state['orders'][cid].get('send_state') == 'UNKNOWN'
                or now_ns - first_seen[cid]['first_seen_ns'] >= stale_ns
            )
        ]
        probe_candidates = [
            cid for cid in timed_out
            if (
                cid not in main_evidence_children
                and not self._is_broker_presence_known(cid, state['orders'][cid])
                and state['orders'][cid].get('native_trading_day') == day
            )
        ]

        probe_lock = self._probe_lock_obj()
        probe_result = None
        reprobe_requested = False
        with probe_lock:
            if getattr(self, '_probe_state', 'IDLE') == 'COMPLETED' and getattr(self, '_probe_task', None) is not None:
                task = self._probe_task
                probe_result = task.get('result')
                reprobe_requested = bool(task.get('reprobe_requested'))
                self._probe_task = None
                self._probe_state = 'IDLE'

        reconcile_evidence = None
        if probe_result is not None:
            is_operator = probe_result.get('mode') == 'OPERATOR_RECONCILE'
            stale_epoch = (
                probe_result.get('generation') != current_gen
                or probe_result.get('source_epoch') != current_td_epoch
                or probe_result.get('adapter_epoch') != adapter_epoch
            )
            if stale_epoch:
                self._emit_throttled_diag(
                    ('local_order_probe', 'stale_epoch'),
                    'LOCAL_ORDER_PROBE_DISCARDED_STALE_EPOCH',
                    task_id=probe_result.get('task_id'),
                    reason='CONNECTION_EPOCH_CHANGED',
                )
                if is_operator:
                    self._last_reconcile_outcome = {
                        'status': 'INVALIDATED_STALE_EPOCH',
                        'task_id': probe_result.get('task_id'),
                        'reason': 'CONNECTION_EPOCH_CHANGED',
                        'at_ns': str(now_ns),
                    }
            elif probe_result.get('error'):
                self._emit_throttled_diag(
                    ('local_order_probe', 'failed'),
                    'LOCAL_ORDER_PROBE_FAILED',
                    stage='operator_reconcile_probe' if is_operator else 'broker_snapshot_probe',
                    task_id=probe_result.get('task_id'),
                    reason=probe_result['error'],
                )
                if is_operator:
                    self._last_reconcile_outcome = {
                        'status': 'FAILED',
                        'task_id': probe_result.get('task_id'),
                        'reason': probe_result['error'],
                        'at_ns': str(now_ns),
                    }
            else:
                order_ids = probe_result.get('order_ids') or frozenset()
                trade_order_ids = probe_result.get('trade_order_ids') or frozenset()
                targets = probe_result.get('target_child_ids') or frozenset()
                started_ns = probe_result.get('started_ns')
                sufficient = (
                    snapshot_complete
                    and not day_held
                    and self._protection_clock_ready()
                    and not bool((self._health or {}).get('reason'))
                    and self._probe_evidence_sufficient(probe_result, expected_day=day)
                )
                absent_candidates = []
                for cid in timed_out:
                    order = state['orders'][cid]
                    native_id = self.order_id(cid)
                    if native_id in order_ids or native_id in trade_order_ids:
                        src = 'PROBE_TRADE' if native_id in trade_order_ids else 'PROBE_ORDER'
                        self._record_pending_presence(
                            cid, native_id, source=src,
                            trading_day=probe_result.get('trading_day') or order.get('native_trading_day') or day,
                        )
                        self._emit_throttled_diag(
                            ('local_order_probe', 'found', cid),
                            'LOCAL_ORDER_PROBE_FOUND_ON_BROKER',
                            contract_id=order['contract_id'],
                            child_order_id=cid,
                            native_order_id=native_id,
                            reason='ORDER_EXISTS_ON_BROKER_AWAITING_PUSH',
                        )
                        continue
                    first_obs_ns = self._order_first_observed_ns(cid, order)
                    if (
                        sufficient
                        and cid in targets
                        and not self._is_broker_presence_known(cid, order)
                        and cid not in main_evidence_children
                        and order.get('native_trading_day') == day
                        and type(started_ns) is int
                        and (first_obs_ns is None or started_ns >= first_obs_ns)
                    ):
                        if is_operator:
                            absent_candidates.append(cid)
                        else:
                            self._emit_throttled_diag(
                                ('local_order_probe', 'absent_evidence', cid),
                                'LOCAL_ORDER_PROBE_ABSENT_EVIDENCE',
                                level=logging.WARNING,
                                contract_id=order['contract_id'],
                                position_id=order.get('position_id'),
                                child_order_id=cid,
                                native_order_id=native_id,
                                authority_effect='NONE',
                                reason='CONTRACT_ISOLATED_AWAITING_RECONCILE',
                            )
                if is_operator:
                    if absent_candidates:
                        reconcile_evidence = {
                            'task_id': probe_result.get('task_id'),
                            'mode': 'OPERATOR_RECONCILE',
                            'generation': probe_result.get('generation'),
                            'source_epoch': probe_result.get('source_epoch'),
                            'adapter_epoch': probe_result.get('adapter_epoch'),
                            'expected_day': day,
                            'probe_trading_day': probe_result.get('trading_day'),
                            'account_key': probe_result.get('account_key'),
                            'started_ns': started_ns,
                            'captured_ns': probe_result.get('captured_ns'),
                            'completed_ns': probe_result.get('completed_ns'),
                            'candidate_child_ids': frozenset(absent_candidates),
                        }
                        self._last_reconcile_outcome = {
                            'status': 'ABSENCE_VERIFIED',
                            'task_id': probe_result.get('task_id'),
                            'child_order_ids': sorted(absent_candidates),
                            'at_ns': str(now_ns),
                        }
                    else:
                        self._last_reconcile_outcome = {
                            'status': 'INSUFFICIENT_EVIDENCE' if not sufficient else 'NOT_RELEASABLE',
                            'task_id': probe_result.get('task_id'),
                            'sufficient': sufficient,
                            'at_ns': str(now_ns),
                        }

        probe_fn = getattr(self, '_broker_snapshot_probe', None)
        if probe_candidates and callable(probe_fn) and snapshot_complete and not day_held:
            if reprobe_requested:
                self._start_or_reuse_probe(
                    probe_fn,
                    mode='OPERATOR_RECONCILE',
                    target_child_ids=probe_candidates,
                    expected_day=day,
                    now_ns=now_ns,
                    current_td_epoch=current_td_epoch,
                    adapter_epoch=adapter_epoch,
                    enforce_cooldown=False,
                )
            elif reconcile_evidence is None:
                self._start_or_reuse_probe(
                    probe_fn,
                    mode='AUTO_DIAGNOSTIC',
                    target_child_ids=probe_candidates,
                    expected_day=day,
                    now_ns=now_ns,
                    current_td_epoch=current_td_epoch,
                    adapter_epoch=adapter_epoch,
                    enforce_cooldown=True,
                )
        return timed_out, reconcile_evidence

    def _classify_reconcile_pending(self, state, *, day: str) -> dict[str, list[str]]:
        pending_map = state.get('sync_pending_by_contract') or {}
        orders_map = state.get('orders') or {}
        live_orders = self.api.get_order(account=self.account) or {}
        live_trades = self.api.get_trade(account=self.account) or {}
        trade_orders = {
            str(getattr(t, 'order_id', '')) for t in live_trades.values() if getattr(t, 'order_id', None)
        }
        real_orders = {
            str(oid) for oid, obj in live_orders.items() if not self._is_synthetic_local_order(obj)
        }
        eligible: list[str] = []
        cross_day: list[str] = []
        present: list[str] = []
        other: list[str] = []
        for children in pending_map.values():
            for child_id in children:
                order = orders_map.get(child_id)
                if order is None or execution_resolved(order):
                    continue
                order_day = order.get('native_trading_day')
                if order_day != day:
                    cross_day.append(child_id)
                    continue
                if self._is_broker_presence_known(child_id, order):
                    present.append(child_id)
                    continue
                if (
                    order.get('send_state') not in {'UNKNOWN', 'CALL_RETURNED'}
                    or order.get('native_id') is not None
                    or order.get('broker_state') not in {None, 'NOT_SEEN'}
                    or order.get('filled_qty')
                ):
                    other.append(child_id)
                    continue
                native_id = self.order_id(child_id)
                if native_id in trade_orders or native_id in real_orders:
                    src = 'MAIN_TRADE' if native_id in trade_orders else 'MAIN_ORDER'
                    self._record_pending_presence(child_id, native_id, source=src, trading_day=order_day)
                    present.append(child_id)
                    continue
                eligible.append(child_id)
        return {
            'eligible': eligible,
            'cross_day': cross_day,
            'present': present,
            'other': other,
        }

    def _handle_standalone_reconcile_pending(self, session, state, *, command, complete_fn):
        """Handle explicit operator RECONCILE non-blockingly via the unified background probe."""
        day = state['trading_day']
        classified = self._classify_reconcile_pending(state, day=day)
        eligible = classified['eligible']
        probe_fn = getattr(self, '_broker_snapshot_probe', None)
        if eligible and callable(probe_fn):
            is_complete = complete_fn() if callable(complete_fn) else bool(complete_fn)
            if not is_complete or not self._protection_clock_ready() or bool((self._health or {}).get('reason')):
                raise TraderError('E_DSV_SYNC', '时钟或柜台快照尚未就绪，暂不能启动独立核对。')
            sample = self._clock_sample()
            windows = [_phase_query(self.calendar, code, sample.now_utc) for code in self.contracts]
            active = [w for w in windows if w['is_trading']]
            if active and any(w['trading_day'] != day for w in active):
                raise TraderError('E_DSV_SYNC', '当前活跃盘段交易日与运行交易日不一致，暂不能启动独立核对。')
            now_ns = time.monotonic_ns()
            status, task_id = self._start_or_reuse_probe(
                probe_fn,
                mode='OPERATOR_RECONCILE',
                target_child_ids=eligible,
                expected_day=day,
                now_ns=now_ns,
                current_td_epoch=self._current_trade_epoch(),
                adapter_epoch=getattr(self, 'epoch', None),
                enforce_cooldown=False,
            )
            if status == 'TIMED_OUT':
                raise TraderError(
                    'E_DSV_SYNC',
                    '上一次独立柜台核对已超时，旧探测线程尚未退出，暂不启动新核对；正常合约继续运行，请稍候重试或重启。',
                )
            if status in {'STARTED', 'PROMOTED', 'IN_FLIGHT'}:
                reason = (
                    'BROKER_RECONCILE_PROBE_STARTED'
                    if status == 'STARTED'
                    else 'BROKER_RECONCILE_PROBE_IN_PROGRESS'
                )
                return {
                    'type': 'COMMAND',
                    'input_id': command.get('id'),
                    'state_after_digest': content_hash(state),
                    'decisions': [{
                        'reason': reason,
                        'probe_task_id': task_id,
                        'target_child_ids': list(eligible),
                        'rule_ids': ['I01', 'I02'],
                    }],
                    'effects': [],
                }
        if classified['cross_day']:
            sample_ids = ','.join(classified['cross_day'][:5])
            raise TraderError(
                'E_DSV_SYNC',
                f'存在跨交易日未结异常委托（{sample_ids}），禁止自动核对释放，请核对柜台历史委托成交与当前持仓后执行跨日人工处置。',
            )
        if classified['present']:
            sample_ids = ','.join(classified['present'][:5])
            raise TraderError(
                'E_DSV_SYNC',
                f'柜台已确认委托存在（{sample_ids}），正等待主连接推送回报，禁止释放占量。',
            )
        return None

    def _verify_reconcile_absent_orders(self, state, *, day: str, complete_fn) -> set[str]:
        """Compatibility helper: return currently eligible same-day probe candidates without blocking."""
        if not callable(getattr(self, '_broker_snapshot_probe', None)):
            return set()
        if not self._protection_clock_ready() or bool((self._health or {}).get('reason')):
            return set()
        if not (complete_fn() if callable(complete_fn) else bool(complete_fn)):
            return set()
        classified = self._classify_reconcile_pending(state, day=day)
        if not classified['eligible']:
            return set()
        # Never block the Owner thread synchronously; require async probe evidence instead.
        with self._probe_lock_obj():
            task = getattr(self, '_probe_task', None)
            probe_result = (
                task.get('result')
                if getattr(self, '_probe_state', 'IDLE') == 'COMPLETED' and isinstance(task, dict)
                else None
            )
        if not isinstance(probe_result, dict):
            return set()
        if (
            probe_result.get('generation') != int(getattr(self, '_local_probe_generation', 0))
            or probe_result.get('source_epoch') != self._current_trade_epoch()
            or probe_result.get('adapter_epoch') != getattr(self, 'epoch', None)
            or not self._probe_evidence_sufficient(probe_result, expected_day=day)
        ):
            return set()
        order_ids = probe_result.get('order_ids') or frozenset()
        trade_order_ids = probe_result.get('trade_order_ids') or frozenset()
        targets = probe_result.get('target_child_ids') or frozenset()
        started_ns = probe_result.get('started_ns')
        verified = set()
        for child_id in classified['eligible']:
            if child_id not in targets or self._is_broker_presence_known(child_id, state['orders'].get(child_id)):
                continue
            native_id = self.order_id(child_id)
            if native_id in order_ids or native_id in trade_order_ids:
                self._record_pending_presence(
                    child_id, native_id,
                    source='PROBE_TRADE' if native_id in trade_order_ids else 'PROBE_ORDER',
                    trading_day=day,
                )
                continue
            first_obs_ns = self._order_first_observed_ns(child_id, state['orders'].get(child_id))
            if type(started_ns) is int and (first_obs_ns is None or started_ns >= first_obs_ns):
                verified.add(child_id)
        return verified

