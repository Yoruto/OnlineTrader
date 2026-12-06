"""Offline tests for A1 manual-origin non-blocking degradation (#87) and A2 cross-day auto-recovery (#83 P0)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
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


class ManualOriginDegradationTests(unittest.TestCase):
    """Covers Section 4.1 (A1 #87) non-blocking degradation, quarantine, backoff, alias, and stability."""

    def _temp_root(self) -> Path:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_normal_missing_corrupt_quarantine_and_recreate(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_file = root / 'manual-origins-test.db'
            mono = [100.0]
            store = ManualOrderOrigins('DEV:a1', 'OFFLINE', monotonic=lambda: mono[0])
            with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: db_file)):
                # Missing DB -> empty origins (NON_MANUAL), healthy.
                self.assertEqual(store.orders(DAY_1), {})
                self.assertFalse(store.is_degraded)

                # Normal record & match.
                store.record(
                    day=DAY_1,
                    order_id='ord-man-1',
                    contract='SHFE.rb2701',
                    direction='BUY',
                    offset='OPEN',
                    origin='MANUAL_OPEN',
                    command_id='cmd-1',
                    child_id='child-1',
                )
                matched = store.match_orders(DAY_1, {
                    'ord-man-1': SimpleNamespace(
                        exchange_id='SHFE', instrument_id='rb2701', direction='BUY', offset='OPEN',
                        exchange_order_id='EX-1001',
                    ),
                })
                self.assertEqual(matched['ord-man-1'], ('SHFE.rb2701', 'BUY', 'OPEN', 'MANUAL_OPEN'))

                # Corrupt SQLite file -> quarantine original (not deleted), recreate fresh DB, new record works.
                db_file.write_bytes(b'NOT-A-VALID-SQLITE-FILE-CORRUPT-BYTES')
                store2 = ManualOrderOrigins('DEV:a1', 'OFFLINE', monotonic=lambda: mono[0])
                self.assertEqual(store2.orders(DAY_1), {})
                self.assertFalse(store2.is_degraded)
                self.assertTrue(store2.health['recovered_from_corruption'])
                qpath = Path(store2.health['quarantine_path'])
                self.assertTrue(qpath.is_file())
                self.assertEqual(qpath.read_bytes(), b'NOT-A-VALID-SQLITE-FILE-CORRUPT-BYTES')
                self.assertTrue(db_file.is_file())
                store2.record(
                    day=DAY_1,
                    order_id='ord-man-2',
                    contract='SHFE.rb2701',
                    direction='BUY',
                    offset='OPEN',
                    origin='MANUAL_OPEN',
                    command_id='cmd-2',
                    child_id='child-2',
                )
                # Restart reads recreated DB cleanly.
                store3 = ManualOrderOrigins('DEV:a1', 'OFFLINE', monotonic=lambda: mono[0])
                self.assertIn('ord-man-2', store3.orders(DAY_1))

    def test_locked_db_degrades_with_bounded_backoff_without_quarantine_and_recovers(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_file = root / 'locked.db'
            mono = [10.0]
            store = ManualOrderOrigins('DEV:a1-lock', 'OFFLINE', monotonic=lambda: mono[0])
            with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: db_file)):
                store.record(
                    day=DAY_1,
                    order_id='ord-man-1',
                    contract='SHFE.rb2701',
                    direction='BUY',
                    offset='OPEN',
                    origin='MANUAL_OPEN',
                    command_id='cmd-1',
                    child_id='child-1',
                )
                reader = ManualOrderOrigins('DEV:a1-lock', 'OFFLINE', monotonic=lambda: mono[0])
                calls = [0]
                real_connect = sqlite3.connect

                def locked_connect(*args, **kwargs):
                    calls[0] += 1
                    raise sqlite3.OperationalError('database is locked')

                with patch('online_trader.dsv_storage.manual_origins.sqlite3.connect', side_effect=locked_connect):
                    self.assertEqual(reader.orders(DAY_1), {})
                    self.assertTrue(reader.is_degraded)
                    self.assertEqual(reader.health['state'], 'DEGRADED_LOCKED')
                    # Original DB was NOT quarantined or deleted.
                    self.assertEqual(list(root.glob('locked.db.corrupt.*')), [])
                    self.assertTrue(db_file.is_file())
                    # Within backoff window, does NOT hammer SQLite.
                    self.assertEqual(reader.orders(DAY_1), {})
                    self.assertEqual(calls[0], 1)
                    # After 1s backoff expires, retries once.
                    mono[0] += 1.5
                    self.assertEqual(reader.orders(DAY_1), {})
                    self.assertEqual(calls[0], 2)

                # Once lock clears and backoff elapses, recovers original record!
                mono[0] += 3.0
                with patch('online_trader.dsv_storage.manual_origins.sqlite3.connect', side_effect=real_connect):
                    recovered = reader.orders(DAY_1)
                self.assertIn('ord-man-1', recovered)
                self.assertFalse(reader.is_degraded)
                self.assertEqual(reader.health['state'], 'HEALTHY')

    def test_alias_write_failure_keeps_exact_matched_origins_valid(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_file = root / 'alias.db'
            store = ManualOrderOrigins('DEV:a1-alias', 'OFFLINE')
            with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: db_file)):
                store.record(
                    day=DAY_1,
                    order_id='ord-exact-1',
                    contract='SHFE.rb2701',
                    direction='BUY',
                    offset='OPEN',
                    origin='MANUAL_OPEN',
                    command_id='cmd-1',
                    child_id='child-1',
                )
                real_connect = sqlite3.connect

                def fail_write_connect(target, *args, **kwargs):
                    if isinstance(target, Path) or (isinstance(target, str) and '?mode=ro' not in target):
                        raise sqlite3.OperationalError('attempt to write a readonly database')
                    return real_connect(target, *args, **kwargs)

                with patch('online_trader.dsv_storage.manual_origins.sqlite3.connect', side_effect=fail_write_connect):
                    matched = store.match_orders(DAY_1, {
                        'ord-exact-1': SimpleNamespace(
                            exchange_id='SHFE', instrument_id='rb2701', direction='BUY', offset='OPEN',
                            exchange_order_id='EX-999',
                        ),
                    })
                self.assertEqual(matched['ord-exact-1'], ('SHFE.rb2701', 'BUY', 'OPEN', 'MANUAL_OPEN'))
                self.assertTrue(store.health['alias_write_failed'])

    def test_corrupt_db_and_missing_machine_guid_never_falsify_account_positions_complete_or_block_strategy(self) -> None:
        root = self._temp_root()
        corrupt_file = root / 'corrupt-origins.db'
        corrupt_file.write_bytes(b'CORRUPTED-MANUAL-ORIGINS')
        _db, clock, api, adapter, session, _prof, _cal = _make_standalone_env(
            root, ('SHFE.rb2701',), account_key='DEV:a1-corrupt-pos',
        )
        self.addCleanup(adapter.close)
        self.addCleanup(session.close)
        api.positions['SHFE.rb2701'].pos_long = 2
        api.positions['SHFE.rb2701'].pos_long_today = 2
        t_ns = int(clock.utc.timestamp()) * 10**9
        api.trades['tr-ext-1'] = SimpleNamespace(
            trade_id='tr-ext-1', order_id='other-software-ord', exchange_id='SHFE', instrument_id='rb2701',
            direction='BUY', offset='OPEN', volume=2, price=1050.0, trade_date_time=t_ns,
        )
        # 1. Corrupt DB: quarantined & recreated, account_positions_complete stays True, unproved trade -> NON_MANUAL!
        with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: corrupt_file)):
            adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        mkt = adapter.dispatch_market['SHFE.rb2701']
        self.assertTrue(mkt['account_positions_complete'])
        self.assertFalse(mkt.get('manual_origin_pending'))
        self.assertEqual(mkt.get('manual_long', 0), 0)
        self.assertEqual(list(root.glob('corrupt-origins.db.corrupt.*')) != [], True)

        # 2. MachineGuid unavailable: broker snapshot stays complete, strategy ARM still converges NON_MANUAL,
        #    while new MANUAL_OPEN is rejected BEFORE sending (zero insert_order for MANUAL_OPEN)!
        adapter.manual_origins = ManualOrderOrigins('DEV:a1-corrupt-pos', 'OFFLINE')
        with patch.object(
            ManualOrderOrigins,
            '_path',
            staticmethod(lambda: (_ for _ in ()).throw(TraderError('E_STORAGE', 'MachineGuid unreadable'))),
        ):
            clock.advance(1_000)
            api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
            adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
            self.assertTrue(adapter.dispatch_market['SHFE.rb2701']['account_positions_complete'])
            self.assertTrue(adapter.manual_origins.is_degraded)

            # New MANUAL_OPEN MUST fail before sending (check_manual_open -> E_STORAGE, zero insert_order)!
            calls_before = len(api.calls)
            adapter.grant = SimpleNamespace(
                in_window=lambda _utc: True,
                permits_day=lambda _day: True,
                daily_targets_per_contract=10,
                value={'contracts': ['SHFE.rb2701'], 'max_order_quantity': 10, 'risk_budget': '1000000'},
            )
            session._sdk_port = adapter
            try:
                with self.assertRaises(TraderError) as ctx:
                    adapter.command(session, {
                        'id': 'cmd-man-open-fail',
                        'action': 'MANUAL_OPEN',
                        'contract_id': 'SHFE.rb2701',
                        'direction': 'LONG',
                        'quantity': 1,
                        'limit_price': '1050',
                        'expected_day': DAY_1,
                    })
                self.assertEqual(ctx.exception.code, 'E_STORAGE')
                self.assertEqual(len(api.calls), calls_before)
            finally:
                session._sdk_port = None
                adapter.grant = None

            # Strategy ARM still closes the 2 NON_MANUAL lots cleanly!
            adapter.command(session, {'id': 'cmd-arm-guid', 'action': 'START'})
            clock.advance(1_000)
            api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
            adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
            self.assertEqual(len(api.calls), calls_before + 1)
            self.assertEqual(api.calls[-1]['direction'], 'SELL')
            self.assertEqual(api.calls[-1]['offset'], 'CLOSETODAY')
            self.assertEqual(api.calls[-1]['volume'], 2)

    def test_recovery_attribution_stability_restores_without_side_effect_and_locks_after_side_effect(self) -> None:
        for armed_during_outage in (False, True):
            with self.subTest(armed_during_outage=armed_during_outage):
                root = self._temp_root()
                db_file = root / 'origins.db'
                acct = f'DEV:a1-stab-{int(armed_during_outage)}'
                _db, clock, api, adapter, session, _prof, _cal = _make_standalone_env(
                    root, ('SHFE.rb2701',), account_key=acct,
                )
                self.addCleanup(adapter.close)
                self.addCleanup(session.close)
                mono = [100.0]
                seed = ManualOrderOrigins(acct, 'OFFLINE', monotonic=lambda: mono[0])
                with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: db_file)):
                    seed.record(
                        day=DAY_1,
                        order_id='ord-manual-prior-boot',
                        contract='SHFE.rb2701',
                        direction='BUY',
                        offset='OPEN',
                        origin='MANUAL_OPEN',
                        command_id='cmd-prev',
                        child_id='child-prev',
                    )
                adapter.manual_origins = ManualOrderOrigins(acct, 'OFFLINE', monotonic=lambda: mono[0])
                api.positions['SHFE.rb2701'].pos_long = 2
                api.positions['SHFE.rb2701'].pos_long_today = 2
                t_ns = int(clock.utc.timestamp()) * 10**9
                api.trades['tr-m1'] = SimpleNamespace(
                    trade_id='tr-m1', order_id='ord-manual-prior-boot', exchange_id='SHFE', instrument_id='rb2701',
                    direction='BUY', offset='OPEN', volume=2, price=1050.0, trade_date_time=t_ns,
                )

                with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: db_file)):
                    real_connect = sqlite3.connect
                    with patch(
                        'online_trader.dsv_storage.manual_origins.sqlite3.connect',
                        side_effect=sqlite3.OperationalError('database is locked'),
                    ):
                        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
                        self.assertEqual(adapter.dispatch_market['SHFE.rb2701'].get('manual_long', 0), 0)
                        if armed_during_outage:
                            adapter.command(session, {'id': 'cmd-arm-outage', 'action': 'START'})
                            clock.advance(1_000)
                            api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
                            adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
                            # Strategy convergence acted on NON_MANUAL -> submitted SELL CLOSETODAY 2.
                            self.assertEqual(len(api.calls), 1)

                    # DB lock clears and backoff elapses -> next step recovers DB!
                    mono[0] += 5.0
                    clock.advance(1_000)
                    api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
                    with patch('online_trader.dsv_storage.manual_origins.sqlite3.connect', side_effect=real_connect):
                        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

                snap = session.snapshot()
                audit = (snap.get('manual_origin_audit') or {}).get(DAY_1) or {}
                if armed_during_outage:
                    # Strategy side effect already executed -> MUST stay locked NON_MANUAL!
                    self.assertEqual(adapter.dispatch_market['SHFE.rb2701'].get('manual_long', 0), 0)
                    self.assertIn('ord-manual-prior-boot', audit.get('locked_non_manual') or {})
                else:
                    # No strategy side effect -> cleanly restored to MANUAL!
                    self.assertEqual(adapter.dispatch_market['SHFE.rb2701'].get('manual_long', 0), 2)
                    self.assertIn('ord-manual-prior-boot', audit.get('reconfirmed_manual') or {})


