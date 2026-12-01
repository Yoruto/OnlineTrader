"""Live-replay integration tests for Market Freshness & Entry Recovery.

Covers all 8 stall/recovery scenarios plus 1024-sample velocity buffer overflow
protection across DsvSdkAdapter, DsvSession (runner), ExplicitOrderController,
AlgorithmExecutionSupervisor, Adaptive, and TWAP.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from uuid import uuid4

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.execution.algorithm_loader import AlgorithmExecutionSupervisor
from online_trader.execution.algorithm_port import (
    AlgorithmExecutionConfig,
    ExecutionSnapshot,
    TickObservation,
)
from online_trader.runtime.startup_metadata import SDK_VERSION
from online_trader.scheduling.calendar import TradingCalendar


CONTRACT_A = 'DCE.p2701'
CONTRACT_B = 'CFFEX.IF2612'
DAY = '2026-11-13'
BEIJING = timezone(timedelta(hours=8))


def _load_real_engine():
    opt_src = Path(__file__).resolve().parents[1] / 'optional' / 'algo_execution' / 'src'
    if str(opt_src) not in sys.path:
        sys.path.insert(0, str(opt_src))
    from online_trader_algo_execution import create_engine
    return create_engine()


class FakeClock:
    def __init__(self, utc: str, monotonic_ms: int = 0):
        self.utc = datetime.fromisoformat(utc)
        self.monotonic_ms = monotonic_ms

    def __call__(self):
        return self.utc, self.monotonic_ms

    def advance(self, milliseconds: int, *, wall_ms: int | None = None):
        self.utc += timedelta(milliseconds=milliseconds if wall_ms is None else wall_ms)
        self.monotonic_ms += milliseconds


class MultiContractRawSdk:
    """Multi-contract raw SDK double exercising DsvSdkAdapter -> DsvSession."""

    def __init__(self, contracts: tuple[str, ...] = (CONTRACT_A,)):
        self.quotes = {}
        self.klines = {}
        self.positions = {}
        for cid in contracts:
            tick_size = 0.2 if cid.startswith('CFFEX.') else 1
            base_px = 4000.0 if cid.startswith('CFFEX.') else 1060.0
            low_px = 3960.0 if cid.startswith('CFFEX.') else 1020.0
            high_px = 4028.0 if cid.startswith('CFFEX.') else 1088.0
            self.quotes[cid] = SimpleNamespace(
                datetime='',
                expired=False,
                last_price=base_px,
                highest=high_px,
                lowest=low_px,
                bid_price1=base_px - tick_size,
                ask_price1=base_px,
                price_tick=tick_size,
                lower_limit=base_px * 0.85,
                upper_limit=base_px * 1.15,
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
        self.cancel_exception: Exception | None = None

    def update_quote(
        self,
        contract_id: str,
        iso_utc: str,
        *,
        last: float | None = None,
        bid1: float | None = None,
        ask1: float | None = None,
    ):
        q = self.quotes[contract_id]
        quote_time = datetime.fromisoformat(iso_utc)
        q.datetime = quote_time.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M:%S.%f')
        if last is not None:
            q.last_price = last
            q.ask_price1 = last if ask1 is None else ask1
            q.bid_price1 = (last - q.price_tick) if bid1 is None else bid1
        else:
            if bid1 is not None:
                q.bid_price1 = bid1
            if ask1 is not None:
                q.ask_price1 = ask1
        self.klines[contract_id].iloc[0]['datetime'] = int(quote_time.timestamp()) // 60 * 60 * 10**9

    def get_quote(self, symbol):
        return self.quotes[symbol]

    def get_kline_serial(self, symbol, duration, *, data_length):
        return self.klines[symbol]

    def get_position(self, symbol, *, account):
        return self.positions[symbol]

    def get_account(self, *, account):
        return self.funds

    def get_order(self, *, account):
        return self.orders

    def get_trade(self, *, account):
        return self.trades

    def wait_update(self, *, deadline):
        return False

    def insert_order(self, *, symbol, direction, offset, volume, limit_price, order_id, account):
        exchange, instrument = symbol.split('.')
        self.orders[order_id] = SimpleNamespace(
            order_id=order_id,
            exchange_id=exchange,
            instrument_id=instrument,
            direction=direction,
            offset=offset,
            volume_orign=volume,
            volume_left=volume,
            limit_price=limit_price,
            status='ALIVE',
            insert_date_time=0,
            is_error=False,
            _this_session=True,
        )
        self.calls.append(('SEND', symbol, offset, volume, limit_price, order_id))
        return self.orders[order_id]

    def cancel_order(self, order_id, *, account):
        self.calls.append(('CANCEL', order_id))
        if self.cancel_exception is not None:
            exc = self.cancel_exception
            self.cancel_exception = None
            raise exc
        if order_id in self.orders:
            order = self.orders[order_id]
            if not order.insert_date_time:
                order.insert_date_time = int(datetime.fromisoformat(DAY + 'T01:40:00Z').timestamp()) * 10**9
            order.status = 'FINISHED'


def _build_profile_and_calendar(
    contracts: tuple[str, ...] = (CONTRACT_A,),
    *,
    trade_overrides: dict | None = None,
    order_volume: int = 5,
    sessions_override: list[dict] | None = None,
):
    base = load_confirmed_baseline()[0].to_settings()
    template = dict(base['symbols'][0])
    symbols = []
    for cid in contracts:
        sym = dict(template)
        sym['code'] = cid
        sym['name'] = cid
        sym['open_offset'] = 40
        sym['stop_offset'] = 8
        sym['profit_offset'] = 20
        sym['order_volume'] = order_volume
        symbols.append(sym)
    base['symbols'] = symbols
    base['trade'].update({
        'continuation_entry': False,
        'no_chase_after_act': False,
        'passive_entry_first': False,
        'max_quote_age_seconds': 2,
        'stale_force_close_seconds': 0,
        'close_before_seconds': 30,
        'participate_auction': False,
        **(trade_overrides or {}),
    })
    default_sessions = [
        {
            'session_id': 'morning',
            'trading_day': DAY,
            'open_utc': DAY + 'T01:00:00Z',
            'close_utc': DAY + 'T02:15:00Z',
            'is_opening_session': True,
            'force_close_at_end': False,
        },
        {
            'session_id': 'afternoon',
            'trading_day': DAY,
            'open_utc': DAY + 'T05:30:00Z',
            'close_utc': DAY + 'T07:00:00Z',
            'is_opening_session': False,
            'force_close_at_end': True,
        },
    ]
    sessions = sessions_override if sessions_override is not None else default_sessions
    calendar = TradingCalendar.from_record({
        'schema_version': 'TRADING_CALENDAR/1',
        'calendar_id': 'freshness-replay',
        'calendar_version': '1',
        'complete': True,
        'coverage_from_utc': DAY + 'T00:00:00Z',
        'coverage_to_utc': DAY + 'T10:00:00Z',
        'contracts': [{'contract_id': cid, 'sessions': sessions} for cid in contracts],
    })
    return DsvProfile.from_settings(base), calendar


@unittest.skipUnless(sys.platform == 'win32', 'Uses the native Windows account owner lock')
class MarketFreshnessAndRecoveryReplayTests(unittest.TestCase):
    def _start_session(
        self,
        *,
        time: str = '01:40:00',
        contracts: tuple[str, ...] = (CONTRACT_A,),
        trade_overrides: dict | None = None,
        order_volume: int = 5,
        algo_config: AlgorithmExecutionConfig | None = None,
        sessions_override: list[dict] | None = None,
    ):
        clock = FakeClock(DAY + 'T' + time + 'Z', monotonic_ms=10_000)
        api = MultiContractRawSdk(contracts)
        for cid in contracts:
            api.update_quote(cid, clock.utc.isoformat())
        profile, calendar = _build_profile_and_calendar(
            contracts,
            trade_overrides=trade_overrides,
            order_volume=order_volume,
            sessions_override=sessions_override,
        )
        account = f'DEV:fresh-{uuid4().hex}'
        adapter = DsvSdkAdapter(
            api,
            object(),
            account_key=account,
            profile=profile,
            calendar=calendar,
            sdk_version=SDK_VERSION,
            clock=clock,
        )
        supervisor = None
        if algo_config is not None:
            supervisor = AlgorithmExecutionSupervisor(algo_config, engine=_load_real_engine())
        directory = self.enterContext(TemporaryDirectory())
        session = self.enterContext(
            DsvSession(
                Path(directory) / 'facts.db',
                account_key=account,
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=adapter,
                algo_supervisor=supervisor,
            )
        )
        session.command({'id': 'start', 'action': 'START'})
        return clock, api, adapter, session, supervisor

    @staticmethod
    def _fill_order(api: MultiContractRawSdk, clock: FakeClock, order_id: str, qty: int, price: float | None = None):
        order = api.orders[order_id]
        cid = f'{order.exchange_id}.{order.instrument_id}'
        fill_px = order.limit_price if price is None else price
        exchange_time = int(clock.utc.timestamp()) * 10**9
        if not order.insert_date_time:
            order.insert_date_time = exchange_time
        order.exchange_order_id = f'cab-{order_id}'
        order.volume_left = max(0, order.volume_left - qty)
        if order.volume_left == 0:
            order.status = 'FINISHED'
        trade_id = f'tr-{order_id}-{len(api.trades) + 1}'
        api.trades[trade_id] = SimpleNamespace(
            trade_id=trade_id,
            order_id=order.order_id,
            exchange_id=order.exchange_id,
            instrument_id=order.instrument_id,
            direction=order.direction,
            offset=order.offset,
            volume=qty,
            price=fill_px,
            trade_date_time=exchange_time,
        )
        pos = api.positions[cid]
        if order.offset == 'OPEN' and order.direction == 'BUY':
            pos.pos_long += qty
            pos.pos_long_today += qty
        elif order.offset != 'OPEN' and order.direction == 'SELL':
            pos.pos_long = max(0, pos.pos_long - qty)
            pos.pos_long_today = max(0, pos.pos_long_today - qty)

    # 1. 普通开仓过程中行情突然断流：已有开仓目标不能因暂时过期被永久停止
    def test_01_ordinary_open_stall_does_not_permanently_stop_target(self):
        clock, api, adapter, session, _ = self._start_session(
            trade_overrides={'max_quote_age_seconds': 2, 'entry_confirm_timeout': 60},
            order_volume=5,
        )
        # Step 0: fresh quote -> establishes open target and sends first OPEN (5 lots)
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
        first_oid = api.calls[-1][5]

        # Simulate partial fill of 2 lots and reprice cancel so 3 lots still remain to open
        self._fill_order(api, clock, first_oid, qty=2)
        api.orders[first_oid].status = 'FINISHED'
        # Mark first child as cancelled for REPRICE by advancing price slightly & cancelling first
        # Simpler: use reprice flow via fresh tick moving ask1 up by 1 tick
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        api.orders[first_oid].status = 'ALIVE'
        api.orders[first_oid].volume_left = 3
        r_reprice = adapter.step(session, trading_day=DAY, complete=True)
        self.assertIn('CANCEL', [e['kind'] for e in r_reprice['effects']])

        # Now feed stalls for > max_quote_age_seconds=2 while remaining 3 lots await re-open
        clock.advance(3000)
        for _ in range(3):
            r_stale = adapter.step(session, trading_day=DAY, complete=True)
            self.assertEqual(r_stale['effects'], [])
            pos = session.snapshot()['symbols'][CONTRACT_A]['position']
            self.assertIsNotNone(pos)
            self.assertFalse(pos['entry_stopped'])
            clock.advance(1000)

        # Feed recovers at +5s -> remaining 3 lots open cleanly
        clock.advance(1000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        r_rec = adapter.step(session, trading_day=DAY, complete=True)
        send_effects = [e for e in r_rec['effects'] if e['kind'] == 'SEND']
        self.assertEqual(len(send_effects), 1)
        self.assertEqual(send_effects[0]['quantity'], 3)
        self.assertFalse(session.snapshot()['symbols'][CONTRACT_A]['position']['entry_stopped'])

    # 2. 行情断流超过 max_quote_age_seconds：不允许继续发送新 OPEN（Native/Adaptive/TWAP），
    #    但保护性平仓（REDUCE）不受开仓新鲜度门禁破坏
    def test_02_stale_quote_blocks_new_open_across_modes_but_preserves_protective_exit(self):
        modes = [
            ('NATIVE', None),
            (
                'ADAPTIVE',
                AlgorithmExecutionConfig(
                    enabled=True,
                    algorithm='DIRECT',
                    adaptive_enabled=True,
                    price_velocity_window_ms=5_000,
                    velocity_aggressive_ticks=2,
                    patience_timeout_ms=10_000,
                    min_reprice_interval_ms=0,
                ),
            ),
            (
                'TWAP',
                AlgorithmExecutionConfig(
                    enabled=True,
                    algorithm='TWAP',
                    adaptive_enabled=True,
                    twap_duration_seconds=60,
                    twap_slices=5,
                    twap_min_slice_qty=1,
                    price_velocity_window_ms=5_000,
                    patience_timeout_ms=10_000,
                    min_reprice_interval_ms=0,
                ),
            ),
        ]
        for label, algo_cfg in modes:
            with self.subTest(mode=label):
                clock, api, adapter, session, _ = self._start_session(
                    trade_overrides={'max_quote_age_seconds': 2},
                    order_volume=5,
                    algo_config=algo_cfg,
                )
                # Initial fresh open: partially fill 1 lot and finish any remaining working qty
                # so ALL modes (NATIVE, ADAPTIVE, TWAP) retain remaining open target (4 lots)
                # with no working OPEN child when the quote goes stale.
                r0 = adapter.step(session, trading_day=DAY, complete=True)
                self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
                first_oid = api.calls[-1][5]
                first_qty = api.calls[-1][3]
                self._fill_order(api, clock, first_oid, qty=1)
                if first_qty > 1:
                    api.orders[first_oid].status = 'FINISHED'

                # Stall quote for 4 seconds (> max_quote_age_seconds=2)
                clock.advance(4000)
                calls_before = len(api.calls)
                r_stale = adapter.step(session, trading_day=DAY, complete=True)
                row_a = session.snapshot()['symbols'][CONTRACT_A]
                pos = row_a['position']
                self.assertEqual(pos['owned'], 1)
                self.assertEqual(pos['quantity'], 5)
                self.assertEqual(row_a['target_execution']['open_needed_qty'], 4)
                # No new OPEN order may be dispatched while stale even though 4 lots remain needed
                open_sends = [e for e in r_stale['effects'] if e['kind'] == 'SEND' and e.get('native_offset') == 'OPEN']
                self.assertEqual(open_sends, [])
                self.assertEqual(len(api.calls), calls_before)

                # Now trigger manual protective close while quote is STILL stale: REDUCE must still work!
                pos_id = pos['id']
                session.command({
                    'id': f'close-{label}',
                    'action': 'REDUCE_ALL',
                    'mode': 'ACTIVE',
                    'position_ids': [pos_id],
                })
                r_exit = adapter.step(session, trading_day=DAY, complete=True)
                reduce_sends = [e for e in r_exit['effects'] if e['kind'] == 'SEND' and e.get('native_offset') != 'OPEN']
                self.assertEqual(len(reduce_sends), 1)
                self.assertEqual(reduce_sends[0]['quantity'], 1)

    # 3. 断流期间价格发生大幅变化：不能将断流期间的变化误判为短窗口速度
    def test_03_price_jump_during_stall_not_misclassified_as_short_window_velocity(self):
        algo_cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='TWAP',
            adaptive_enabled=True,
            twap_duration_seconds=60,
            twap_slices=5,
            twap_min_slice_qty=1,
            price_velocity_window_ms=5_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=10_000,
            min_reprice_interval_ms=0,
        )
        clock, api, adapter, session, supervisor = self._start_session(
            trade_overrides={'max_quote_age_seconds': 2},
            order_volume=5,
            algo_config=algo_cfg,
        )
        # t=0s: fresh quote at 1060 -> slice 1 opens (PATIENT)
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(r0['effects']), 1)
        self._fill_order(api, clock, api.calls[-1][5], qty=1)
        initial_mono = supervisor.recent_ticks(CONTRACT_A)[0].mono_ns

        # t=0.5s, 1.0s, 1.5s: repeated reads of the SAME unchanged quote must NOT refresh timestamp
        for _ in range(3):
            clock.advance(500)
            adapter.step(session, trading_day=DAY, complete=True)
            self.assertEqual([o.mono_ns for o in supervisor.recent_ticks(CONTRACT_A)], [initial_mono])

        # t=2.5s, 3.0s: quote is now stale (> max_quote_age_seconds=2) -> marks stale reset pending
        for _ in range(2):
            clock.advance(500)
            adapter.step(session, trading_day=DAY, complete=True)

        # t=3.5s (still within 5s velocity window!): feed recovers with +5 tick jump to 1065
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1065, bid1=1064, ask1=1065)
        adapter.step(session, trading_day=DAY, complete=True)

        pos = session.snapshot()['symbols'][CONTRACT_A]['position']
        self.assertNotIn('VELOCITY_AGGRESSIVE', str(pos.get('algo_execution_reason') or ''))
        bucket = supervisor.recent_ticks(CONTRACT_A)
        self.assertEqual(len(bucket), 1)
        self.assertEqual(Decimal(bucket[0].ask1), Decimal('1065'))

    # 4. 行情恢复后的第一条新报价建立新的 Adaptive 速度基准，第二条新报价才具备两点速度条件
    def test_04_first_fresh_quote_after_recovery_sets_new_baseline_and_second_enables_velocity(self):
        algo_cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='DIRECT',
            adaptive_enabled=True,
            price_velocity_window_ms=5_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=30_000,
            min_reprice_interval_ms=0,
        )
        clock, api, adapter, session, supervisor = self._start_session(
            trade_overrides={'max_quote_age_seconds': 2},
            order_volume=5,
            algo_config=algo_cfg,
        )
        # t=0s: initial open at 1060 (PATIENT -> bid1=1059)
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(r0['effects']), 1)
        self.assertEqual(r0['effects'][0]['limit_price'], '1059')
        first_oid = api.calls[-1][5]

        # Stall for 3s (> max_quote_age_seconds=2), cancel first order on simulated reprice/exchange cancel
        clock.advance(3000)
        adapter.step(session, trading_day=DAY, complete=True)

        # First fresh quote after recovery jumps +4 ticks to 1064 (bid1=1063, ask1=1064):
        # Must NOT wait for a 2nd tick and must NOT trigger VELOCITY_AGGRESSIVE (1-point baseline).
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1064, bid1=1063, ask1=1064)
        adapter.step(session, trading_day=DAY, complete=True)
        bucket1 = supervisor.recent_ticks(CONTRACT_A)
        self.assertEqual(len(bucket1), 1)
        self.assertEqual(Decimal(bucket1[0].ask1), Decimal('1064'))
        pos1 = session.snapshot()['symbols'][CONTRACT_A]['position']
        self.assertNotIn('VELOCITY_AGGRESSIVE', str(pos1.get('algo_execution_reason') or ''))

        # Second fresh quote after recovery moves another +3 ticks to 1067 within 500ms:
        # Now 2-point velocity is active and triggers ADAPTIVE_VELOCITY_AGGRESSIVE!
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1067, bid1=1066, ask1=1067)
        adapter.step(session, trading_day=DAY, complete=True)
        bucket2 = supervisor.recent_ticks(CONTRACT_A)
        self.assertEqual(len(bucket2), 2)
        pos2 = session.snapshot()['symbols'][CONTRACT_A]['position']
        self.assertIn('ADAPTIVE_VELOCITY_AGGRESSIVE', str(pos2.get('algo_execution_reason') or ''))
        # Confirm original order was repriced/cancelled on aggressive signal
        self.assertTrue(any(call[0] == 'CANCEL' and call[1] == first_oid for call in api.calls))

    # 5. TWAP 长时间断流后恢复：不能一次性释放全部积压拆单
    def test_05_twap_long_stall_recovery_does_not_burst_remaining_slices(self):
        algo_cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='TWAP',
            adaptive_enabled=True,
            twap_duration_seconds=60,
            twap_slices=6,
            twap_min_slice_qty=1,
            price_velocity_window_ms=3_000,
            patience_timeout_ms=10_000,
            min_reprice_interval_ms=0,
        )
        clock, api, adapter, session, supervisor = self._start_session(
            trade_overrides={'max_quote_age_seconds': 2},
            order_volume=6,
            algo_config=algo_cfg,
        )
        # t=0s: slice 1 released (1 lot)
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(r0['effects']), 1)
        self.assertEqual(r0['effects'][0]['quantity'], 1)
        self._fill_order(api, clock, api.calls[-1][5], qty=1)
        pos0 = session.snapshot()['symbols'][CONTRACT_A]['position']
        plan_key = (pos0.get('target_id', pos0['id']), int(pos0.get('target_revision', 1)))
        elapsed_before_stall = supervisor._plan_active_elapsed_ms.get(plan_key, 0)

        # Feed stalls for 90 seconds (> full 60s TWAP duration!)
        for _ in range(18):
            clock.advance(5_000)
            r_stall = adapter.step(session, trading_day=DAY, complete=True)
            self.assertEqual(r_stall['effects'], [])

        # Cumulative active TWAP elapsed time must NOT have advanced during the 90s stall
        self.assertEqual(supervisor._plan_active_elapsed_ms.get(plan_key, 0), elapsed_before_stall)

        # Feed recovers at t=90s: TWAP clock resumes from pre-stall progress without bursting
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
        r_rec = adapter.step(session, trading_day=DAY, complete=True)
        open_sends = [e for e in r_rec['effects'] if e['kind'] == 'SEND']
        total_burst = sum(e['quantity'] for e in open_sends)
        self.assertLessEqual(total_burst, 1)
        self.assertLess(supervisor._plan_active_elapsed_ms.get(plan_key, 0), 5_000)
        for _ in open_sends:
            self._fill_order(api, clock, api.calls[-1][5], qty=api.calls[-1][3])

        # Observe continuous post-recovery pacing over the next 60s (12 x 5s fresh steps)
        release_steps = []
        filled_at_20s = None
        for step_idx in range(1, 13):
            clock.advance(5_000)
            api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
            r_next = adapter.step(session, trading_day=DAY, complete=True)
            step_sends = [e for e in r_next['effects'] if e['kind'] == 'SEND' and e.get('native_offset') == 'OPEN']
            step_qty = sum(e['quantity'] for e in step_sends)
            self.assertLessEqual(step_qty, 1)
            if step_qty:
                release_steps.append(step_idx)
                self._fill_order(api, clock, api.calls[-1][5], qty=api.calls[-1][3])
            if step_idx == 4:
                filled_at_20s = session.snapshot()['symbols'][CONTRACT_A]['position']['owned']

        # At +20s post-recovery, TWAP must still be pacing gradually (not already completed all 6 lots)
        self.assertLess(filled_at_20s, 6)
        # Remaining slices release steadily across multiple steps rather than bursting
        self.assertGreaterEqual(len(release_steps), 4)
        # Sync final fill into session state
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(session.snapshot()['symbols'][CONTRACT_A]['position']['owned'], 6)

    # 6. 报单前最后一刻行情过期：确定未发送，并能在新报价到来后恢复
    def test_06_last_moment_quote_age_at_sdk_dispatch_is_definitely_not_sent_and_recovers(self):
        clock, api, adapter, session, _ = self._start_session(
            trade_overrides={'max_quote_age_seconds': 2},
            order_volume=5,
        )
        # Inject a 3-second clock slip right before sdk_adapter.send() executes,
        # simulating the quote aging past max_quote_age_seconds between plan and send.
        orig_send = adapter.send
        slipped = {'done': False}

        def _slip_once(effect):
            if not slipped['done'] and effect.get('kind') == 'SEND':
                slipped['done'] = True
                clock.advance(3_000)
            return orig_send(effect)

        adapter.send = _slip_once

        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
        # SDK layer-2 check refused before broker insert_order
        self.assertEqual(api.calls, [])
        snap0 = session.snapshot()
        pos0 = snap0['symbols'][CONTRACT_A]['position']
        self.assertIsNotNone(pos0)
        self.assertFalse(pos0['entry_stopped'])
        child0 = next(iter(snap0['orders'].values()))
        self.assertEqual(child0['send_state'], 'DEFINITELY_NOT_SENT')
        self.assertEqual(child0['local_send_rejection']['rejection_reason'], 'QUOTE_AGE')

        # Next step while quote is still stale: must stay alive (not stopped, not retired, no send)
        clock.advance(500)
        r1 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(r1['effects'], [])
        self.assertEqual(api.calls, [])
        pos1 = session.snapshot()['symbols'][CONTRACT_A]['position']
        self.assertIsNotNone(pos1)
        self.assertFalse(pos1['entry_stopped'])

        # Recovery step with a newer fresh quote: controller retries and SDK sends the OPEN order!
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
        r2 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r2['effects']], ['SEND'])
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(api.calls[0][0], 'SEND')
        self.assertEqual(api.calls[0][2], 'OPEN')
        self.assertEqual(api.calls[0][3], 5)

    # 7. 行情恢复时正好进入集合竞价：不能错误恢复连续竞价权限
    def test_07_recovery_during_auction_does_not_restore_continuous_entry_permission(self):
        # Use a short inter-session break so the transition stays well within the 15s
        # clock-continuity threshold and exercises real AUCTION_ORDERING (not a clock fault).
        auction_sessions = [
            {
                'session_id': 'morning',
                'trading_day': DAY,
                'open_utc': DAY + 'T01:00:00Z',
                'close_utc': DAY + 'T01:40:05Z',
                'is_opening_session': False,
                'force_close_at_end': False,
            },
            {
                'session_id': 'afternoon',
                'trading_day': DAY,
                'open_utc': DAY + 'T01:43:00Z',
                'close_utc': DAY + 'T02:15:00Z',
                'is_opening_session': True,
                'force_close_at_end': True,
            },
        ]
        clock, api, adapter, session, _ = self._start_session(
            time='01:40:00',
            trade_overrides={'max_quote_age_seconds': 2, 'participate_auction': False, 'close_before_seconds': 0},
            order_volume=5,
            sessions_override=auction_sessions,
        )
        # Establish open target right before break, simulate last-moment QUOTE_AGE so target remains pending
        orig_send = adapter.send
        slipped = {'done': False}

        def _slip_once(effect):
            if not slipped['done'] and effect.get('kind') == 'SEND':
                slipped['done'] = True
                clock.advance(3_000)
            return orig_send(effect)

        adapter.send = _slip_once
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(api.calls, [])
        self.assertIsNotNone(session.snapshot()['symbols'][CONTRACT_A]['position'])

        # Advance 5s into the pre-open auction window (01:40:08Z, 172s before 01:43:00Z) with a fresh quote
        clock.advance(5_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
        r_auc = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(r_auc['effects'], [])
        self.assertEqual(api.calls, [])
        snap = session.snapshot()
        self.assertIsNone(snap.get('clock_recovery_required'))
        perm = snap['symbols'][CONTRACT_A]['market_permission']
        self.assertEqual(perm['market_phase'], 'AUCTION_ORDERING')
        self.assertNotEqual(perm['status_source'], 'CLOCK_UNVERIFIED')
        self.assertFalse(perm['continuous_matching'])
        self.assertFalse(perm['can_open'])

    # 8. 多个合约同时断流和恢复：各合约的采样与执行进度互不影响
    def test_08_multi_contract_stall_and_recovery_are_isolated(self):
        algo_cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='TWAP',
            adaptive_enabled=True,
            twap_duration_seconds=30,
            twap_slices=3,
            twap_min_slice_qty=1,
            price_velocity_window_ms=5_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=10_000,
            min_reprice_interval_ms=0,
        )
        clock, api, adapter, session, supervisor = self._start_session(
            contracts=(CONTRACT_A, CONTRACT_B),
            trade_overrides={'max_quote_age_seconds': 2},
            order_volume=3,
            algo_config=algo_cfg,
        )
        # t=0s: both contracts open slice 1 (1 lot each)
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(r0['effects']), 2)
        for call in list(api.calls):
            self._fill_order(api, clock, call[5], qty=1)

        # Advance 16 seconds: keep CONTRACT_B fresh every 1s while CONTRACT_A stalls completely
        for _ in range(16):
            clock.advance(1_000)
            api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=4000.0, bid1=3999.8, ask1=4000.0)
            r_step = adapter.step(session, trading_day=DAY, complete=True)
            for eff in r_step['effects']:
                if eff['kind'] == 'SEND':
                    # Only CONTRACT_B may advance and open slice 2 while CONTRACT_A is stalled!
                    self.assertEqual(eff['contract_id'], CONTRACT_B)
                    self._fill_order(api, clock, api.calls[-1][5], qty=eff['quantity'])

        snap_mid = session.snapshot()
        self.assertEqual(snap_mid['symbols'][CONTRACT_A]['position']['owned'], 1)
        self.assertGreaterEqual(snap_mid['symbols'][CONTRACT_B]['position']['owned'], 2)

        # Now CONTRACT_A recovers with a +5 tick jump while CONTRACT_B stays fresh:
        # CONTRACT_A resets only its own baseline (len == 1) and does NOT burst slices or disturb CONTRACT_B.
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1065, bid1=1064, ask1=1065)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=4000.6, bid1=4000.4, ask1=4000.6)
        adapter.step(session, trading_day=DAY, complete=True)

        bucket_a = supervisor.recent_ticks(CONTRACT_A)
        bucket_b = supervisor.recent_ticks(CONTRACT_B)
        self.assertEqual(len(bucket_a), 1)
        self.assertEqual(Decimal(bucket_a[0].ask1), Decimal('1065'))
        # CONTRACT_B retained its pre-move anchor and detected its own +3 tick move
        self.assertGreaterEqual(len(bucket_b), 2)
        self.assertEqual(Decimal(bucket_b[-1].ask1), Decimal('4000.6'))

    # P2: 1024 条缓存溢出保护：溢出时标记速度数据不完整，不触发激进追价，窗口滚过后恢复
    def test_09_velocity_buffer_overflow_marks_incomplete_and_suppresses_aggressive(self):
        cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='DIRECT',
            adaptive_enabled=True,
            price_velocity_window_ms=60_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=120_000,
        )
        engine = _load_real_engine()
        sup = AlgorithmExecutionSupervisor(cfg, engine=engine)
        cid = CONTRACT_B

        # Feed 1030 distinct price updates within 20.6s (< 60s window) -> triggers 1024-item cap
        recent = ()
        for i in range(1030):
            ts_ns = (1_000 + i * 20) * 1_000_000
            if i == 0:
                ask = Decimal('4000.0')
            elif i == 1029:
                ask = Decimal('4010.0')
            else:
                ask = Decimal('4001.0') if (i % 2 == 0) else Decimal('4001.2')
            bid = ask - Decimal('0.2')
            recent = sup.record_tick(
                cid,
                TickObservation(mono_ns=ts_ns, last=str(ask), bid1=str(bid), ask1=str(ask)),
                window_ms=60_000,
                max_items=1024,
                quote_version=f'v-{i}',
            )

        last_ns = (1_000 + 1029 * 20) * 1_000_000
        self.assertEqual(len(recent), 1024)
        self.assertTrue(sup.is_velocity_window_incomplete(cid, now_mono_ns=last_ns, window_ms=60_000))

        snap = ExecutionSnapshot(
            target_id='t-ovf',
            target_revision=1,
            contract_id=cid,
            direction='BUY',
            effect='OPEN',
            execution_category='ORDINARY_OPEN',
            target_qty=5,
            confirmed_qty=0,
            pending_qty=0,
            needed_qty=5,
            uncertain_qty=0,
            has_cancel_pending=False,
            active_orders=(),
            tick_size='0.2',
            bid1='4009.8',
            ask1='4010.0',
            last='4010.0',
            lower_limit='3600.0',
            upper_limit='4400.0',
            quote_fresh=True,
            quote_revision='v-1029',
            continuous_matching=True,
            allow_new_order=True,
            theory_price='4000.0',
            strategy_price_cap='4020.0',
            plan_initial_remaining_qty=5,
            plan_started_mono_ns=1_000 * 1_000_000,
            now_mono_ns=last_ns,
            min_order_qty=1,
            max_order_qty=20,
            config=cfg.resolve_for_contract(cid),
            recent_ticks=recent,
            velocity_data_incomplete=True,
        )
        prop = engine.propose(snap)
        # Because velocity data is incomplete, Adaptive must NOT trigger VELOCITY_AGGRESSIVE
        self.assertEqual(prop.urgency, 'PATIENT')
        self.assertNotIn('VELOCITY_AGGRESSIVE', prop.reason_code)

        # Once the 60s window advances past the overflow timestamp, incomplete flag clears automatically
        after_ns = last_ns + 61_000 * 1_000_000
        self.assertFalse(sup.is_velocity_window_incomplete(cid, now_mono_ns=after_ns, window_ms=60_000))

    # 10. 全局行情健康门禁（feed_entry_blocked）必须阻止已有开仓目标释放后续 OPEN 子单，同时保留 REDUCE 权限
    def test_10_global_feed_health_block_prevents_existing_target_open_but_preserves_exit(self):
        # Subcase A: Two active contracts go silent with max_quote_age_seconds=0 -> FEED_SUSPECTED_STALLED
        with self.subTest(case='FEED_SUSPECTED_STALLED_with_age_limit_zero'):
            clock, api, adapter, session, _ = self._start_session(
                contracts=(CONTRACT_A, CONTRACT_B),
                trade_overrides={'max_quote_age_seconds': 0},
                order_volume=5,
            )
            r0 = adapter.step(session, trading_day=DAY, complete=True)
            a_sends = [e for e in r0['effects'] if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A]
            self.assertEqual(len(a_sends), 1)
            first_oid_a = next(c[5] for c in api.calls if c[0] == 'SEND' and c[1] == CONTRACT_A)
            self._fill_order(api, clock, first_oid_a, qty=1)
            api.orders[first_oid_a].status = 'FINISHED'

            # Both contracts go silent for 6s (> 5s default stall threshold); max_quote_age_seconds=0
            clock.advance(6_000)
            calls_before = len(api.calls)
            r_blocked = adapter.step(session, trading_day=DAY, complete=True)
            self.assertEqual(adapter.market_health['status'], 'FEED_SUSPECTED_STALLED')
            self.assertTrue(adapter.market_health['feed_entry_blocked'])
            self.assertTrue(adapter.market_health['age_filter_disabled'])
            self.assertFalse(adapter.market_health['age_filter_enabled'])
            open_sends = [
                e for e in r_blocked['effects']
                if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A and e.get('native_offset') == 'OPEN'
            ]
            self.assertEqual(open_sends, [])
            self.assertEqual(len(api.calls), calls_before)

            # Protective exit (REDUCE) must still be permitted during FEED_SUSPECTED_STALLED
            pos_a = session.snapshot()['symbols'][CONTRACT_A]['position']
            self.assertEqual(pos_a['owned'], 1)
            session.command({
                'id': 'close-feed-stalled',
                'action': 'REDUCE_ALL',
                'mode': 'ACTIVE',
                'position_ids': [pos_a['id']],
            })
            r_exit = adapter.step(session, trading_day=DAY, complete=True)
            reduce_sends = [
                e for e in r_exit['effects']
                if e['kind'] == 'SEND' and e['contract_id'] == CONTRACT_A and e.get('native_offset') != 'OPEN'
            ]
            self.assertEqual(len(reduce_sends), 1)
            self.assertEqual(reduce_sends[0]['quantity'], 1)

        # Subcase B: OWNER_STALLED (SDK pump gap 2s < 15s OWNER_SCHEDULING_GAP) with fresh quote
        with self.subTest(case='OWNER_STALLED_pump_gap_blocks_existing_target_open'):
            clock, api, adapter, session, _ = self._start_session(
                trade_overrides={'max_quote_age_seconds': 5},
                order_volume=5,
            )
            r0 = adapter.step(session, trading_day=DAY, complete=True)
            self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
            first_oid = api.calls[-1][5]
            self._fill_order(api, clock, first_oid, qty=1)
            api.orders[first_oid].status = 'FINISHED'

            # Advance 2s with a fresh quote, and inject a 2s SDK pump gap (> 1.5s OWNER_STALLED threshold)
            clock.advance(2_000)
            api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
            adapter._last_pump_ns = time.monotonic_ns() - 2_000_000_000
            calls_before = len(api.calls)
            r_stalled = adapter.step(session, trading_day=DAY, complete=True)
            self.assertEqual(adapter.market_health['status'], 'OWNER_STALLED')
            self.assertTrue(adapter.market_health['feed_entry_blocked'])
            self.assertIsNone(session.snapshot().get('clock_recovery_required'))
            open_sends = [e for e in r_stalled['effects'] if e['kind'] == 'SEND' and e.get('native_offset') == 'OPEN']
            self.assertEqual(open_sends, [])
            self.assertEqual(len(api.calls), calls_before)

    # 11. 断线重连（20秒断开、60秒速度窗口、恢复后价格跳跃）不触发虚假 Adaptive 速度激进信号
    def test_11_disconnect_reconnect_resets_adaptive_velocity_baseline(self):
        algo_cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='DIRECT',
            adaptive_enabled=True,
            price_velocity_window_ms=60_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=60_000,
            min_reprice_interval_ms=0,
        )
        clock, api, adapter, session, supervisor = self._start_session(
            trade_overrides={'max_quote_age_seconds': 5},
            order_volume=5,
            algo_config=algo_cfg,
        )
        # Initial passive OPEN order establishes pre-disconnect velocity baseline at 1060
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
        first_oid = api.calls[-1][5]
        api.orders[first_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[first_oid].exchange_order_id = f'cab-{first_oid}'
        self.assertEqual(len(supervisor.recent_ticks(CONTRACT_A)), 1)

        # Disconnect for 20s (< 60s velocity window), stepping while disconnected so Owner clock stays continuous
        adapter.disconnect(session)
        self.assertEqual(supervisor.recent_ticks(CONTRACT_A), ())
        for _ in range(4):
            clock.advance(5_000)
            res = adapter.step(session, trading_day=DAY, complete=False)
            self.assertEqual(res['type'], 'DISCONNECTED')

        # Reconnect and resync with a 5-tick price jump (1060 -> 1065) under the new source_epoch
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1065, bid1=1064, ask1=1065)
        adapter.step(session, trading_day=DAY, complete=True)
        snap_rec = session.snapshot()
        self.assertIsNone(snap_rec.get('clock_recovery_required'))
        # First fresh quote after reconnect must ONLY set the new 1-point baseline and NOT trigger VELOCITY_AGGRESSIVE
        bucket1 = supervisor.recent_ticks(CONTRACT_A)
        self.assertEqual(len(bucket1), 1)
        self.assertEqual(Decimal(bucket1[0].ask1), Decimal('1065'))
        pos1 = snap_rec['symbols'][CONTRACT_A]['position']
        self.assertNotIn('VELOCITY_AGGRESSIVE', str(pos1.get('algo_execution_reason') or ''))

        # Second fresh quote after reconnect jumps +3 ticks from the new 1065 baseline (1065 -> 1068)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1068, bid1=1067, ask1=1068)
        adapter.step(session, trading_day=DAY, complete=True)
        bucket2 = supervisor.recent_ticks(CONTRACT_A)
        self.assertEqual(len(bucket2), 2)
        pos2 = session.snapshot()['symbols'][CONTRACT_A]['position']
        self.assertIn('VELOCITY_AGGRESSIVE', str(pos2.get('algo_execution_reason') or ''))

        # Direct source_epoch change in record_tick also clears pre-epoch samples
        t1 = TickObservation(mono_ns=1_000_000_000, last='100', bid1='99', ask1='100')
        t2 = TickObservation(mono_ns=2_000_000_000, last='110', bid1='109', ask1='110')
        supervisor.record_tick(CONTRACT_B, t1, window_ms=60_000, quote_version=('ep1', 'q1', 1), source_epoch='ep1')
        after_epoch = supervisor.record_tick(
            CONTRACT_B, t2, window_ms=60_000, quote_version=('ep2', 'q2', 2), source_epoch='ep2',
        )
        self.assertEqual(len(after_epoch), 1)
        self.assertEqual(after_epoch[0].last, '110')

    # 12. 双合约断流后不同步恢复：B 先恢复解除全局门禁时，A 若仍停留在旧 quote_version，不得复用断流前速度样本
    def test_12_asynchronous_feed_recovery_does_not_reuse_pre_stall_adaptive_velocity(self):
        algo_cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='DIRECT',
            adaptive_enabled=True,
            price_velocity_window_ms=60_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=60_000,
            min_reprice_interval_ms=0,
        )
        clock, api, adapter, session, supervisor = self._start_session(
            contracts=(CONTRACT_A, CONTRACT_B),
            trade_overrides={'max_quote_age_seconds': 15},
            order_volume=5,
            algo_config=algo_cfg,
        )
        # Step 0 & Step 1: establish a +3 tick pre-stall velocity sample on CONTRACT_A (1060 -> 1063)
        adapter.step(session, trading_day=DAY, complete=True)
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1063, bid1=1062, ask1=1063)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=4000.0, bid1=3999.8, ask1=4000.0)
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertGreaterEqual(len(supervisor.recent_ticks(CONTRACT_A)), 2)

        # Simulate global feed stall via OWNER_STALLED / FEED_SUSPECTED_STALLED while A stays within 15s max_quote_age_seconds
        clock.advance(2_000)
        adapter._last_pump_ns = time.monotonic_ns() - 2_000_000_000
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertTrue(adapter.market_health['feed_entry_blocked'])
        # Pending stale reset must hide pre-stall ticks immediately
        self.assertEqual(supervisor.recent_ticks(CONTRACT_A), ())

        # Now CONTRACT_B recovers and global feed_entry_blocked clears, while CONTRACT_A keeps its old quote_version
        clock.advance(1_000)
        api.update_quote(CONTRACT_B, clock.utc.isoformat(), last=4000.2, bid1=4000.0, ask1=4000.2)
        adapter._last_pump_ns = time.monotonic_ns()
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertFalse(adapter.market_health['feed_entry_blocked'])
        # Because CONTRACT_A has not emitted a new quote_version yet, pre-stall samples must NOT be returned
        self.assertEqual(supervisor.recent_ticks(CONTRACT_A), ())
        pos_a = session.snapshot()['symbols'][CONTRACT_A]['position']
        self.assertNotIn('VELOCITY_AGGRESSIVE', str(pos_a.get('algo_execution_reason') or ''))

        # Once CONTRACT_A emits a genuinely new quote_version, it establishes a clean 1-point baseline
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1066, bid1=1065, ask1=1066)
        adapter.step(session, trading_day=DAY, complete=True)
        bucket_a = supervisor.recent_ticks(CONTRACT_A)
        self.assertEqual(len(bucket_a), 1)
        self.assertEqual(Decimal(bucket_a[0].ask1), Decimal('1066'))

    # 13. TWAP 执行中发生 90 秒断线重连：恢复首帧重新锚定时钟，不累加断线时间或提前释放切片
    def test_13_twap_disconnect_90s_pauses_clock_without_early_slice_release(self):
        algo_cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='TWAP',
            adaptive_enabled=False,
            twap_duration_seconds=60,
            twap_slices=3,
            twap_min_slice_qty=1,
            min_reprice_interval_ms=0,
        )
        clock, api, adapter, session, supervisor = self._start_session(
            trade_overrides={'max_quote_age_seconds': 5},
            order_volume=6,
            algo_config=algo_cfg,
        )
        # Step 0: releases only the first TWAP slice (2 of 6 lots)
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        open_sends_0 = [e for e in r0['effects'] if e['kind'] == 'SEND']
        self.assertEqual(len(open_sends_0), 1)
        self.assertEqual(open_sends_0[0]['quantity'], 2)
        first_oid = api.calls[-1][5]
        self._fill_order(api, clock, first_oid, qty=2)
        api.orders[first_oid].status = 'FINISHED'

        # Advance 28s (< 30s second slice boundary for 60s/3-slice schedule); still only 1st slice released
        for _ in range(28):
            clock.advance(1_000)
            api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
            r_tick = adapter.step(session, trading_day=DAY, complete=True)
            self.assertEqual([e for e in r_tick['effects'] if e['kind'] == 'SEND'], [])

        pos = session.snapshot()['symbols'][CONTRACT_A]['position']
        plan_key = (pos.get('target_id', pos['id']), int(pos.get('target_revision', 1)))
        elapsed_before = supervisor._plan_active_elapsed_ms[plan_key]
        self.assertEqual(elapsed_before, 28_000)

        # Disconnect for 90s while keeping Owner clock continuous
        adapter.disconnect(session)
        for _ in range(18):
            clock.advance(5_000)
            res = adapter.step(session, trading_day=DAY, complete=False)
            self.assertEqual(res['type'], 'DISCONNECTED')

        # Reconnect and resync: first fresh step must re-anchor TWAP clock with 0ms added (not +5000ms -> 33s)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
        r_resume = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e for e in r_resume['effects'] if e['kind'] == 'SEND'], [])
        self.assertEqual(supervisor._plan_active_elapsed_ms[plan_key], elapsed_before)

        # Advance 2 more real active seconds -> reaches 30s boundary and releases 2nd slice (2 lots)
        clock.advance(2_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
        r_slice2 = adapter.step(session, trading_day=DAY, complete=True)
        open_sends_2 = [e for e in r_slice2['effects'] if e['kind'] == 'SEND']
        self.assertEqual(len(open_sends_2), 1)
        self.assertEqual(open_sends_2[0]['quantity'], 2)

    # 14. 断线期间发生部分成交且原 OPEN 委托仍 ALIVE：重连对账后严禁重复开仓
    def test_14_disconnect_partial_fill_order_still_alive_no_duplicate_open(self):
        clock, api, adapter, session, _ = self._start_session(
            trade_overrides={'max_quote_age_seconds': 5, 'entry_confirm_timeout': 120},
            order_volume=5,
        )
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
        first_oid = api.calls[-1][5]
        api.orders[first_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[first_oid].exchange_order_id = f'cab-{first_oid}'

        # Disconnect while 5-lot OPEN is resting at exchange
        adapter.disconnect(session)
        clock.advance(5_000)
        res_disc = adapter.step(session, trading_day=DAY, complete=False)
        self.assertEqual(res_disc['type'], 'DISCONNECTED')

        # During disconnect: 2 lots fill, 3 lots remain ALIVE at exchange
        self._fill_order(api, clock, first_oid, qty=2)
        self.assertEqual(api.orders[first_oid].status, 'ALIVE')
        self.assertEqual(api.orders[first_oid].volume_left, 3)

        # Reconnect with fresh quote at same price: must reconcile owned=2, pending=3, needed=0, 0 new SENDs
        clock.advance(5_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
        send_count_before = sum(1 for c in api.calls if c[0] == 'SEND')
        r_rec = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e for e in r_rec['effects'] if e['kind'] == 'SEND'], [])
        self.assertEqual(sum(1 for c in api.calls if c[0] == 'SEND'), send_count_before)
        snap = session.snapshot()
        pos = snap['symbols'][CONTRACT_A]['position']
        self.assertEqual(pos['owned'], 2)
        self.assertEqual(pos['quantity'], 5)
        self.assertEqual(pos['entry_filled'], 2)

    # 15. 断线期间部分成交且余单被交易所外部撤单：子单快照未齐必须阻塞，同步后准确核算持仓且不盲目重开
    def test_15_disconnect_partial_fill_cancelled_sync_barrier_and_exact_remainder(self):
        clock, api, adapter, session, _ = self._start_session(
            trade_overrides={'max_quote_age_seconds': 5, 'entry_confirm_timeout': 120},
            order_volume=5,
        )
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
        first_oid = api.calls[-1][5]
        api.orders[first_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[first_oid].exchange_order_id = f'cab-{first_oid}'

        # Disconnect; during disconnect 2 lots fill and remaining 3 lots are externally cancelled by exchange
        adapter.disconnect(session)
        clock.advance(5_000)
        adapter.step(session, trading_day=DAY, complete=False)
        self._fill_order(api, clock, first_oid, qty=2)
        api.orders[first_oid].status = 'FINISHED'
        api.orders[first_oid].volume_left = 3

        # Reconnect round 1: fault-inject missing child order in broker snapshot -> sync_pending_by_contract must block
        saved_order = api.orders.pop(first_oid)
        saved_trades = dict(api.trades)
        api.trades.clear()
        clock.advance(5_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
        r_missing = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e for e in r_missing['effects'] if e['kind'] == 'SEND'], [])
        self.assertTrue((session.snapshot().get('sync_pending_by_contract') or {}).get(CONTRACT_A))

        # Reconnect round 2: broker snapshot delivers terminal order and 2-lot trade -> sync clears, owned=2,
        # and unrequested external cancel (cancel_reason=None) stays OPEN_NOT_RETRYABLE without blind re-open
        api.orders[first_oid] = saved_order
        api.trades.update(saved_trades)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1060, bid1=1059, ask1=1060)
        r_synced = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e for e in r_synced['effects'] if e['kind'] == 'SEND'], [])
        snap = session.snapshot()
        self.assertFalse((snap.get('sync_pending_by_contract') or {}).get(CONTRACT_A))
        pos = snap['symbols'][CONTRACT_A]['position']
        self.assertEqual(pos['owned'], 2)
        self.assertEqual(pos['entry_filled'], 2)

    # 16. 本机撤单后断线且成交回报晚于订单终态到达：未收齐成交回报前持仓错配阻塞，收齐后仅补发精确剩余 3 手
    def test_16_disconnect_trade_report_lags_order_terminal_no_over_open(self):
        clock, api, adapter, session, _ = self._start_session(
            trade_overrides={'max_quote_age_seconds': 5, 'entry_confirm_timeout': 120},
            order_volume=5,
        )
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
        first_oid = api.calls[-1][5]
        api.orders[first_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[first_oid].exchange_order_id = f'cab-{first_oid}'

        # Trigger local REPRICE cancel before disconnect (simulate broker accepted cancel request, still ALIVE)
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        api.cancel_exception = RuntimeError('cancel response delayed before disconnect')
        r_cancel = adapter.step(session, trading_day=DAY, complete=True)
        self.assertIn('CANCEL', [e['kind'] for e in r_cancel['effects']])

        # Disconnect; during disconnect 2 lots fill and remaining 3 lots finish/cancel at exchange
        adapter.disconnect(session)
        clock.advance(5_000)
        adapter.step(session, trading_day=DAY, complete=False)
        self._fill_order(api, clock, first_oid, qty=2)
        api.orders[first_oid].status = 'FINISHED'
        api.orders[first_oid].volume_left = 3

        # Reconnect round 1: order FINISHED (volume_left=3 -> reported 2 filled) arrives BEFORE trade report
        lagged_trades = dict(api.trades)
        api.trades.clear()
        clock.advance(5_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        r_lag = adapter.step(session, trading_day=DAY, complete=True)
        open_sends_lag = [e for e in r_lag['effects'] if e['kind'] == 'SEND' and e.get('native_offset') == 'OPEN']
        # Must NEVER re-open 5 lots when 2 lots are already reported filled on the terminal order / position
        self.assertEqual(open_sends_lag, [])

        # Reconnect round 2: lagged 2-lot trade arrives -> converges and sends only exact 3-lot remainder
        api.trades.update(lagged_trades)
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        r_converged = adapter.step(session, trading_day=DAY, complete=True)
        open_sends_ok = [e for e in r_converged['effects'] if e['kind'] == 'SEND' and e.get('native_offset') == 'OPEN']
        self.assertEqual(len(open_sends_ok), 1)
        self.assertEqual(open_sends_ok[0]['quantity'], 3)
        self.assertEqual(session.snapshot()['symbols'][CONTRACT_A]['position']['owned'], 2)

    # 17. 撤单在途/UNKNOWN 遇断线且断线期间发生部分成交：撤单终态与成交回报收敛前禁止释放占量或重发
    def test_17_unknown_cancel_disconnect_with_partial_fill_waits_for_convergence(self):
        clock, api, adapter, session, _ = self._start_session(
            trade_overrides={'max_quote_age_seconds': 5, 'entry_confirm_timeout': 120},
            order_volume=5,
        )
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
        first_oid = api.calls[-1][5]
        api.orders[first_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[first_oid].exchange_order_id = f'cab-{first_oid}'

        # Price moves +1 tick -> triggers REPRICE cancel, but cancel_order raises (UNKNOWN cancel outcome)
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        api.cancel_exception = RuntimeError('cancel rpc disconnected')
        r_cancel = adapter.step(session, trading_day=DAY, complete=True)
        self.assertIn('CANCEL', [e['kind'] for e in r_cancel['effects']])
        self.assertEqual([e for e in r_cancel['effects'] if e['kind'] == 'SEND'], [])

        # Immediately disconnect; during disconnect 2 lots fill while order is still ALIVE (cancel not yet terminal)
        adapter.disconnect(session)
        clock.advance(5_000)
        adapter.step(session, trading_day=DAY, complete=False)
        self._fill_order(api, clock, first_oid, qty=2)
        self.assertEqual(api.orders[first_oid].status, 'ALIVE')
        self.assertEqual(api.orders[first_oid].volume_left, 3)

        # Reconnect round 1: order still ALIVE -> cancel still pending, MUST NOT send replacement OPEN
        clock.advance(5_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        r_alive = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e for e in r_alive['effects'] if e['kind'] == 'SEND'], [])
        self.assertEqual(session.snapshot()['symbols'][CONTRACT_A]['position']['owned'], 2)

        # Reconnect round 2: broker finally confirms cancel terminal (FINISHED, volume_left=3) -> send exact 3 lots
        api.orders[first_oid].status = 'FINISHED'
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        r_done = adapter.step(session, trading_day=DAY, complete=True)
        open_sends = [e for e in r_done['effects'] if e['kind'] == 'SEND' and e.get('native_offset') == 'OPEN']
        self.assertEqual(len(open_sends), 1)
        self.assertEqual(open_sends[0]['quantity'], 3)
        self.assertEqual(session.snapshot()['symbols'][CONTRACT_A]['position']['owned'], 2)

    # 18. 订单、成交、持仓三方不一致（成交量少于 volume_left 推算值 / 持仓查询滞后为 0）：三方收敛前严禁释放剩余开仓
    def test_18_order_trade_position_three_way_mismatch_blocks_until_converged(self):
        clock, api, adapter, session, _ = self._start_session(
            trade_overrides={'max_quote_age_seconds': 5, 'entry_confirm_timeout': 120},
            order_volume=5,
        )
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
        first_oid = api.calls[-1][5]
        api.orders[first_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[first_oid].exchange_order_id = f'cab-{first_oid}'

        # Trigger local REPRICE cancel before disconnect
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        api.cancel_exception = RuntimeError('cancel response delayed before disconnect')
        r_cancel = adapter.step(session, trading_day=DAY, complete=True)
        self.assertIn('CANCEL', [e['kind'] for e in r_cancel['effects']])

        # Disconnect; during disconnect 2 separate 1-lot fills occur and remaining 3 lots cancel (FINISHED, volume_left=3)
        adapter.disconnect(session)
        clock.advance(5_000)
        adapter.step(session, trading_day=DAY, complete=False)
        self._fill_order(api, clock, first_oid, qty=1)
        self._fill_order(api, clock, first_oid, qty=1)
        api.orders[first_oid].status = 'FINISHED'
        api.orders[first_oid].volume_left = 3
        all_trades = dict(api.trades)
        trade_ids = sorted(all_trades)
        self.assertEqual(len(trade_ids), 2)

        # Round 1: order FINISHED reports 2 filled (volume_left=3) and position=2, but only 1-lot trade has arrived
        api.trades.clear()
        api.trades[trade_ids[0]] = all_trades[trade_ids[0]]
        clock.advance(5_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        r_partial_trades = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e for e in r_partial_trades['effects'] if e['kind'] == 'SEND'], [])

        # Round 2: both trades arrive (filled=2 matches order reported=2), but broker position query lags at 0
        api.trades[trade_ids[1]] = all_trades[trade_ids[1]]
        api.positions[CONTRACT_A].pos_long = 0
        api.positions[CONTRACT_A].pos_long_today = 0
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        r_lag_pos = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e for e in r_lag_pos['effects'] if e['kind'] == 'SEND'], [])

        # Round 3: broker position converges to 2 (order=2, trades=2, position=2) -> releases exact 3-lot remainder
        api.positions[CONTRACT_A].pos_long = 2
        api.positions[CONTRACT_A].pos_long_today = 2
        clock.advance(1_000)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        r_converged = adapter.step(session, trading_day=DAY, complete=True)
        open_sends = [e for e in r_converged['effects'] if e['kind'] == 'SEND' and e.get('native_offset') == 'OPEN']
        self.assertEqual(len(open_sends), 1)
        self.assertEqual(open_sends[0]['quantity'], 3)
        self.assertEqual(session.snapshot()['symbols'][CONTRACT_A]['position']['owned'], 2)

    # 19. 撤单 UNKNOWN 后重试持续被拒且原单保持 ALIVE：剩余占量不得释放，原单后续成交后不重复开仓
    def test_19_unknown_cancel_rejected_while_order_stays_alive_preserves_reservation(self):
        clock, api, adapter, session, _ = self._start_session(
            trade_overrides={'max_quote_age_seconds': 5, 'entry_confirm_timeout': 120},
            order_volume=5,
        )
        r0 = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e['kind'] for e in r0['effects']], ['SEND'])
        first_oid = api.calls[-1][5]
        api.orders[first_oid].insert_date_time = int(clock.utc.timestamp()) * 10**9
        api.orders[first_oid].exchange_order_id = f'cab-{first_oid}'

        # Trigger REPRICE cancel with UNKNOWN outcome
        clock.advance(500)
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        api.cancel_exception = RuntimeError('cancel rpc disconnected')
        r_cancel = adapter.step(session, trading_day=DAY, complete=True)
        self.assertIn('CANCEL', [e['kind'] for e in r_cancel['effects']])
        self.assertEqual([e for e in r_cancel['effects'] if e['kind'] == 'SEND'], [])

        # Disconnect; during disconnect 2 lots fill while remaining 3 lots stay ALIVE
        adapter.disconnect(session)
        clock.advance(5_000)
        adapter.step(session, trading_day=DAY, complete=False)
        self._fill_order(api, clock, first_oid, qty=2)
        self.assertEqual(api.orders[first_oid].status, 'ALIVE')
        self.assertEqual(api.orders[first_oid].volume_left, 3)

        # Reconnect and step through multiple cancel-retry rejections while order remains ALIVE
        send_count_before = sum(1 for c in api.calls if c[0] == 'SEND')
        for _ in range(3):
            clock.advance(6_000)
            api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
            api.cancel_exception = RuntimeError('broker rejected cancel request')
            r_retry = adapter.step(session, trading_day=DAY, complete=True)
            self.assertEqual([e for e in r_retry['effects'] if e['kind'] == 'SEND'], [])
            self.assertEqual(sum(1 for c in api.calls if c[0] == 'SEND'), send_count_before)
            self.assertEqual(session.snapshot()['symbols'][CONTRACT_A]['position']['owned'], 2)

        # Remaining 3 lots on the still-ALIVE original order eventually fill -> total owned=5, never over-opened
        clock.advance(1_000)
        self._fill_order(api, clock, first_oid, qty=3)
        self.assertEqual(api.orders[first_oid].status, 'FINISHED')
        api.update_quote(CONTRACT_A, clock.utc.isoformat(), last=1061, bid1=1060, ask1=1061)
        r_final = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([e for e in r_final['effects'] if e['kind'] == 'SEND'], [])
        self.assertEqual(sum(1 for c in api.calls if c[0] == 'SEND'), send_count_before)
        pos = session.snapshot()['symbols'][CONTRACT_A]['position']
        self.assertEqual(pos['owned'], 5)
        self.assertEqual(pos['entry_filled'], 5)


if __name__ == '__main__':
    unittest.main()
