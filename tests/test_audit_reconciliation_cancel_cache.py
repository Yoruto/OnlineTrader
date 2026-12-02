"""Fault-injection and concurrency regression tests for second-round audit P1/P2 fixes.

Covers:
1. Stale CALL_RETURNED order isolation (contract-level, preserving risk reservation for
   both OPEN and CLOSE orders, without affecting other normal contracts).
2. Late broker ORDER/TRADE ack recovery without state-machine conflict.
3. Trade-before-order-ack forbidding negative reconciliation even during explicit RECONCILE.
4. Disconnect/reconnect invalidating in-flight background probes and MD-only reconnect
   not advancing td_source_epoch.
5. Trading day switch forbidding negative reconciliation across DsvSdkAdapter and controller.
6. Explicit operator RECONCILE recovery with dual-source verified complete snapshots and
   fail-closed rejection of insufficient/incomplete probes.
7. Cancel command feedback matching current effect_id/cancel_seq dispatch result (immune to
   historical failures) and distinguishing batch partial success/failure.
8. Manual cancel bypassing the auto 12-attempt cap while enforcing minimum send interval
   and broker/SDK risk controls.
9. Unified-checkpoint read consistency for broker_report, load_standalone_report_from_cache,
   and recent_history under concurrent SQLite WAL writes.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.contracts.codec import payload_hash
from online_trader.dsv_runtime.controller import CancelNotAttempted, ExplicitOrderController, terminal
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner, _summarize_cancel_command_reason
from online_trader.errors import TraderError
from online_trader.gateway.tqkq import TqKqPort
from online_trader.runtime.account_cache import broker_report, initialize_cache, recent_history
from online_trader.runtime.export import load_standalone_report_from_cache
from online_trader.runtime.startup_metadata import SDK_VERSION
from online_trader.scheduling.calendar import TradingCalendar


CONTRACT_A = 'DCE.p2701'
CONTRACT_B = 'DCE.m2701'
DAY_1 = '2026-11-13'
DAY_2 = '2026-11-16'
BEIJING = timezone(timedelta(hours=8))


class _FakeClock:
    def __init__(self, utc: str, monotonic_ms: int = 1_000):
        self.utc = datetime.fromisoformat(utc)
        self.monotonic_ms = monotonic_ms

    def __call__(self):
        return self.utc, self.monotonic_ms

    def advance(self, milliseconds: int) -> None:
        self.utc += timedelta(milliseconds=milliseconds)
        self.monotonic_ms += milliseconds


class _MultiContractSdkDouble:
    """Offline SDK double for two contracts supporting synthetic LOCAL_ORDER fault injection."""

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
            available=500000, balance=500000, margin=0, frozen_margin=0, risk_ratio=0,
        )
        self.orders: dict[str, SimpleNamespace] = {}
        self.trades: dict[str, SimpleNamespace] = {}
        self.calls: list[tuple] = []
        self.cancel_calls: list[str] = []

    def update_quote(
        self,
        contract_id: str,
        iso_utc: str,
        *,
        last: float | None = None,
        bid1: float | None = None,
        ask1: float | None = None,
        lowest: float | None = None,
        highest: float | None = None,
    ) -> None:
        q = self.quotes[contract_id]
        dt = datetime.fromisoformat(iso_utc)
        q.datetime = dt.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M:%S.%f')
        if last is not None:
            q.last_price = last
            q.ask_price1 = last if ask1 is None else ask1
            q.bid_price1 = (last - q.price_tick) if bid1 is None else bid1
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
        # Create TqSdk-shaped synthetic LOCAL_ORDER placeholder (insert_date_time=0, no exchange_order_id).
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
        return self.orders[order_id]

    def cancel_order(self, order_id, account=None):
        self.cancel_calls.append(order_id)
        return self.orders.get(order_id)


def _build_profile(contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B), *, order_volume: int = 5) -> DsvProfile:
    settings = load_confirmed_baseline()[0].to_settings()
    settings['trade'].update({
        'continuation_entry': False,
        'no_chase_after_act': False,
        'passive_entry_first': False,
        'max_quote_age_seconds': 60,
        'entry_confirm_timeout': 120,
        'stale_force_close_seconds': 0,
        'close_before_seconds': 30,
        'no_open_after_open': False,
        'participate_auction': True,
    })
    template = dict(settings['symbols'][0])
    symbols = []
    for cid in contracts:
        row = dict(template)
        row.update({
            'name': cid,
            'code': cid,
            'order_volume': order_volume,
            'open_offset': 40,
            'stop_offset': 10,
            'profit_offset': 20,
        })
        symbols.append(row)
    settings['symbols'] = symbols
    return DsvProfile.from_settings(settings)


def _build_calendar(
    contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B),
    days: tuple[str, ...] = (DAY_1, DAY_2),
) -> TradingCalendar:
    sessions = [
        {
            'session_id': f'day-{day}',
            'trading_day': day,
            'open_utc': f'{day}T01:00:00Z',
            'close_utc': f'{day}T07:00:00Z',
            'is_opening_session': True,
            'force_close_at_end': False,
        }
        for day in days
    ]
    return TradingCalendar.from_record({
        'schema_version': 'TRADING_CALENDAR/1',
        'calendar_id': 'audit-reconcile',
        'calendar_version': '1',
        'complete': True,
        'coverage_from_utc': f'{days[0]}T00:00:00Z',
        'coverage_to_utc': f'{days[-1]}T10:00:00Z',
        'contracts': [{'contract_id': cid, 'sessions': sessions} for cid in contracts],
    })


def _insert_snapshot_row(
    db: sqlite3.Connection,
    *,
    account_key: str,
    snapshot_id: str,
    day: str,
    balance: str,
    trades: list[dict],
    orders: list[dict] | None = None,
    observed_at_utc: str = '2026-11-13T02:00:00Z',
    complete: int = 1,
) -> None:
    payload = {
        'account_key': account_key,
        'snapshot_id': snapshot_id,
        'trading_day': day,
        'gateway_identity': 'gw-1',
        'source_epoch': 1,
        'complete': bool(complete),
        'funds': {
            'pre_balance': '100000',
            'balance': balance,
            'available': balance,
            'margin': '0',
        },
        'positions': [],
        'orders': list(orders or []),
        'trades': list(trades),
    }
    raw = json.dumps(payload, sort_keys=True)
    db.execute(
        '''INSERT INTO broker_snapshots
            (snapshot_id, trading_day, gateway_identity, source_epoch, observed_at_utc, complete, payload_json, payload_hash)
            VALUES(?,?,?,?,?,?,?,?)''',
        (snapshot_id, day, 'gw-1', 1, observed_at_utc, complete, raw, f'hash-{snapshot_id}'),
    )


class TestOrderReconciliationAuditFixes(unittest.TestCase):
    def _make_standalone_env(
        self,
        *,
        contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B),
        broker_snapshot_probe=None,
        account_key: str = 'DEV:audit-reconcile',
    ):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = _FakeClock(f'{DAY_1}T01:10:00+00:00')
        api = _MultiContractSdkDouble(contracts)
        for cid in contracts:
            api.update_quote(cid, clock.utc.isoformat(), last=1055.0, lowest=1020.0, highest=1088.0)
        profile = _build_profile(contracts)
        calendar = _build_calendar(contracts)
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
        session = DsvSession(
            Path(tmp.name) / 'journal.sqlite',
            account_key=account_key,
            provider='OFFLINE',
            trading_day=DAY_1,
            profile=profile,
            port=adapter,
        )
        self.addCleanup(session.close)
        # Initial sync & arm entries
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        adapter.command(session, {'id': 'cmd-start', 'action': 'START'})
        return tmp, clock, api, adapter, session

    def _open_and_fill_contract_a(self, clock, api, adapter, session) -> str:
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0, lowest=1020.0, highest=1088.0)
        receipt = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        send_effects = [e for e in receipt['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A]
        self.assertEqual(len(send_effects), 1)
        open_child = send_effects[0]['child_order_id']
        open_oid = adapter.order_id(open_child)
        now_ns = int(clock.utc.timestamp()) * 10**9
        order_obj = api.orders[open_oid]
        order_obj.insert_date_time = now_ns
        order_obj.exchange_order_id = f'ex-{open_oid}'
        order_obj.status = 'FINISHED'
        order_obj.volume_left = 0
        api.trades[f'tr-{open_oid}'] = SimpleNamespace(
            trade_id=f'tr-{open_oid}',
            order_id=open_oid,
            exchange_id='DCE',
            instrument_id='p2701',
            direction='BUY',
            offset='OPEN',
            price=1061.0,
            volume=5,
            trade_date_time=now_ns + 1_000_000,
        )
        api.positions[CONTRACT_A].pos_long = 5
        api.positions[CONTRACT_A].pos_long_today = 5
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertEqual(session.snapshot()['symbols'][CONTRACT_A]['position']['owned'], 5)
        return open_child

    def _trigger_stale_close_on_contract_a(self, clock, api, adapter, session) -> tuple[str, str]:
        # Drop CONTRACT_A to 1050 (<= 1061 - 10 stop_offset) -> sends 5-lot CLOSE order in CALL_RETURNED
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0, lowest=1020.0, highest=1061.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0, lowest=1020.0, highest=1088.0)
        receipt = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        close_effects = [
            e for e in receipt['effects']
            if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A and e['native_offset'] != 'OPEN'
        ]
        self.assertEqual(len(close_effects), 1)
        close_child = close_effects[0]['child_order_id']
        close_oid = adapter.order_id(close_child)
        self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'CALL_RETURNED')
        # First observation records first_seen; backdate beyond _LOCAL_ORDER_STALE_SECONDS (no sleep).
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        entry = adapter._local_order_first_seen[close_child]
        entry['first_seen_ns'] -= int((adapter._LOCAL_ORDER_STALE_SECONDS + 5.0) * 1_000_000_000)
        return close_child, close_oid

    def test_stale_call_returned_close_preserves_reservation_and_isolates_only_affected_contract(self):
        probe_done = Event()

        def empty_complete_probe():
            try:
                return {
                    'order_ids': frozenset(),
                    'trade_order_ids': frozenset(),
                    'trading_day': DAY_1,
                    'account_key': 'DEV:audit-reconcile',
                    'complete': True,
                    'captured_ns': time.monotonic_ns(),
                }
            finally:
                probe_done.set()

        _tmp, clock, api, adapter, session = self._make_standalone_env(
            broker_snapshot_probe=empty_complete_probe,
        )
        self._open_and_fill_contract_a(clock, api, adapter, session)
        close_child, _close_oid = self._trigger_stale_close_on_contract_a(clock, api, adapter, session)
        sends_before = len(api.calls)

        # Round 1 past stale threshold: isolates CONTRACT_A, starts background probe, does NOT block CONTRACT_B!
        # Meanwhile CONTRACT_B triggers a valid breakout at 1061.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0, lowest=1020.0, highest=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

        self.assertTrue(probe_done.wait(timeout=3.0), 'Background probe did not finish')
        # Give probe finally-block a deterministic turn to publish result under lock.
        deadline = time.monotonic() + 2.0
        while adapter.probe_status_summary()['in_flight'] and time.monotonic() < deadline:
            time.sleep(0.005)

        # Round 2 consumes completed empty probe result: MUST NOT terminate order or release reservation!
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1061.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

        snap = session.snapshot()
        self.assertTrue(snap['synchronized'])
        self.assertEqual((snap.get('sync_pending_by_contract') or {}).get(CONTRACT_A), [close_child])
        self.assertIsNone((snap.get('sync_pending_by_contract') or {}).get(CONTRACT_B))
        # CLOSE order stayed CALL_RETURNED (NOT DEFINITELY_NOT_SENT), reservation preserved -> zero duplicate closes!
        close_order = snap['orders'][close_child]
        self.assertEqual(close_order['send_state'], 'CALL_RETURNED')
        self.assertFalse(terminal(close_order))
        pos_a = snap['symbols'][CONTRACT_A]['position']
        self.assertEqual(session._controller.target_accounting(snap, pos_a, 'REDUCE').needed_qty, 0)
        # Only CONTRACT_B sent a new order; CONTRACT_A sent ZERO duplicate close orders!
        new_calls = api.calls[sends_before:]
        self.assertEqual([c[0] for c in new_calls], [CONTRACT_B])

    def test_late_order_and_trade_ack_recovers_stale_isolated_contract_without_error(self):
        probe_done = Event()

        def empty_complete_probe():
            try:
                return {
                    'order_ids': frozenset(),
                    'trade_order_ids': frozenset(),
                    'trading_day': DAY_1,
                    'account_key': 'DEV:audit-reconcile',
                    'complete': True,
                    'captured_ns': time.monotonic_ns(),
                }
            finally:
                probe_done.set()

        _tmp, clock, api, adapter, session = self._make_standalone_env(
            broker_snapshot_probe=empty_complete_probe,
        )
        self._open_and_fill_contract_a(clock, api, adapter, session)
        close_child, close_oid = self._trigger_stale_close_on_contract_a(clock, api, adapter, session)

        # Trigger isolation + background empty probe consumption
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertTrue(probe_done.wait(timeout=3.0))
        deadline = time.monotonic() + 2.0
        while adapter.probe_status_summary()['in_flight'] and time.monotonic() < deadline:
            time.sleep(0.005)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertEqual((session.snapshot().get('sync_pending_by_contract') or {}).get(CONTRACT_A), [close_child])

        # Late broker ORDER + TRADE arrives on main connection -> must bind cleanly with zero E_DSV_NATIVE_FACT!
        now_ns = int(clock.utc.timestamp()) * 10**9
        order_obj = api.orders[close_oid]
        order_obj.insert_date_time = now_ns
        order_obj.exchange_order_id = f'ex-late-{close_oid}'
        order_obj.status = 'FINISHED'
        order_obj.volume_left = 0
        api.trades[f'tr-{close_oid}'] = SimpleNamespace(
            trade_id=f'tr-{close_oid}',
            order_id=close_oid,
            exchange_id='DCE',
            instrument_id='p2701',
            direction='SELL',
            offset=order_obj.offset,
            price=1050.0,
            volume=5,
            trade_date_time=now_ns + 1_000_000,
        )
        api.positions[CONTRACT_A].pos_long = 0
        api.positions[CONTRACT_A].pos_long_today = 0

        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

        snap = session.snapshot()
        self.assertFalse(snap.get('sync_pending_by_contract'))
        self.assertEqual(snap['orders'][close_child]['send_state'], 'NATIVE_SEEN')
        self.assertEqual(snap['orders'][close_child]['broker_state'], 'FILLED')
        self.assertEqual(snap['orders'][close_child]['filled_qty'], 5)

    def test_trade_before_order_ack_forbids_negative_reconciliation_even_on_explicit_reconcile(self):
        def lagging_empty_probe():
            return {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-reconcile',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        _tmp, clock, api, adapter, session = self._make_standalone_env(
            broker_snapshot_probe=lagging_empty_probe,
        )
        self._open_and_fill_contract_a(clock, api, adapter, session)
        close_child, close_oid = self._trigger_stale_close_on_contract_a(clock, api, adapter, session)

        # Inject trade-before-order-ack on main connection (orders still has synthetic insert_date_time=0!)
        now_ns = int(clock.utc.timestamp()) * 10**9
        api.trades[f'tr-early-{close_oid}'] = SimpleNamespace(
            trade_id=f'tr-early-{close_oid}',
            order_id=close_oid,
            exchange_id='DCE',
            instrument_id='p2701',
            direction='SELL',
            offset=api.orders[close_oid].offset,
            price=1050.0,
            volume=5,
            trade_date_time=now_ns + 1_000_000,
        )

        # Early trade-before-order-ack immediately binds NATIVE_SEEN + filled_qty AND records presence veto!
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertIn(close_child, adapter._broker_presence_map())
        snap_early = session.snapshot()
        self.assertEqual(snap_early['orders'][close_child]['send_state'], 'NATIVE_SEEN')
        self.assertEqual(snap_early['orders'][close_child]['filled_qty'], 5)
        self.assertFalse(terminal(snap_early['orders'][close_child]))

        # Explicit operator RECONCILE with empty probe MUST NEVER revert NATIVE_SEEN to DEFINITELY_NOT_SENT!
        try:
            adapter.command(session, {'id': 'cmd-reconcile-trade-first', 'action': 'RECONCILE'})
        except TraderError as exc:
            self.assertEqual(exc.code, 'E_DSV_SYNC')
        self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'NATIVE_SEEN')
        self.assertEqual(session.snapshot()['orders'][close_child]['filled_qty'], 5)

        # Now real ORDER ack arrives -> pairs cleanly with the earlier trade!
        order_obj = api.orders[close_oid]
        order_obj.insert_date_time = now_ns
        order_obj.exchange_order_id = f'ex-{close_oid}'
        order_obj.status = 'FINISHED'
        order_obj.volume_left = 0
        api.positions[CONTRACT_A].pos_long = 0
        api.positions[CONTRACT_A].pos_long_today = 0

        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        snap = session.snapshot()
        self.assertFalse(snap.get('sync_pending_by_contract'))
        self.assertEqual(snap['orders'][close_child]['filled_qty'], 5)
        self.assertEqual(snap['orders'][close_child]['send_state'], 'NATIVE_SEEN')

    def test_disconnect_invalidates_inflight_probe_and_md_only_reconnect_does_not_reconcile_unknown(self):
        probe_entered = Event()
        probe_release = Event()
        probe_exited = Event()

        def blocking_probe():
            probe_entered.set()
            probe_release.wait(timeout=5.0)
            try:
                return {
                    'order_ids': frozenset(),
                    'trade_order_ids': frozenset(),
                    'trading_day': DAY_1,
                    'account_key': 'DEV:audit-reconcile',
                    'complete': True,
                    'captured_ns': time.monotonic_ns(),
                }
            finally:
                probe_exited.set()

        _tmp, clock, api, adapter, session = self._make_standalone_env(
            broker_snapshot_probe=blocking_probe,
        )
        self._open_and_fill_contract_a(clock, api, adapter, session)
        _close_child, _close_oid = self._trigger_stale_close_on_contract_a(clock, api, adapter, session)

        # Start background probe and wait until it is actively executing.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertTrue(probe_entered.wait(timeout=3.0))

        # Disconnect while probe is still in flight -> generation advances & stale state cleared.
        gen_before = adapter._local_probe_generation
        adapter.disconnect(session)
        self.assertEqual(adapter._local_probe_generation, gen_before + 1)
        self.assertEqual(adapter._local_order_first_seen, {})

        # Release the pre-disconnect probe thread and wait for its finally block.
        probe_release.set()
        self.assertTrue(probe_exited.wait(timeout=3.0))
        deadline = time.monotonic() + 2.0
        while adapter.probe_status_summary()['in_flight'] and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertEqual(adapter.probe_status_summary()['state'], 'IDLE')

        # Part B: MD-only reconnect on TqKqPort increments source_epoch but NOT td_source_epoch.
        notify = {}
        fake_port = TqKqPort.__new__(TqKqPort)
        fake_port.api = SimpleNamespace(_data={'notify': notify})
        fake_port.clock = None
        fake_port.quotes = {}
        fake_port._known_notifications = set()
        fake_port._transport_up = True
        fake_port._md_transport_up = True
        fake_port._td_transport_up = True
        fake_port.fault = False
        fake_port.source_epoch = 1
        fake_port.td_source_epoch = 1
        fake_port.last_poll_updated = False
        fake_port._quote_trace = None

        with patch('online_trader.gateway.tqkq.wait_update_slice', return_value=(True, 'WAIT')):
            notify['n-md'] = {'code': 2019112902, 'content': '与行情服务器重连成功', 'url': 'wss://md'}
            fake_port.poll_updates(0.01)
            self.assertEqual(fake_port.source_epoch, 2)
            self.assertEqual(fake_port.td_source_epoch, 1)

            # Bind fake_port as adapter.connection and record an UNKNOWN order at td_source_epoch=1.
            adapter.connection = fake_port
            unk_state = {
                'trading_day': DAY_1,
                'orders': {
                    'c-unk-md': {
                        'child_order_id': 'c-unk-md',
                        'contract_id': CONTRACT_A,
                        'send_state': 'UNKNOWN',
                        'native_id': None,
                        'broker_state': None,
                        'filled_qty': 0,
                        'terminal_confirmed': False,
                        'reported_fill_qty': 0,
                        'native_trading_day': DAY_1,
                    },
                },
            }
            adapter._record_unknown_snapshots(unk_state, trading_day=DAY_1)
            # Another MD-only reconnect MUST NOT reconcile UNKNOWN!
            notify['n-md-2'] = {'code': 2019112902, 'content': '行情重连成功', 'url': 'wss://md'}
            fake_port.poll_updates(0.01)
            self.assertEqual(fake_port.source_epoch, 3)
            self.assertEqual(fake_port.td_source_epoch, 1)
            self.assertEqual(
                adapter._absent_unknown_orders(
                    unk_state, {}, {}, [], reconcile=True, snapshot_complete=True, trading_day=DAY_1,
                ),
                [],
            )

            # Genuine TD reconnect increments td_source_epoch -> now reconciles UNKNOWN on same day!
            notify['n-td'] = {'code': 2019112902, 'content': '与交易服务器重连成功', 'url': 'wss://td'}
            fake_port.poll_updates(0.01)
            self.assertEqual(fake_port.td_source_epoch, 2)
            self.assertEqual(
                adapter._absent_unknown_orders(
                    unk_state, {}, {}, [], reconcile=True, snapshot_complete=True, trading_day=DAY_1,
                ),
                ['c-unk-md'],
            )

    def test_trading_day_switch_forbids_negative_reconciliation_for_unknown_and_call_returned(self):
        _tmp, _clock, _api, adapter, session = self._make_standalone_env(
            broker_snapshot_probe=lambda: {
                'order_ids': frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_2,
                'account_key': 'DEV:audit-reconcile',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            },
        )
        conn = SimpleNamespace(broker_connected=True, source_epoch=1, td_source_epoch=1, complete=lambda: True)
        adapter.connection = conn
        unk_order = {
            'child_order_id': 'c-unk-day1',
            'contract_id': CONTRACT_A,
            'position_id': 'p-1',
            'effect': 'REDUCE',
            'send_state': 'UNKNOWN',
            'native_id': None,
            'broker_state': None,
            'filled_qty': 0,
            'terminal_confirmed': False,
            'reported_fill_qty': 0,
            'native_trading_day': DAY_1,
        }
        call_ret_order = dict(unk_order, child_order_id='c-callret-day1', send_state='CALL_RETURNED')
        state = {
            'trading_day': DAY_2,
            'sync_pending_by_contract': {CONTRACT_A: ['c-callret-day1']},
            'symbols': {CONTRACT_A: {'position': None}},
            'orders': {'c-unk-day1': unk_order, 'c-callret-day1': call_ret_order},
        }
        adapter._record_unknown_snapshots(state, trading_day=DAY_1)
        # TD epoch advances across trading day change (DAY_1 -> DAY_2)
        conn.source_epoch = 2
        conn.td_source_epoch = 2
        self.assertEqual(
            adapter._absent_unknown_orders(
                state, {}, {}, [], reconcile=True, snapshot_complete=True, trading_day=DAY_2,
            ),
            [],
        )
        # Explicit reconcile on DAY_2 also refuses to negatively reconcile DAY_1 CALL_RETURNED order.
        self.assertEqual(
            adapter._verify_reconcile_absent_orders(state, day=DAY_2, complete_fn=lambda: True),
            set(),
        )
        # Defense-in-depth in controller.confirm_absent rejects cross-day frame with E_DSV_SCOPE.
        with self.assertRaises(TraderError) as ctx:
            session._controller.confirm_absent(
                state,
                'c-unk-day1',
                frame={'id': 'f-day2', 'sequence': 9, 'trading_day': DAY_2, 'broker_order_snapshot_complete': True},
            )
        self.assertEqual(ctx.exception.code, 'E_DSV_SCOPE')

    def test_explicit_operator_reconcile_recovers_stale_close_and_rejects_insufficient_probes(self):
        probe_box = {'fn': lambda: (frozenset(), frozenset())}  # Legacy 2-tuple -> insufficient!

        _tmp, clock, api, adapter, session = self._make_standalone_env(
            broker_snapshot_probe=lambda: probe_box['fn'](),
        )
        self._open_and_fill_contract_a(clock, api, adapter, session)
        close_child, close_oid = self._trigger_stale_close_on_contract_a(clock, api, adapter, session)

        # Isolate CONTRACT_A via stale timeout.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        self.assertEqual((session.snapshot().get('sync_pending_by_contract') or {}).get(CONTRACT_A), [close_child])

        def _wait_probe_idle():
            deadline = time.monotonic() + 3.0
            while adapter.probe_status_summary()['in_flight'] and time.monotonic() < deadline:
                time.sleep(0.005)

        # Wait for any initial background diagnostic probe to finish before testing operator RECONCILE.
        _wait_probe_idle()

        # Insufficient probes MUST fail closed without blocking the Owner thread during RECONCILE.
        insufficient_payloads = [
            lambda: (frozenset(), frozenset()),
            lambda: {
                'order_ids': frozenset(), 'trade_order_ids': frozenset(),
                'trading_day': DAY_1, 'account_key': 'DEV:audit-reconcile',
                'complete': False, 'captured_ns': time.monotonic_ns(),
            },
            lambda: {
                'order_ids': frozenset(), 'trade_order_ids': frozenset(),
                'trading_day': DAY_1, 'account_key': 'DEV:wrong-account',
                'complete': True, 'captured_ns': time.monotonic_ns(),
            },
            lambda: {
                'order_ids': frozenset(), 'trade_order_ids': frozenset(),
                'trading_day': DAY_2, 'account_key': 'DEV:audit-reconcile',
                'complete': True, 'captured_ns': time.monotonic_ns(),
            },
            lambda: {
                'order_ids': frozenset(), 'trade_order_ids': frozenset(),
                'trading_day': DAY_1, 'account_key': 'DEV:audit-reconcile',
                'complete': True, 'captured_ns': 1,  # Older than started_ns!
            },
        ]
        for idx, bad_fn in enumerate(insufficient_payloads):
            probe_box['fn'] = bad_fn
            rec = adapter.command(session, {'id': f'cmd-bad-reconcile-{idx}', 'action': 'RECONCILE'})
            self.assertIn(
                rec['decisions'][0]['reason'],
                {'BROKER_RECONCILE_PROBE_STARTED', 'BROKER_RECONCILE_PROBE_IN_PROGRESS'},
            )
            _wait_probe_idle()
            clock.advance(1_000)
            api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
            api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
            adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
            self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'CALL_RETURNED')
            self.assertEqual((session.snapshot().get('sync_pending_by_contract') or {}).get(CONTRACT_A), [close_child])

        # Now provide a valid complete same-day probe proving absence -> async RECONCILE recovers cleanly!
        probe_box['fn'] = lambda: {
            'order_ids': frozenset(),
            'trade_order_ids': frozenset(),
            'trading_day': DAY_1,
            'account_key': 'DEV:audit-reconcile',
            'complete': True,
            'captured_ns': time.monotonic_ns(),
        }
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        start_receipt = adapter.command(session, {'id': 'cmd-good-reconcile-start', 'action': 'RECONCILE'})
        self.assertIn(
            start_receipt['decisions'][0]['reason'],
            {'BROKER_RECONCILE_PROBE_STARTED', 'BROKER_RECONCILE_PROBE_IN_PROGRESS'},
        )
        _wait_probe_idle()
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        receipt = adapter.command(session, {'id': 'cmd-good-reconcile', 'action': 'RECONCILE'})
        self.assertEqual(receipt['decisions'][0]['reason'], 'BROKER_FACTS_RECONCILED')
        snap = session.snapshot()
        self.assertFalse(snap.get('sync_pending_by_contract'))
        self.assertEqual(snap['orders'][close_child]['send_state'], 'DEFINITELY_NOT_SENT')
        self.assertTrue(terminal(snap['orders'][close_child]))
        # Close reservation was safely released on RECONCILE and replacement 5-lot close order was emitted!
        self.assertIn(close_oid, api.orders)
        close_orders = [
            o for o in snap['orders'].values()
            if o['contract_id'] == CONTRACT_A and o['effect'] == 'REDUCE'
        ]
        self.assertEqual(len(close_orders), 2)
        replacement = [o for o in close_orders if o['child_order_id'] != close_child][0]
        self.assertEqual(replacement['original_qty'], 5)
        self.assertEqual(replacement['send_state'], 'CALL_RETURNED')
        # Dead synthetic local order for the reconciled child does not crash subsequent step().
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

    def test_probe_found_on_broker_permanently_vetoes_reconcile_absence(self):
        probe_box = {'found': True}

        def switching_probe():
            return {
                'order_ids': frozenset({close_oid}) if probe_box['found'] else frozenset(),
                'trade_order_ids': frozenset(),
                'trading_day': DAY_1,
                'account_key': 'DEV:audit-reconcile',
                'complete': True,
                'captured_ns': time.monotonic_ns(),
            }

        _tmp, clock, api, adapter, session = self._make_standalone_env(
            broker_snapshot_probe=switching_probe,
        )
        self._open_and_fill_contract_a(clock, api, adapter, session)
        close_child, close_oid = self._trigger_stale_close_on_contract_a(clock, api, adapter, session)

        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1050.0)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=1055.0)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

        # First RECONCILE observes order exists on broker -> vetoes child_id.
        with self.assertRaises(TraderError):
            adapter.command(session, {'id': 'cmd-rec-found', 'action': 'RECONCILE'})
        self.assertIn(close_child, adapter._broker_presence_map())

        # Even if a later probe returns empty, prior FOUND_ON_BROKER veto forbids confirm_absent!
        probe_box['found'] = False
        with self.assertRaises(TraderError):
            adapter.command(session, {'id': 'cmd-rec-vetoed', 'action': 'RECONCILE'})
        self.assertEqual(session.snapshot()['orders'][close_child]['send_state'], 'CALL_RETURNED')


class TestCancelFeedbackAndRetryAuditFixes(unittest.TestCase):
    def _make_cancel_session(self, cancel_behavior):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        profile = _build_profile((CONTRACT_A,))

        class _Port:
            def send(self, effect):
                return {'ok': True}

            def cancel(self, effect):
                return cancel_behavior(effect)

        session = DsvSession(
            Path(tmp.name) / 'cancel-journal.sqlite',
            account_key='DEV:audit-cancel',
            provider='OFFLINE',
            trading_day=DAY_1,
            profile=profile,
            port=_Port(),
        )
        self.addCleanup(session.close)
        # Seed synchronized state with 4 orders at t=1000.0
        state = session._state
        state['synchronized'] = True
        state['time_sample'] = {
            'now_utc': '2026-11-13T01:16:40Z',
            'monotonic_ns': '1000000000000',
        }
        for idx in range(1, 5):
            cid = f'c-{idx}'
            state['orders'][cid] = {
                'child_order_id': cid,
                'intent_id': f'i-{idx}',
                'attempt_id': cid,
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
                'native_id': f'nat-{idx}',
                'native_trading_day': DAY_1,
            }
        # Mark c-4 as already terminal
        state['orders']['c-4'].update(broker_state='FILLED', filled_qty=2, reported_fill_qty=2, terminal_confirmed=True)
        with session._journal.transaction():
            session._journal.save(state)
        session._state_digest = None
        return tmp, session

    def test_cancel_feedback_reflects_exact_effect_dispatch_and_batch_partial_outcomes(self):
        mode = {'c-1': 'MARKET_PHASE', 'c-2': 'UNKNOWN', 'c-3': 'RISK_REFUSED'}

        def cancel_fn(effect):
            cid = effect['child_order_id']
            action = mode.get(cid, 'OK')
            if action == 'MARKET_PHASE':
                return CancelNotAttempted(
                    effect['id'],
                    effect['native_order_id'],
                    'E_DSV_MARKET_PHASE',
                    {'type': 'TraderError', 'message': 'Auction matching disallows cancel'},
                )
            if action == 'RISK_REFUSED':
                return CancelNotAttempted(
                    effect['id'],
                    effect['native_order_id'],
                    'E_DSV_SDK_CANCEL_RISK',
                    {'type': 'TqRiskRuleError', 'message': '撤单频率超过风控阈值'},
                )
            if action == 'UNKNOWN':
                raise RuntimeError('socket timeout during cancel')
            return {'ok': True}

        _tmp, session = self._make_cancel_session(cancel_fn)

        # 1. Single cancel blocked by market phase -> MUST NOT say submitted!
        r1 = session.command({'id': 'cmd-c1-phase', 'action': 'CANCEL_MANY', 'child_order_ids': ['c-1']})
        reason1 = _summarize_cancel_command_reason(r1['decisions'], r1['effects'], session.snapshot())
        self.assertIn('当前交易阶段不允许撤单', reason1)
        self.assertNotIn('已提交', reason1)

        # 2. Historical failure on c-1 (cancel_seq=1) MUST NOT pollute cancel_seq=2 when it succeeds!
        mode['c-1'] = 'OK'
        r2 = session.command({'id': 'cmd-c1-ok', 'action': 'CANCEL_MANY', 'child_order_ids': ['c-1']})
        reason2 = _summarize_cancel_command_reason(r2['decisions'], r2['effects'], session.snapshot())
        self.assertEqual(reason2, '撤单请求已提交，等待柜台回报。')
        self.assertEqual(session.snapshot()['orders']['c-1']['last_cancel_dispatch']['effect_id'], r2['effects'][0]['id'])

        # 3. Retry failure on c-1 (cancel_seq=3) after 5s restores cancel_status='CALL_RETURNED',
        #    yet feedback MUST reflect THIS effect_id's MARKET_PHASE rejection (not restored CALL_RETURNED)!
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:46Z'
        session._state['time_sample']['monotonic_ns'] = '1006000000000'
        mode['c-1'] = 'MARKET_PHASE'
        r3 = session.command({'id': 'cmd-c1-retry-phase', 'action': 'CANCEL_MANY', 'child_order_ids': ['c-1']})
        snap3 = session.snapshot()
        self.assertEqual(snap3['orders']['c-1']['cancel_status'], 'CALL_RETURNED')
        reason3 = _summarize_cancel_command_reason(r3['decisions'], r3['effects'], snap3)
        self.assertIn('当前交易阶段不允许撤单', reason3)
        self.assertNotIn('已提交', reason3)

        # 4. Single cancel risk refusal -> shows risk refusal detail.
        r4 = session.command({'id': 'cmd-c3-risk', 'action': 'CANCEL_MANY', 'child_order_ids': ['c-3']})
        reason4 = _summarize_cancel_command_reason(r4['decisions'], r4['effects'], session.snapshot())
        self.assertIn('风控拒绝', reason4)
        self.assertIn('撤单频率超过风控阈值', reason4)

        # 5. Batch cancel with mixed outcomes:
        #    c-1 (retry >=5s -> OK/SUBMITTED), c-2 (UNKNOWN), c-3 (cooldown -> after 5s -> MARKET_PHASE), c-4 (ALREADY_TERMINAL)
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:52Z'
        session._state['time_sample']['monotonic_ns'] = '1012000000000'
        mode['c-1'] = 'OK'
        mode['c-2'] = 'UNKNOWN'
        mode['c-3'] = 'MARKET_PHASE'
        r_batch = session.command({
            'id': 'cmd-batch-mixed',
            'action': 'CANCEL_MANY',
            'child_order_ids': ['c-1', 'c-2', 'c-3', 'c-4'],
        })
        batch_reason = _summarize_cancel_command_reason(r_batch['decisions'], r_batch['effects'], session.snapshot())
        self.assertIn('已提交 1 笔', batch_reason)
        self.assertIn('结果待核对 1 笔', batch_reason)
        self.assertIn('已结束无需撤单 1 笔', batch_reason)
        self.assertIn('交易阶段不允许 1 笔', batch_reason)

    def test_manual_cancel_exceeds_auto_12_limit_but_enforces_min_interval_and_risk_control(self):
        dispatched = []
        risk_mode = {'refuse': False}

        def cancel_fn(effect):
            dispatched.append(effect)
            if risk_mode['refuse']:
                return CancelNotAttempted(
                    effect['id'],
                    effect['native_order_id'],
                    'E_DSV_SDK_CANCEL_RISK',
                    {'type': 'TqRiskRuleError', 'message': 'broker cancel limit'},
                )
            return {'ok': True}

        _tmp, session = self._make_cancel_session(cancel_fn)
        t0 = datetime.fromisoformat('2026-11-13T01:16:40+00:00').timestamp()
        order = session._state['orders']['c-1']
        order.update(
            cancel_status='CALL_RETURNED',
            cancel_attempt=12,
            cancel_seq=12,
            cancel_requested_at=str(t0),
        )
        with session._journal.transaction():
            session._journal.save(session._state)
        session._state_digest = None

        # Auto-retry is capped at MAX_CANCEL_TOTAL_ATTEMPTS (12).
        auto_effects = session._controller._plan_owned_cancellations(
            session._state, [order], excess_qty=0, permitted=True, wall_time=t0 + 200.0, mono_time=None,
        )
        self.assertEqual(auto_effects, [])

        # Manual retry within 5s minimum interval MUST be blocked (CANCEL_AWAITING_NATIVE_RESULT).
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:42Z'
        session._state['time_sample']['monotonic_ns'] = '1002000000000'
        r_early = session.command({'id': 'cmd-manual-early', 'action': 'CANCEL', 'child_order_id': 'c-1'})
        self.assertEqual(r_early['decisions'][0]['reason'], 'CANCEL_AWAITING_NATIVE_RESULT')
        self.assertEqual(len(dispatched), 0)

        # Manual retry at >=5s breaks past 12-attempt auto limit and updates shared attempt/timestamp.
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:46Z'
        session._state['time_sample']['monotonic_ns'] = '1006000000000'
        r_ok = session.command({'id': 'cmd-manual-13', 'action': 'CANCEL', 'child_order_id': 'c-1'})
        self.assertEqual(r_ok['decisions'][0]['reason'], 'USER_CANCEL')
        self.assertEqual(len(dispatched), 1)
        snap = session.snapshot()
        self.assertEqual(snap['orders']['c-1']['cancel_attempt'], 13)
        self.assertEqual(snap['orders']['c-1']['cancel_seq'], 13)

        # Risk refusal on c-2 enforces minimum send interval before next manual retry, and still checks SDK risk!
        risk_mode['refuse'] = True
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:50Z'
        session._state['time_sample']['monotonic_ns'] = '1010000000000'
        r_risk1 = session.command({'id': 'cmd-risk-1', 'action': 'CANCEL', 'child_order_id': 'c-2'})
        self.assertEqual(r_risk1['decisions'][0]['reason'], 'USER_CANCEL')
        self.assertEqual(session.snapshot()['orders']['c-2']['local_cancel_rejection']['error_code'], 'E_DSV_SDK_CANCEL_RISK')
        self.assertIsNone(session.snapshot()['orders']['c-2']['cancel_status'])

        # 2s later -> blocked by minimum send interval (CANCEL_RETRY_COOLDOWN)!
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:52Z'
        session._state['time_sample']['monotonic_ns'] = '1012000000000'
        r_risk_cool = session.command({'id': 'cmd-risk-cool', 'action': 'CANCEL', 'child_order_id': 'c-2'})
        self.assertEqual(r_risk_cool['decisions'][0]['reason'], 'CANCEL_RETRY_COOLDOWN')
        self.assertIn('发送间隔未满', _summarize_cancel_command_reason(
            r_risk_cool['decisions'], r_risk_cool['effects'], session.snapshot()))

        # 6s later -> allowed to retry and still hits SDK risk control!
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:56Z'
        session._state['time_sample']['monotonic_ns'] = '1016000000000'
        r_risk2 = session.command({'id': 'cmd-risk-2', 'action': 'CANCEL', 'child_order_id': 'c-2'})
        self.assertEqual(r_risk2['decisions'][0]['reason'], 'USER_CANCEL')
        self.assertIn('风控拒绝', _summarize_cancel_command_reason(
            r_risk2['decisions'], r_risk2['effects'], session.snapshot()))

    def test_standalone_owner_submit_command_uses_dispatch_cancel_feedback(self):
        def refuse_phase(effect):
            return CancelNotAttempted(
                effect['id'],
                effect['native_order_id'],
                'E_DSV_MARKET_PHASE',
                {'type': 'TraderError', 'message': 'Market closed'},
            )

        _tmp, session = self._make_cancel_session(refuse_phase)
        profile = _build_profile((CONTRACT_A,))
        boot_id = 'boot-cancel-1'
        session._scope['runtime_boot_id'] = boot_id
        binding = SimpleNamespace(boot_id=boot_id, account_key='DEV:audit-cancel')
        adapter = SimpleNamespace(
            command=lambda sess, cmd: sess.command(cmd),
            step=lambda *a, **kw: None,
            connection=SimpleNamespace(broker_connected=True, read_only=False, complete=lambda: True),
        )
        owner = StandaloneDsvOwner(
            session, adapter, adapter.connection, profile, binding, configuration_revision='1',
        )
        ctx_id = owner.contexts.issue(
            'peer-1',
            'OPERATOR_COMMAND',
            'CANCEL_SELECTED',
            'c-1',
            revisions=owner.revisions,
            kernel_epoch=str(owner.kernel_epoch),
        )['context_id']
        message = {
            'protocol_version': '1.0',
            'type': 'OperatorCommand',
            'message_id': 'msg-ui-cancel-1',
            'connection_id': 'connection-dev',
            'correlation_id': None,
            'account_key': 'DEV:audit-cancel',
            'kernel_boot_id': boot_id,
            'sent_at_utc': '2026-11-13T01:16:40Z',
            'body': {
                'command_id': 'ui-cancel-1',
                'context_id': ctx_id,
                'operation': 'CANCEL_SELECTED',
                'scope': {'scope_type': 'SELECTED_ORDERS', 'scope_ids': ['c-1']},
                'parameters': {'child_order_ids': ['c-1']},
                'expected_revisions': owner.revisions,
                'kernel_epoch': str(owner.kernel_epoch),
                'payload_hash': '0' * 64,
            },
        }
        message['body']['payload_hash'] = payload_hash(message)
        receipt = owner.execute_command(message, 'peer-1').result(timeout=5.0)
        self.assertEqual(receipt['status'], 'SUCCEEDED')
        self.assertIn('当前交易阶段不允许撤单', receipt['reason'])
        self.assertNotIn('已提交', receipt['reason'])


class TestAccountHistoryCheckpointConsistency(unittest.TestCase):
    def test_broker_report_and_standalone_report_ignore_concurrent_wal_write_after_checkpoint(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:wal-consistency'
            initialize_cache(db_path, account_key, 'TQSDK_SIM')
            with closing(sqlite3.connect(db_path)) as writer:
                writer.execute('PRAGMA journal_mode=WAL')
                _insert_snapshot_row(
                    writer,
                    account_key=account_key,
                    snapshot_id='snap-1',
                    day=DAY_1,
                    balance='100',
                    trades=[],
                    orders=[],
                )
                writer.commit()

            def _commit_snapshot_2():
                with closing(sqlite3.connect(db_path)) as writer2:
                    _insert_snapshot_row(
                        writer2,
                        account_key=account_key,
                        snapshot_id='snap-2',
                        day=DAY_1,
                        balance='90',
                        trades=[{
                            'trade_id': 'T-2',
                            'order_id': 'O-2',
                            'contract_id': CONTRACT_A,
                            'direction': 'BUY',
                            'offset': 'OPEN',
                            'quantity': 1,
                            'price': '1050',
                            'commission': '10',
                            'trade_time_utc': f'{DAY_1}T02:05:00Z',
                        }],
                        orders=[{
                            'order_id': 'O-2',
                            'contract_id': CONTRACT_A,
                            'direction': 'BUY',
                            'offset': 'OPEN',
                            'quantity': 1,
                            'filled_qty': 1,
                            'limit_price': '1050',
                            'status': 'FILLED',
                            'order_time_utc': f'{DAY_1}T02:04:59Z',
                        }],
                        observed_at_utc=f'{DAY_1}T02:05:01Z',
                    )
                    writer2.commit()

            class _InjectingConnectionProxy:
                """Commits snapshot 2 on a second WAL connection right after the funds query."""

                def __init__(self, real_conn: sqlite3.Connection, trigger_sql_fragment: str):
                    self._real = real_conn
                    self._trigger = trigger_sql_fragment
                    self._injected = False

                @property
                def row_factory(self):
                    return self._real.row_factory

                @row_factory.setter
                def row_factory(self, value):
                    self._real.row_factory = value

                def execute(self, sql, *args):
                    cursor = self._real.execute(sql, *args)
                    if not self._injected and self._trigger in sql:
                        self._injected = True
                        _commit_snapshot_2()
                    return cursor

                def close(self):
                    self._real.close()

                def __getattr__(self, name):
                    return getattr(self._real, name)

            # 1. Test broker_report(): inject snap-2 right after reading $.funds!
            real_open = sqlite3.connect

            def _open_for_broker_report(path):
                conn = real_open(path)
                conn.row_factory = sqlite3.Row
                return _InjectingConnectionProxy(conn, "json_extract(payload_json, '$.funds')")

            with patch('online_trader.runtime.account_cache._open', side_effect=_open_for_broker_report):
                report = broker_report(db_path, account_key)

            # MUST stay strictly at checkpoint 1 (balance=100 AND zero trades from snap-2)!
            self.assertEqual(report['read_at_snapshot_seq'], '1')
            self.assertEqual(len(report['daily']), 1)
            self.assertEqual(report['daily'][0]['balance'], '100')
            self.assertEqual(report['trades'], [])

            # 2. Test load_standalone_report_from_cache(): reset DB to snap-1, inject snap-2 after funds read!
            with closing(sqlite3.connect(db_path)) as cleanup_db:
                cleanup_db.execute("DELETE FROM broker_snapshots WHERE snapshot_id = 'snap-2'")
                cleanup_db.commit()

            def _connect_for_export(*args, **kwargs):
                conn = real_open(*args, **kwargs)
                return _InjectingConnectionProxy(conn, "json_extract(payload_json, '$.funds')")

            with patch('online_trader.runtime.export.sqlite3.connect', side_effect=_connect_for_export):
                standalone_report = load_standalone_report_from_cache(
                    db_path, account_key, from_day=DAY_1, to_day=DAY_1,
                )

            self.assertEqual(len(standalone_report['daily']), 1)
            self.assertEqual(standalone_report['daily'][0]['balance'], '100')
            self.assertEqual(standalone_report['trades'], [])
            self.assertEqual(standalone_report['orders'], [])

            # 3. Test recent_history(): inject snap-3 right after checkpoint read!
            with closing(sqlite3.connect(db_path)) as cleanup_db:
                cleanup_db.execute("DELETE FROM broker_snapshots WHERE snapshot_id = 'snap-2'")
                cleanup_db.commit()

            def _open_for_recent(path):
                conn = real_open(path)
                conn.row_factory = sqlite3.Row
                return _InjectingConnectionProxy(conn, 'coalesce(max(snapshot_seq),0)')

            with patch('online_trader.runtime.account_cache._open', side_effect=_open_for_recent):
                recent = recent_history(db_path, account_key, limit=5)
            max_seen = max(int(obs['event_seq']) for obs in recent['observations'])
            self.assertLessEqual(max_seen, int(recent['read_at_event_seq']))

    def test_multithreaded_wal_writer_and_report_readers_remain_mutually_consistent(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:wal-stress'
            initialize_cache(db_path, account_key, 'TQSDK_SIM')
            with closing(sqlite3.connect(db_path)) as init_db:
                init_db.execute('PRAGMA journal_mode=WAL')
                _insert_snapshot_row(
                    init_db,
                    account_key=account_key,
                    snapshot_id='snap-0',
                    day=DAY_1,
                    balance='100000',
                    trades=[],
                )
                init_db.commit()

            writer_done = Event()
            errors: list[BaseException] = []

            def writer_loop():
                try:
                    with closing(sqlite3.connect(db_path, timeout=5.0)) as wdb:
                        trades_acc = []
                        for step in range(1, 35):
                            trades_acc.append({
                                'trade_id': f'T-{step}',
                                'order_id': f'O-{step}',
                                'contract_id': CONTRACT_A,
                                'direction': 'BUY',
                                'offset': 'OPEN',
                                'quantity': 1,
                                'price': '1050',
                                'commission': '10',
                                'trade_time_utc': f'{DAY_1}T02:00:{step % 60:02d}Z',
                            })
                            _insert_snapshot_row(
                                wdb,
                                account_key=account_key,
                                snapshot_id=f'snap-{step}',
                                day=DAY_1,
                                balance=str(100000 - 10 * step),
                                trades=list(trades_acc),
                                observed_at_utc=f'{DAY_1}T02:01:{step % 60:02d}Z',
                            )
                            wdb.commit()
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    writer_done.set()

            t = Thread(target=writer_loop, daemon=True)
            t.start()
            reads = 0
            while not writer_done.is_set() or reads < 10:
                br = broker_report(db_path, account_key)
                self.assertEqual(len(br['daily']), 1)
                bal = Decimal(br['daily'][0]['balance'])
                self.assertEqual(int(Decimal('100000') - bal), 10 * len(br['trades']))

                sr = load_standalone_report_from_cache(db_path, account_key, from_day=DAY_1, to_day=DAY_1)
                self.assertEqual(len(sr['daily']), 1)
                sbal = Decimal(sr['daily'][0]['balance'])
                self.assertEqual(int(Decimal('100000') - sbal), 10 * len(sr['trades']))
                reads += 1
            t.join(timeout=10.0)
            self.assertFalse(errors, f'Writer thread failed: {errors!r}')


if __name__ == '__main__':
    unittest.main()