class StandaloneCrossDayAutoRecoveryTests(unittest.TestCase):
    """Covers Section 4.2 & 4.3 (A2 #83 P0) cross-day lifecycle, DISARMED risk reduction, and isolation."""

    def _temp_root(self) -> Path:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_cross_day_local_expiry_preserves_evidence_and_late_order_trade_presence_rebind(self) -> None:
        root = self._temp_root()
        _db, clock, api, adapter, session, profile, _cal = _make_standalone_env(
            root, ('SHFE.rb2701',), account_key='DEV:a2-late-rebind',
        )
        self.addCleanup(adapter.close)
        self.addCleanup(session.close)
        # Day 1: open position and inject UNKNOWN close child order.
        api.positions['SHFE.rb2701'].pos_long = 3
        api.positions['SHFE.rb2701'].pos_long_his = 3
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
        adapter.command(session, {'id': 'cmd-start-d1', 'action': 'START'})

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

        # Roll to Day 2 with empty broker order book and flat position -> local expiry (NOT DEFINITELY_NOT_SENT!).
        api.orders.clear()
        api.trades.clear()
        api.positions['SHFE.rb2701'].pos_long = 0
        api.positions['SHFE.rb2701'].pos_long_his = 0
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
        self.assertFalse(snap['cross_day_cleanup']['active'])

        # Standalone view NEVER emits CROSS_DAY_MANUAL_REVIEW_REQUIRED and rejects RESOLVE_CROSS_DAY_ORDERS!
        adapter.grant = SimpleNamespace(value={'calendar_hash': adapter.calendar.content_hash})
        try:
            view = workbench_view(snap, profile=profile, adapter=adapter, configuration_revision='1')
        finally:
            adapter.grant = None
        self.assertFalse(any(b['reason_code'] == 'CROSS_DAY_MANUAL_REVIEW_REQUIRED' for b in view['blocks']))
        self.assertEqual(view['connection']['cross_day_manual_review'], [])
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

        # Late REAL ORDER arrives still ALIVE on Day 2 -> supersedes local expiry and auto-cancels under DISARMED!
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
        self.assertIn(native_oid, api.cancel_calls)
        self.assertFalse(snap_revived['running'])

        # Broker confirms cancel terminal + late partial TRADE (1 lot filled) + 2 residual lots still held!
        api.orders[native_oid].status = 'FINISHED'
        api.orders[native_oid].volume_left = 2
        api.trades['tr-late-1'] = SimpleNamespace(
            trade_id='tr-late-1', order_id=native_oid, exchange_id='SHFE', instrument_id='rb2701',
            direction='SELL', offset='CLOSE', volume=1, price=1050.0, trade_date_time=d1_ns,
        )
        api.positions['SHFE.rb2701'].pos_long = 2
        api.positions['SHFE.rb2701'].pos_long_his = 2
        calls_before = len(api.calls)
        clock.advance(1_000)
        api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        snap_after_late = session.snapshot()
        self.assertEqual(snap_after_late['orders'][child_id]['filled_qty'], 1)
        self.assertTrue(terminal(snap_after_late['orders'][child_id]))
        # Automatically sends a 2-lot CLOSE under DISARMED for the remaining 2 lots!
        new_calls = api.calls[calls_before:]
        self.assertEqual(len(new_calls), 1)
        self.assertEqual(new_calls[0]['direction'], 'SELL')
        self.assertEqual(new_calls[0]['offset'], 'CLOSE')
        self.assertEqual(new_calls[0]['volume'], 2)
        self.assertFalse(snap_after_late['running'])

    def test_four_contract_independent_cross_day_handling_under_disarmed(self) -> None:
        """Section 3.4 Step 6 matrix: rb flattens, ag cancels old order first, TA waits for quote, IF isolated."""
        root = self._temp_root()
        contracts = ('SHFE.rb2701', 'SHFE.ag2702', 'CZCE.TA701', 'CFFEX.IF2701')
        _db, clock, api, adapter, session, _prof, _cal = _make_standalone_env(
            root, contracts, account_key='DEV:a2-4contracts',
        )
        self.addCleanup(adapter.close)
        self.addCleanup(session.close)
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

        # Setup Day 2 state across the 4 contracts:
        # 1. SHFE.rb2701: 4 historical long lots, valid quote -> auto-flattens immediately!
        api.positions['SHFE.rb2701'].pos_long = 4
        api.positions['SHFE.rb2701'].pos_long_his = 4
        # 2. SHFE.ag2702: 3 historical long lots + still-ALIVE prior-day external order -> cancels first, waits terminal!
        api.positions['SHFE.ag2702'].pos_long = 3
        api.positions['SHFE.ag2702'].pos_long_his = 3
        d1_ns = int(datetime(2026, 11, 12, 1, 15, 0, tzinfo=timezone.utc).timestamp()) * 10**9
        api.orders['ext-ag-old'] = SimpleNamespace(
            order_id='ext-ag-old', exchange_id='SHFE', instrument_id='ag2702',
            direction='SELL', offset='CLOSE', volume_orign=1, volume_left=1,
            limit_price=1060.0, status='ALIVE', is_error=False,
            insert_date_time=d1_ns, _this_session=False, exchange_order_id='EX-AG-1', last_msg='',
        )
        # 3. CZCE.TA701: 2 historical short lots, quote missing/expired -> waits!
        api.positions['CZCE.TA701'].pos_short = 2
        api.positions['CZCE.TA701'].pos_short_his = 2
        # 4. CFFEX.IF2701: corrupt/inconsistent broker position -> isolated!
        api.positions['CFFEX.IF2701'].pos_long = None

        _fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1050.0)
        api.quotes['CZCE.TA701'].datetime = ''
        api.set_quote('CFFEX.IF2701', clock.utc, last_price=1050.0)

        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        snap = session.snapshot()
        self.assertFalse(snap['running'])
        # rb2701 flattened immediately (SELL CLOSE 4)!
        rb_calls = [c for c in api.calls if c['symbol'] == 'SHFE.rb2701']
        self.assertEqual(len(rb_calls), 1)
        self.assertEqual((rb_calls[0]['direction'], rb_calls[0]['offset'], rb_calls[0]['volume']), ('SELL', 'CLOSE', 4))
        # ag2702 cancelled old order and did NOT send close yet!
        self.assertIn('ext-ag-old', api.cancel_calls)
        self.assertEqual([c for c in api.calls if c['symbol'] == 'SHFE.ag2702'], [])
        self.assertEqual(snap['convergence_status']['SHFE.ag2702']['status'], 'CANCELLING_PRIOR_DAY_ORDERS')
        # TA701 waited for quote!
        self.assertEqual([c for c in api.calls if c['symbol'] == 'CZCE.TA701'], [])
        # IF2701 isolated as DEFERRED_FACTS_INCOMPLETE!
        self.assertEqual([c for c in api.calls if c['symbol'] == 'CFFEX.IF2701'], [])
        self.assertEqual(snap['convergence_status']['CFFEX.IF2701']['status'], 'DEFERRED_FACTS_INCOMPLETE')
        # Zero OPEN orders anywhere!
        self.assertFalse(any(c['offset'] == 'OPEN' for c in api.calls))

        # Repeat tick with no change -> idempotent, ZERO duplicate close orders for rb2701!
        clock.advance(1_000)
        api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1050.0)
        api.set_quote('CFFEX.IF2701', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(len([c for c in api.calls if c['symbol'] == 'SHFE.rb2701']), 1)

        # Now ag2702 old order finishes cancel, TA701 quote arrives, IF2701 position recovers -> all close cleanly!
        api.orders['ext-ag-old'].status = 'FINISHED'
        api.orders['ext-ag-old'].volume_left = 1
        api.positions['CFFEX.IF2701'].pos_long = 1
        api.positions['CFFEX.IF2701'].pos_long_his = 1
        clock.advance(1_000)
        for cid in contracts:
            api.set_quote(cid, clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        ag_calls = [c for c in api.calls if c['symbol'] == 'SHFE.ag2702']
        ta_calls = [c for c in api.calls if c['symbol'] == 'CZCE.TA701']
        if_calls = [c for c in api.calls if c['symbol'] == 'CFFEX.IF2701']
        self.assertEqual(len(ag_calls), 1)
        self.assertEqual((ag_calls[0]['direction'], ag_calls[0]['offset'], ag_calls[0]['volume']), ('SELL', 'CLOSE', 3))
        self.assertEqual(len(ta_calls), 1)
        self.assertEqual((ta_calls[0]['direction'], ta_calls[0]['offset'], ta_calls[0]['volume']), ('BUY', 'CLOSE', 2))
        self.assertEqual(len(if_calls), 1)
        self.assertEqual((if_calls[0]['direction'], if_calls[0]['offset'], if_calls[0]['volume']), ('SELL', 'CLOSE', 1))

    def test_limit_locked_shfe_bucket_guard_restart_recovery_and_night_midnight_no_false_roll(self) -> None:
        root1 = self._temp_root()
        db_path, clock, api, adapter, session, profile, calendar = _make_standalone_env(
            root1,
            ('SHFE.ag2702',),
            account_key='DEV:a2-edges',
            start_iso=f'{DAY_1}T15:59:58+00:00',  # 23:59:58 BJT night session of DAY_2!
            start_day=DAY_2,
            with_night_rollover=True,
        )
        self.addCleanup(adapter.close)
        self.addCleanup(session.close)
        # Same trading day (DAY_2) crossing calendar midnight 00:00 BJT -> MUST NOT trigger cross-day cleanup!
        api.positions['SHFE.ag2702'].pos_long = 2
        api.positions['SHFE.ag2702'].pos_long_his = 2
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        clock.advance(5_000)  # 00:00:03 BJT next calendar date, SAME trading_day DAY_2!
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(api.calls, [])
        self.assertIsNone(session.snapshot().get('cross_day_cleanup'))

        # Now test limit-locked deferral, SHFE inconsistent bucket guard, and mid-close Journal restart recovery!
        root2 = self._temp_root()
        db_path, clock, api, adapter, session, profile, calendar = _make_standalone_env(
            root2, ('SHFE.ag2702',), account_key='DEV:a2-restart',
        )
        adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)

        # Roll to Day 2 with SHFE inconsistent buckets (pos_long=5, today=0, his=3 != 5) -> MUST NOT guess!
        api.positions['SHFE.ag2702'].pos_long = 5
        api.positions['SHFE.ag2702'].pos_long_today = 0
        api.positions['SHFE.ag2702'].pos_long_his = 3
        _fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1050.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(api.calls, [])
        self.assertEqual(session.snapshot()['convergence_status']['SHFE.ag2702']['wait_reason'], 'MISSING_TODAY_HIS_BUCKETS')

        # Fix buckets, but market is limit-down locked (last==lower_limit, bid1=NaN) -> defers DEFERRED_LIMIT_LOCKED!
        api.positions['SHFE.ag2702'].pos_long_his = 5
        clock.advance(1_000)
        api.set_quote('SHFE.ag2702', clock.utc, last_price=900.0, lower_limit=900.0, bid_price1=float('nan'))
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(api.calls, [])
        self.assertEqual(session.snapshot()['convergence_status']['SHFE.ag2702']['status'], 'DEFERRED_LIMIT_LOCKED')

        # Limit unlocks -> sends 5-lot SELL CLOSE!
        clock.advance(1_000)
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1040.0, bid_price1=1039.0, ask_price1=1041.0)
        adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(len(api.calls), 1)
        first_oid = api.calls[0]['order_id']
        self.assertEqual((api.calls[0]['offset'], api.calls[0]['volume']), ('CLOSE', 5))

        # 2 of 5 fill and order cancels, leaving 3 historical lots -> Runtime restarts mid-close!
        d2_ns = int(clock.utc.timestamp()) * 10**9
        api.orders[first_oid].status = 'FINISHED'
        api.orders[first_oid].volume_left = 3
        api.orders[first_oid].insert_date_time = d2_ns
        api.trades['tr-p1'] = SimpleNamespace(
            trade_id='tr-p1', order_id=first_oid, exchange_id='SHFE', instrument_id='ag2702',
            direction='SELL', offset='CLOSE', volume=2, price=1040.0, trade_date_time=d2_ns,
        )
        api.positions['SHFE.ag2702'].pos_long = 3
        api.positions['SHFE.ag2702'].pos_long_his = 3
        session.close()
        adapter.close()

        # Reopen session from Journal on restart -> resumes cleanup for exact remaining 3 lots under DISARMED!
        adapter2 = DsvSdkAdapter(
            api, SimpleNamespace(name='offline-acct'), account_key='DEV:a2-restart',
            profile=profile, calendar=calendar, sdk_version=SDK_VERSION, clock=clock, owner_mode='STANDALONE',
        )
        self.addCleanup(adapter2.close)
        binding2 = StandaloneOwnerBinding(
            'boot-a1-a2', 'DEV:a2-restart', 'OFFLINE', _StubRuntimeLock(), _StubAccountLock('DEV:a2-restart'),
        )
        session2 = DsvSession(
            db_path, account_key='DEV:a2-restart', provider='OFFLINE', trading_day=DAY_1,
            profile=profile, port=adapter2, _owner_binding=binding2,
        )
        self.addCleanup(session2.close)
        clock.advance(1_000)
        api.set_quote('SHFE.ag2702', clock.utc, last_price=1040.0, bid_price1=1039.0, ask_price1=1041.0)
        adapter2.step(session2, trading_day=DAY_2, complete=True, force_full_round=True)
        self.assertEqual(len(api.calls), 2)
        self.assertEqual((api.calls[1]['direction'], api.calls[1]['offset'], api.calls[1]['volume']), ('SELL', 'CLOSE', 3))
        self.assertFalse(session2.snapshot()['running'])


