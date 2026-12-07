"""Offline tests for A1 manual-origin non-blocking degradation (#87) and A2 cross-day auto-recovery (#83 P0)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.dsv_runtime.order_risk import execution_resolved, locally_cross_day_expired, terminal
from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_runtime.standalone_commands import translate_workbench_command
from online_trader.dsv_runtime.standalone_projection import workbench_view
from online_trader.dsv_storage.manual_origins import ManualOrderOrigins
from online_trader.errors import TraderError
from online_trader.runtime.instance import AccountLock, RuntimeLock
from online_trader.runtime.startup_metadata import SDK_VERSION
from online_trader.scheduling.calendar import TradingCalendar
from online_trader.scheduling.clock import ClockSample

DAY_1 = '2026-11-12'
DAY_2 = '2026-11-13'


class _StubRuntimeLock(RuntimeLock):
    def __init__(self) -> None:
        pass

    def matches(self) -> bool:
        return True


class _StubAccountLock(AccountLock):
    def __init__(self, account_key: str) -> None:
        self._account_key = account_key

    def matches(self, account_key: str) -> bool:
        return account_key == self._account_key


class _Clock:
    def __init__(self, iso_utc: str, mono_ms: int = 10_000) -> None:
        self.utc = datetime.fromisoformat(iso_utc)
        self.mono_ms = mono_ms

    def advance(self, ms: int = 1_000) -> None:
        self.utc += timedelta(milliseconds=ms)
        self.mono_ms += ms

    def __call__(self) -> tuple[datetime, int]:
        return self.utc, self.mono_ms


class _FakeKline:
    def __init__(self, bars: list[dict] | None = None) -> None:
        self._bars = list(bars or ())

    @property
    def iloc(self):
        return self._bars

    def tail(self, count: int):
        return SimpleNamespace(to_dict=lambda _mode: self._bars[-count:])


class _SdkDouble:
    def __init__(self, contracts: tuple[str, ...]) -> None:
        self.contracts = contracts
        self.quotes: dict[str, SimpleNamespace] = {}
        self.positions: dict[str, SimpleNamespace] = {}
        self.klines: dict[str, _FakeKline] = {}
        self.orders: dict[str, SimpleNamespace] = {}
        self.trades: dict[str, SimpleNamespace] = {}
        self.funds = SimpleNamespace(
            balance=500000.0,
            available=400000.0,
            margin=10000.0,
            frozen_margin=0.0,
            risk_ratio=0.02,
            commission=0.0,
        )
        self.calls: list[dict] = []
        self.cancel_calls: list[str] = []
        self.insert_hook = None
        self.position_error: Exception | None = None
        for cid in contracts:
            self.quotes[cid] = SimpleNamespace(
                instrument_id=cid,
                expired=False,
                ins_class='FUTURE',
                volume_multiple=10,
                price_tick=1.0,
                lower_limit=900.0,
                upper_limit=1200.0,
                last_price=1050.0,
                open=1040.0,
                highest=1060.0,
                lowest=1020.0,
                bid_price1=1049.0,
                ask_price1=1051.0,
                margin=4000.0,
                datetime=f'{DAY_1} 09:10:00.000000',
                trading_time={'day': [['09:00:00', '15:00:00']], 'night': []},
            )
            self.positions[cid] = SimpleNamespace(
                pos_long=0,
                pos_short=0,
                pos_long_today=0,
                pos_long_his=0,
                pos_short_today=0,
                pos_short_his=0,
                margin=0.0,
            )
            self.klines[cid] = _FakeKline([])

    def set_quote(self, cid: str, dt_utc: datetime, **kwargs) -> None:
        bjt = dt_utc + timedelta(hours=8)
        q = self.quotes[cid]
        q.datetime = bjt.strftime('%Y-%m-%d %H:%M:%S.000000')
        for key, value in kwargs.items():
            setattr(q, key, value)

    def wait_update(self, deadline=None) -> bool:
        return True

    def get_quote(self, code: str):
        return self.quotes[code]

    def get_kline_serial(self, code: str, _seconds: int, data_length: int = 500):
        return self.klines[code]

    def get_position(self, code=None, account=None):
        if self.position_error is not None:
            raise self.position_error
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
        rec = {
            'symbol': symbol,
            'direction': direction,
            'offset': offset,
            'volume': volume,
            'limit_price': limit_price,
            'order_id': order_id,
        }
        self.calls.append(rec)
        exchange, instrument = symbol.split('.', 1)
        order = SimpleNamespace(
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
        self.orders[order_id] = order
        if callable(self.insert_hook):
            self.insert_hook(rec, order)
        return order

    def cancel_order(self, order_id: str, account=None):
        self.cancel_calls.append(order_id)
        return self.orders.get(order_id)


def _make_profile(contracts: tuple[str, ...]) -> DsvProfile:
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
            'order_volume': 5,
            'open_offset': 40,
            'stop_offset': 10,
            'profit_offset': 20,
        })
        symbols.append(row)
    settings['symbols'] = symbols
    return DsvProfile.from_settings(settings)


def _make_calendar(contracts: tuple[str, ...], *, with_night_rollover: bool = False) -> TradingCalendar:
    sessions = [
        {
            'session_id': f'day-{DAY_1}',
            'trading_day': DAY_1,
            'open_utc': f'{DAY_1}T01:00:00Z',
            'close_utc': f'{DAY_1}T07:00:00Z',
            'is_opening_session': True,
            'force_close_at_end': False,
        },
    ]
    if with_night_rollover:
        sessions.append({
            'session_id': f'night-{DAY_2}',
            'trading_day': DAY_2,
            'open_utc': f'{DAY_1}T13:00:00Z',
            'close_utc': f'{DAY_1}T18:30:00Z',
            'is_opening_session': True,
            'force_close_at_end': False,
        })
    sessions.append({
        'session_id': f'day-{DAY_2}',
        'trading_day': DAY_2,
        'open_utc': f'{DAY_2}T01:00:00Z',
        'close_utc': f'{DAY_2}T07:00:00Z',
        'is_opening_session': not with_night_rollover,
        'force_close_at_end': False,
    })
    return TradingCalendar.from_record({
        'schema_version': 'TRADING_CALENDAR/1',
        'calendar_id': 'test-a1-a2',
        'calendar_version': '1',
        'complete': True,
        'coverage_from_utc': f'{DAY_1}T00:00:00Z',
        'coverage_to_utc': f'{DAY_2}T10:00:00Z',
        'contracts': [{'contract_id': cid, 'sessions': list(sessions)} for cid in contracts],
    })


def _make_standalone_env(
    root: Path,
    contracts: tuple[str, ...],
    *,
    account_key: str = 'DEV:standalone-a1-a2',
    start_iso: str = f'{DAY_1}T01:10:00+00:00',
    start_day: str = DAY_1,
    with_night_rollover: bool = False,
    db_name: str = 'journal.sqlite',
):
    db_path = root / db_name
    clock = _Clock(start_iso)
    api = _SdkDouble(contracts)
    for cid in contracts:
        api.set_quote(cid, clock.utc, last_price=1050.0, lowest=1020.0, highest=1088.0)
    profile = _make_profile(contracts)
    calendar = _make_calendar(contracts, with_night_rollover=with_night_rollover)
    adapter = DsvSdkAdapter(
        api,
        SimpleNamespace(name='offline-acct'),
        account_key=account_key,
        profile=profile,
        calendar=calendar,
        sdk_version=SDK_VERSION,
        clock=clock,
        owner_mode='STANDALONE',
    )
    binding = StandaloneOwnerBinding(
        'boot-a1-a2',
        account_key,
        'OFFLINE',
        _StubRuntimeLock(),
        _StubAccountLock(account_key),
    )
    session = DsvSession(
        db_path,
        account_key=account_key,
        provider='OFFLINE',
        trading_day=start_day,
        profile=profile,
        port=adapter,
        _owner_binding=binding,
    )
    return db_path, clock, api, adapter, session, profile, calendar


def _fast_forward(clock: _Clock, adapter: DsvSdkAdapter, iso_utc: str) -> None:
    target = datetime.fromisoformat(iso_utc)
    prev = target - timedelta(seconds=1)
    prev_iso = prev.isoformat().replace('+00:00', 'Z')
    base_ms = max(clock.mono_ms + 1_000, 100_000)
    clock.utc = target
    clock.mono_ms = base_ms + 1_000
    epoch = adapter._continuity.previous.clock_epoch if adapter._continuity.previous is not None else adapter._clock_epoch
    adapter._continuity.previous = ClockSample(prev_iso, str(base_ms * 1_000_000), epoch)
    adapter._continuity.continuous_samples = 2




class ManualOriginNonBlockingTests(unittest.TestCase):
    """Covers Stage 04 minimal SQLite ManualOrderOrigins: load-once-per-day, quarantine, and non-blocking writes."""

    def _temp_root(self) -> Path:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_exact_id_current_day_cleanup_and_corrupt_non_blocking(self) -> None:
        root = self._temp_root()
        db_file = root / 'manual-origins-test.db'
        store = ManualOrderOrigins('DEV:a1', 'OFFLINE')
        with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: db_file)):
            # No manual order yet -> does not create DB file.
            self.assertEqual(store.orders(DAY_1), {})
            self.assertFalse(db_file.exists())

            store.record(
                day=DAY_1, order_id='ord-m1', contract='SHFE.rb2701',
                direction='BUY', offset='OPEN', origin='MANUAL_OPEN',
                command_id='cmd-1', child_id='child-1',
            )
            self.assertIn('ord-m1', store.orders(DAY_1))
            self.assertTrue(store.flush(timeout_seconds=2.0))
            store.close()

            # Reload from fresh instance on same day reads persisted exact-ID record.
            store2 = ManualOrderOrigins('DEV:a1', 'OFFLINE')
            self.addCleanup(store2.close)
            self.assertEqual(store2.orders(DAY_1)['ord-m1'], ('SHFE.rb2701', 'BUY', 'OPEN', 'MANUAL_OPEN'))

            # No exchange_order_id alias recovery: a different native order_id is NOT matched as manual.
            alias_order = SimpleNamespace(
                exchange_id='SHFE', instrument_id='rb2701', direction='BUY', offset='OPEN',
                exchange_order_id='EX-999',
            )
            matched = store2.match_orders(DAY_1, {'ord-different-id': alias_order})
            self.assertNotIn('ord-different-id', matched)

            # Next trading day write cleans up old trading days without deleting current trading day.
            store2.record(
                day=DAY_2, order_id='ord-m2', contract='SHFE.rb2701',
                direction='BUY', offset='OPEN', origin='MANUAL_OPEN',
            )
            self.assertTrue(store2.flush(timeout_seconds=2.0))
            store2.close()
            store_day2 = ManualOrderOrigins('DEV:a1', 'OFFLINE')
            self.addCleanup(store_day2.close)
            self.assertEqual(store_day2.orders(DAY_1), {})
            self.assertIn('ord-m2', store_day2.orders(DAY_2))

            # Corrupt DB file -> auto-quarantines corrupt file and self-recovers on next write without raising.
            db_file.write_bytes(b'NOT-A-SQLITE-HEADER')
            store3 = ManualOrderOrigins('DEV:a1', 'OFFLINE')
            self.addCleanup(store3.close)
            self.assertEqual(store3.orders(DAY_2), {})
            self.assertTrue(list(root.glob('manual-origins-test.db.corrupt.*')))
            store3.record(
                day=DAY_2, order_id='ord-m3', contract='SHFE.rb2701',
                direction='BUY', offset='OPEN', origin='MANUAL_OPEN',
            )
            self.assertTrue(store3.flush(timeout_seconds=2.0))
            store3.close()
            store4 = ManualOrderOrigins('DEV:a1', 'OFFLINE')
            self.addCleanup(store4.close)
            self.assertIn('ord-m3', store4.orders(DAY_2))

    def test_load_once_per_day_never_flips_attribution_mid_boot(self) -> None:
        root = self._temp_root()
        db_file = root / 'stable-origins.db'
        store = ManualOrderOrigins('DEV:a1-stable', 'OFFLINE')
        self.addCleanup(store.close)
        with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: db_file)):
            store.record(
                day=DAY_1, order_id='ord-1', contract='SHFE.rb2701',
                direction='BUY', offset='OPEN', origin='MANUAL_OPEN',
                command_id='cmd-1', child_id='child-1',
            )
            self.assertTrue(store.flush(timeout_seconds=2.0))
            loaded = store.orders(DAY_1)
            self.assertIn('ord-1', loaded)
            # Even if DB is corrupted/deleted mid-boot, same-day cache stays intact and never flips.
            db_file.write_bytes(b'CORRUPT-MID-BOOT')
            self.assertIn('ord-1', store.orders(DAY_1))

    def test_locked_sqlite_never_blocks_send_and_emits_degraded_diagnostic(self) -> None:
        root = self._temp_root()
        db_file = root / 'locked-origins.db'
        _db, _clock, api, adapter, session, _prof, _cal = _make_standalone_env(
            root, ('SHFE.rb2701',), account_key='DEV:a1-locked-send',
        )
        self.addCleanup(adapter.close)
        self.addCleanup(session.close)

        # Hold an exclusive SQLite lock so any synchronous write would stall >=500ms and fail.
        locker = sqlite3.connect(db_file, isolation_level=None)
        locker.execute('CREATE TABLE IF NOT EXISTS lock_holder (id INTEGER)')
        locker.execute('BEGIN EXCLUSIVE')
        emitted: list[tuple[str, dict]] = []
        orig_emit = adapter._diag().emit

        def _capture_emit(event_type, *args, **kwargs):
            emitted.append((event_type, dict(kwargs)))
            return orig_emit(event_type, *args, **kwargs)

        try:
            with (
                patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: db_file)),
                patch.object(adapter._diag(), 'emit', side_effect=_capture_emit),
            ):
                adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
                with session._journal.transaction():
                    effect = session._controller.new_manual_open(
                        session._state,
                        {
                            'id': 'cmd-manual-open-locked',
                            'contract_id': 'SHFE.rb2701',
                            'direction': 'LONG',
                            'quantity': 1,
                            'limit_price': '1051',
                        },
                    )
                    session._journal.save(session._state)
                adapter.session = session
                adapter.enabled = True
                started = time.monotonic()
                send_result = adapter.send(effect)
                elapsed = time.monotonic() - started

                self.assertIsNone(send_result)
                self.assertLess(elapsed, 0.25)
                self.assertEqual(len(api.calls), 1)
                native_order_id = api.calls[0]['order_id']
                self.assertIn(native_order_id, adapter.manual_origins._orders)
                self.assertTrue(adapter.manual_origins.flush(timeout_seconds=2.0))
                degraded = [fields for event, fields in emitted if event == 'MANUAL_ORIGIN_RECORD_DEGRADED']
                self.assertEqual(len(degraded), 1)
                self.assertEqual(degraded[0]['contract_id'], 'SHFE.rb2701')
                self.assertEqual(degraded[0]['child_order_id'], effect['child_order_id'])
                self.assertEqual(degraded[0]['origin'], 'MANUAL_OPEN')
                self.assertTrue(degraded[0]['reason'])
        finally:
            locker.execute('ROLLBACK')
            locker.close()

    def test_corrupt_db_and_path_error_never_block_strategy(self) -> None:
        root = self._temp_root()
        _db, _clock, _api, adapter, session, _prof, _cal = _make_standalone_env(
            root, ('SHFE.rb2701',), account_key='DEV:a1-no-guid',
        )
        self.addCleanup(adapter.close)
        self.addCleanup(session.close)
        with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: (_ for _ in ()).throw(TraderError('E_TEST', 'MachineGuid unreadable')))):
            adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
            self.assertTrue(adapter.dispatch_market['SHFE.rb2701']['account_positions_complete'])
            adapter.command(session, {'id': 'cmd-start', 'action': 'START'})
            self.assertTrue(session.snapshot()['running'])


class StandaloneCrossDayAndNotStartedTests(unittest.TestCase):
    """Covers Stage 06 NOT_STARTED iron law, cross-day rollover expiry, late rebind, and TRADING convergence."""

    def _temp_root(self) -> Path:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_cross_day_rollover_resets_to_not_started_and_emits_zero_auto_actions(self) -> None:
        root = self._temp_root()
        _db, clock, api, adapter, session, profile, _cal = _make_standalone_env(
            root, ('SHFE.rb2701',), account_key='DEV:a2-late-rebind',
        )
        self.addCleanup(adapter.close)
        self.addCleanup(session.close)

        # Day 1: open position and inject UNKNOWN close child order while TRADING.
        api.positions['SHFE.rb2701'].pos_long = 3
        api.positions['SHFE.rb2701'].pos_long_his = 3
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        # Before START (NOT_STARTED), zero orders and zero cancels are emitted.
        self.assertEqual(api.calls, [])
        self.assertEqual(api.cancel_calls, [])
        self.assertEqual(session.snapshot()['auth_mode'], 'NOT_STARTED')

        adapter.command(session, {'id': 'cmd-start-d1', 'action': 'START'})
        self.assertEqual(session.snapshot()['auth_mode'], 'TRADING')

        def fail_send(rec, _order):
            if rec['offset'] != 'OPEN':
                raise RuntimeError('broker send timeout')

        api.insert_hook = fail_send
        clock.advance(1_000)
        api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
        rec = adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        child_id = [e['child_order_id'] for e in rec['effects'] if e['kind'] == 'SEND'][0]
        native_oid = adapter.order_id(child_id)
        api.insert_hook = None
        calls_d1 = len(api.calls)

        # Roll to Day 2 with overnight 2-lot position + empty broker order book -> expires Day-1 UNKNOWN locally,
        # resets to NOT_STARTED, and emits ZERO automatic orders or cancels while NOT_STARTED!
        api.orders.clear()
        api.trades.clear()
        api.positions['SHFE.rb2701'].pos_long = 2
        api.positions['SHFE.rb2701'].pos_long_his = 2
        _fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        snap = session.snapshot()
        expired = snap['orders'][child_id]
        self.assertEqual(expired['send_state'], 'UNKNOWN')
        self.assertFalse(terminal(expired))
        self.assertTrue(locally_cross_day_expired(expired))
        self.assertTrue(execution_resolved(expired))
        self.assertFalse(snap['running'])
        self.assertEqual(snap['auth_mode'], 'NOT_STARTED')
        self.assertEqual(len(api.calls), calls_d1)
        self.assertEqual(api.cancel_calls, [])

        # Standalone view never emits CROSS_DAY_MANUAL_REVIEW_REQUIRED and rejects cross_day_manual_resolution.
        adapter.grant = SimpleNamespace(value={'calendar_hash': adapter.calendar.content_hash})
        try:
            view = workbench_view(snap, profile=profile, adapter=adapter, configuration_revision='1')
        finally:
            adapter.grant = None
        self.assertFalse(any(b['reason_code'] == 'CROSS_DAY_MANUAL_REVIEW_REQUIRED' for b in view['blocks']))
        with self.assertRaises(TraderError) as ctx:
            translate_workbench_command(
                {
                    'command_id': 'cmd-forbid-resolve',
                    'operation': 'REQUEST_RECONCILIATION',
                    'scope': {'scope_type': 'ACCOUNT', 'scope_ids': []},
                    'binding': {
                        'account_key': 'DEV:a2-late-rebind',
                        'kernel_boot_id': 'boot-a1-a2',
                        'config_revision': '1',
                    },
                    'parameters': {
                        'cross_day_manual_resolution': {
                            'child_order_ids': [child_id],
                            'expected_order_days': {child_id: DAY_1},
                            'operator_confirmed': True,
                        },
                    },
                },
                snap,
                runtime_boot_id='boot-a1-a2',
                configuration_revision='1',
            )
        self.assertEqual(ctx.exception.code, 'E_AUTH')

        # Late real ORDER arrives on Day 2 -> re-binds cleanly, STILL emits 0 auto-cancels/auto-closes while NOT_STARTED!
        d1_ns = int(datetime(2026, 11, 12, 1, 10, 1, tzinfo=timezone.utc).timestamp()) * 10**9
        api.orders[native_oid] = SimpleNamespace(
            order_id=native_oid, exchange_id='SHFE', instrument_id='rb2701',
            direction='SELL', offset='CLOSE', volume_orign=3, volume_left=2,
            limit_price=900.0, status='ALIVE', is_error=False,
            insert_date_time=d1_ns, _this_session=False, exchange_order_id='EX-LATE-1', last_msg='',
        )
        clock.advance(1_000)
        api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        snap_revived = session.snapshot()
        self.assertFalse(locally_cross_day_expired(snap_revived['orders'][child_id]))
        self.assertEqual(snap_revived['orders'][child_id]['send_state'], 'NATIVE_SEEN')
        self.assertEqual(snap_revived['orders'][child_id]['native_id'], native_oid)
        self.assertEqual(len(api.calls), calls_d1)
        self.assertEqual(api.cancel_calls, [])

        # Broker confirms terminal + late partial TRADE (1 lot filled), leaving 2 lots.
        api.orders[native_oid].status = 'FINISHED'
        api.orders[native_oid].volume_left = 2
        api.trades['tr-late-1'] = SimpleNamespace(
            trade_id='tr-late-1', order_id=native_oid, exchange_id='SHFE', instrument_id='rb2701',
            direction='SELL', offset='CLOSE', volume=1, price=1050.0, trade_date_time=d1_ns,
        )
        clock.advance(1_000)
        api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(session.snapshot()['orders'][child_id]['filled_qty'], 1)
        self.assertTrue(terminal(session.snapshot()['orders'][child_id]))
        # Still NOT_STARTED -> 0 auto closes!
        self.assertEqual(len(api.calls), calls_d1)

        # Once user clicks START (TRADING), unified convergence immediately flattens the 2 overnight lots!
        adapter.command(session, {'id': 'cmd-start-d2', 'action': 'START'})
        clock.advance(1_000)
        api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        new_calls = api.calls[calls_d1:]
        self.assertEqual(len(new_calls), 1)
        self.assertEqual((new_calls[0]['direction'], new_calls[0]['offset'], new_calls[0]['volume']), ('SELL', 'CLOSE', 2))

    def test_limit_locked_shfe_bucket_guard_and_night_midnight_no_false_roll(self) -> None:
        # 1. Night session crossing calendar midnight 00:00 BJT on same trading_day MUST NOT roll day.
        root1 = self._temp_root()
        _db1, clock, api, adapter, session, _profile, _calendar = _make_standalone_env(
            root1,
            ('SHFE.ag2702',),
            account_key='DEV:a2-edges',
            start_iso=f'{DAY_1}T15:59:58+00:00',
            start_day=DAY_2,
            with_night_rollover=True,
        )
        self.addCleanup(adapter.close)
        self.addCleanup(session.close)
        api.positions['SHFE.ag2702'].pos_long = 2
        api.positions['SHFE.ag2702'].pos_long_his = 2
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        clock.advance(5_000)
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(api.calls, [])
        self.assertEqual(session.snapshot()['trading_day'], DAY_2)

        # 2. Once TRADING, SHFE inconsistent buckets and limit-locked quotes defer safely without guessing.
        adapter.command(session, {'id': 'cmd-start-ag', 'action': 'START'})
        api.positions['SHFE.ag2702'].pos_long = 5
        api.positions['SHFE.ag2702'].pos_long_today = 0
        api.positions['SHFE.ag2702'].pos_long_his = 3
        clock.advance(1_000)
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(api.calls, [])
        self.assertEqual(session.snapshot()['convergence_status']['SHFE.ag2702']['wait_reason'], 'MISSING_TODAY_HIS_BUCKETS')

        # Fix buckets, but market is limit-down locked -> DEFERRED_LIMIT_LOCKED.
        api.positions['SHFE.ag2702'].pos_long_his = 5
        clock.advance(1_000)
        api.set_quote('SHFE.ag2702', clock.utc, last_price=900.0, lower_limit=900.0, bid_price1=float('nan'))
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(api.calls, [])
        self.assertEqual(session.snapshot()['convergence_status']['SHFE.ag2702']['status'], 'DEFERRED_LIMIT_LOCKED')

        # Limit unlocks -> sends 5-lot SELL CLOSE cleanly!
        clock.advance(1_000)
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1040.0, bid_price1=1039.0, ask_price1=1041.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual((api.calls[0]['direction'], api.calls[0]['offset'], api.calls[0]['volume']), ('SELL', 'CLOSE', 5))
