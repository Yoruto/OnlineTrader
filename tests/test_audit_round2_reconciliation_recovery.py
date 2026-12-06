"""Fault-injection lifecycle tests for second-round audit PR 1, PR 2, and PR 3.

Covers all 12 lifecycle & fault-injection scenarios:
1. SDK creates synthetic local order placeholder then throws -> UNKNOWN without Runtime fault.
2. Cross-trading-day abnormal order -> forbids auto/ordinary release, surfaces manual review,
   and recovers cleanly via controlled operator Scheme A manual resolution (both open-position
   and already-filled broker outcomes).
3. Trade connection reconnect during/after reconcile probe -> invalidates stale absence evidence
   at commit time; bare provenance-less absent sets fail closed.
4. Probe discovers order on broker then process restarts on persistent Journal -> positive
   evidence survives restart and permanently vetoes confirm_absent.
5. Independent SDK login blocks during operator RECONCILE -> non-blocking single-flight,
   healthy contract continues stop-loss without interruption.
6. Scheduled close fires on healthy contract while operator RECONCILE probe is blocked.
7. Operator RECONCILE during night-session rollover and untrusted clock uses dynamic
   trading_day resolution and day_held protection consistently.
8. Historical cancel risk refusal does not block auto-retry after manual cancel succeeds;
   fail-closed cancel feedback fallback returns UNKNOWN; local market-phase refusal does
   not trigger 5s cooldown or reset retry timer; monotonic clock resists UTC jumps.
9. Late broker ack or presence after negative reconciliation triggers explicit E_DSV_NATIVE_FACT
   conflict (classified PERSISTENT_DISARM).
10. All configured contracts simultaneously isolated -> account not reported READY/synchronized,
    recovery_required=True and maintenance blocked.
11. Partial fill followed by lost remaining order -> preserves exact owned qty and remaining
    reservation, forbids negative reconciliation, and settles accurately on late fill.
12. Background probe exception, timeout abandonment, and owner.close() never permanently
    occupy the single-flight probe slot or leak stale results.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.contracts.codec import payload_hash
from online_trader.contracts.validation import validate_message
from online_trader.desktop.workbench_ui.home_attention import attention_summary
from online_trader.dsv_runtime.controller import CancelNotAttempted, cross_day_unresolved_orders, terminal
from online_trader.dsv_runtime.order_risk import execution_resolved
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_runtime.standalone_owner import (
    StandaloneDsvOwner,
    _classify_cancel_outcome,
    _summarize_cancel_command_reason,
)
from online_trader.dsv_runtime.standalone_projection import projection_batch, workbench_view
from online_trader.errors import TraderError
from online_trader.runtime.maintenance_policy import evaluate_responsibility
from online_trader.runtime.owner_tick import classify_owner_tick_error
from online_trader.runtime.startup_metadata import SDK_VERSION
from online_trader.scheduling.calendar import TradingCalendar
from online_trader.scheduling.clock import ClockSample, utc_text


CONTRACT_A = 'DCE.p2701'
CONTRACT_B = 'DCE.m2701'
DAY_1 = '2026-11-13'
DAY_2 = '2026-11-16'
BEIJING = timezone(timedelta(hours=8))


class _FaultClock:
    def __init__(self, utc: str, monotonic_ms: int = 10_000, *, protection_ready: bool = True):
        self.utc = datetime.fromisoformat(utc)
        self.monotonic_ms = monotonic_ms
        self._protection_ready = protection_ready
        self._epoch = 'a' * 32

    def capture(self) -> ClockSample:
        return ClockSample(utc_text(self.utc), str(self.monotonic_ms * 1_000_000), self._epoch)

    def protection_ready(self) -> bool:
        return self._protection_ready

    def entry_ready(self) -> bool:
        return self._protection_ready

    def set_protection_ready(self, ready: bool) -> None:
        self._protection_ready = bool(ready)

    def advance(self, milliseconds: int) -> None:
        self.utc += timedelta(milliseconds=milliseconds)
        self.monotonic_ms += milliseconds

    def advance_to(self, iso_utc: str) -> None:
        target = datetime.fromisoformat(iso_utc)
        delta_ms = int((target - self.utc).total_seconds() * 1000)
        self.utc = target
        self.monotonic_ms += max(1, delta_ms)

    def jump_utc_only(self, seconds: int) -> None:
        self.utc += timedelta(seconds=seconds)


class _FaultSdkDouble:
    """SDK double with realistic insert_order fault injection (synthetic local order + raise)."""

    def __init__(self, contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B)):
        self.quotes = {}
        self.klines = {}
        self.positions = {}
        for cid in contracts:
            self.quotes[cid] = SimpleNamespace(
                datetime='',
                expired=False,
                last_price=1055.0,
                highest=1088.0,
                lowest=1020.0,
                bid_price1=1054.0,
                ask_price1=1055.0,
                price_tick=1.0,
                lower_limit=900.0,
                upper_limit=1200.0,
                volume_multiple=10,
                margin=1000,
            )
            self.klines[cid] = SimpleNamespace(iloc=[{'datetime': 0}])
            self.positions[cid] = SimpleNamespace(
                pos_long=0,
                pos_long_today=0,
                pos_long_his=0,
                pos_short=0,
                pos_short_today=0,
                pos_short_his=0,
                margin=0,
            )
        self.funds = SimpleNamespace(
            available=500000,
            balance=500000,
            margin=0,
            frozen_margin=0,
            risk_ratio=0,
        )
        self.orders: dict[str, SimpleNamespace] = {}
        self.trades: dict[str, SimpleNamespace] = {}
        self.calls: list[tuple] = []
        self.cancel_calls: list[str] = []
        self.insert_fault_hook = None
        self.cancel_fault_hook = None

    def update_quote(
        self,
        contract_id: str,
        iso_utc: str,
        *,
        last: float | None = None,
        lowest: float | None = None,
        highest: float | None = None,
    ) -> None:
        q = self.quotes[contract_id]
        dt = datetime.fromisoformat(iso_utc)
        q.datetime = dt.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M:%S.%f')
        if last is not None:
            q.last_price = last
            q.ask_price1 = last
            q.bid_price1 = last - q.price_tick
        if lowest is not None:
            q.lowest = lowest
        if highest is not None:
            q.highest = highest
        self.klines[contract_id].iloc[0]['datetime'] = int(dt.timestamp()) // 60 * 60 * 10**9

    def wait_update(self, deadline=None):
        return True

    def get_quote(self, code):
        return self.quotes[code]

    def get_kline_serial(self, code, _seconds, data_length=500):
        return self.klines[code]

    def get_position(self, code=None, account=None):
        if code is None:
            return dict(self.positions)
        return self.positions[code]

    def get_account(self, account=None):
        return self.funds

    def get_order(self, account=None):
        return self.orders

    def get_trade(self, account=None):
        return self.trades

    def insert_order(self, *, symbol, direction, offset, volume, limit_price, order_id, account=None, **_kw):
        self.calls.append((symbol, direction, offset, volume, limit_price, order_id))
        exchange, instrument = symbol.split('.', 1)
        self.orders[order_id] = SimpleNamespace(
            order_id=order_id,
            exchange_id=exchange,
            instrument_id=instrument,
            direction=direction,
            offset=offset,
            volume_orign=volume,
            volume_left=volume,
            limit_price=float(limit_price),
            status='ALIVE',
            is_error=False,
            insert_date_time=0,
            _this_session=True,
            exchange_order_id='',
            last_msg='',
        )
        if callable(self.insert_fault_hook):
            self.insert_fault_hook(symbol=symbol, offset=offset, order_id=order_id, order_obj=self.orders[order_id])
        return self.orders[order_id]

    def cancel_order(self, order_id, account=None):
        self.cancel_calls.append(order_id)
        if callable(self.cancel_fault_hook):
            return self.cancel_fault_hook(order_id)
        return self.orders.get(order_id)


def _profile(contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B), *, close_before_seconds: int = 30) -> DsvProfile:
    settings = load_confirmed_baseline()[0].to_settings()
    settings['trade'].update(
        {
            'continuation_entry': False,
            'no_chase_after_act': False,
            'passive_entry_first': False,
            'max_quote_age_seconds': 60,
            'entry_confirm_timeout': 120,
            'stale_force_close_seconds': 0,
            'close_before_seconds': close_before_seconds,
            'no_open_after_open': False,
            'participate_auction': True,
        }
    )
    template = dict(settings['symbols'][0])
    symbols = []
    for cid in contracts:
        row = dict(template)
        row.update(
            {
                'name': cid,
                'code': cid,
                'order_volume': 5,
                'open_offset': 40,
                'stop_offset': 10,
                'profit_offset': 20,
            }
        )
        symbols.append(row)
    settings['symbols'] = symbols
    return DsvProfile.from_settings(settings)


def _calendar(
    contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B),
    *,
    force_close_at_end: bool = False,
    with_night_rollover: bool = False,
) -> TradingCalendar:
    sessions = [
        {
            'session_id': f'day-{DAY_1}',
            'trading_day': DAY_1,
            'open_utc': f'{DAY_1}T01:00:00Z',
            'close_utc': f'{DAY_1}T07:00:00Z',
            'is_opening_session': True,
            'force_close_at_end': force_close_at_end,
        },
    ]
    if with_night_rollover:
        sessions.append(
            {
                'session_id': f'night-{DAY_2}',
                'trading_day': DAY_2,
                'open_utc': f'{DAY_1}T13:00:00Z',
                'close_utc': f'{DAY_1}T15:00:00Z',
                'is_opening_session': True,
                'force_close_at_end': False,
            }
        )
    sessions.append(
        {
            'session_id': f'day-{DAY_2}',
            'trading_day': DAY_2,
            'open_utc': f'{DAY_2}T01:00:00Z',
            'close_utc': f'{DAY_2}T07:00:00Z',
            'is_opening_session': not with_night_rollover,
            'force_close_at_end': force_close_at_end,
        }
    )
    return TradingCalendar.from_record(
        {
            'schema_version': 'TRADING_CALENDAR/1',
            'calendar_id': 'audit-round2',
            'calendar_version': '1',
            'complete': True,
            'coverage_from_utc': f'{DAY_1}T00:00:00Z',
            'coverage_to_utc': f'{DAY_2}T10:00:00Z',
            'contracts': [{'contract_id': cid, 'sessions': sessions} for cid in contracts],
        }
    )


class TestAuditRound2LifecycleAndFaultInjection(unittest.TestCase):
    def _make_env(
        self,
        *,
        contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B),
        broker_snapshot_probe=None,
        force_close_at_end: bool = False,
        with_night_rollover: bool = False,
        account_key: str = 'DEV:audit-round2',
    ):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / 'journal.sqlite'
        clock = _FaultClock(f'{DAY_1}T01:10:00+00:00')
        api = _FaultSdkDouble(contracts)
        for cid in contracts:
            api.update_quote(cid, clock.utc.isoformat(), last=1055.0, lowest=1020.0, highest=1088.0)
        profile = _profile(contracts)
        calendar = _calendar(
            contracts,
            force_close_at_end=force_close_at_end,
            with_night_rollover=with_night_rollover,
        )
        adapter = DsvSdkAdapter(
            api,
            SimpleNamespace(name='offline-acct'),
            account_key=account_key,
            profile=profile,
            calendar=calendar,
            sdk_version=SDK_VERSION,
            clock=clock,
            owner_mode='STANDALONE',
            broker_snapshot_probe=broker_snapshot_probe,
        )
        self.addCleanup(adapter.close)
        session = DsvSession(
            db_path,
            account_key=account_key,
            provider='OFFLINE',
            trading_day=DAY_1,
            profile=profile,
            port=adapter,
        )
        self.addCleanup(session.close)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        adapter.command(session, {'id': 'cmd-start', 'action': 'START'})
        return db_path, clock, api, adapter, session, profile, calendar

    @staticmethod
    def _fast_forward(clock: _FaultClock, adapter: DsvSdkAdapter, iso_utc: str) -> None:
        """Advance simulated time cleanly without injecting an artificial OWNER_SCHEDULING_GAP."""
        target = datetime.fromisoformat(iso_utc)
        pre_iso = (target - timedelta(seconds=1)).isoformat()
        clock.advance_to(pre_iso)
        adapter._continuity.previous = clock.capture()
        adapter._continuity.continuous_samples = 2
        clock.advance(1_000)

    def _fill_order(
        self,
        api: _FaultSdkDouble,
        clock: _FaultClock,
        oid: str,
        *,
        contract_id: str,
        qty: int,
        price: float,
        offset: str,
        direction: str,
        finish: bool = True,
        trade_suffix: str = '1',
    ) -> None:
        now_ns = int(clock.utc.timestamp()) * 10**9
        order_obj = api.orders[oid]
        if not order_obj.insert_date_time:
            order_obj.insert_date_time = now_ns
        order_obj.exchange_order_id = f'ex-{oid}'
        order_obj.volume_left = max(0, order_obj.volume_left - qty)
        order_obj.status = 'FINISHED' if (finish or order_obj.volume_left == 0) else 'ALIVE'
        exchange, instrument = contract_id.split('.', 1)
        api.trades[f'tr-{oid}-{trade_suffix}'] = SimpleNamespace(
            trade_id=f'tr-{oid}-{trade_suffix}',
            order_id=oid,
            exchange_id=exchange,
            instrument_id=instrument,
            direction=direction,
            offset=offset,
            price=float(price),
            volume=qty,
            trade_date_time=now_ns + 1_000_000,
        )
        pos = api.positions[contract_id]
        if offset == 'OPEN':
            if direction == 'BUY':
                pos.pos_long += qty
                pos.pos_long_today += qty
            else:
                pos.pos_short += qty
                pos.pos_short_today += qty
        else:
            if direction == 'SELL':
                pos.pos_long = max(0, pos.pos_long - qty)
                pos.pos_long_today = max(0, pos.pos_long_today - qty)
            else:
                pos.pos_short = max(0, pos.pos_short - qty)
                pos.pos_short_today = max(0, pos.pos_short_today - qty)

    def _open_and_fill(self, clock, api, adapter, session, contract_id: str, *, day: str = DAY_1) -> str:
        clock.advance(1_000)
        for cid in adapter.contracts:
            if cid == contract_id:
                api.update_quote(cid, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
            else:
                api.update_quote(cid, clock.utc.isoformat())
        receipt = adapter.step(session, trading_day=day, complete=True, force_full_round=True)
        send_effects = [e for e in receipt['effects'] if e['kind'] == 'SEND' and e['contract_id'] == contract_id]
        self.assertEqual(len(send_effects), 1)
        child_id = send_effects[0]['child_order_id']
        oid = adapter.order_id(child_id)
        self._fill_order(
            api,
            clock,
            oid,
            contract_id=contract_id,
            qty=5,
            price=1061.0,
            offset='OPEN',
            direction='BUY',
        )
        clock.advance(1_000)
        for cid in adapter.contracts:
            api.update_quote(cid, clock.utc.isoformat())
        adapter.step(session, trading_day=day, complete=True, force_full_round=True)
        self.assertEqual(session.snapshot()['symbols'][contract_id]['position']['owned'], 5)
        return child_id

    @staticmethod
    def _wait_probe_idle(adapter: DsvSdkAdapter, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while adapter.probe_status_summary()['in_flight'] and time.monotonic() < deadline:
            time.sleep(0.005)

    def test_01_unknown_with_sdk_synthetic_local_order_isolates_without_runtime_fault(self):
        """Scenario 1: insert_order creates local placeholder then raises -> no E_DSV_SDK_FACT, no dup send."""
        probe_box = {'empty': True}
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(
            broker_snapshot_probe=lambda: {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-round2',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            },
        )
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)

        # Inject realistic SDK fault: local synthetic order created BEFORE RuntimeError escapes.
        faulted = {'fired': False}

        def fail_close_after_local_placeholder(*, symbol, offset, order_id, order_obj):
            if symbol == CONTRACT_A and offset != 'OPEN' and not faulted['fired']:
                faulted['fired'] = True
                raise RuntimeError('connection write interrupted after local placeholder creation')

        api.insert_fault_hook = fail_close_after_local_placeholder

        # Trigger stop-loss on CONTRACT_A -> close order becomes UNKNOWN with live synthetic local placeholder!
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        receipt = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_effects = [e for e in receipt['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A]
        self.assertEqual(len(close_effects), 1)
        close_child = close_effects[0]['child_order_id']
        close_oid = adapter.order_id(close_child)
        self.assertIn(close_oid, api.orders)
        self.assertEqual(api.orders[close_oid].insert_date_time, 0)
        self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'UNKNOWN')

        # Next step MUST NOT raise E_DSV_SDK_FACT! Must isolate CONTRACT_A only and emit ZERO duplicates.
        # Reset _last_pump_ns so one-time lazy import of tqsdk inside _sdk_send_refused_before_queue
        # does not look like a live Owner scheduling stall in market_health.
        adapter._last_pump_ns = time.monotonic_ns()
        calls_before = len(api.calls)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1048.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        step_rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        snap = session.snapshot()
        self.assertEqual(snap['orders'][close_child]['send_state'], 'UNKNOWN')
        self.assertEqual(snap['orders'][close_child]['local_order_id'], close_oid)
        self.assertEqual((snap.get('sync_pending_by_contract') or {}).get(CONTRACT_A), [close_child])
        self.assertNotIn(CONTRACT_B, snap.get('sync_pending_by_contract') or {})
        # No duplicate close for CONTRACT_A, while healthy CONTRACT_B still opens normally!
        a_new = [c for c in api.calls[calls_before:] if c[0] == CONTRACT_A]
        b_new = [c for c in api.calls[calls_before:] if c[0] == CONTRACT_B]
        self.assertEqual(a_new, [])
        self.assertEqual(len(b_new), 1)
        self.assertEqual(len([e for e in step_rec['effects'] if e['contract_id'] == CONTRACT_B]), 1)

        # Operator RECONCILE via independent broker absence probe cleanly recovers the UNKNOWN placeholder!
        self._wait_probe_idle(adapter)
        rec_start = adapter.command(session, {'id': 'cmd-rec-unk', 'action': 'RECONCILE'})
        self.assertIn(
            rec_start['decisions'][0]['reason'],
            {'BROKER_RECONCILE_PROBE_STARTED', 'BROKER_RECONCILE_PROBE_IN_PROGRESS'},
        )
        self._wait_probe_idle(adapter)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1048.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        snap_after = session.snapshot()
        self.assertEqual(snap_after['orders'][close_child]['send_state'], 'DEFINITELY_NOT_SENT')
        self.assertTrue(terminal(snap_after['orders'][close_child]))
        self.assertNotIn(CONTRACT_A, snap_after.get('sync_pending_by_contract') or {})
        # Replacement 5-lot close order was safely emitted for CONTRACT_A!
        a_closes = [
            o for o in snap_after['orders'].values() if o['contract_id'] == CONTRACT_A and o['effect'] == 'REDUCE'
        ]
        self.assertEqual(len(a_closes), 2)
        self.assertTrue(probe_box['empty'])

    def test_02_cross_day_abnormal_order_forbids_auto_release_and_recovers_via_scheme_a(self):
        """Scenario 2: Cross-day UNKNOWN blocks auto/normal RECONCILE, recovers via explicit Scheme A manual resolution."""
        for broker_filled_yesterday in (False, True):
            with self.subTest(broker_filled_yesterday=broker_filled_yesterday):
                acct_key = f'DEV:audit-round2-cross-{int(broker_filled_yesterday)}'
                _db, clock, api, adapter, session, profile, _cal = self._make_env(
                    account_key=acct_key,
                    broker_snapshot_probe=lambda _acct=acct_key: {
                        'order_ids': frozenset(),
                        'trade_order_ids': frozenset(),
                        'trading_day': DAY_2,
                        'account_key': _acct,
                        'complete': True,
                        'captured_ns': time.monotonic_ns(),
                    },
                )
                self._open_and_fill(clock, api, adapter, session, CONTRACT_A)

                # Fail close order on DAY_1 -> UNKNOWN with 5-lot reservation.
                def fail_once(*, symbol, offset, **_kw):
                    if symbol == CONTRACT_A and offset != 'OPEN':
                        raise RuntimeError('timeout sending close on day 1')

                api.insert_fault_hook = fail_once
                clock.advance(1_000)
                api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
                api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
                rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
                close_child = [
                    e['child_order_id']
                    for e in rec['effects']
                    if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
                ][0]
                api.insert_fault_hook = None

                # Roll to DAY_2: broker daily order/trade books reset!
                api.orders.clear()
                api.trades.clear()
                if broker_filled_yesterday:
                    api.positions[CONTRACT_A].pos_long = 0
                    api.positions[CONTRACT_A].pos_long_today = 0
                    api.positions[CONTRACT_A].pos_long_his = 0
                else:
                    api.positions[CONTRACT_A].pos_long = 5
                    api.positions[CONTRACT_A].pos_long_today = 0
                    api.positions[CONTRACT_A].pos_long_his = 5

                self._fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
                api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0, lowest=1020.0, highest=1061.0)
                api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0, lowest=1020.0, highest=1088.0)
                adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

                snap_day2 = session.snapshot()
                self.assertEqual(snap_day2['trading_day'], DAY_2)
                self.assertFalse(terminal(snap_day2['orders'][close_child]))
                self.assertEqual((snap_day2.get('sync_pending_by_contract') or {}).get(CONTRACT_A), [close_child])
                self.assertEqual(len(cross_day_unresolved_orders(snap_day2)), 1)

                # Ordinary RECONCILE MUST refuse cross-day release!
                with self.assertRaises(TraderError) as ctx:
                    adapter.command(session, {'id': 'cmd-rec-cross-day', 'action': 'RECONCILE'})
                self.assertEqual(ctx.exception.code, 'E_DSV_SYNC')
                self.assertIn('跨交易日', str(ctx.exception))

                # Workbench projection & HomeAttention explicitly direct user to cross-day manual resolution.
                snap_for_view = dict(snap_day2)
                snap_for_view['scope'] = dict(snap_day2['scope'], runtime_boot_id='boot-cross-day')
                view = workbench_view(
                    snap_for_view,
                    profile=profile,
                    configuration_revision='1',
                    projection_inputs={
                        'profile_hash': profile.content_hash,
                        'calendar_hash': adapter.calendar.content_hash,
                        'broker_connected': True,
                        'adapter_synchronized': True,
                        'clock_health': None,
                        'market_health': None,
                        'reconciliation_probe': adapter.probe_status_summary(),
                        'schedule_display': None,
                        'dispatch_market': {
                            CONTRACT_A: {'long_qty': api.positions[CONTRACT_A].pos_long, 'short_qty': 0},
                            CONTRACT_B: {'long_qty': 0, 'short_qty': 0},
                        },
                        'unconfigured_dispatch_market': {},
                        'market_details': {},
                        'minute_bars': {},
                    },
                )
                self.assertTrue(any(b['reason_code'] == 'CROSS_DAY_MANUAL_REVIEW_REQUIRED' for b in view['blocks']))
                self.assertEqual(len(view['connection']['cross_day_manual_review']), 1)
                banner = attention_summary(
                    view,
                    (),
                    stale=False,
                    truncated=False,
                    issue='',
                    owner_lifecycle={},
                    snapshot_age=0,
                )
                self.assertIsNotNone(banner)
                self.assertIn('跨交易日', banner['title'])
                self.assertFalse(banner['reconcile'])

                # IPC schema validation & StandaloneDsvOwner Scheme A command execution!
                boot_id = 'boot-cross-day'
                session._scope['runtime_boot_id'] = boot_id
                binding = SimpleNamespace(boot_id=boot_id, account_key=acct_key)
                conn = SimpleNamespace(broker_connected=True, read_only=False, complete=lambda: True)
                owner = StandaloneDsvOwner(session, adapter, conn, profile, binding, configuration_revision='1')

                # Mismatched expected_order_days MUST fail closed.
                with self.assertRaises(TraderError):
                    adapter.command(
                        session,
                        {
                            'id': 'cmd-bad-day-resolve',
                            'action': 'RESOLVE_CROSS_DAY_ORDERS',
                            'child_order_ids': [close_child],
                            'expected_order_days': {close_child: DAY_2},
                            'operator_confirmed': True,
                        },
                    )

                if not broker_filled_yesterday:
                    # Active resting broker order on the affected contract MUST forbid manual cross-day resolution!
                    exchange_a, inst_a = CONTRACT_A.split('.', 1)
                    api.orders['live-active-day2'] = SimpleNamespace(
                        order_id='live-active-day2',
                        exchange_id=exchange_a,
                        instrument_id=inst_a,
                        direction='SELL',
                        offset='CLOSETODAY',
                        volume_orign=1,
                        volume_left=1,
                        limit_price=1045.0,
                        status='ALIVE',
                        is_error=False,
                        last_msg='',
                        insert_date_time=int(clock.utc.timestamp()) * 10**9,
                        exchange_order_id='ex-live-active-day2',
                        _this_session=False,
                    )
                    with self.assertRaises(TraderError) as active_ctx:
                        adapter.command(
                            session,
                            {
                                'id': 'cmd-active-order-resolve',
                                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                                'child_order_ids': [close_child],
                                'expected_order_days': {close_child: DAY_1},
                                'operator_confirmed': True,
                            },
                        )
                    self.assertEqual(active_ctx.exception.code, 'E_DSV_SYNC')
                    api.orders.pop('live-active-day2', None)

                ctx_id = owner.contexts.issue(
                    'peer-1',
                    'OPERATOR_COMMAND',
                    'REQUEST_RECONCILIATION',
                    acct_key,
                    revisions=owner.revisions,
                    kernel_epoch=str(owner.kernel_epoch),
                )['context_id']
                msg = {
                    'protocol_version': '1.0',
                    'type': 'OperatorCommand',
                    'message_id': 'msg-cross-day-1',
                    'connection_id': 'conn-1',
                    'correlation_id': None,
                    'account_key': acct_key,
                    'kernel_boot_id': boot_id,
                    'sent_at_utc': f'{DAY_2}T01:10:05Z',
                    'body': {
                        'command_id': 'cmd-resolve-day1-close',
                        'context_id': ctx_id,
                        'operation': 'REQUEST_RECONCILIATION',
                        'scope': {'scope_type': 'ACCOUNT', 'scope_ids': []},
                        'parameters': {
                            'requested_scope': 'FULL_ACCOUNT',
                            'position_cycle_id': None,
                            'cross_day_manual_resolve': {
                                'child_order_ids': [close_child],
                                'expected_order_days': {close_child: DAY_1},
                                'operator_confirmed': True,
                                'resolution_note': 'verified broker statement on day 2',
                            },
                        },
                        'expected_revisions': owner.revisions,
                        'kernel_epoch': str(owner.kernel_epoch),
                        'payload_hash': '0' * 64,
                    },
                }
                msg['body']['payload_hash'] = payload_hash(msg)
                validate_message(msg)

                clock.advance(1_000)
                api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0)
                api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
                if broker_filled_yesterday:
                    # Restricted recovery FORBIDS rewriting derived position['owned'] when broker disagrees!
                    with self.assertRaises(TraderError) as owner_ctx:
                        owner.execute_command(msg, 'peer-1').result(timeout=5.0)
                    self.assertEqual(owner_ctx.exception.code, 'E_DSV_OWNERSHIP')
                    snap_refused = session.snapshot()
                    self.assertEqual(snap_refused['symbols'][CONTRACT_A]['position']['owned'], 5)
                    self.assertFalse(terminal(snap_refused['orders'][close_child]))
                    self.assertEqual((snap_refused.get('sync_pending_by_contract') or {}).get(CONTRACT_A), [close_child])
                else:
                    cmd_receipt = owner.execute_command(msg, 'peer-1').result(timeout=5.0)
                    self.assertEqual(cmd_receipt['status'], 'SUCCEEDED')
                    self.assertIn('跨交易日异常委托已完成人工核对结案', cmd_receipt['reason'])

                    snap_resolved = session.snapshot()
                    # Must stay DISARMED, never forge DEFINITELY_NOT_SENT, preserve exact lot ledger (owned=5).
                    self.assertFalse(snap_resolved['running'])
                    self.assertEqual(snap_resolved['orders'][close_child]['send_state'], 'UNKNOWN')
                    self.assertFalse(terminal(snap_resolved['orders'][close_child]))
                    self.assertTrue(execution_resolved(snap_resolved['orders'][close_child]))
                    self.assertFalse(snap_resolved.get('sync_pending_by_contract'))
                    self.assertTrue(snap_resolved['synchronized'])
                    self.assertEqual(snap_resolved['symbols'][CONTRACT_A]['position']['owned'], 5)

                    # No new OPEN order may be emitted on DAY_2 while entry_authority stays DISARMED.
                    day2_opens = [
                        o
                        for o in snap_resolved['orders'].values()
                        if o['effect'] == 'OPEN' and o['native_trading_day'] == DAY_2
                    ]
                    self.assertEqual(day2_opens, [])

                    # Existing live position's protective exit immediately unblocks and emits 5-lot close on DAY_2!
                    day2_closes = [
                        o
                        for o in snap_resolved['orders'].values()
                        if o['contract_id'] == CONTRACT_A
                        and o['effect'] == 'REDUCE'
                        and o['native_trading_day'] == DAY_2
                    ]
                    self.assertEqual(len(day2_closes), 1)
                    self.assertEqual(day2_closes[0]['original_qty'], 5)

                    # Filling the Day 2 protective exit cleanly reduces lots and settles with ZERO ledger conflict!
                    day2_close_oid = adapter.order_id(day2_closes[0]['child_order_id'])
                    api.positions[CONTRACT_A].pos_long_his = 0
                    self._fill_order(
                        api,
                        clock,
                        day2_close_oid,
                        contract_id=CONTRACT_A,
                        qty=5,
                        price=1045.0,
                        offset='CLOSE',
                        direction='SELL',
                    )
                    clock.advance(1_000)
                    api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0)
                    api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
                    adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
                    snap_after_close = session.snapshot()
                    self.assertFalse(snap_after_close['symbols'][CONTRACT_A].get('native_conflicts'))
                    clock.advance(6_000)
                    api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0)
                    api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
                    adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
                    self.assertIsNone(session.snapshot()['symbols'][CONTRACT_A]['position'])

    def test_02b_cross_day_manual_resolution_forbids_broker_presence_and_yields_to_late_facts(self):
        """Full-chain Adapter->Runner->Journal test: broker presence veto, late trade-only, cancel restore, excess cancel."""
        # Part A: Broker presence veto + late TRADE-ONLY (no ORDER image in api.orders!) via DsvSdkAdapter.step().
        acct_key = 'DEV:audit-round2-cross-late-trade'
        _db, clock, api, adapter, session, _profile, _cal = self._make_env(account_key=acct_key)
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)

        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('timeout sending close on day 1'))
            if symbol == CONTRACT_A and offset != 'OPEN'
            else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child = [
            e['child_order_id'] for e in rec['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        close_oid = adapter.order_id(close_child)
        close_offset = session.snapshot()['orders'][close_child]['native_offset']
        api.insert_fault_hook = None

        day1_trade_ns = int(clock.utc.timestamp()) * 10**9 + 1_000_000

        # Roll to DAY_2 with matching broker position (5 long his), empty broker order/trade books.
        api.orders.clear()
        api.trades.clear()
        api.positions[CONTRACT_A].pos_long = 5
        api.positions[CONTRACT_A].pos_long_today = 0
        api.positions[CONTRACT_A].pos_long_his = 5
        self._fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0, lowest=1020.0, highest=1088.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        # If broker_presence_observed is recorded, manual cross-day resolution MUST fail closed!
        state_copy = session.snapshot()
        state_copy['orders'][close_child]['broker_presence_observed'] = {
            'native_order_id': close_oid,
            'source': 'PROBE_ORDER',
            'sources': ['PROBE_ORDER'],
        }
        with self.assertRaises(TraderError) as pres_ctx:
            session._controller.resolve_cross_day_manual(
                state_copy,
                child_order_ids=[close_child],
                expected_order_days={close_child: DAY_1},
                operator_confirmed=True,
                command_id='cmd-forbidden-presence',
                broker_positions_by_contract={CONTRACT_A: {'long_qty': 5, 'short_qty': 0, 'position_known': True}},
            )
        self.assertEqual(pres_ctx.exception.code, 'E_DSV_SYNC')

        # Valid restricted cross-day resolution via adapter.command() -> emits Day 2 replacement close (5 lots).
        adapter.command(
            session,
            {
                'id': 'cmd-resolve-then-late-fact',
                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                'child_order_ids': [close_child],
                'expected_order_days': {close_child: DAY_1},
                'operator_confirmed': True,
            },
        )
        snap_res = session.snapshot()
        self.assertFalse(terminal(snap_res['orders'][close_child]))
        self.assertTrue(execution_resolved(snap_res['orders'][close_child]))
        day2_closes = [
            o for o in snap_res['orders'].values()
            if o['contract_id'] == CONTRACT_A and o['effect'] == 'REDUCE' and o['native_trading_day'] == DAY_2
        ]
        self.assertEqual(len(day2_closes), 1)
        day2_close_child = day2_closes[0]['child_order_id']
        day2_close_oid = adapter.order_id(day2_close_child)
        # Acknowledge Day 2 replacement close as ALIVE (native order accepted on broker).
        api.orders[day2_close_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[day2_close_oid].exchange_order_id = f'ex-{day2_close_oid}'
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        # Late TRADE-ONLY (NO ORDER object in api.orders!) arrives for Day 1 close_child via DsvSdkAdapter.step()!
        exchange_a, inst_a = CONTRACT_A.split('.', 1)
        api.trades['tr-late-trade-only-1'] = SimpleNamespace(
            trade_id='tr-late-trade-only-1',
            order_id=close_oid,
            exchange_id=exchange_a,
            instrument_id=inst_a,
            direction='SELL',
            offset=close_offset,
            price=1050.0,
            volume=2,
            trade_date_time=day1_trade_ns,
        )
        api.positions[CONTRACT_A].pos_long = 3
        api.positions[CONTRACT_A].pos_long_his = 3
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        snap_after_trade = session.snapshot()
        order_after_trade = snap_after_trade['orders'][close_child]
        self.assertEqual(order_after_trade['send_state'], 'NATIVE_SEEN')
        self.assertEqual(order_after_trade['filled_qty'], 2)
        self.assertFalse(terminal(order_after_trade))
        self.assertFalse(execution_resolved(order_after_trade))
        self.assertTrue(order_after_trade['cross_day_manual_resolution']['superseded_by_native'])
        self.assertEqual(snap_after_trade['symbols'][CONTRACT_A]['position']['owned'], 3)
        # Excess pending close (Day 1 remaining 3 + Day 2 5 = 8 > 3 owned) MUST trigger cancel on Day 2 close!
        self.assertIn(day2_close_oid, api.cancel_calls)

        # Part B: Revived cross-day ALIVE order restores prior cancel_status (never stuck at NOT_NEEDED) AND cancels excess!
        acct_key_b = 'DEV:audit-round2-cross-cancel-restore'
        _db_b, clock_b, api_b, adapter_b, session_b, _prof_b, _cal_b = self._make_env(account_key=acct_key_b)
        self._open_and_fill(clock_b, api_b, adapter_b, session_b, CONTRACT_A)
        # Trigger stale CALL_RETURNED close on DAY_1 (no insert_date_time yet).
        clock_b.advance(1_000)
        api_b.update_quote(CONTRACT_A, clock_b.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api_b.update_quote(CONTRACT_B, clock_b.utc.isoformat(), last=1055.0)
        rec_b = adapter_b.step(session_b, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child_b = [
            e['child_order_id'] for e in rec_b['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        close_oid_b = adapter_b.order_id(close_child_b)
        day1_order_ns_b = int(clock_b.utc.timestamp()) * 10**9
        # Simulate prior cancel attempt (CALL_RETURNED) on Day 1 before day rollover.
        session_b._state['orders'][close_child_b]['cancel_status'] = 'CALL_RETURNED'
        session_b._state['orders'][close_child_b]['cancel_attempt'] = 1
        session_b._state['orders'][close_child_b]['cancel_seq'] = 1
        session_b._journal.save(session_b._state)

        api_b.orders.clear()
        api_b.trades.clear()
        api_b.positions[CONTRACT_A].pos_long = 5
        api_b.positions[CONTRACT_A].pos_long_today = 0
        api_b.positions[CONTRACT_A].pos_long_his = 5
        self._fast_forward(clock_b, adapter_b, f'{DAY_2}T01:10:00+00:00')
        api_b.update_quote(CONTRACT_A, clock_b.utc.isoformat(), last=1045.0, lowest=1020.0, highest=1061.0)
        api_b.update_quote(CONTRACT_B, clock_b.utc.isoformat(), last=1055.0, lowest=1020.0, highest=1088.0)
        adapter_b.step(session_b, trading_day=DAY_2, complete=True, force_full_round=True)

        # Manual resolve sets cancel_status='NOT_NEEDED' and saves prior_cancel_status='CALL_RETURNED'.
        adapter_b.command(
            session_b,
            {
                'id': 'cmd-resolve-restore-cancel',
                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                'child_order_ids': [close_child_b],
                'expected_order_days': {close_child_b: DAY_1},
                'operator_confirmed': True,
            },
        )
        snap_b_res = session_b.snapshot()
        self.assertEqual(snap_b_res['orders'][close_child_b]['cancel_status'], 'NOT_NEEDED')
        self.assertEqual(
            snap_b_res['orders'][close_child_b]['cross_day_manual_resolution']['prior_cancel_status'],
            'CALL_RETURNED',
        )
        day2_close_b = [
            o for o in snap_b_res['orders'].values()
            if o['contract_id'] == CONTRACT_A and o['effect'] == 'REDUCE' and o['native_trading_day'] == DAY_2
        ][0]
        day2_oid_b = adapter_b.order_id(day2_close_b['child_order_id'])
        api_b.orders[day2_oid_b].insert_date_time = int(clock_b.utc.timestamp()) * 10**9
        api_b.orders[day2_oid_b].exchange_order_id = f'ex-{day2_oid_b}'
        clock_b.advance(1_000)
        api_b.update_quote(CONTRACT_A, clock_b.utc.isoformat(), last=1045.0)
        api_b.update_quote(CONTRACT_B, clock_b.utc.isoformat(), last=1055.0)
        adapter_b.step(session_b, trading_day=DAY_2, complete=True, force_full_round=True)

        # Now late real ALIVE ORDER ack arrives for Day 1 close_child_b via adapter_b.step()!
        orig_b = session_b.snapshot()['orders'][close_child_b]
        api_b.orders[close_oid_b] = SimpleNamespace(
            order_id=close_oid_b,
            exchange_id=exchange_a,
            instrument_id=inst_a,
            direction=orig_b['direction'],
            offset=orig_b['native_offset'],
            volume_orign=orig_b['original_qty'],
            volume_left=orig_b['original_qty'],
            limit_price=float(orig_b['limit_price']),
            status='ALIVE',
            is_error=False,
            last_msg='',
            insert_date_time=day1_order_ns_b,
            exchange_order_id=f'ex-late-alive-{close_oid_b}',
            _this_session=False,
        )
        clock_b.advance(1_000)
        api_b.update_quote(CONTRACT_A, clock_b.utc.isoformat(), last=1045.0)
        api_b.update_quote(CONTRACT_B, clock_b.utc.isoformat(), last=1055.0)
        adapter_b.step(session_b, trading_day=DAY_2, complete=True, force_full_round=True)

        snap_b_revived = session_b.snapshot()
        revived_order = snap_b_revived['orders'][close_child_b]
        self.assertFalse(terminal(revived_order))
        self.assertTrue(revived_order['cross_day_manual_resolution']['superseded_by_native'])
        # cancel_status MUST be restored from NOT_NEEDED back to prior_cancel_status (CALL_RETURNED)!
        self.assertEqual(revived_order['cancel_status'], 'CALL_RETURNED')
        self.assertTrue(revived_order['cross_day_manual_resolution']['cancel_status_restored'])
        # Excess pending reduce (Day 1 5 + Day 2 5 = 10 > 5) MUST cancel Day 2 replacement close!
        self.assertIn(day2_oid_b, api_b.cancel_calls)

    def test_03_reconnect_during_reconcile_probe_invalidates_absence_evidence_at_commit(self):
        """Scenario 3: TD reconnect during probe OR before commit invalidates absence evidence."""
        probe_entered = Event()
        probe_release = Event()

        def slow_probe():
            probe_entered.set()
            probe_release.wait(timeout=5.0)
            return {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-round2',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        _db, clock, api, adapter, session, _prof, _cal = self._make_env(broker_snapshot_probe=slow_probe)
        conn = SimpleNamespace(
            broker_connected=True,
            source_epoch=1,
            td_source_epoch=1,
            complete=lambda: True,
            poll_updates=lambda _w: None,
            last_poll_updated=True,
        )
        adapter.connection = conn
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)

        # Create stale CALL_RETURNED close on CONTRACT_A.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child = [
            e['child_order_id'] for e in rec['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        adapter._local_order_first_seen[close_child]['first_seen_ns'] -= int(25.0 * 1_000_000_000)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertTrue(probe_entered.wait(timeout=3.0))

        # Promote active probe to OPERATOR_RECONCILE without spawning a second probe.
        op_rec = adapter.command(session, {'id': 'cmd-rec-promote', 'action': 'RECONCILE'})
        self.assertEqual(op_rec['decisions'][0]['reason'], 'BROKER_RECONCILE_PROBE_IN_PROGRESS')

        # Now trade connection reconnects (td_source_epoch advances) while probe is still running!
        conn.source_epoch = 2
        conn.td_source_epoch = 2
        adapter.disconnect(session)
        probe_release.set()
        self._wait_probe_idle(adapter)

        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'CALL_RETURNED')

        # Also directly verify commit-time provenance check rejects stale evidence AND bare explicit_absent!
        stale_evidence = {
            'task_id': 'probe-stale',
            'mode': 'OPERATOR_RECONCILE',
            'generation': adapter._local_probe_generation,
            'source_epoch': 1,  # Stale! Current is 2.
            'adapter_epoch': adapter.epoch,
            'expected_day': DAY_1,
            'probe_trading_day': DAY_1,
            'account_key': 'DEV:audit-round2',
            'started_ns': time.monotonic_ns(),
            'captured_ns': time.monotonic_ns(),
            'completed_ns': time.monotonic_ns(),
            'candidate_child_ids': frozenset({close_child}),
        }
        self.assertEqual(
            adapter._absent_unknown_orders(
                session.snapshot(),
                api.orders,
                api.trades,
                [],
                reconcile=True,
                snapshot_complete=True,
                trading_day=DAY_1,
                reconcile_evidence=stale_evidence,
            ),
            [],
        )
        self.assertEqual(
            adapter._absent_unknown_orders(
                session.snapshot(),
                api.orders,
                api.trades,
                [],
                reconcile=True,
                snapshot_complete=True,
                trading_day=DAY_1,
                explicit_absent=frozenset({close_child}),
            ),
            [],
        )

    def test_04_broker_presence_persisted_in_journal_survives_process_restart(self):
        """Scenario 4: Probe finds order -> committed in Journal -> survives restart with fresh Adapter."""
        probe_state = {'found': True, 'oid': None}

        def probe_fn():
            return {
                'order_ids': frozenset({probe_state['oid']})
                if (probe_state['found'] and probe_state['oid'])
                else frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-round2',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        db_path, clock, api, adapter, session, profile, calendar = self._make_env(broker_snapshot_probe=probe_fn)
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)

        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child = [
            e['child_order_id'] for e in rec['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        close_oid = adapter.order_id(close_child)
        probe_state['oid'] = close_oid

        # Make stale and let probe find the order on broker, then commit in next step.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        adapter._local_order_first_seen[close_child]['first_seen_ns'] -= int(25.0 * 1_000_000_000)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self._wait_probe_idle(adapter)

        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertTrue(session.snapshot()['orders'][close_child].get('broker_presence_observed'))

        # Simulate process crash/restart: close old adapter+session and reopen brand-new instances on SAME Journal!
        adapter.close()
        session.close()
        probe_state['found'] = False  # Subsequent probe returns EMPTY!

        restarted_adapter = DsvSdkAdapter(
            api,
            SimpleNamespace(name='offline-acct'),
            account_key='DEV:audit-round2',
            profile=profile,
            calendar=calendar,
            sdk_version=SDK_VERSION,
            clock=clock,
            owner_mode='STANDALONE',
            broker_snapshot_probe=probe_fn,
        )
        self.addCleanup(restarted_adapter.close)
        restarted_session = DsvSession(
            db_path,
            account_key='DEV:audit-round2',
            provider='OFFLINE',
            trading_day=DAY_1,
            profile=profile,
            port=restarted_adapter,
        )
        self.addCleanup(restarted_session.close)
        # In-memory _broker_presence is EMPTY after restart, yet durable Journal holds positive presence!
        self.assertEqual(restarted_adapter._broker_presence_map(), {})
        self.assertTrue(restarted_session.snapshot()['orders'][close_child].get('broker_presence_observed'))

        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        restarted_adapter.step(restarted_session, trading_day=DAY_1, complete=True, force_full_round=True)

        # RECONCILE MUST immediately veto absence without launching a release!
        with self.assertRaises(TraderError) as ctx:
            restarted_adapter.command(restarted_session, {'id': 'cmd-rec-after-restart', 'action': 'RECONCILE'})
        self.assertEqual(ctx.exception.code, 'E_DSV_SYNC')
        self.assertIn('柜台已确认委托存在', str(ctx.exception))

        # Direct controller.confirm_absent defense-in-depth MUST also reject with E_DSV_NATIVE_FACT!
        with self.assertRaises(TraderError) as ctl_ctx:
            restarted_session._controller.confirm_absent(
                restarted_session.snapshot(),
                close_child,
                frame={'id': 'f-veto', 'sequence': 99, 'trading_day': DAY_1, 'broker_order_snapshot_complete': True},
            )
        self.assertEqual(ctl_ctx.exception.code, 'E_DSV_NATIVE_FACT')

    def test_05_slow_reconcile_probe_does_not_block_healthy_contract_stop_loss(self):
        """Scenario 5: Blocked second SDK login never stalls Owner; healthy CONTRACT_B triggers stop-loss."""
        probe_entered = Event()
        probe_release = Event()
        probe_calls = {'count': 0}

        def hung_login_probe():
            probe_calls['count'] += 1
            probe_entered.set()
            probe_release.wait(timeout=10.0)
            return {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-round2',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        self.addCleanup(probe_release.set)
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(broker_snapshot_probe=hung_login_probe)
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)
        self._open_and_fill(clock, api, adapter, session, CONTRACT_B)

        # Trigger stop-loss on CONTRACT_A (remains stale CALL_RETURNED) while CONTRACT_B holds at 1061.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_a = [e['child_order_id'] for e in rec['effects'] if e['contract_id'] == CONTRACT_A][0]
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        adapter._local_order_first_seen[close_a]['first_seen_ns'] -= int(25.0 * 1_000_000_000)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertTrue(probe_entered.wait(timeout=3.0))

        # Click RECONCILE twice while probe is blocked: both return non-blockingly with single-flight count == 1!
        t0 = time.monotonic()
        r1 = adapter.command(session, {'id': 'cmd-rec-nonblock-1', 'action': 'RECONCILE'})
        r2 = adapter.command(session, {'id': 'cmd-rec-nonblock-2', 'action': 'RECONCILE'})
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.5)
        self.assertEqual(r1['decisions'][0]['reason'], 'BROKER_RECONCILE_PROBE_IN_PROGRESS')
        self.assertEqual(r2['decisions'][0]['reason'], 'BROKER_RECONCILE_PROBE_IN_PROGRESS')
        self.assertEqual(probe_calls['count'], 1)

        # While probe is STILL blocked, CONTRACT_B drops to stop-loss (1050) -> MUST emit close immediately!
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1049.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        b_step = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        b_closes = [
            e
            for e in b_step['effects']
            if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_B and e['native_offset'] != 'OPEN'
        ]
        self.assertEqual(len(b_closes), 1)
        self.assertEqual(b_closes[0]['quantity'], 5)

        probe_release.set()
        self._wait_probe_idle(adapter)

    def test_06_scheduled_close_fires_for_healthy_contract_while_reconcile_probe_blocked(self):
        """Scenario 6: Market reaches close_before_seconds while probe is blocked -> healthy contract closes on time."""
        probe_entered = Event()
        probe_release = Event()

        def blocked_probe():
            probe_entered.set()
            probe_release.wait(timeout=10.0)
            return {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-round2',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        self.addCleanup(probe_release.set)
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(
            broker_snapshot_probe=blocked_probe,
            force_close_at_end=True,
        )
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)
        self._open_and_fill(clock, api, adapter, session, CONTRACT_B)

        # Isolate CONTRACT_A via UNKNOWN close without blocking CONTRACT_B.
        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('send timeout')) if symbol == CONTRACT_A and offset != 'OPEN' else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        api.insert_fault_hook = None

        # Isolate & trigger operator reconcile probe (which blocks on probe_release).
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertTrue(probe_entered.wait(timeout=3.0))
        rec = adapter.command(session, {'id': 'cmd-rec-close-window', 'action': 'RECONCILE'})
        self.assertEqual(rec['decisions'][0]['reason'], 'BROKER_RECONCILE_PROBE_IN_PROGRESS')

        # Advance into scheduled close window (06:59:45Z, 15s before 07:00:00Z close_before_seconds=30).
        self._fast_forward(clock, adapter, f'{DAY_1}T06:59:45+00:00')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1062.0)
        close_step = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        b_decisions = [d['reason'] for d in close_step['decisions'] if d.get('contract_id') == CONTRACT_B]
        self.assertIn('SCHEDULED_CLOSE', b_decisions)
        b_closes = [
            e
            for e in close_step['effects']
            if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_B and e['native_offset'] != 'OPEN'
        ]
        self.assertEqual(len(b_closes), 1)
        probe_release.set()
        self._wait_probe_idle(adapter)

    def test_07_reconcile_during_night_rollover_and_untrusted_clock_uses_dynamic_day_and_day_held(self):
        """Scenario 7: Active RECONCILE uses dynamic trading_day + day_held; never reconciles Day 1 order on Day 2 night."""
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(with_night_rollover=True)
        conn = SimpleNamespace(
            broker_connected=True,
            source_epoch=1,
            td_source_epoch=1,
            complete=lambda: True,
            poll_updates=lambda _w: None,
            last_poll_updated=True,
        )
        adapter.connection = conn
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)

        # Create UNKNOWN close order on DAY_1.
        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('socket reset')) if symbol == CONTRACT_A and offset != 'OPEN' else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child = [e['child_order_id'] for e in rec['effects'] if e['contract_id'] == CONTRACT_A][0]
        api.insert_fault_hook = None
        # Track UNKNOWN at td_source_epoch=1, then simulate broker rollover + TD reconnect into DAY_2 night session!
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

        # Part A: Untrusted clock during same-day TD reconnect MUST set day_held=True even on RECONCILE!
        api.orders.clear()
        conn.source_epoch = 2
        conn.td_source_epoch = 2
        clock.set_protection_ready(False)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        with self.assertRaises(TraderError):
            adapter.command(session, {'id': 'cmd-rec-clock-untrusted', 'action': 'RECONCILE'})
        self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'UNKNOWN')

        # Part B: Clock recovers right as night session opens for DAY_2 (DAY_1 13:10Z -> trading_day DAY_2).
        # Active RECONCILE MUST dynamically resolve DAY_2 and refuse to falsely release DAY_1 UNKNOWN!
        clock.set_protection_ready(True)
        self._fast_forward(clock, adapter, f'{DAY_1}T13:10:00+00:00')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        with self.assertRaises(TraderError) as ctx:
            adapter.command(session, {'id': 'cmd-rec-night-rollover', 'action': 'RECONCILE'})
        self.assertEqual(ctx.exception.code, 'E_DSV_SYNC')
        snap = session.snapshot()
        self.assertEqual(snap['trading_day'], DAY_2)
        self.assertEqual(snap['orders'][close_child]['send_state'], 'UNKNOWN')
        self.assertFalse(terminal(snap['orders'][close_child]))

    def test_08_cancel_risk_recovery_fail_closed_feedback_and_monotonic_throttling(self):
        """Scenario 8: PR 3 fixes (#07 historical risk refusal, #08 fail-closed feedback, #10 monotonic + phase)."""
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        profile = _profile((CONTRACT_A,))
        cancel_mode = {'action': 'RISK'}
        dispatched = []

        class _Port:
            def send(self, effect):
                return {'ok': True}

            def cancel(self, effect):
                dispatched.append(effect)
                if cancel_mode['action'] == 'RISK':
                    return CancelNotAttempted(
                        effect['id'],
                        effect['native_order_id'],
                        'E_DSV_SDK_CANCEL_RISK',
                        {'type': 'TqRiskRuleError', 'message': 'risk cancel limit'},
                    )
                if cancel_mode['action'] == 'PHASE':
                    return CancelNotAttempted(
                        effect['id'],
                        effect['native_order_id'],
                        'E_DSV_MARKET_PHASE',
                        {'type': 'TraderError', 'message': 'auction match'},
                    )
                return {'ok': True}

        session = DsvSession(
            Path(tmp.name) / 'cancel-pr3.sqlite',
            account_key='DEV:audit-pr3',
            provider='OFFLINE',
            trading_day=DAY_1,
            profile=profile,
            port=_Port(),
        )
        self.addCleanup(session.close)
        state = session._state
        state['synchronized'] = True
        state['monotonic_ms'] = '100000'
        state['time_sample'] = {'now_utc': f'{DAY_1}T01:16:40Z', 'monotonic_ns': '100000000000'}
        state['orders']['c-1'] = {
            'child_order_id': 'c-1',
            'intent_id': 'i-1',
            'attempt_id': 'c-1',
            'position_id': 'p-1',
            'contract_id': CONTRACT_A,
            'direction': 'BUY',
            'native_offset': 'OPEN',
            'effect': 'OPEN',
            'original_qty': 2,
            'filled_qty': 0,
            'limit_price': '1060',
            'send_state': 'NATIVE_SEEN',
            'broker_state': 'ALIVE',
            'cancel_status': None,
            'terminal_confirmed': False,
            'reported_fill_qty': 0,
            'native_id': 'nat-1',
            'native_trading_day': DAY_1,
        }
        state['orders']['c-phase'] = dict(state['orders']['c-1'], child_order_id='c-phase', native_id='nat-phase')
        with session._journal.transaction():
            session._journal.save(state)
        session._state_digest = None

        # A (#07): First cancel hit E_DSV_SDK_CANCEL_RISK -> auto cancel blocked.
        r1 = session.command({'id': 'cmd-risk-first', 'action': 'CANCEL', 'child_order_id': 'c-1'})
        self.assertEqual(r1['decisions'][0]['reason'], 'USER_CANCEL')
        self.assertTrue(session._controller._is_cancel_risk_blocked(session.snapshot()['orders']['c-1']))
        self.assertIsNone(session._controller.cancel(session.snapshot()['orders']['c-1'], 'REPRICE'))

        # Manual retry after 6s monotonic succeeds -> clears risk block while preserving historical local_cancel_rejection!
        session._state['monotonic_ms'] = '106000'
        session._state['time_sample']['monotonic_ns'] = '106000000000'
        cancel_mode['action'] = 'OK'
        r2 = session.command({'id': 'cmd-manual-ok', 'action': 'CANCEL', 'child_order_id': 'c-1'})
        self.assertEqual(r2['decisions'][0]['reason'], 'USER_CANCEL')
        snap2 = session.snapshot()
        self.assertEqual(snap2['orders']['c-1']['local_cancel_rejection']['error_code'], 'E_DSV_SDK_CANCEL_RISK')
        self.assertEqual(snap2['orders']['c-1']['last_cancel_dispatch']['result'], 'CALL_RETURNED')
        self.assertFalse(session._controller._is_cancel_risk_blocked(snap2['orders']['c-1']))

        # Auto-retry after another 6s monotonic MUST NOT be blocked by historical risk refusal!
        auto_effects = session._controller._plan_owned_cancellations(
            session._state,
            [session._state['orders']['c-1']],
            excess_qty=0,
            permitted=True,
            wall_time=0.0,
            mono_time=112.0,
        )
        self.assertEqual(len(auto_effects), 1)
        self.assertEqual(auto_effects[0]['child_order_id'], 'c-1')

        # B (#10): Local E_DSV_MARKET_PHASE refusal does NOT enforce 5s cooldown when phase resumes 1s later!
        cancel_mode['action'] = 'PHASE'
        session._state['monotonic_ms'] = '200000'
        r_phase = session.command({'id': 'cmd-phase-1', 'action': 'CANCEL', 'child_order_id': 'c-phase'})
        self.assertIn(
            '当前交易阶段不允许撤单',
            _summarize_cancel_command_reason(
                r_phase['decisions'],
                r_phase['effects'],
                session.snapshot(),
            ),
        )
        self.assertIsNone(session.snapshot()['orders']['c-phase'].get('cancel_throttled_mono_s'))
        # 1 second later continuous trading resumes -> immediate cancel allowed (no 5s wait)!
        cancel_mode['action'] = 'OK'
        session._state['monotonic_ms'] = '201000'
        r_phase_ok = session.command({'id': 'cmd-phase-2', 'action': 'CANCEL', 'child_order_id': 'c-phase'})
        self.assertEqual(r_phase_ok['decisions'][0]['reason'], 'USER_CANCEL')
        self.assertEqual(session.snapshot()['orders']['c-phase']['cancel_status'], 'CALL_RETURNED')

        # UTC clock jumps +60s while monotonic only moves +1s -> MUST remain throttled!
        session._state['time_sample']['now_utc'] = f'{DAY_1}T01:17:40Z'
        session._state['monotonic_ms'] = '202000'
        r_utc_jump = session.command({'id': 'cmd-utc-jump', 'action': 'CANCEL', 'child_order_id': 'c-phase'})
        self.assertEqual(r_utc_jump['decisions'][0]['reason'], 'CANCEL_AWAITING_NATIVE_RESULT')

        # Retry refused locally by MARKET_PHASE MUST NOT reset existing cancel_throttled_mono_s!
        orig_mono = session.snapshot()['orders']['c-phase']['cancel_throttled_mono_s']
        cancel_mode['action'] = 'PHASE'
        session._state['monotonic_ms'] = '207000'
        session.command({'id': 'cmd-retry-phase-no-reset', 'action': 'CANCEL', 'child_order_id': 'c-phase'})
        self.assertEqual(session.snapshot()['orders']['c-phase']['cancel_throttled_mono_s'], orig_mono)

        # C (#08): Fail-closed cancel feedback fallback MUST return UNKNOWN (never SUBMITTED)!
        cat, _detail = _classify_cancel_outcome(
            {'reason': 'USER_CANCEL', 'child_order_id': 'c-x'},
            {'id': 'eff-unmatched', 'cancel_seq': 9},
            {'cancel_status': 'SEND_POSSIBLE'},
        )
        self.assertEqual(cat, 'UNKNOWN')
        cat_none, _detail = _classify_cancel_outcome(
            {'reason': 'USER_CANCEL', 'child_order_id': 'c-x'},
            {'id': 'eff-unmatched', 'cancel_seq': 9},
            None,
        )
        self.assertEqual(cat_none, 'UNKNOWN')

    def test_09_late_broker_ack_after_negative_reconcile_triggers_persistent_conflict(self):
        """Scenario 9: Late real broker ORDER ack after DEFINITELY_NOT_SENT raises E_DSV_NATIVE_FACT (PERSISTENT_DISARM)."""
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(
            broker_snapshot_probe=lambda: {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-round2',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            },
        )
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child = [e['child_order_id'] for e in rec['effects'] if e['contract_id'] == CONTRACT_A][0]
        close_oid = adapter.order_id(close_child)

        # Isolate and reconcile absent -> DEFINITELY_NOT_SENT.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        adapter._local_order_first_seen[close_child]['first_seen_ns'] -= int(25.0 * 1_000_000_000)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self._wait_probe_idle(adapter)
        adapter.command(session, {'id': 'cmd-rec-neg', 'action': 'RECONCILE'})
        self._wait_probe_idle(adapter)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'DEFINITELY_NOT_SENT')

        # Now a LATE real broker ack arrives for that previously negatively reconciled order!
        calls_before = len(api.calls)
        now_ns = int(clock.utc.timestamp()) * 10**9
        api.orders[close_oid].insert_date_time = now_ns
        api.orders[close_oid].exchange_order_id = 'ex-late-conflict'
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        with self.assertRaises(TraderError) as ctx:
            adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertEqual(ctx.exception.code, 'E_DSV_NATIVE_FACT')
        self.assertEqual(classify_owner_tick_error(ctx.exception), 'PERSISTENT_DISARM')
        # Zero new blind orders sent!
        self.assertEqual(len(api.calls), calls_before)

    def test_10_all_configured_contracts_isolated_reports_not_synchronized_and_recovery_required(self):
        """Scenario 10: All configured contracts isolated simultaneously -> never reported READY / synchronized."""
        _db, clock, api, adapter, session, profile, _cal = self._make_env()
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)
        self._open_and_fill(clock, api, adapter, session, CONTRACT_B)

        # Inject UNKNOWN on BOTH CONTRACT_A and CONTRACT_B close orders simultaneously!
        api.insert_fault_hook = lambda *, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('broker write error')) if offset != 'OPEN' else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        api.insert_fault_hook = None

        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1050.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

        snap = session.snapshot()
        self.assertEqual(set((snap.get('sync_pending_by_contract') or {}).keys()), {CONTRACT_A, CONTRACT_B})
        batch = projection_batch(snap)
        self.assertEqual(batch['records'][0]['kernel_state'], 'RECONCILING')

        boot_id = 'boot-all-iso'
        session._scope['runtime_boot_id'] = boot_id
        binding = SimpleNamespace(boot_id=boot_id, account_key='DEV:audit-round2')
        conn = SimpleNamespace(broker_connected=True, read_only=False, complete=lambda: True)
        owner = StandaloneDsvOwner(session, adapter, conn, profile, binding, configuration_revision='1')
        self.assertTrue(owner._make_snapshot()['recovery_required'])
        adapter.grant = SimpleNamespace(value={'calendar_hash': 'test-cal-hash'})
        view = workbench_view(session.snapshot(), profile=profile, adapter=adapter, configuration_revision='1')
        self.assertFalse(view['connection']['synchronized'])
        self.assertTrue(view['connection']['recovery_required'])
        resp = evaluate_responsibility(snap)
        self.assertIn('BROKER_FACTS_INCOMPLETE', resp['blockers'])
        self.assertFalse(resp['maintenance_allowed'])

    def test_11_partial_fill_then_lost_remaining_order_preserves_exact_position_and_reservation(self):
        """Scenario 11: 5-lot close partially fills 2 lots then remaining 3 lots disconnect -> exact reservation."""
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(
            broker_snapshot_probe=lambda: {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-round2',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            },
        )
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child = [e['child_order_id'] for e in rec['effects'] if e['contract_id'] == CONTRACT_A][0]
        close_oid = adapter.order_id(close_child)

        # Partial fill 2 of 5 lots -> broker order ALIVE with 3 remaining.
        self._fill_order(
            api,
            clock,
            close_oid,
            contract_id=CONTRACT_A,
            qty=2,
            price=1050.0,
            offset='CLOSE',
            direction='SELL',
            finish=False,
            trade_suffix='part1',
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        snap = session.snapshot()
        self.assertEqual(snap['symbols'][CONTRACT_A]['position']['owned'], 3)
        self.assertEqual(snap['orders'][close_child]['filled_qty'], 2)

        # Now order disappears across disconnect (lost remaining 3 lots)!
        saved_order = api.orders.pop(close_oid)
        adapter.disconnect(session)
        calls_before = len(api.calls)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1048.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

        snap_lost = session.snapshot()
        self.assertEqual(snap_lost['symbols'][CONTRACT_A]['position']['owned'], 3)
        self.assertEqual((snap_lost.get('sync_pending_by_contract') or {}).get(CONTRACT_A), [close_child])
        # Zero duplicate close orders sent, and accounting reserves exact remaining 3 lots!
        self.assertEqual(len(api.calls), calls_before)
        acct = session._controller.target_accounting(snap_lost, snap_lost['symbols'][CONTRACT_A]['position'], 'REDUCE')
        self.assertEqual(acct.pending_qty, 3)
        self.assertEqual(acct.needed_qty, 0)
        # Negative reconciliation is strictly forbidden on a partially filled/bound order!
        with self.assertRaises(TraderError):
            session._controller.confirm_absent(
                snap_lost,
                close_child,
                frame={'id': 'f-part', 'sequence': 99, 'trading_day': DAY_1, 'broker_order_snapshot_complete': True},
            )

        # Late broker recovery delivers remaining 3-lot fill -> position cleanly closes to 0!
        api.orders[close_oid] = saved_order
        self._fill_order(
            api,
            clock,
            close_oid,
            contract_id=CONTRACT_A,
            qty=3,
            price=1048.0,
            offset='CLOSE',
            direction='SELL',
            finish=True,
            trade_suffix='part2',
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1048.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        snap_done = session.snapshot()
        self.assertFalse(snap_done.get('sync_pending_by_contract'))
        self.assertEqual(snap_done['orders'][close_child]['filled_qty'], 5)
        self.assertTrue(terminal(snap_done['orders'][close_child]))
        pos_after = snap_done['symbols'][CONTRACT_A]['position']
        if pos_after is not None:
            self.assertEqual(pos_after['owned'], 0)
            # After 5s protection_sync window completes, flat position settles cleanly to None.
            clock.advance(6_000)
            api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1048.0)
            api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
            adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
            self.assertIsNone(session.snapshot()['symbols'][CONTRACT_A]['position'])

    def test_12_probe_exception_timeout_and_owner_close_never_permanently_occupy_slot(self):
        """Scenario 12: Strictly single live probe thread; TIMED_OUT blocks new probes until exit without blocking trading."""
        hang_entered = Event()
        hang_release = Event()
        probe_calls = {'count': 0}
        mode = {'kind': 'RAISE'}

        def flaky_probe():
            probe_calls['count'] += 1
            if mode['kind'] == 'RAISE':
                raise RuntimeError('broker probe connection refused')
            if mode['kind'] == 'HANG':
                hang_entered.set()
                hang_release.wait(timeout=10.0)
                return {
                    'order_ids': frozenset(),
                    'trade_order_ids': frozenset(),
                    'trading_day': DAY_1,
                    'account_key': 'DEV:audit-round2',
                    'complete': True,
                    'captured_ns': time.monotonic_ns(),
                }
            return {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-round2',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        self.addCleanup(hang_release.set)
        _db, clock, api, adapter, session, profile, _cal = self._make_env(broker_snapshot_probe=flaky_probe)
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)
        self._open_and_fill(clock, api, adapter, session, CONTRACT_B)
        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('send unknown')) if symbol == CONTRACT_A and offset != 'OPEN' else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child = [e['child_order_id'] for e in rec['effects'] if e['contract_id'] == CONTRACT_A][0]
        api.insert_fault_hook = None

        # 1. Probe throws exception -> result consumed on next step, returns to IDLE.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self._wait_probe_idle(adapter)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertEqual(adapter.probe_status_summary()['state'], 'IDLE')

        # 2. Async REQUEST_RECONCILIATION via StandaloneDsvOwner returns COMMITTED (not SUCCEEDED).
        mode['kind'] = 'HANG'
        adapter._LOCAL_ORDER_PROBE_TIMEOUT_SECONDS = 0.05
        boot_id = 'boot-probe-timeout'
        session._scope['runtime_boot_id'] = boot_id
        binding = SimpleNamespace(boot_id=boot_id, account_key='DEV:audit-round2')
        conn = SimpleNamespace(broker_connected=True, read_only=False, complete=lambda: True)
        owner = StandaloneDsvOwner(session, adapter, conn, profile, binding, configuration_revision='1')
        ctx_id = owner.contexts.issue(
            'peer-1',
            'OPERATOR_COMMAND',
            'REQUEST_RECONCILIATION',
            'DEV:audit-round2',
            revisions=owner.revisions,
            kernel_epoch=str(owner.kernel_epoch),
        )['context_id']
        req_msg = {
            'protocol_version': '1.0',
            'type': 'OperatorCommand',
            'message_id': 'msg-async-rec-1',
            'connection_id': 'conn-1',
            'correlation_id': None,
            'account_key': 'DEV:audit-round2',
            'kernel_boot_id': boot_id,
            'sent_at_utc': f'{DAY_1}T01:15:00Z',
            'body': {
                'command_id': 'cmd-async-rec-1',
                'context_id': ctx_id,
                'operation': 'REQUEST_RECONCILIATION',
                'scope': {'scope_type': 'ACCOUNT', 'scope_ids': []},
                'parameters': {'requested_scope': 'FULL_ACCOUNT', 'position_cycle_id': None},
                'expected_revisions': owner.revisions,
                'kernel_epoch': str(owner.kernel_epoch),
                'payload_hash': '0' * 64,
            },
        }
        req_msg['body']['payload_hash'] = payload_hash(req_msg)
        validate_message(req_msg)
        async_receipt = owner.execute_command(req_msg, 'peer-1').result(timeout=5.0)
        self.assertEqual(async_receipt['status'], 'COMMITTED')
        self.assertIn('尚未完成', async_receipt['reason'])
        self.assertTrue(hang_entered.wait(timeout=3.0))
        calls_while_hung = probe_calls['count']

        # 3. Timeout revokes result permission & enters TIMED_OUT, forbidding ANY new probe while old thread lives!
        with adapter._probe_lock_obj():
            adapter._probe_task['started_ns'] -= int(5.0 * 1_000_000_000)
        self.assertTrue(adapter._reap_timed_out_probe(time.monotonic_ns()))
        summary = adapter.probe_status_summary()
        self.assertEqual(summary['state'], 'TIMED_OUT')
        self.assertTrue(summary['timed_out_waiting_exit'])

        # Operator RECONCILE while TIMED_OUT MUST NOT spawn a second thread!
        with self.assertRaises(TraderError) as to_ctx:
            adapter.command(session, {'id': 'cmd-rec-while-timed-out', 'action': 'RECONCILE'})
        self.assertEqual(to_ctx.exception.code, 'E_DSV_SYNC')
        self.assertEqual(probe_calls['count'], calls_while_hung)

        # Projection & HomeAttention clearly report TIMED_OUT waiting-exit to the user.
        snap_to = session.snapshot()
        snap_to['scope'] = dict(snap_to['scope'], runtime_boot_id=boot_id)
        view_to = workbench_view(
            snap_to,
            profile=profile,
            configuration_revision='1',
            projection_inputs={
                'profile_hash': profile.content_hash,
                'calendar_hash': adapter.calendar.content_hash,
                'broker_connected': True,
                'adapter_synchronized': True,
                'clock_health': None,
                'market_health': None,
                'reconciliation_probe': adapter.probe_status_summary(),
                'schedule_display': None,
                'dispatch_market': {
                    CONTRACT_A: {'long_qty': 5, 'short_qty': 0},
                    CONTRACT_B: {'long_qty': 5, 'short_qty': 0},
                },
                'unconfigured_dispatch_market': {},
                'market_details': {},
                'minute_bars': {},
            },
        )
        self.assertTrue(any(b['reason_code'] == 'RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT' for b in view_to['blocks']))
        banner_to = attention_summary(
            view_to, (), stale=False, truncated=False, issue='', owner_lifecycle={}, snapshot_age=0
        )
        self.assertIsNotNone(banner_to)
        self.assertIn('超时', banner_to['title'])
        self.assertFalse(banner_to['reconcile'])

        # Normal trading loop continues unaffected: healthy CONTRACT_B triggers stop-loss while probe is TIMED_OUT!
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        b_rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        b_sends = [e for e in b_rec['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_B]
        self.assertEqual(len(b_sends), 1)
        self.assertEqual(probe_calls['count'], calls_while_hung)

        # 4. Once old hung thread exits, its stale result is discarded, state returns to IDLE, and new probe succeeds!
        hang_release.set()
        self._wait_probe_idle(adapter)
        self.assertEqual(adapter.probe_status_summary()['state'], 'IDLE')
        # Timed-out thread's result MUST NOT have released close_child!
        self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'UNKNOWN')

        mode['kind'] = 'OK'
        adapter._LOCAL_ORDER_PROBE_TIMEOUT_SECONDS = 25.0
        op_rec2 = adapter.command(session, {'id': 'cmd-rec-after-exit', 'action': 'RECONCILE'})
        self.assertEqual(op_rec2['decisions'][0]['reason'], 'BROKER_RECONCILE_PROBE_STARTED')
        self._wait_probe_idle(adapter)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1050.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'DEFINITELY_NOT_SENT')

        # 5. adapter.close() prevents any further probes from starting.
        adapter.close()
        self.assertEqual(adapter.probe_status_summary()['state'], 'CLOSED')
        status, task_id = adapter._start_or_reuse_probe(
            flaky_probe,
            mode='OPERATOR_RECONCILE',
            target_child_ids=['c-any'],
            expected_day=DAY_1,
            now_ns=time.monotonic_ns(),
            current_td_epoch=1,
            adapter_epoch=adapter.epoch,
            enforce_cooldown=False,
        )
        self.assertEqual(status, 'CLOSED')
        self.assertIsNone(task_id)

    def test_13_real_cold_restart_with_new_temporary_journal_syncs_prior_boot_broker_state(self):
        """Release verification: real Standalone cold restart on a BRAND-NEW temporary Journal syncs prior boot state."""
        for scenario in ('filled_on_broker', 'alive_resting_on_broker'):
            with self.subTest(scenario=scenario):
                acct_key = f'DEV:audit-round2-cold-{scenario}'
                _db1, clock, api, adapter1, session1, profile, calendar = self._make_env(account_key=acct_key)

                # Boot 1: send an OPEN order on CONTRACT_A whose dispatch raises -> UNKNOWN in Boot 1's temp Journal,
                # while the broker actually accepted it (either filled or still ALIVE resting).
                captured_oid = {'value': None}

                def boot1_fault_hook(*, symbol, offset, order_id, order_obj):
                    if symbol == CONTRACT_A and offset == 'OPEN':
                        captured_oid['value'] = order_id
                        now_ns = int(clock.utc.timestamp()) * 10**9
                        order_obj.insert_date_time = now_ns
                        order_obj.exchange_order_id = f'ex-boot1-{order_id}'
                        if scenario == 'filled_on_broker':
                            order_obj.volume_left = 0
                            order_obj.status = 'FINISHED'
                            exchange, inst = symbol.split('.', 1)
                            api.trades[f'tr-boot1-{order_id}'] = SimpleNamespace(
                                trade_id=f'tr-boot1-{order_id}',
                                order_id=order_id,
                                exchange_id=exchange,
                                instrument_id=inst,
                                direction=order_obj.direction,
                                offset=offset,
                                price=float(order_obj.limit_price),
                                volume=int(order_obj.volume_orign),
                                trade_date_time=now_ns + 1_000_000,
                            )
                            api.positions[symbol].pos_long += int(order_obj.volume_orign)
                            api.positions[symbol].pos_long_today += int(order_obj.volume_orign)
                        raise RuntimeError('boot 1 process crashed right after broker received order')

                api.insert_fault_hook = boot1_fault_hook
                clock.advance(1_000)
                api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
                api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
                adapter1.step(session1, trading_day=DAY_1, complete=True, force_full_round=True)
                self.assertIsNotNone(captured_oid['value'])
                api.insert_fault_hook = None
                adapter1.close()
                session1.close()

                # Boot 2: Brand-new temporary Journal (as required by target_owner_startup.py), starting DISARMED!
                calls_before_boot2 = len(api.calls)
                cancels_before_boot2 = len(api.cancel_calls)
                boot2_tmp = TemporaryDirectory(prefix='ot-audit-cold-boot2-')
                self.addCleanup(boot2_tmp.cleanup)
                boot2_db = Path(boot2_tmp.name) / 'temp-boot2.sqlite3'
                from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
                from online_trader.runtime.instance import AccountLock, RuntimeLock

                class _ColdRuntimeLock(RuntimeLock):
                    def __init__(self):
                        pass

                    def matches(self):
                        return True

                class _ColdAccountLock(AccountLock):
                    def __init__(self, expected_key: str):
                        self._expected_key = expected_key

                    def matches(self, account_key: str):
                        return account_key == self._expected_key

                binding2 = StandaloneOwnerBinding(
                    'boot-cold-2', acct_key, 'OFFLINE', _ColdRuntimeLock(), _ColdAccountLock(acct_key),
                )
                if scenario == 'filled_on_broker':
                    fill_bar_ns = int(clock.utc.timestamp()) // 60 * 60 * 10**9
                    day_open_ns = int(datetime.fromisoformat(f'{DAY_1}T01:00:00+00:00').timestamp()) * 10**9
                    api.klines[CONTRACT_A].iloc = [
                        {'datetime': fill_bar_ns, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0},
                        {'datetime': day_open_ns, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0},
                        {'datetime': fill_bar_ns, 'open': 1025.0, 'high': 1030.0, 'low': 1020.0, 'close': 1028.0},
                    ]
                adapter2 = DsvSdkAdapter(
                    api,
                    SimpleNamespace(name='offline-acct'),
                    account_key=acct_key,
                    profile=profile,
                    calendar=calendar,
                    sdk_version=SDK_VERSION,
                    clock=clock,
                    owner_mode='STANDALONE',
                )
                self.addCleanup(adapter2.close)
                session2 = DsvSession(
                    boot2_db,
                    account_key=acct_key,
                    provider='OFFLINE',
                    trading_day=DAY_1,
                    profile=profile,
                    port=adapter2,
                    _owner_binding=binding2,
                )
                self.addCleanup(session2.close)

                # Boot 2 DISARMED sync: MUST observe broker truth with ZERO orders or cancels!
                clock.advance(1_000)
                api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
                api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
                adapter2.step(session2, trading_day=DAY_1, complete=True, force_full_round=True)
                snap2 = session2.snapshot()
                self.assertFalse(snap2['running'])
                self.assertTrue(snap2['synchronized'])
                self.assertEqual(len(api.calls), calls_before_boot2)
                self.assertEqual(len(api.cancel_calls), cancels_before_boot2)

                if scenario == 'filled_on_broker':
                    # Broker actual position (5 long) is immediately visible in dispatch_market; DISARMED sends nothing.
                    self.assertEqual(adapter2.dispatch_market[CONTRACT_A]['long_qty'], 5)
                    # Once ARMED, convergence sees actual=5 vs target=0 (no Plan B proof in fresh double) and exits
                    # without ever sending a duplicate OPEN order!
                    adapter2.command(session2, {'id': 'cmd-boot2-arm', 'action': 'START'})
                    clock.advance(1_000)
                    api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
                    api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
                    adapter2.step(session2, trading_day=DAY_1, complete=True, force_full_round=True)
                    boot2_sends = api.calls[calls_before_boot2:]
                    self.assertTrue(
                        all(call[2] != 'OPEN' for call in boot2_sends if call[0] == CONTRACT_A),
                        f'Cold restart must never duplicate OPEN for prior boot fill: {boot2_sends}',
                    )
                    # Complete the convergence close fill and verify final flat ALIGNED settlement on Boot 2!
                    conv_closes = [
                        o for o in session2.snapshot()['orders'].values()
                        if o.get('convergence_order') and o['contract_id'] == CONTRACT_A
                    ]
                    self.assertEqual(len(conv_closes), 1)
                    conv_oid = adapter2.order_id(conv_closes[0]['child_order_id'])
                    self._fill_order(
                        api, clock, conv_oid, contract_id=CONTRACT_A, qty=5, price=1061.0,
                        offset=conv_closes[0]['native_offset'], direction='SELL',
                    )
                    clock.advance(1_000)
                    api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1055.0)
                    api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
                    adapter2.step(session2, trading_day=DAY_1, complete=True, force_full_round=True)
                    self.assertEqual(api.positions[CONTRACT_A].pos_long, 0)
                    self.assertTrue(terminal(session2.snapshot()['orders'][conv_closes[0]['child_order_id']]))
                    self.assertEqual(
                        (session2.snapshot().get('convergence_status') or {}).get(CONTRACT_A, {}).get('status'),
                        'ALIGNED',
                    )
                else:
                    # Prior boot's ALIVE resting order is detected as external active order; once ARMED, it is cancelled
                    # cleanly before any new send on CONTRACT_A!
                    self.assertTrue(adapter2.dispatch_market[CONTRACT_A]['external_active_orders'])
                    adapter2.command(session2, {'id': 'cmd-boot2-arm', 'action': 'START'})
                    clock.advance(1_000)
                    api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
                    api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
                    adapter2.step(session2, trading_day=DAY_1, complete=True, force_full_round=True)
                    self.assertIn(captured_oid['value'], api.cancel_calls[cancels_before_boot2:])
                    self.assertEqual(
                        [c for c in api.calls[calls_before_boot2:] if c[0] == CONTRACT_A],
                        [],
                        'Must cancel resting prior-boot order before sending any new order on CONTRACT_A',
                    )

    def test_14_convergence_order_cross_day_manual_recovery_and_global_disarm_consistency(self):
        """P1 fixes: unowned convergence order cross-day recovery & global DISARMED stops other contracts' open targets."""
        from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
        from online_trader.runtime.instance import AccountLock, RuntimeLock

        class _TestRtLock(RuntimeLock):
            def __init__(self):
                pass

            def matches(self):
                return True

        class _TestAcctLock(AccountLock):
            def __init__(self, key: str):
                self._key = key

            def matches(self, account_key: str):
                return account_key == self._key

        # Part A: Convergence order (unowned 5 lots long) enters UNKNOWN on DAY_1, rolls to DAY_2 with 5 lots still held.
        acct_conv = 'DEV:audit-round2-conv-crossday'
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_conv = Path(tmp.name) / 'conv.sqlite'
        clock = _FaultClock(f'{DAY_1}T01:10:00+00:00')
        api = _FaultSdkDouble((CONTRACT_A, CONTRACT_B))
        for cid in (CONTRACT_A, CONTRACT_B):
            api.update_quote(cid, clock.utc.isoformat(), last=1055.0, lowest=1020.0, highest=1088.0)
        api.positions[CONTRACT_A].pos_long = 5
        api.positions[CONTRACT_A].pos_long_his = 5
        profile = _profile((CONTRACT_A, CONTRACT_B))
        calendar = _calendar((CONTRACT_A, CONTRACT_B))
        adapter = DsvSdkAdapter(
            api,
            SimpleNamespace(name='offline-acct'),
            account_key=acct_conv,
            profile=profile,
            calendar=calendar,
            sdk_version=SDK_VERSION,
            clock=clock,
            owner_mode='STANDALONE',
        )
        self.addCleanup(adapter.close)
        binding = StandaloneOwnerBinding('boot-conv-cross', acct_conv, 'OFFLINE', _TestRtLock(), _TestAcctLock(acct_conv))
        session = DsvSession(
            db_conv,
            account_key=acct_conv,
            provider='OFFLINE',
            trading_day=DAY_1,
            profile=profile,
            port=adapter,
            _owner_binding=binding,
        )
        self.addCleanup(session.close)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        adapter.command(session, {'id': 'cmd-start-conv', 'action': 'START'})

        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('timeout on convergence close'))
            if symbol == CONTRACT_A and offset != 'OPEN'
            else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1055.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        conv_child = [
            e['child_order_id'] for e in rec['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        api.insert_fault_hook = None
        self.assertTrue(session.snapshot()['orders'][conv_child]['convergence_order'])
        self.assertEqual(session.snapshot()['orders'][conv_child]['baseline_broker_qty'], 5)

        # Roll to DAY_2 with 5 unowned long lots still on broker.
        api.orders.clear()
        api.trades.clear()
        self._fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1055.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual((session.snapshot().get('sync_pending_by_contract') or {}).get(CONTRACT_A), [conv_child])

        # Manual cross-day resolution MUST succeed for convergence order even though broker still holds 5 unowned lots!
        calls_before_resolve = len(api.calls)
        adapter.command(
            session,
            {
                'id': 'cmd-resolve-conv-crossday',
                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                'child_order_ids': [conv_child],
                'expected_order_days': {conv_child: DAY_1},
                'operator_confirmed': True,
            },
        )
        snap_after = session.snapshot()
        self.assertFalse(snap_after['running'])
        self.assertFalse(terminal(snap_after['orders'][conv_child]))
        self.assertTrue(execution_resolved(snap_after['orders'][conv_child]))
        self.assertFalse(snap_after.get('sync_pending_by_contract'))
        self.assertEqual(snap_after['orders'][conv_child]['cross_day_manual_resolution']['resolved_broker_qty'], 5)
        self.assertEqual(len(api.calls), calls_before_resolve)

        # Once operator re-arms, plan_convergence resumes and emits a fresh 5-lot close for the unowned position!
        adapter.command(session, {'id': 'cmd-rearm-conv', 'action': 'START'})
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1055.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        day2_conv_sends = [c for c in api.calls[calls_before_resolve:] if c[0] == CONTRACT_A]
        self.assertEqual(len(day2_conv_sends), 1)
        self.assertEqual(day2_conv_sends[0][3], 5)

        # Part B: Global DISARMED during cross-day resolution MUST also stop CONTRACT_B's remaining open target!
        acct_disarm = 'DEV:audit-round2-global-disarm'
        _db2, clock2, api2, adapter2, session2, _prof2, _cal2 = self._make_env(account_key=acct_disarm)
        self._open_and_fill(clock2, api2, adapter2, session2, CONTRACT_A)
        # Open CONTRACT_B with 5-lot target, partially fill 2 lots, and cancel the resting 3-lot remainder so
        # CONTRACT_B has owned=2, quantity=5, entry_stopped=False (3 lots remaining open target!).
        clock2.advance(1_000)
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1055.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        rec_b_open = adapter2.step(session2, trading_day=DAY_1, complete=True, force_full_round=True)
        b_open_child = [e['child_order_id'] for e in rec_b_open['effects'] if e['contract_id'] == CONTRACT_B][0]
        b_open_oid = adapter2.order_id(b_open_child)
        self._fill_order(
            api2, clock2, b_open_oid, contract_id=CONTRACT_B, qty=2, price=1061.0,
            offset='OPEN', direction='BUY', finish=False,
        )
        clock2.advance(1_000)
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1055.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1061.0)
        adapter2.step(session2, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertEqual(session2.snapshot()['symbols'][CONTRACT_B]['position']['owned'], 2)
        self.assertFalse(session2.snapshot()['symbols'][CONTRACT_B]['position']['entry_stopped'])

        # Fail close on CONTRACT_A -> UNKNOWN on DAY_1, roll to DAY_2.
        api2.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('close timeout'))
            if symbol == CONTRACT_A and offset != 'OPEN'
            else None
        )
        clock2.advance(1_000)
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1061.0)
        rec_a_close = adapter2.step(session2, trading_day=DAY_1, complete=True, force_full_round=True)
        a_close_child = [e['child_order_id'] for e in rec_a_close['effects'] if e['contract_id'] == CONTRACT_A][0]
        api2.insert_fault_hook = None

        # Finish CONTRACT_B's Day 1 order as cancelled with 2 filled so it has 3 remaining target and 0 pending orders.
        api2.orders[b_open_oid].status = 'FINISHED'
        api2.orders[b_open_oid].volume_left = 3
        clock2.advance(1_000)
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1050.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1061.0)
        adapter2.step(session2, trading_day=DAY_1, complete=True, force_full_round=True)

        api2.orders.clear()
        api2.trades.clear()
        api2.positions[CONTRACT_A].pos_long = 5
        api2.positions[CONTRACT_A].pos_long_today = 0
        api2.positions[CONTRACT_A].pos_long_his = 5
        api2.positions[CONTRACT_B].pos_long = 2
        api2.positions[CONTRACT_B].pos_long_today = 0
        api2.positions[CONTRACT_B].pos_long_his = 2
        # Keep CONTRACT_B's entry_stopped=False explicitly to test global disarm enforcement.
        session2._state['symbols'][CONTRACT_B]['position']['entry_stopped'] = False
        session2._journal.save(session2._state)

        self._fast_forward(clock2, adapter2, f'{DAY_2}T01:10:00+00:00')
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1045.0, lowest=1020.0, highest=1061.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        adapter2.step(session2, trading_day=DAY_2, complete=True, force_full_round=True)

        calls_before_resolve2 = len(api2.calls)
        adapter2.command(
            session2,
            {
                'id': 'cmd-resolve-global-disarm',
                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                'child_order_ids': [a_close_child],
                'expected_order_days': {a_close_child: DAY_1},
                'operator_confirmed': True,
            },
        )
        snap2_after = session2.snapshot()
        self.assertFalse(snap2_after['running'])
        self.assertTrue(snap2_after['symbols'][CONTRACT_B]['position']['entry_stopped'])
        # Step again on DAY_2 -> CONTRACT_B MUST emit ZERO new OPEN orders!
        clock2.advance(1_000)
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1045.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1061.0)
        adapter2.step(session2, trading_day=DAY_2, complete=True, force_full_round=True)
        b_new_opens = [c for c in api2.calls[calls_before_resolve2:] if c[0] == CONTRACT_B and c[2] == 'OPEN']
        self.assertEqual(b_new_opens, [])

        # Part C (same-day START without _roll_day): re-START on DAY_2, open a fresh partial position on CONTRACT_B
        # (2/5 filled, entry_stopped=False), then have a late ALIVE broker ack supersede CONTRACT_A's manual resolution
        # on the SAME day -> _disarm_all_entries() MUST globally disarm & set CONTRACT_B entry_stopped=True!
        api2.positions[CONTRACT_B].pos_long = 0
        api2.positions[CONTRACT_B].pos_long_his = 0
        session2._state['symbols'][CONTRACT_B]['position'] = None
        session2._journal.save(session2._state)
        adapter2.command(session2, {'id': 'cmd-day2-restart', 'action': 'START'})
        clock2.advance(1_000)
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1045.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        rec_b_day2 = adapter2.step(session2, trading_day=DAY_2, complete=True, force_full_round=True)
        b_day2_child = [e['child_order_id'] for e in rec_b_day2['effects'] if e['contract_id'] == CONTRACT_B][0]
        b_day2_oid = adapter2.order_id(b_day2_child)
        self._fill_order(
            api2, clock2, b_day2_oid, contract_id=CONTRACT_B, qty=2, price=1061.0,
            offset='OPEN', direction='BUY', finish=False,
        )
        clock2.advance(1_000)
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1045.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1061.0)
        adapter2.step(session2, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertTrue(session2.snapshot()['running'])
        self.assertFalse(session2.snapshot()['symbols'][CONTRACT_B]['position']['entry_stopped'])

        # Late real broker ALIVE order arrives on DAY_2 for CONTRACT_A's manually resolved Day 1 close!
        a_close_oid = adapter2.order_id(a_close_child)
        a_close_orig = session2.snapshot()['orders'][a_close_child]
        ex_a, inst_a = CONTRACT_A.split('.', 1)
        api2.orders[a_close_oid] = SimpleNamespace(
            order_id=a_close_oid,
            exchange_id=ex_a,
            instrument_id=inst_a,
            direction=a_close_orig['direction'],
            offset=a_close_orig['native_offset'],
            volume_orign=a_close_orig['original_qty'],
            volume_left=a_close_orig['original_qty'],
            limit_price=float(a_close_orig['limit_price']),
            status='ALIVE',
            is_error=False,
            last_msg='',
            insert_date_time=int(datetime.fromisoformat(f'{DAY_1}T01:10:05+00:00').timestamp()) * 10**9,
            exchange_order_id=f'ex-late-{a_close_oid}',
            _this_session=False,
        )
        calls_before_supersede = len(api2.calls)
        clock2.advance(1_000)
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1045.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1061.0)
        adapter2.step(session2, trading_day=DAY_2, complete=True, force_full_round=True)
        snap2_sup = session2.snapshot()
        self.assertFalse(snap2_sup['running'])
        self.assertTrue(snap2_sup['symbols'][CONTRACT_B]['position']['entry_stopped'])
        self.assertIn(b_day2_oid, api2.cancel_calls)
        self.assertEqual(
            [c for c in api2.calls[calls_before_supersede:] if c[0] == CONTRACT_B and c[2] == 'OPEN'],
            [],
        )

    def test_15_cross_day_resolve_gates_clock_inflight_probe_and_missing_qty(self):
        """P2 fix: RESOLVE_CROSS_DAY_ORDERS enforces clock health, active probe, and non-defaulted broker qty gates."""
        probe_entered = Event()
        probe_release = Event()
        self.addCleanup(probe_release.set)

        def blocking_probe():
            probe_entered.set()
            probe_release.wait(timeout=10.0)
            return {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_2,
                'account_key': 'DEV:audit-round2-gates',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        _db, clock, api, adapter, session, _prof, _cal = self._make_env(
            account_key='DEV:audit-round2-gates',
            broker_snapshot_probe=blocking_probe,
        )
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)
        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('close timeout'))
            if symbol == CONTRACT_A and offset != 'OPEN'
            else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child = [e['child_order_id'] for e in rec['effects'] if e['contract_id'] == CONTRACT_A][0]
        api.insert_fault_hook = None

        api.orders.clear()
        api.trades.clear()
        api.positions[CONTRACT_A].pos_long = 5
        api.positions[CONTRACT_A].pos_long_today = 0
        api.positions[CONTRACT_A].pos_long_his = 5
        self._fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0, lowest=1020.0, highest=1088.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        resolve_cmd = {
            'id': 'cmd-resolve-gated',
            'action': 'RESOLVE_CROSS_DAY_ORDERS',
            'child_order_ids': [close_child],
            'expected_order_days': {close_child: DAY_1},
            'operator_confirmed': True,
        }

        # 1. Untrusted clock MUST fail closed.
        clock.set_protection_ready(False)
        with self.assertRaises(TraderError) as clk_ctx:
            adapter.command(session, dict(resolve_cmd, id='cmd-resolve-bad-clock'))
        self.assertEqual(clk_ctx.exception.code, 'E_DSV_SYNC')
        clock.set_protection_ready(True)

        # 2. Active RUNNING probe MUST fail closed so resolution cannot race with unconsumed probe presence!
        status, _tid = adapter._start_or_reuse_probe(
            blocking_probe,
            mode='AUTO_DIAGNOSTIC',
            target_child_ids=[close_child],
            expected_day=DAY_2,
            now_ns=time.monotonic_ns(),
            current_td_epoch=adapter._current_trade_epoch(),
            adapter_epoch=adapter.epoch,
            enforce_cooldown=False,
        )
        self.assertEqual(status, 'STARTED')
        self.assertTrue(probe_entered.wait(timeout=3.0))
        with self.assertRaises(TraderError) as probe_ctx:
            adapter.command(session, dict(resolve_cmd, id='cmd-resolve-running-probe'))
        self.assertEqual(probe_ctx.exception.code, 'E_DSV_SYNC')
        probe_release.set()
        self._wait_probe_idle(adapter)
        # Consume COMPLETED result from the prior probe so state returns cleanly to IDLE.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(adapter.probe_status_summary()['state'], 'IDLE')

        # 3. Missing long_qty/short_qty in broker_positions MUST fail closed (never default to 0!).
        with self.assertRaises(TraderError) as miss_ctx:
            session._controller.resolve_cross_day_manual(
                session.snapshot(),
                child_order_ids=[close_child],
                expected_order_days={close_child: DAY_1},
                operator_confirmed=True,
                command_id='cmd-resolve-missing-qty',
                broker_positions_by_contract={CONTRACT_A: {'position_known': True}},
            )
        self.assertEqual(miss_ctx.exception.code, 'E_DSV_SYNC')

        # 4. TIMED_OUT probe does not deadlock operator recovery, yet late positive broker presence from that
        # TIMED_OUT probe thread IMMEDIATELY supersedes the manual resolution on the next step!
        close_oid = adapter.order_id(close_child)
        to_entered = Event()
        to_release = Event()
        self.addCleanup(to_release.set)

        def timed_out_positive_probe():
            to_entered.set()
            to_release.wait(timeout=10.0)
            return {
                'order_ids': frozenset({close_oid}),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-round2-gates',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        adapter._LOCAL_ORDER_PROBE_TIMEOUT_SECONDS = 0.05
        st_to, _tid_to = adapter._start_or_reuse_probe(
            timed_out_positive_probe,
            mode='AUTO_DIAGNOSTIC',
            target_child_ids=[close_child],
            expected_day=DAY_2,
            now_ns=time.monotonic_ns(),
            current_td_epoch=adapter._current_trade_epoch(),
            adapter_epoch=adapter.epoch,
            enforce_cooldown=False,
        )
        self.assertEqual(st_to, 'STARTED')
        self.assertTrue(to_entered.wait(timeout=3.0))
        with adapter._probe_lock_obj():
            adapter._probe_task['started_ns'] -= int(5.0 * 1_000_000_000)
        self.assertTrue(adapter._reap_timed_out_probe(time.monotonic_ns()))
        self.assertEqual(adapter.probe_status_summary()['state'], 'TIMED_OUT')

        # Operator resolves while probe is TIMED_OUT -> succeeds (not permanently deadlocked).
        adapter.command(session, dict(resolve_cmd, id='cmd-resolve-during-timed-out'))
        resolved_order = session.snapshot()['orders'][close_child]
        self.assertFalse(terminal(resolved_order))
        self.assertTrue(execution_resolved(resolved_order))

        # Now the TIMED_OUT thread exits and records positive broker presence -> next step supersedes manual resolution!
        to_release.set()
        self._wait_probe_idle(adapter)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        snap_sup = session.snapshot()
        self.assertTrue(bool(snap_sup['orders'][close_child].get('broker_presence_observed')))
        self.assertTrue(snap_sup['orders'][close_child]['cross_day_manual_resolution']['superseded_by_broker_presence'])
        self.assertFalse(terminal(snap_sup['orders'][close_child]))
        self.assertFalse(execution_resolved(snap_sup['orders'][close_child]))
        self.assertFalse(snap_sup['running'])

    def test_16_late_open_fill_revives_retired_position_without_blocking_cancel_or_exit(self):
        """P1/P2 boundary fixes: late open revival without terminal_conflict, UNKNOWN-safe excess cancel, prior REDUCE cancel."""
        # Part A (P1 #1): Day 1 5-lot OPEN -> UNKNOWN -> Day 2 manual resolve settles position to retired_positions ->
        # late 2-lot TRADE + ALIVE ORDER (3 left) revives position WITHOUT terminal_conflict -> auto cancel 3 left ->
        # protective exit flattens 2 owned cleanly!
        acct_key = 'DEV:audit-round2-late-open-revive'
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(account_key=acct_key)

        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('open timeout on day 1'))
            if symbol == CONTRACT_A and offset == 'OPEN'
            else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        open_child = [
            e['child_order_id'] for e in rec['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        open_oid = adapter.order_id(open_child)
        open_order_ns = int(clock.utc.timestamp()) * 10**9
        api.insert_fault_hook = None

        # Roll to DAY_2 with flat broker position (0 long).
        api.orders.clear()
        api.trades.clear()
        self._fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        # Operator resolves Day 1 UNKNOWN OPEN while flat -> position settles into retired_positions.
        adapter.command(
            session,
            {
                'id': 'cmd-resolve-day1-open',
                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                'child_order_ids': [open_child],
                'expected_order_days': {open_child: DAY_1},
                'operator_confirmed': True,
            },
        )
        snap_flat = session.snapshot()
        self.assertIsNone(snap_flat['symbols'][CONTRACT_A]['position'])
        self.assertFalse(terminal(snap_flat['orders'][open_child]))
        self.assertTrue(execution_resolved(snap_flat['orders'][open_child]))

        # Late 2-lot TRADE + ALIVE ORDER (3 remaining) arrives on DAY_2 via DsvSdkAdapter.step()!
        ex_a, inst_a = CONTRACT_A.split('.', 1)
        api.orders[open_oid] = SimpleNamespace(
            order_id=open_oid,
            exchange_id=ex_a,
            instrument_id=inst_a,
            direction='BUY',
            offset='OPEN',
            volume_orign=5,
            volume_left=3,
            limit_price=float(snap_flat['orders'][open_child]['limit_price']),
            status='ALIVE',
            is_error=False,
            last_msg='',
            insert_date_time=open_order_ns,
            exchange_order_id=f'ex-late-open-{open_oid}',
            _this_session=False,
        )
        api.trades['tr-late-open-2'] = SimpleNamespace(
            trade_id='tr-late-open-2',
            order_id=open_oid,
            exchange_id=ex_a,
            instrument_id=inst_a,
            direction='BUY',
            offset='OPEN',
            price=1061.0,
            volume=2,
            trade_date_time=open_order_ns + 1_000_000,
        )
        api.positions[CONTRACT_A].pos_long = 2
        api.positions[CONTRACT_A].pos_long_his = 2
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        snap_revived = session.snapshot()
        revived_pos = snap_revived['symbols'][CONTRACT_A]['position']
        self.assertIsNotNone(revived_pos)
        self.assertEqual(revived_pos['owned'], 2)
        self.assertEqual(revived_pos['exit_target'], 0)
        self.assertTrue(revived_pos['entry_stopped'])
        revived_order = snap_revived['orders'][open_child]
        # Must NOT mislabel manual-resolution supersession as native terminal_conflict!
        self.assertFalse(bool(revived_order.get('terminal_conflict')))
        # Automatic maintenance MUST emit CANCEL for the remaining 3-lot open order!
        self.assertIn(open_oid, api.cancel_calls)

        # Broker confirms cancellation of remaining 3 lots -> protective exit IMMEDIATELY emits 2-lot close!
        api.orders[open_oid].status = 'FINISHED'
        api.orders[open_oid].volume_left = 3
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        snap_closing = session.snapshot()
        self.assertTrue(terminal(snap_closing['orders'][open_child]))
        day2_exits = [
            o for o in snap_closing['orders'].values()
            if o['contract_id'] == CONTRACT_A and o['effect'] == 'REDUCE' and o['native_trading_day'] == DAY_2
        ]
        self.assertEqual(len(day2_exits), 1)
        self.assertEqual(day2_exits[0]['original_qty'], 2)

        # Part B (P1 #2): Uncancellable newer UNKNOWN order MUST NOT consume excess and hide older ALIVE order!
        state_ex = session.snapshot()
        pos_ex = state_ex['symbols'][CONTRACT_A]['position']
        exit_child = day2_exits[0]['child_order_id']
        # Bind exit_child as ALIVE (2 lots), and add a newer 2-lot UNKNOWN close order -> excess=2.
        state_ex['orders'][exit_child].update(
            send_state='NATIVE_SEEN',
            native_id='nid-alive-older',
            broker_state='ALIVE',
            cancel_status=None,
            terminal_confirmed=False,
        )
        unk_child = 'child-newer-unknown-reduce'
        state_ex['orders'][unk_child] = dict(
            state_ex['orders'][exit_child],
            child_order_id=unk_child,
            attempt_id=unk_child,
            send_state='UNKNOWN',
            native_id=None,
            local_order_id=None,
            broker_state=None,
            cancel_status=None,
            terminal_confirmed=False,
        )
        pos_ex['children'].append(unk_child)
        effects_ex = session._controller.plan_maintenance(
            state_ex,
            state_ex['symbols'][CONTRACT_A],
            {'contract_id': CONTRACT_A, 'allow_cancel': True, 'market_permission': {'can_cancel': True}},
        )
        self.assertEqual([e['child_order_id'] for e in effects_ex], [exit_child])

        # Part C (P2 #4): prior retired-cycle ALIVE REDUCE order IS cancelled, while current cycle's REDUCE is preserved!
        state_prior = session.snapshot()
        prior_reduce_id = 'child-prior-cycle-reduce'
        state_prior['orders'][prior_reduce_id] = dict(
            state_prior['orders'][exit_child],
            child_order_id=prior_reduce_id,
            attempt_id=prior_reduce_id,
            position_id='position-retired-prior-cycle',
            send_state='NATIVE_SEEN',
            native_id='nid-prior-reduce-alive',
            broker_state='ALIVE',
            cancel_status=None,
            terminal_confirmed=False,
        )
        state_prior['orders'][exit_child].update(
            send_state='NATIVE_SEEN',
            native_id='nid-current-reduce-alive',
            broker_state='ALIVE',
            cancel_status=None,
            terminal_confirmed=False,
        )
        effects_prior = session._controller.plan_maintenance(
            state_prior,
            state_prior['symbols'][CONTRACT_A],
            {'contract_id': CONTRACT_A, 'allow_cancel': True, 'market_permission': {'can_cancel': True}},
        )
        self.assertEqual([e['child_order_id'] for e in effects_prior], [prior_reduce_id])

    def test_17_fully_filled_late_open_trade_without_order_ack_allows_protective_exit_and_settles(self):
        """P1 fix: 5/5 late open TRADE with permanently missing ORDER ack still allows protective exit without forging terminal."""
        acct_key = 'DEV:audit-round2-full-trade-only'
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(account_key=acct_key)

        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('open timeout on day 1'))
            if symbol == CONTRACT_A and offset == 'OPEN'
            else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        open_child = [
            e['child_order_id'] for e in rec['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        open_oid = adapter.order_id(open_child)
        open_order_ns = int(clock.utc.timestamp()) * 10**9
        api.insert_fault_hook = None

        # Roll to DAY_2 with flat broker position -> manual resolve settles position to retired_positions.
        api.orders.clear()
        api.trades.clear()
        self._fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        adapter.command(
            session,
            {
                'id': 'cmd-resolve-day1-open-full',
                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                'child_order_ids': [open_child],
                'expected_order_days': {open_child: DAY_1},
                'operator_confirmed': True,
            },
        )
        self.assertIsNone(session.snapshot()['symbols'][CONTRACT_A]['position'])

        # Late 5/5 TRADE ONLY (NO ORDER object in api.orders!) + broker position=5 arrives via adapter.step()!
        ex_a, inst_a = CONTRACT_A.split('.', 1)
        api.trades['tr-late-full-open-5'] = SimpleNamespace(
            trade_id='tr-late-full-open-5',
            order_id=open_oid,
            exchange_id=ex_a,
            instrument_id=inst_a,
            direction='BUY',
            offset='OPEN',
            price=1061.0,
            volume=5,
            trade_date_time=open_order_ns + 1_000_000,
        )
        api.positions[CONTRACT_A].pos_long = 5
        api.positions[CONTRACT_A].pos_long_his = 5
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        snap_exit = session.snapshot()
        open_rec = snap_exit['orders'][open_child]
        # terminal() stays strictly False (never forges terminal_confirmed), yet protective exit IS emitted!
        self.assertFalse(terminal(open_rec))
        self.assertFalse(open_rec['terminal_confirmed'])
        self.assertEqual(open_rec['send_state'], 'NATIVE_SEEN')
        self.assertEqual(open_rec['filled_qty'], 5)
        self.assertEqual(snap_exit['symbols'][CONTRACT_A]['position']['owned'], 5)
        self.assertEqual(snap_exit['symbols'][CONTRACT_A]['position']['exit_target'], 0)
        day2_exits = [
            o for o in snap_exit['orders'].values()
            if o['contract_id'] == CONTRACT_A and o['effect'] == 'REDUCE' and o['native_trading_day'] == DAY_2
        ]
        self.assertEqual(len(day2_exits), 1)
        self.assertEqual(day2_exits[0]['original_qty'], 5)
        # Zero new OPEN orders emitted on DAY_2.
        self.assertEqual(
            [o for o in snap_exit['orders'].values() if o['effect'] == 'OPEN' and o['native_trading_day'] == DAY_2],
            [],
        )

        # Fill the Day 2 protective exit -> ledger owned=0, broker pos=0, zero conflicts, zero duplicate closes!
        exit_child = day2_exits[0]['child_order_id']
        exit_oid = adapter.order_id(exit_child)
        api.positions[CONTRACT_A].pos_long_his = 0
        self._fill_order(
            api, clock, exit_oid, contract_id=CONTRACT_A, qty=5, price=1050.0,
            offset=day2_exits[0]['native_offset'], direction='SELL',
        )
        calls_after_exit = len(api.calls)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        snap_flat = session.snapshot()
        self.assertEqual(api.positions[CONTRACT_A].pos_long, 0)
        self.assertTrue(terminal(snap_flat['orders'][exit_child]))
        self.assertFalse(snap_flat['symbols'][CONTRACT_A].get('native_conflicts'))
        self.assertEqual(snap_flat['symbols'][CONTRACT_A]['position']['owned'], 0)
        self.assertEqual(len(api.calls), calls_after_exit)
        # Once the missing Day 1 ORDER ack finally arrives, position settles cleanly to None!
        api.orders[open_oid] = SimpleNamespace(
            order_id=open_oid,
            exchange_id=ex_a,
            instrument_id=inst_a,
            direction='BUY',
            offset='OPEN',
            volume_orign=5,
            volume_left=0,
            limit_price=float(open_rec['limit_price']),
            status='FINISHED',
            is_error=False,
            last_msg='',
            insert_date_time=open_order_ns,
            exchange_order_id=f'ex-late-ack-{open_oid}',
            _this_session=False,
        )
        clock.advance(6_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertTrue(terminal(session.snapshot()['orders'][open_child]))
        self.assertIsNone(session.snapshot()['symbols'][CONTRACT_A]['position'])

    def test_18_exhausted_cancel_retries_do_not_mask_older_cancellable_order_full_chain(self):
        """P2 fix (full Adapter->Runner->Journal chain): cancel-exhausted newer order must not hide older cancellable ALIVE order."""
        acct_key = 'DEV:audit-round2-cancel-exhausted'
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(account_key=acct_key)
        self._open_and_fill(clock, api, adapter, session, CONTRACT_A)

        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('close timeout on day 1'))
            if symbol == CONTRACT_A and offset != 'OPEN'
            else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close1_child = [
            e['child_order_id'] for e in rec['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        close1_oid = adapter.order_id(close1_child)
        close1_ns = int(clock.utc.timestamp()) * 10**9
        api.insert_fault_hook = None

        api.orders.clear()
        api.trades.clear()
        api.positions[CONTRACT_A].pos_long = 5
        api.positions[CONTRACT_A].pos_long_today = 0
        api.positions[CONTRACT_A].pos_long_his = 5
        self._fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        # Manual resolve Day 1 close -> Day 2 emits replacement close2 (5 lots).
        adapter.command(
            session,
            {
                'id': 'cmd-resolve-exhausted-test',
                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                'child_order_ids': [close1_child],
                'expected_order_days': {close1_child: DAY_1},
                'operator_confirmed': True,
            },
        )
        snap_res = session.snapshot()
        close2 = [
            o for o in snap_res['orders'].values()
            if o['contract_id'] == CONTRACT_A and o['effect'] == 'REDUCE' and o['native_trading_day'] == DAY_2
        ][0]
        close2_child = close2['child_order_id']
        close2_oid = adapter.order_id(close2_child)
        api.orders[close2_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[close2_oid].exchange_order_id = f'ex-{close2_oid}'
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        # Exhaust cancel retries on close2 (attempt == 12, still ALIVE + CALL_RETURNED).
        session._state['orders'][close2_child]['cancel_status'] = 'CALL_RETURNED'
        session._state['orders'][close2_child]['cancel_attempt'] = 12
        session._state['orders'][close2_child]['cancel_seq'] = 12
        session._journal.save(session._state)

        # Now late ALIVE ORDER ack arrives for older close1 via real adapter.step()!
        ex_a, inst_a = CONTRACT_A.split('.', 1)
        close1_rec = session.snapshot()['orders'][close1_child]
        api.orders[close1_oid] = SimpleNamespace(
            order_id=close1_oid,
            exchange_id=ex_a,
            instrument_id=inst_a,
            direction=close1_rec['direction'],
            offset=close1_rec['native_offset'],
            volume_orign=close1_rec['original_qty'],
            volume_left=close1_rec['original_qty'],
            limit_price=float(close1_rec['limit_price']),
            status='ALIVE',
            is_error=False,
            last_msg='',
            insert_date_time=close1_ns,
            exchange_order_id=f'ex-revived-{close1_oid}',
            _this_session=False,
        )
        cancels_before = len(api.cancel_calls)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1045.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        # Exhausted close2 MUST NOT mask close1 -> adapter.step() cancels close1 while keeping close2's reservation!
        self.assertIn(close1_oid, api.cancel_calls[cancels_before:])
        self.assertNotIn(close2_oid, api.cancel_calls[cancels_before:])
        snap_after = session.snapshot()
        self.assertFalse(terminal(snap_after['orders'][close2_child]))
        self.assertEqual(snap_after['orders'][close2_child]['cancel_status'], 'CALL_RETURNED')

    def test_19_limit_locked_late_revival_and_timed_out_probe_commit_gap_recovery(self):
        """P2 fault tests: limit-down locked late revival preserves exit_target; TIMED_OUT commit-gap presence supersedes."""
        # Part A: Limit-down locked quote during late open revival preserves exit_target=0, zero dup sends, exits on unlock.
        acct_lim = 'DEV:audit-round2-limit-lock'
        _db, clock, api, adapter, session, _prof, _cal = self._make_env(account_key=acct_lim)
        api.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('open timeout'))
            if symbol == CONTRACT_A and offset == 'OPEN'
            else None
        )
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        open_child = [
            e['child_order_id'] for e in rec['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        open_oid = adapter.order_id(open_child)
        open_ns = int(clock.utc.timestamp()) * 10**9
        api.insert_fault_hook = None

        api.orders.clear()
        api.trades.clear()
        self._fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        adapter.command(
            session,
            {
                'id': 'cmd-resolve-limit-lock',
                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                'child_order_ids': [open_child],
                'expected_order_days': {open_child: DAY_1},
                'operator_confirmed': True,
            },
        )

        # Simulate limit-down locked market (no legal bid price / invalid quote side) when late 5/5 open TRADE arrives!
        ex_a, inst_a = CONTRACT_A.split('.', 1)
        api.trades['tr-limit-lock-open-5'] = SimpleNamespace(
            trade_id='tr-limit-lock-open-5',
            order_id=open_oid,
            exchange_id=ex_a,
            instrument_id=inst_a,
            direction='BUY',
            offset='OPEN',
            price=1061.0,
            volume=5,
            trade_date_time=open_ns + 1_000_000,
        )
        api.positions[CONTRACT_A].pos_long = 5
        api.positions[CONTRACT_A].pos_long_his = 5
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=900.0)
        api.quotes[CONTRACT_A].bid_price1 = float('nan')
        api.quotes[CONTRACT_A].ask_price1 = float('nan')
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        calls_before_lock = len(api.calls)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)

        snap_locked = session.snapshot()
        self.assertEqual(snap_locked['symbols'][CONTRACT_A]['position']['owned'], 5)
        self.assertEqual(snap_locked['symbols'][CONTRACT_A]['position']['exit_target'], 0)
        # Protective exit queues exactly ONE 5-lot SELL clamped to lower_limit (900.0) with zero OPENs!
        locked_sends = api.calls[calls_before_lock:]
        self.assertEqual(len(locked_sends), 1)
        self.assertEqual(locked_sends[0][0], CONTRACT_A)
        self.assertEqual(locked_sends[0][1], 'SELL')
        self.assertEqual(locked_sends[0][3], 5)
        self.assertEqual(float(locked_sends[0][4]), 900.0)

        # Acknowledge resting limit-down sell as ALIVE; repeated limit-down ticks MUST NOT duplicate orders!
        lim_oid = locked_sends[0][5]
        api.orders[lim_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[lim_oid].exchange_order_id = f'ex-lim-{lim_oid}'
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=900.0)
        api.quotes[CONTRACT_A].bid_price1 = float('nan')
        api.quotes[CONTRACT_A].ask_price1 = float('nan')
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(len(api.calls), calls_before_lock + 1)
        self.assertEqual(session.snapshot()['symbols'][CONTRACT_A]['position']['exit_target'], 0)

        # Board unlocks -> resting limit-down sell fills cleanly, flat position with zero conflicts!
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=920.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        api.positions[CONTRACT_A].pos_long_his = 0
        self._fill_order(
            api, clock, lim_oid, contract_id=CONTRACT_A, qty=5, price=920.0,
            offset=locked_sends[0][2], direction='SELL',
        )
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(api.positions[CONTRACT_A].pos_long, 0)
        self.assertEqual(session.snapshot()['symbols'][CONTRACT_A]['position']['owned'], 0)
        self.assertEqual(len(api.calls), calls_before_lock + 1)

        # Part B: TIMED_OUT probe returns positive presence in the EXACT gap right as session.command commits ->
        # the immediate post-command step() supersedes manual resolution BEFORE any replacement close is emitted!
        acct_gap = 'DEV:audit-round2-commit-gap'
        gap_entered = Event()
        gap_release = Event()
        self.addCleanup(gap_release.set)
        oid_box = {'oid': None}

        def gap_positive_probe():
            gap_entered.set()
            gap_release.wait(timeout=10.0)
            return {
                'order_ids': frozenset({oid_box['oid']}) if oid_box['oid'] else frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': acct_gap,
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        _db2, clock2, api2, adapter2, session2, _prof2, _cal2 = self._make_env(
            account_key=acct_gap,
            broker_snapshot_probe=gap_positive_probe,
        )
        self._open_and_fill(clock2, api2, adapter2, session2, CONTRACT_A)
        api2.insert_fault_hook = lambda *, symbol, offset, **_kw: (
            (_ for _ in ()).throw(RuntimeError('close timeout'))
            if symbol == CONTRACT_A and offset != 'OPEN'
            else None
        )
        clock2.advance(1_000)
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1055.0)
        rec2 = adapter2.step(session2, trading_day=DAY_1, complete=True, force_full_round=True)
        close_child2 = [
            e['child_order_id'] for e in rec2['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A
        ][0]
        oid_box['oid'] = adapter2.order_id(close_child2)
        api2.insert_fault_hook = None

        api2.orders.clear()
        api2.trades.clear()
        api2.positions[CONTRACT_A].pos_long = 5
        api2.positions[CONTRACT_A].pos_long_today = 0
        api2.positions[CONTRACT_A].pos_long_his = 5
        self._fast_forward(clock2, adapter2, f'{DAY_2}T01:10:00+00:00')
        api2.update_quote(CONTRACT_A, clock2.utc.isoformat(), last=1045.0, lowest=1020.0, highest=1061.0)
        api2.update_quote(CONTRACT_B, clock2.utc.isoformat(), last=1055.0)
        adapter2.step(session2, trading_day=DAY_2, complete=True, force_full_round=True)

        adapter2._LOCAL_ORDER_PROBE_TIMEOUT_SECONDS = 0.05
        st, _tid = adapter2._start_or_reuse_probe(
            gap_positive_probe,
            mode='AUTO_DIAGNOSTIC',
            target_child_ids=[close_child2],
            expected_day=DAY_2,
            now_ns=time.monotonic_ns(),
            current_td_epoch=adapter2._current_trade_epoch(),
            adapter_epoch=adapter2.epoch,
            enforce_cooldown=False,
        )
        self.assertEqual(st, 'STARTED')
        self.assertTrue(gap_entered.wait(timeout=3.0))
        with adapter2._probe_lock_obj():
            adapter2._probe_task['started_ns'] -= int(5.0 * 1_000_000_000)
        self.assertTrue(adapter2._reap_timed_out_probe(time.monotonic_ns()))

        # Wrap session2.command so the TIMED_OUT probe thread finishes with positive presence DURING commit!
        orig_command = session2.command

        def racing_command(cmd, **kw):
            res = orig_command(cmd, **kw)
            gap_release.set()
            self._wait_probe_idle(adapter2)
            return res

        session2.command = racing_command
        calls_before_gap = len(api2.calls)
        adapter2.command(
            session2,
            {
                'id': 'cmd-resolve-commit-gap',
                'action': 'RESOLVE_CROSS_DAY_ORDERS',
                'child_order_ids': [close_child2],
                'expected_order_days': {close_child2: DAY_1},
                'operator_confirmed': True,
            },
        )
        snap_gap = session2.snapshot()
        # Positive evidence superseded BEFORE any replacement close order was sent!
        self.assertEqual(len(api2.calls), calls_before_gap)
        self.assertTrue(bool(snap_gap['orders'][close_child2].get('broker_presence_observed')))
        self.assertTrue(snap_gap['orders'][close_child2]['cross_day_manual_resolution']['superseded_by_broker_presence'])
        self.assertFalse(terminal(snap_gap['orders'][close_child2]))
        self.assertFalse(snap_gap['running'])


if __name__ == '__main__':
    unittest.main()