class JointAttributionCrossDayTests(unittest.TestCase):
    """Joint fault injection: corrupted manual_origins.db + cross-day rollover with active old order & residual."""

    def _temp_root(self) -> Path:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_joint_corrupt_manual_origins_and_cross_day_auto_recovery(self) -> None:
        root = self._temp_root()
        corrupt_db = root / 'joint-manual-origins.db'
        corrupt_db.write_bytes(b'BROKEN-SQLITE-HEADER')
        _db, clock, api, adapter, session, _prof, _cal = _make_standalone_env(
            root, ('SHFE.rb2701',), account_key='DEV:joint-a1-a2',
        )
        self.addCleanup(adapter.close)
        self.addCleanup(session.close)
        with patch.object(ManualOrderOrigins, '_path', staticmethod(lambda: corrupt_db)):
            adapter.step(session, trading_day=DAY_1, complete=True, force_full_round=True)
            self.assertTrue(adapter.dispatch_market['SHFE.rb2701']['account_positions_complete'])
            self.assertTrue(adapter.manual_origins.health['recovered_from_corruption'])

            # Roll to Day 2 with overnight 3-lot position + active prior-day external order -> auto-recovers DISARMED!
            api.positions['SHFE.rb2701'].pos_long = 3
            api.positions['SHFE.rb2701'].pos_long_his = 3
            d1_ns = int(datetime(2026, 11, 12, 1, 20, 0, tzinfo=timezone.utc).timestamp()) * 10**9
            api.orders['ext-old-joint'] = SimpleNamespace(
                order_id='ext-old-joint', exchange_id='SHFE', instrument_id='rb2701',
                direction='SELL', offset='CLOSE', volume_orign=1, volume_left=1,
                limit_price=1060.0, status='ALIVE', is_error=False,
                insert_date_time=d1_ns, _this_session=False, exchange_order_id='EX-J1', last_msg='',
            )
            _fast_forward(clock, adapter, f'{DAY_2}T01:10:00+00:00')
            api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
            adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
            self.assertIn('ext-old-joint', api.cancel_calls)
            self.assertEqual(api.calls, [])

            # Prior-day order cancels -> flattens 3 lots automatically under DISARMED!
            api.orders['ext-old-joint'].status = 'FINISHED'
            api.orders['ext-old-joint'].volume_left = 1
            clock.advance(1_000)
            api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
            adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
            self.assertEqual(len(api.calls), 1)
            self.assertEqual((api.calls[0]['direction'], api.calls[0]['offset'], api.calls[0]['volume']), ('SELL', 'CLOSE', 3))
            self.assertFalse(session.snapshot()['running'])

            # Complete close fill -> flat -> new Day-2 MANUAL_OPEN records cleanly on recreated DB!
            close_oid = api.calls[0]['order_id']
            d2_ns = int(clock.utc.timestamp()) * 10**9
            api.orders[close_oid].status = 'FINISHED'
            api.orders[close_oid].volume_left = 0
            api.orders[close_oid].insert_date_time = d2_ns
            api.trades['tr-joint-close'] = SimpleNamespace(
                trade_id='tr-joint-close', order_id=close_oid, exchange_id='SHFE', instrument_id='rb2701',
                direction='SELL', offset='CLOSE', volume=3, price=1050.0, trade_date_time=d2_ns,
            )
            api.positions['SHFE.rb2701'].pos_long = 0
            api.positions['SHFE.rb2701'].pos_long_his = 0
            clock.advance(1_000)
            api.set_quote('SHFE.rb2701', clock.utc, last_price=1050.0)
            adapter.step(session, trading_day=DAY_2, complete=True, force_full_round=True)
            self.assertFalse(session.snapshot()['cross_day_cleanup']['active'])
            self.assertFalse(session.snapshot()['running'])

            adapter.manual_origins.record(
                day=DAY_2,
                order_id='ord-day2-manual',
                contract='SHFE.rb2701',
                direction='BUY',
                offset='OPEN',
                origin='MANUAL_OPEN',
                command_id='cmd-d2-m',
                child_id='child-d2-m',
            )
            self.assertIn('ord-day2-manual', adapter.manual_origins.orders(DAY_2))


if __name__ == '__main__':
    unittest.main()
