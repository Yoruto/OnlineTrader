"""Targeted regression tests for Stages 03-06 Standalone Subtraction contracts."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.contracts.codec import strict_loads
from online_trader.dsv_runtime.controller import ExplicitOrderController
from online_trader.dsv_runtime.manual_inventory import classify_manual_inventory
from online_trader.dsv_runtime.market_health import evaluate_market_health
from online_trader.dsv_runtime.market_permissions import evaluate_market_permissions
from online_trader.dsv_runtime.order_risk import execution_resolved, locally_ttl_expired, order_risk
from online_trader.dsv_runtime.runner import DsvSession, initial_state
from online_trader.dsv_runtime.sdk_market_snapshot import quote_age_quality
from online_trader.dsv_runtime.target_execution import account_position_target
from online_trader.dsv_storage.journal import Journal
from online_trader.errors import TraderError
from online_trader.gateway.native_days import ATTRIBUTION_CONFIRMED_TODAY, ATTRIBUTION_UNCONFIRMED

CONTRACT = 'SHFE.ag2702'
DAY = '2026-12-03'


class StandaloneSubtractionContractsTests(unittest.TestCase):
    def test_no_ntp_quote_leads_local_utc_keeps_quote_valid_and_usable(self) -> None:
        # Quote timestamp leads unverified local wall clock by 15s (common when NTP is offline).
        quality, reason = quote_age_quality(
            -15_000_000_000,
            {'reference_status': 'CLOCK_UNVERIFIED', 'reason': None, 'protection_ready': True},
        )
        self.assertEqual(quality, 'CLOCK_UNVERIFIED')
        self.assertEqual(reason, 'QUOTE_LEADS_LOCAL_UTC')

        health = evaluate_market_health(
            [CONTRACT],
            {CONTRACT: {
                'market_session_active': True,
                'ticks': [{'native_time': f'{DAY}T01:10:15Z', 'last': '7800'}],
                'quote_observation': {
                    'source_time_utc': f'{DAY}T01:10:15Z',
                    'age_quality': quality,
                    'reason': reason,
                    'source_age_raw_ns': '-15000000000',
                    'silence_ns': '0',
                },
            }},
            clock_health={'reference_status': 'CLOCK_UNVERIFIED', 'reason': None, 'protection_ready': True},
            synchronized=True,
            connection_complete=True,
            sdk_pump_gap_ns=10_000_000,
            sdk_updated=True,
            max_quote_age_seconds=5,
        )
        self.assertEqual(health['symbols'][CONTRACT], 'FRESH')
        self.assertFalse(health['feed_entry_blocked'])

    def test_open_only_broker_phase_rejection_never_closes_can_close_or_can_cancel(self) -> None:
        perm = evaluate_market_permissions(
            contract_id=CONTRACT,
            live_trading_status='CONTINOUS',
            calendar_phase={
                'complete': True,
                'is_trading': True,
                'market_phase': 'CONTINUOUS',
            },
            has_valid_quote=True,
            clock_unverified=False,
            broker_phase_override={
                'phase': 'AUCTION_ORDERING',
                'reason': 'BROKER_MARKET_PHASE',
                'open_only': True,
            },
        )
        self.assertFalse(perm['can_open'])
        self.assertTrue(perm['can_close'])
        self.assertTrue(perm['can_cancel'])

    def test_local_ttl_expiry_never_forges_unsent_and_late_open_trade_recovers_after_settle(self) -> None:
        scope = {'account_key': 'DEV:ttl-test', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        pos = {
            'id': 'pos-ttl-1', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 2, 'owned': 0, 'entry_filled': 0, 'entry_notional': '0',
            'today': 0, 'historical': 0, 'exit_target': None,
            'entry_stopped': False, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = pos
        market = {
            'contract_id': CONTRACT,
            'tick': {
                'native_time': f'{DAY}T01:05:00Z', 'last': '7800', 'bid1': '7799', 'ask1': '7800',
                'tick_size': '1', 'lower_limit': '7300', 'upper_limit': '8300',
            },
        }
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(
                    send=lambda _e: (_ for _ in ()).throw(RuntimeError('timeout')),
                    cancel=lambda _e: None,
                )
                ctrl = ExplicitOrderController(scope, journal, port)
                with journal.transaction():
                    eff = ctrl.new_order(state, pos, market, 'OPEN', 2, '7800', 'OPEN')
                    journal.save(state)
                child_id = eff['child_order_id']
                ctrl.dispatch(state, [eff])
                self.assertEqual(state['orders'][child_id]['send_state'], 'UNKNOWN')

                # Confirm absent -> writes local_ttl_expiry WITHOUT forging DEFINITELY_NOT_SENT, sets 60s cooldown.
                with journal.transaction():
                    ctrl.confirm_absent(
                        state, child_id,
                        frame={'id': 'f-ttl', 'sequence': 2, 'broker_order_snapshot_complete': True},
                    )
                    ctrl.settle(state, state['symbols'][CONTRACT])
                    journal.save(state)
                order = state['orders'][child_id]
                self.assertEqual(order['send_state'], 'UNKNOWN')
                self.assertTrue(locally_ttl_expired(order))
                self.assertTrue(execution_resolved(order))
                self.assertEqual(order_risk(order).reservation_qty, 0)
                self.assertIsNone(state['symbols'][CONTRACT]['position'])
                self.assertIn('unconfirmed_open_ttl_cooldown_until_mono_ns', state['symbols'][CONTRACT])

                # Late real broker TRADE arrives after settle() -> recovers cleanly without E_DSV_NATIVE_FACT!
                with journal.transaction():
                    ctrl.accept_native(state, [{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'BUY',
                        'native_offset': 'OPEN', 'child_order_id': child_id, 'native_order_id': 'nat-late-1',
                        'native_trade_id': 'trd-late-1', 'quantity': 2, 'price': '7800',
                        'trading_day': DAY, 'fill_day': DAY,
                    }])
                    journal.save(state)
                self.assertEqual(order['send_state'], 'NATIVE_SEEN')
                self.assertEqual(order['filled_qty'], 2)
                self.assertTrue(order['local_ttl_expiry']['superseded_by_native'])
                self.assertIsNotNone(state['symbols'][CONTRACT]['position'])
                self.assertEqual(state['symbols'][CONTRACT]['position']['owned'], 2)
                self.assertNotIn('unconfirmed_open_ttl_cooldown_until_mono_ns', state['symbols'][CONTRACT])
            finally:
                journal.close()

    def test_reduce_ttl_expiry_holds_8s_when_manual_same_side_lots_exist(self) -> None:
        now_ns = time.monotonic_ns()
        order = {
            'child_order_id': 'c-red-1',
            'contract_id': CONTRACT,
            'effect': 'REDUCE',
            'direction': 'SELL',
            'native_offset': 'CLOSETODAY',
            'original_qty': 2,
            'filled_qty': 0,
            'reported_fill_qty': 0,
            'send_state': 'UNKNOWN',
            'broker_state': 'NOT_SEEN',
            'terminal_confirmed': False,
            'native_id': None,
            'quote_at': f'{DAY}T01:05:00Z',
            'local_ttl_expiry': {
                'expired_at_mono_ns': str(now_ns),
            },
        }
        # Within 8s of TTL expiry and manual_long > 0 -> hold retry to avoid accidentally closing manual lots.
        tick_fresh = {'native_time': f'{DAY}T01:06:00Z', 'native_quote_stamp': f'{DAY} 09:06:00', 'last': '7800'}
        self.assertFalse(ExplicitOrderController._retry_unsent_exit(
            order, {'contract_id': CONTRACT, 'manual_long': 3, 'tick': tick_fresh},
            newer_target=False,
        ))
        # No manual lots on same side -> allows retry cleanly on fresh quote.
        self.assertTrue(ExplicitOrderController._retry_unsent_exit(
            order, {'contract_id': CONTRACT, 'manual_long': 0, 'tick': tick_fresh},
            newer_target=False,
        ))

    def test_call_returned_open_waits_30s_ttl_while_unknown_and_reduce_stay_8s(self) -> None:
        from unittest.mock import patch
        from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
        from online_trader.scheduling.clock import NS_PER_SECOND

        t0 = 1_000 * NS_PER_SECOND
        adapter = DsvSdkAdapter.__new__(DsvSdkAdapter)
        adapter._local_returns = {'c-open-ret', 'c-red-ret'}
        adapter.connection = None
        adapter.epoch = 'e-ttl'
        adapter.order_id = lambda child_id: f'nat-{child_id}'
        diags: list[dict] = []
        adapter._emit_throttled_diag = lambda _key, _ev, **kw: diags.append(kw)

        state = {
            'orders': {
                'c-open-ret': {
                    'child_order_id': 'c-open-ret', 'contract_id': CONTRACT, 'position_id': 'p1',
                    'effect': 'OPEN', 'send_state': 'CALL_RETURNED', 'broker_state': None,
                    'terminal_confirmed': False, 'native_trading_day': DAY, 'original_qty': 1, 'filled_qty': 0,
                },
                'c-open-unk': {
                    'child_order_id': 'c-open-unk', 'contract_id': CONTRACT, 'position_id': 'p2',
                    'effect': 'OPEN', 'send_state': 'UNKNOWN', 'broker_state': None,
                    'terminal_confirmed': False, 'native_trading_day': DAY, 'original_qty': 1, 'filled_qty': 0,
                },
                'c-red-ret': {
                    'child_order_id': 'c-red-ret', 'contract_id': CONTRACT, 'position_id': 'p3',
                    'effect': 'REDUCE', 'send_state': 'CALL_RETURNED', 'broker_state': None,
                    'terminal_confirmed': False, 'native_trading_day': DAY, 'original_qty': 1, 'filled_qty': 0,
                },
            },
        }
        now_box = [t0]
        with patch('online_trader.dsv_runtime.sdk_reconciliation.time.monotonic_ns', side_effect=lambda: now_box[0]):
            self.assertEqual(
                adapter._reconcile_unconfirmed_orders(state, {}, {}, [], day=DAY, day_held=False, snapshot_complete=True, reconcile=False),
                [],
            )
            # At +9s: UNKNOWN OPEN and CALL_RETURNED REDUCE expire at 8s; CALL_RETURNED OPEN remains tracked for 30s!
            now_box[0] = t0 + 9 * NS_PER_SECOND
            absent_9s = adapter._reconcile_unconfirmed_orders(
                state, {}, {}, [], day=DAY, day_held=False, snapshot_complete=True, reconcile=False,
            )
            self.assertEqual(set(absent_9s), {'c-open-unk', 'c-red-ret'})
            self.assertTrue(all(d['ttl_seconds'] == 8.0 for d in diags))
            for cid in absent_9s:
                state['orders'][cid]['terminal_confirmed'] = True

            # At +29s: CALL_RETURNED OPEN is STILL retained (not dropped prematurely before 30s).
            now_box[0] = t0 + 29 * NS_PER_SECOND
            self.assertEqual(
                adapter._reconcile_unconfirmed_orders(state, {}, {}, [], day=DAY, day_held=False, snapshot_complete=True, reconcile=False),
                [],
            )

            # At +31s: CALL_RETURNED OPEN finally expires via 30s TTL.
            diags.clear()
            now_box[0] = t0 + 31 * NS_PER_SECOND
            absent_31s = adapter._reconcile_unconfirmed_orders(
                state, {}, {}, [], day=DAY, day_held=False, snapshot_complete=True, reconcile=False,
            )
            self.assertEqual(absent_31s, ['c-open-ret'])
            self.assertEqual(diags[0]['ttl_seconds'], 30.0)

    def test_late_open_trade_recovery_retains_strategy_protection_without_forcing_flatten(self) -> None:
        profile = self._single_contract_profile(
            order_volume=5, open_offset='30', stop_offset='20', profit_offset='60', max_daily_orders=2,
        )
        sent: list[dict] = []
        port = SimpleNamespace(send=lambda eff: sent.append(dict(eff)), cancel=lambda _eff: None)
        with TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / 'j.sqlite',
                account_key='DEV:late-trade-protect',
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=port,
            )
            try:
                session.command({'id': 'cmd-start', 'action': 'START'})
                # Round 1: signal triggers 5-lot LONG open at 7800.
                r1 = session.apply_round(self._round_frame(
                    1, wall_time=f'{DAY}T01:10:00Z', last='7800', day_low='7770', day_high='7801',
                    candle_id='bar-1', standalone_external_model=False,
                ))
                self.assertEqual(r1['decisions'][0]['reason'], 'NORMAL_ENTRY')
                child_id = sent[0]['child_order_id']

                # Round 2: broker snapshot is complete while ack delayed past TTL -> confirm absent retires position.
                frame2 = self._round_frame(
                    2, wall_time=f'{DAY}T01:10:32Z', last='7800', day_low='7770', day_high='7801',
                    candle_id='bar-1', standalone_external_model=False,
                )
                frame2['broker_order_snapshot_complete'] = True
                frame2['absent_orders'] = [child_id]
                session.apply_round(frame2)
                snap_retired = session.snapshot()
                self.assertIsNone(snap_retired['symbols'][CONTRACT]['position'])
                self.assertTrue(session._state['retired_positions'])

                # Round 3: late exchange fill pushes @ 7800 within neutral zone (stop=7780, profit=7860) ->
                # MUST restore protection WITHOUT forcing exit_target=0!
                r3 = session.apply_round(self._round_frame(
                    3, wall_time=f'{DAY}T01:12:09Z', last='7802', day_low='7770', day_high='7805',
                    candle_id='bar-2', long_qty=5, long_today=5, standalone_external_model=False,
                    native=[
                        {'kind': 'ORDER', 'child_order_id': child_id, 'native_order_id': 'nat-late-1',
                         'status': 'FINISHED', 'filled_qty': 5, 'trading_day': DAY},
                        {'kind': 'TRADE', 'child_order_id': child_id, 'native_order_id': 'nat-late-1',
                         'native_trade_id': 'trd-late-1', 'quantity': 5, 'price': '7800', 'fill_day': DAY},
                    ],
                ))
                pos3 = session.snapshot()['symbols'][CONTRACT]['position']
                self.assertIsNotNone(pos3)
                self.assertEqual(pos3['owned'], 5)
                self.assertTrue(pos3['entry_stopped'])
                self.assertFalse(pos3['preserve_open_on_stop'])
                self.assertIsNone(pos3['exit_target'])
                self.assertEqual(len(sent), 1)
                self.assertEqual(r3['decisions'][0]['reason'], 'POSITION_OR_ENTRY_PENDING')

                # Round 4: price actually hits stop-loss (7780 <= 7800 - 20) -> now strict exit fires!
                r4 = session.apply_round(self._round_frame(
                    4, wall_time=f'{DAY}T01:13:00Z', last='7780', day_low='7770', day_high='7805',
                    candle_id='bar-3', long_qty=5, long_today=5, standalone_external_model=False,
                ))
                self.assertEqual(len(sent), 2)
                self.assertEqual(
                    session.snapshot()['orders'][sent[1]['child_order_id']]['effect'],
                    'REDUCE',
                )
                self.assertEqual(sent[1]['direction'], 'SELL')
                self.assertEqual(sent[1]['quantity'], 5)
                self.assertEqual(r4['decisions'][0]['reason'], 'STOP_LOSS')
            finally:
                session.close()

    def test_runner_preview_external_stats_uses_per_contract_position_known(self) -> None:
        base, _ = load_confirmed_baseline()
        rec = base.to_record()
        rec['settings']['symbols'] = rec['settings']['symbols'][:2]
        profile = DsvProfile.from_record(rec)
        contracts = [row['code'] for row in profile.to_settings()['symbols']]
        with TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / 'j.sqlite',
                account_key='DEV:preview-per-contract',
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=None,
            )
            try:
                state = session._state
                # Non-blocking standalone accounting: today_trades statistics apply per contract without locked_by_boot,
                # while per-contract position_known=False only isolates contracts[1] from entry during apply_round.
                frame = {
                    'account_positions_complete': False,
                    'market': [
                        {'contract_id': contracts[0], 'position_known': True},
                        {'contract_id': contracts[1], 'position_known': False},
                    ],
                    'account_trade_statistics': {
                        contracts[0]: {
                            'evidence': {'invalid_trade_count': 0},
                            'today_trades': [
                                {'trade_id': 't1', 'order_id': 'o1', 'direction': 'BUY', 'offset': 'OPEN',
                                 'quantity': 1, 'price': '1000', 'timestamp_utc': f'{DAY}T01:05:00Z'},
                            ],
                        },
                        contracts[1]: {
                            'evidence': {'invalid_trade_count': 0},
                            'today_trades': [
                                {'trade_id': 't2', 'order_id': 'o2', 'direction': 'BUY', 'offset': 'OPEN',
                                 'quantity': 1, 'price': '2000', 'timestamp_utc': f'{DAY}T01:05:00Z'},
                            ],
                        },
                    },
                }
                session._update_external_statistics(state, frame, DAY)
                self.assertEqual(state['symbols'][contracts[0]]['external_open_count'], 1)
                self.assertEqual(state['symbols'][contracts[1]]['external_open_count'], 1)
                session.command({'id': 'cmd-start', 'action': 'START'})
                round_res = session.apply_round({
                    'id': 'r-per-contract-known', 'sequence': 1, 'session_id': 's1',
                    'wall_time': f'{DAY}T01:10:00Z', 'monotonic_ms': 1000, 'synchronized': True, 'sync_orders': [],
                    'market': [
                        {
                            'contract_id': contracts[0], 'ticks': [{'native_time': f'{DAY}T01:10:00Z', 'candle_id': 'b1',
                                'last': '1000', 'open': '1000', 'day_high': '1005', 'day_low': '995',
                                'bid1': '999', 'ask1': '1001', 'tick_size': '1', 'lower_limit': '900', 'upper_limit': '1100'}],
                            'opening_session': False, 'session_open': f'{DAY}T01:00:00Z', 'session_close': f'{DAY}T07:00:00Z',
                            'long_qty': 0, 'long_today': 0, 'long_historical': 0, 'short_qty': 0, 'short_today': 0, 'short_historical': 0,
                            'available': '500000', 'margin_per_lot': '10000', 'multiplier': '10',
                            'position_known': True, 'standalone_external_model': True, 'manual_long': 0, 'manual_short': 0,
                        },
                        {
                            'contract_id': contracts[1], 'ticks': [{'native_time': f'{DAY}T01:10:00Z', 'candle_id': 'b1',
                                'last': '2000', 'open': '2000', 'day_high': '2005', 'day_low': '1995',
                                'bid1': '1999', 'ask1': '2001', 'tick_size': '1', 'lower_limit': '1800', 'upper_limit': '2200'}],
                            'opening_session': False, 'session_open': f'{DAY}T01:00:00Z', 'session_close': f'{DAY}T07:00:00Z',
                            'long_qty': 0, 'long_today': 0, 'long_historical': 0, 'short_qty': 0, 'short_today': 0, 'short_historical': 0,
                            'available': '500000', 'margin_per_lot': '10000', 'multiplier': '10',
                            'position_known': False, 'standalone_external_model': True, 'manual_long': 0, 'manual_short': 0,
                        },
                    ],
                    'native': [],
                })
                deferred = [d for d in round_res['decisions'] if d.get('contract_id') == contracts[1]]
                healthy = [d for d in round_res['decisions'] if d.get('contract_id') == contracts[0]]
                self.assertEqual(deferred[0]['reason'], 'DEFERRED_FACTS_INCOMPLETE')
                self.assertNotEqual(healthy[0]['reason'], 'DEFERRED_FACTS_INCOMPLETE')
            finally:
                session.close()

    @staticmethod
    def _single_contract_profile(
        *,
        order_volume: int = 5,
        open_offset: str = '10',
        stop_offset: str = '20',
        profit_offset: str = '40',
        max_daily_orders: int = 1,
    ) -> DsvProfile:
        base, _ = load_confirmed_baseline()
        rec = base.to_record()
        sym = dict(rec['settings']['symbols'][0])
        sym.update(
            code=CONTRACT,
            order_volume=order_volume,
            open_offset=open_offset,
            stop_offset=stop_offset,
            profit_offset=profit_offset,
            half_close_ratio='0',
        )
        rec['settings']['symbols'] = [sym]
        rec['settings']['trade'].update(
            max_volume=max(order_volume, 10),
            max_daily_orders=max_daily_orders,
            no_open_after_open=False,
            no_open_before_close_minutes='0',
            half_close_enabled=False,
            protect_80_enabled=False,
            trailing_activate_ratio='0',
            passive_entry_first=False,
            entry_slip_ratio='0.5',
            chase_slip_ratio='0.5',
            chase_window_minutes='0',
            max_quote_age_seconds='60',
            stale_force_close_seconds='0',
            close_before_seconds=300,
        )
        return DsvProfile.from_record(rec)

    @staticmethod
    def _round_frame(
        seq: int,
        *,
        wall_time: str,
        last: str,
        day_low: str = '7790',
        day_high: str = '7802',
        candle_id: str = 'bar-1',
        long_qty: int = 0,
        long_today: int | None = None,
        long_historical: int = 0,
        short_qty: int = 0,
        native: list[dict] | None = None,
        liquidation_at: str | None = None,
        standalone_external_model: bool = True,
    ) -> dict:
        lt = long_qty if long_today is None else long_today
        market = {
            'contract_id': CONTRACT,
            'ticks': [{
                'native_time': wall_time,
                'candle_id': candle_id,
                'last': last,
                'open': day_low,
                'day_high': day_high,
                'day_low': day_low,
                'bid1': str(int(last) - 1),
                'ask1': last,
                'tick_size': '1',
                'lower_limit': '7000',
                'upper_limit': '8600',
            }],
            'opening_session': False,
            'session_open': f'{DAY}T01:00:00Z',
            'session_close': f'{DAY}T07:00:00Z',
            'long_qty': long_qty,
            'long_today': lt,
            'long_historical': long_historical,
            'short_qty': short_qty,
            'short_today': short_qty,
            'short_historical': 0,
            'available': '500000',
            'margin_per_lot': '10000',
            'multiplier': '15',
            'position_known': True,
            'standalone_external_model': standalone_external_model,
            'manual_long': 0,
            'manual_short': 0,
        }
        if liquidation_at is not None:
            market['liquidation_at'] = liquidation_at
        return {
            'id': f'r-{seq}',
            'sequence': seq,
            'session_id': 'sess-1',
            'wall_time': wall_time,
            'monotonic_ms': seq * 1000,
            'synchronized': True,
            'sync_orders': [],
            'market': [market],
            'native': list(native or ()),
        }

    def test_not_started_manual_partial_close_never_activates_auto_protection_and_start_resumes(self) -> None:
        profile = self._single_contract_profile(order_volume=5, open_offset='30', stop_offset='20', profit_offset='60')
        sent: list[dict] = []
        port = SimpleNamespace(send=lambda eff: sent.append(dict(eff)), cancel=lambda _eff: None)
        with TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / 'j.sqlite',
                account_key='DEV:p1-auth-boundary',
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=port,
            )
            try:
                # Seed a cold-start Plan B PROVED 5-lot LONG while auth_mode == NOT_STARTED.
                pos = {
                    'id': 'planb-1', 'target_id': 'tgt-1', 'target_revision': 1,
                    'target_reason': 'STARTUP_PLAN_B_PROVED', 'target_fact_sequence': 0,
                    'contract_id': CONTRACT, 'direction': 'LONG',
                    'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
                    'entry_notional': '39000', 'theory': '7800', 'cap': '7805',
                    'stop': '20', 'profit': '60', 'mode': 'ACTIVE',
                    'order_ms': '1000', 'submitted_at': '1000', 'context_at': '1000',
                    'children': [], 'entry_stopped': True, 'preserve_open_on_stop': False,
                    'entry_slip_checked': True, 'inferred_from_startup': True,
                    'awaiting_start_arm': True, 'activated_in_boot': False,
                    'peak': '0', 'protected': False, 'half_stage': 0,
                    'exit_target': None, 'open_day': DAY, 'fills': [],
                    'entry_kind': 'STARTUP_PLAN_B_PROVED', 'multiplier': '15',
                }
                session._state['symbols'][CONTRACT]['position'] = pos
                self.assertEqual(session.snapshot()['auth_mode'], 'NOT_STARTED')

                # Round 1: before START, price breaches stop-loss (7750 <= 7780) -> zero auto orders.
                r1 = session.apply_round(self._round_frame(
                    1, wall_time=f'{DAY}T01:10:00Z', last='7750', day_low='7750', day_high='7802',
                    candle_id='bar-1', long_qty=5,
                ))
                self.assertEqual(r1['decisions'][0]['reason'], 'STARTUP_PROVED_AWAITING_START')
                self.assertEqual(sent, [])

                # User manually closes 3 lots while STILL NOT_STARTED.
                session.command({
                    'id': 'cmd-manual-reduce-3', 'action': 'REDUCE',
                    'contract_id': CONTRACT, 'quantity': 3,
                    'expected_target_revision': 1,
                })
                self.assertEqual(session.snapshot()['auth_mode'], 'NOT_STARTED')

                # Round 2: manual REDUCE order for 3 lots dispatches; still no auto stop-loss!
                r2 = session.apply_round(self._round_frame(
                    2, wall_time=f'{DAY}T01:11:00Z', last='7750', day_low='7750', day_high='7802',
                    candle_id='bar-2', long_qty=5,
                ))
                self.assertEqual(r2['decisions'][0]['reason'], 'STARTUP_PROVED_AWAITING_START')
                self.assertEqual(len(sent), 1)
                reduce_child = sent[0]['child_order_id']
                self.assertEqual(session.snapshot()['orders'][reduce_child]['effect'], 'REDUCE')
                self.assertEqual(sent[0]['quantity'], 3)

                # Round 3: 3 lots fill; price drops even further (7740) and enters close window -> STILL zero auto orders!
                r3 = session.apply_round(self._round_frame(
                    3, wall_time=f'{DAY}T06:58:00Z', last='7740', day_low='7740', day_high='7802',
                    candle_id='bar-3', long_qty=2,
                    liquidation_at=f'{DAY}T07:00:00Z',
                    native=[
                        {'kind': 'ORDER', 'child_order_id': reduce_child, 'native_order_id': 'nat-r1',
                         'status': 'FILLED', 'filled_qty': 3},
                        {'kind': 'TRADE', 'child_order_id': reduce_child, 'native_order_id': 'nat-r1',
                         'native_trade_id': 'trd-r1', 'quantity': 3, 'price': '7750'},
                    ],
                ))
                self.assertEqual(r3['decisions'][0]['reason'], 'STARTUP_PROVED_AWAITING_START')
                self.assertEqual(len(sent), 1)
                snap3 = session.snapshot()
                self.assertEqual(snap3['auth_mode'], 'NOT_STARTED')
                self.assertEqual(snap3['symbols'][CONTRACT]['position']['owned'], 2)
                self.assertEqual(snap3['symbols'][CONTRACT]['position']['exit_target'], 2)

                # Now user clicks START -> automatic protection activates and closes remaining 2 lots.
                session.command({'id': 'cmd-start', 'action': 'START'})
                r4 = session.apply_round(self._round_frame(
                    4, wall_time=f'{DAY}T01:15:00Z', last='7740', day_low='7740', day_high='7802',
                    candle_id='bar-4', long_qty=2,
                ))
                self.assertTrue(any(d.get('reason') == 'STOP_LOSS' for d in r4['decisions']))
                self.assertEqual(len(sent), 2)
                self.assertEqual(session.snapshot()['orders'][sent[1]['child_order_id']]['effect'], 'REDUCE')
                self.assertEqual(sent[1]['quantity'], 2)
            finally:
                session.close()

    def test_entry_point_top_up_after_pre_start_manual_reduce_only_at_valid_entry_point(self) -> None:
        profile = self._single_contract_profile(
            order_volume=5, open_offset='30', stop_offset='20', profit_offset='60', max_daily_orders=1,
        )
        sent: list[dict] = []
        port = SimpleNamespace(send=lambda eff: sent.append(dict(eff)), cancel=lambda _eff: None)
        with TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / 'j.sqlite',
                account_key='DEV:topup-proved',
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=port,
            )
            try:
                row = session._state['symbols'][CONTRACT]
                row['target_count'] = 1
                row['last_signal_bar'] = 'bar-0'
                row['position'] = {
                    'id': 'planb-2', 'target_id': 'tgt-2', 'target_revision': 1,
                    'target_reason': 'STARTUP_PLAN_B_PROVED', 'target_fact_sequence': 0,
                    'contract_id': CONTRACT, 'direction': 'LONG',
                    'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
                    'entry_notional': '39000', 'theory': '7800', 'cap': '7815',
                    'stop': '20', 'profit': '60', 'mode': 'ACTIVE',
                    'order_ms': '1000', 'submitted_at': '1000', 'context_at': '1000',
                    'children': [], 'entry_stopped': True, 'preserve_open_on_stop': False,
                    'entry_slip_checked': True, 'inferred_from_startup': True,
                    'awaiting_start_arm': True, 'activated_in_boot': False,
                    'peak': '0', 'protected': False, 'half_stage': 0,
                    'exit_target': None, 'open_day': DAY, 'fills': [],
                    'entry_kind': 'STARTUP_PLAN_B_PROVED', 'multiplier': '15',
                }
                # User manually closes 3 lots before START.
                session.command({
                    'id': 'cmd-reduce-3', 'action': 'REDUCE',
                    'contract_id': CONTRACT, 'quantity': 3,
                    'expected_target_revision': 1,
                })
                session.apply_round(self._round_frame(
                    1, wall_time=f'{DAY}T01:10:00Z', last='7795', day_low='7770', day_high='7802',
                    candle_id='bar-1', long_qty=5,
                ))
                reduce_child = sent[0]['child_order_id']
                session.apply_round(self._round_frame(
                    2, wall_time=f'{DAY}T01:11:00Z', last='7795', day_low='7770', day_high='7802',
                    candle_id='bar-2', long_qty=2,
                    native=[
                        {'kind': 'ORDER', 'child_order_id': reduce_child, 'native_order_id': 'nat-r2',
                         'status': 'FILLED', 'filled_qty': 3},
                        {'kind': 'TRADE', 'child_order_id': reduce_child, 'native_order_id': 'nat-r2',
                         'native_trade_id': 'trd-r2', 'quantity': 3, 'price': '7795'},
                    ],
                ))

                # Start strategy: price is NOT at entry point (7795 < 7800) -> MUST NOT chase/buy!
                session.command({'id': 'cmd-start', 'action': 'START'})
                r3 = session.apply_round(self._round_frame(
                    3, wall_time=f'{DAY}T01:12:00Z', last='7795', day_low='7770', day_high='7802',
                    candle_id='bar-3', long_qty=2,
                ))
                self.assertEqual(len(sent), 1)
                self.assertFalse(any(d.get('reason') == 'ENTRY_POINT_TOP_UP' for d in r3['decisions']))

                # Price reaches valid LONG entry point (7801 >= 7800, within cap 7815) -> buys 3 lots to reach 5!
                r4 = session.apply_round(self._round_frame(
                    4, wall_time=f'{DAY}T01:13:00Z', last='7801', day_low='7770', day_high='7802',
                    candle_id='bar-4', long_qty=2,
                ))
                self.assertTrue(any(d.get('reason') == 'ENTRY_POINT_TOP_UP' for d in r4['decisions']))
                self.assertEqual(len(sent), 2)
                open_child = sent[1]['child_order_id']
                self.assertEqual(session.snapshot()['orders'][open_child]['effect'], 'OPEN')
                self.assertEqual(sent[1]['direction'], 'BUY')
                self.assertEqual(sent[1]['quantity'], 3)

                # Fill 3 lots -> total owned becomes 5, target_count stays 1, no further orders.
                session.apply_round(self._round_frame(
                    5, wall_time=f'{DAY}T01:14:00Z', last='7802', day_low='7770', day_high='7803',
                    candle_id='bar-5', long_qty=5,
                    native=[
                        {'kind': 'ORDER', 'child_order_id': open_child, 'native_order_id': 'nat-o5',
                         'status': 'FILLED', 'filled_qty': 3},
                        {'kind': 'TRADE', 'child_order_id': open_child, 'native_order_id': 'nat-o5',
                         'native_trade_id': 'trd-o5', 'quantity': 3, 'price': '7801'},
                    ],
                ))
                snap5 = session.snapshot()
                self.assertEqual(snap5['symbols'][CONTRACT]['position']['owned'], 5)
                self.assertEqual(snap5['symbols'][CONTRACT]['position']['quantity'], 5)
                self.assertEqual(snap5['symbols'][CONTRACT]['target_count'], 1)
                self.assertEqual(len(sent), 2)
            finally:
                session.close()

    def test_unproved_same_side_inventory_converges_to_zero_before_opening_new_entry(self) -> None:
        profile = self._single_contract_profile(
            order_volume=5, open_offset='30', stop_offset='20', profit_offset='60', max_daily_orders=2,
        )
        sent: list[dict] = []
        port = SimpleNamespace(send=lambda eff: sent.append(dict(eff)), cancel=lambda _eff: None)
        with TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / 'j.sqlite',
                account_key='DEV:conv-before-open',
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=port,
            )
            try:
                session.command({'id': 'cmd-start', 'action': 'START'})

                # Round 1: 2 unproved non-manual LONG lots even at valid LONG entry price -> MUST wait for convergence!
                r1 = session.apply_round(self._round_frame(
                    1, wall_time=f'{DAY}T01:11:00Z', last='7801', day_low='7770', day_high='7802',
                    candle_id='bar-1', long_qty=2, long_today=1, long_historical=1,
                ))
                self.assertEqual(r1['decisions'][0]['reason'], 'CONVERGENCE_FLATTEN_PENDING')
                self.assertEqual(sent, [])
                self.assertIsNone(session.snapshot()['symbols'][CONTRACT]['position'])

                # Round 2: once non-manual inventory reaches 0, valid entry signal opens fresh 5-lot strategy position cleanly.
                r2 = session.apply_round(self._round_frame(
                    2, wall_time=f'{DAY}T01:12:00Z', last='7805', day_low='7770', day_high='7806',
                    candle_id='bar-2', long_qty=0, long_today=0, long_historical=0,
                ))
                self.assertEqual(r2['decisions'][0]['reason'], 'NORMAL_ENTRY')
                self.assertEqual(len(sent), 1)
                open_child = sent[0]['child_order_id']
                self.assertEqual(session.snapshot()['orders'][open_child]['effect'], 'OPEN')
                self.assertEqual(sent[0]['direction'], 'BUY')
                self.assertEqual(sent[0]['quantity'], 5)
            finally:
                session.close()

    def test_unallocated_reduce_fill_preserves_real_facts_and_routes_from_broker_snapshot(self) -> None:
        scope = {'account_key': 'DEV:p2-reduce-buckets', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        pos = {
            'id': 'pos-p2-1', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
            'entry_notional': '39000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = pos
        market = self._reduce_test_market(CONTRACT, long_qty=5, long_today=5, long_historical=0)
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)
                with journal.transaction():
                    eff_today = ctrl.new_order(state, pos, market, 'REDUCE', 1, '7799', 'CLOSETODAY')
                    eff_close = ctrl.new_order(state, pos, market, 'REDUCE', 2, '7799', 'CLOSE')
                    eff_over = ctrl.new_order(state, pos, market, 'REDUCE', 3, '7799', 'CLOSETODAY')
                    journal.save(state)
                ctrl.dispatch(state, [eff_today, eff_close, eff_over])

                # 1) Normal matching CLOSETODAY fill allocates cleanly via _allocate_reduce.
                with journal.transaction():
                    ctrl.accept_native(state, [{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL', 'native_offset': 'CLOSETODAY',
                        'child_order_id': eff_today['child_order_id'], 'native_order_id': 'nat-today-1',
                        'native_trade_id': 'trd-today-1', 'quantity': 1, 'price': '7799',
                        'trading_day': DAY, 'fill_day': DAY,
                    }])
                    journal.save(state)
                self.assertEqual(pos['owned'], 4)
                self.assertEqual(ctrl.position_buckets(state, pos, CONTRACT), {'today': 4, 'historical': 0})
                self.assertEqual(len(pos['fills']), 1)
                self.assertEqual(pos['fills'][0]['offset_kind'], 'CLOSETODAY')
                self.assertEqual(pos['fills'][0]['quantity'], 1)

                # 2) SHFE offset mismatch (CLOSE on today-only internal ledger):
                #    updates owned by exact fill qty without rewriting offset or blocking closes.
                close_trade = {
                    'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL', 'native_offset': 'CLOSE',
                    'child_order_id': eff_close['child_order_id'], 'native_order_id': 'nat-close-1',
                    'native_trade_id': 'trd-close-1', 'quantity': 2, 'price': '7799',
                    'trading_day': DAY, 'fill_day': DAY,
                }
                with journal.transaction():
                    ctrl.accept_native(state, [close_trade])
                    journal.save(state)
                self.assertEqual(state['orders'][eff_close['child_order_id']]['filled_qty'], 2)
                self.assertEqual(pos['owned'], 2)
                self.assertEqual(len(pos['fills']), 1)
                self.assertFalse(pos.get('reduce_reconciliation_required'))

                # 3) Duplicate late delivery of same trade -> zero duplicate deduction.
                with journal.transaction():
                    ctrl.accept_native(state, [close_trade])
                    journal.save(state)
                self.assertEqual(state['orders'][eff_close['child_order_id']]['filled_qty'], 2)
                self.assertEqual(pos['owned'], 2)
                self.assertEqual(len(self._journal_native_trades(journal)), 2)

                # 4) Over-quantity reduce fill (qty=3 > owned=2) clamps owned=0, preserves real fill=3, no fake fill.
                with journal.transaction():
                    ctrl.accept_native(state, [{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL', 'native_offset': 'CLOSETODAY',
                        'child_order_id': eff_over['child_order_id'], 'native_order_id': 'nat-over-1',
                        'native_trade_id': 'trd-over-1', 'quantity': 3, 'price': '7799',
                        'trading_day': DAY, 'fill_day': DAY,
                    }])
                    journal.save(state)
                self.assertEqual(state['orders'][eff_over['child_order_id']]['filled_qty'], 3)
                self.assertEqual(pos['owned'], 0)
                self.assertEqual(len(pos['fills']), 1)

                # 5) SHFE live broker snapshot (today=2, historical=3) routes 2 CLOSETODAY + 3 CLOSE
                #    strictly from broker facts even when internal ledger is unaligned.
                pos_split = {
                    'id': 'pos-p2-split', 'contract_id': CONTRACT, 'direction': 'LONG',
                    'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 7,
                    'entry_notional': '39000', 'exit_target': 0,
                    'entry_stopped': True, 'preserve_open_on_stop': False,
                    'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
                }
                state['symbols'][CONTRACT]['position'] = pos_split
                shfe_split_market = self._reduce_test_market(
                    CONTRACT, long_qty=5, long_today=2, long_historical=3, standalone_external_model=True,
                )
                routes, reason = ctrl._reduction_routes_with_reason(state, pos_split, shfe_split_market, 5)
                self.assertIsNone(reason)
                self.assertEqual(
                    routes,
                    [{'native_offset': 'CLOSETODAY', 'quantity': 2}, {'native_offset': 'CLOSE', 'quantity': 3}],
                )
            finally:
                journal.close()

    @staticmethod
    def _reduce_test_market(
        contract: str = CONTRACT,
        *,
        long_qty: int = 5,
        long_today: int | None = None,
        long_historical: int = 0,
        manual_long: int | None = 0,
        manual_short: int | None = 0,
        manual_force_close: bool = False,
        position_known: bool = True,
        position_buckets_inconsistent: bool = False,
        standalone_external_model: bool = True,
    ) -> dict:
        lt = long_qty if long_today is None else long_today
        market = {
            'contract_id': contract,
            'tick': {
                'native_time': f'{DAY}T01:05:00Z', 'last': '7800', 'bid1': '7799', 'ask1': '7800',
                'tick_size': '1', 'lower_limit': '7300', 'upper_limit': '8300',
            },
            'long_qty': long_qty,
            'long_today': lt,
            'long_historical': long_historical,
            'short_qty': 0,
            'short_today': 0,
            'short_historical': 0,
            'manual_force_close': manual_force_close,
            'position_known': position_known,
            'standalone_external_model': standalone_external_model,
            'allow_protective_exit': True,
            'allow_new_order': True,
            'allow_cancel': True,
        }
        if manual_long is not None:
            market['manual_long'] = manual_long
        if manual_short is not None:
            market['manual_short'] = manual_short
        if position_buckets_inconsistent:
            market['position_buckets_inconsistent'] = True
        return market

    @staticmethod
    def _journal_native_trades(journal: Journal) -> list[dict]:
        rows = journal._db.execute('SELECT payload FROM native_trades ORDER BY rowid').fetchall()
        return [strict_loads(row[0]) for row in rows]

    @staticmethod
    def _journal_events(journal: Journal, kind: str) -> list[dict]:
        rows = journal._db.execute(
            'SELECT payload FROM events WHERE kind=? ORDER BY seq', (kind,)
        ).fetchall()
        return [strict_loads(row[0]) for row in rows]

    @staticmethod
    def _reduce_fill_facts(
        contract: str,
        *,
        child_order_id: str,
        native_order_id: str,
        native_trade_id: str,
        native_offset: str,
        quantity: int,
        price: str,
        direction: str = 'SELL',
    ) -> list[dict]:
        return [
            {
                'kind': 'ORDER',
                'contract_id': contract,
                'direction': direction,
                'native_offset': native_offset,
                'child_order_id': child_order_id,
                'native_order_id': native_order_id,
                'status': 'FILLED',
                'filled_qty': quantity,
                'original_qty': quantity,
                'trading_day': DAY,
            },
            {
                'kind': 'TRADE',
                'contract_id': contract,
                'direction': direction,
                'native_offset': native_offset,
                'child_order_id': child_order_id,
                'native_order_id': native_order_id,
                'native_trade_id': native_trade_id,
                'quantity': quantity,
                'price': price,
                'trading_day': DAY,
                'fill_day': DAY,
            },
        ]

    def test_unallocated_reduce_buckets_greater_than_owned_never_fabricates_fills(self) -> None:
        other_contract = 'SHFE.rb2705'
        scope = {'account_key': 'DEV:p2-gt-owned', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT, other_contract])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        pos = {
            'id': 'pos-gt-1', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 7,
            'entry_notional': '39000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        other_pos = {
            'id': 'pos-other-1', 'contract_id': other_contract, 'direction': 'LONG',
            'quantity': 2, 'owned': 2, 'entry_filled': 2, 'legacy_owned': 2,
            'entry_notional': '6000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '3000', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = pos
        state['symbols'][other_contract]['position'] = other_pos
        market = self._reduce_test_market(CONTRACT, long_qty=3, standalone_external_model=True)
        other_market = self._reduce_test_market(other_contract, long_qty=2, standalone_external_model=True)
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)
                with journal.transaction():
                    eff = ctrl.new_order(state, pos, market, 'REDUCE', 2, '7799', 'CLOSETODAY')
                    journal.save(state)
                ctrl.dispatch(state, [eff])
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        CONTRACT,
                        child_order_id=eff['child_order_id'],
                        native_order_id='nat-gt-1',
                        native_trade_id='trd-gt-1',
                        native_offset='CLOSETODAY',
                        quantity=2,
                        price='7799',
                    ))
                    journal.save(state)

                order = state['orders'][eff['child_order_id']]
                self.assertEqual(order['filled_qty'], 2)
                trades = self._journal_native_trades(journal)
                self.assertEqual(len(trades), 1)
                self.assertEqual(trades[0]['quantity'], 2)
                # Must NOT fabricate 4-lot synthetic fill; updates owned strictly by actual fill qty (5 - 2 = 3).
                self.assertEqual(pos['fills'], [])
                self.assertEqual(pos['owned'], 3)
                self.assertFalse(pos.get('reduce_reconciliation_required'))

                # Updated live broker snapshot reflects the 2-lot fill (3 -> 1 remaining).
                market_after_2 = self._reduce_test_market(CONTRACT, long_qty=1, standalone_external_model=True)
                routes, reason = ctrl._reduction_routes_with_reason(state, pos, market_after_2, 3)
                self.assertIsNone(reason)
                self.assertEqual(routes, [{'native_offset': 'CLOSETODAY', 'quantity': 1}])
                self.assertTrue(ctrl.proves_position(state, pos, market_after_2, for_effect='REDUCE'))
                with journal.transaction():
                    planned = ctrl.plan(state, state['symbols'][CONTRACT], market_after_2, 100.0)
                    journal.save(state)
                self.assertEqual(len(planned), 1)
                self.assertEqual(planned[0]['contract_id'], CONTRACT)
                self.assertEqual(planned[0]['native_offset'], 'CLOSETODAY')
                self.assertEqual(planned[0]['quantity'], 1)
                ctrl.dispatch(state, planned)
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        CONTRACT,
                        child_order_id=planned[0]['child_order_id'],
                        native_order_id='nat-gt-2',
                        native_trade_id='trd-gt-2',
                        native_offset='CLOSETODAY',
                        quantity=1,
                        price='7799',
                    ))
                    journal.save(state)

                # Broker is now flat (0): settle() retires strategy position while preserving original ledger.
                market_flat = self._reduce_test_market(CONTRACT, long_qty=0, standalone_external_model=True)
                with journal.transaction():
                    planned_flat = ctrl.plan(state, state['symbols'][CONTRACT], market_flat, 101.0)
                    journal.save(state)
                self.assertEqual(planned_flat, [])
                self.assertIsNone(state['symbols'][CONTRACT]['position'])
                retired = state['retired_positions']['pos-gt-1']
                self.assertEqual(retired['owned'], 2)
                self.assertEqual(retired['legacy_owned'], 7)
                self.assertEqual(retired['fills'], [])
                retire_events = self._journal_events(journal, 'POSITION_RETIRED_BROKER_ZERO')
                self.assertEqual(len(retire_events), 1)
                self.assertEqual(retire_events[0]['owned_ledger'], 2)
                self.assertEqual(retire_events[0]['broker_total_qty'], 0)

                # Healthy sibling contract remains completely unaffected.
                with journal.transaction():
                    other_planned = ctrl.plan(state, state['symbols'][other_contract], other_market, 100.0)
                    journal.save(state)
                self.assertEqual(len(other_planned), 1)
                self.assertEqual(other_planned[0]['contract_id'], other_contract)
                self.assertEqual(other_planned[0]['quantity'], 2)
            finally:
                journal.close()

    def test_unallocated_reduce_buckets_less_than_owned_updates_by_real_fill_and_resumes_close(self) -> None:
        scope = {'account_key': 'DEV:p2-lt-owned', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        pos = {
            'id': 'pos-lt-1', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 3,
            'entry_notional': '39000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = pos
        market = self._reduce_test_market(CONTRACT, long_qty=4, standalone_external_model=True)
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)
                with journal.transaction():
                    eff = ctrl.new_order(state, pos, market, 'REDUCE', 1, '7799', 'CLOSETODAY')
                    journal.save(state)
                ctrl.dispatch(state, [eff])
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        CONTRACT,
                        child_order_id=eff['child_order_id'],
                        native_order_id='nat-lt-1',
                        native_trade_id='trd-lt-1',
                        native_offset='CLOSETODAY',
                        quantity=1,
                        price='7799',
                    ))
                    journal.save(state)

                order = state['orders'][eff['child_order_id']]
                self.assertEqual(order['filled_qty'], 1)
                trades = self._journal_native_trades(journal)
                self.assertEqual(len(trades), 1)
                self.assertEqual(trades[0]['quantity'], 1)
                self.assertEqual(pos['owned'], 4)
                self.assertEqual(pos['fills'], [])
                self.assertFalse(pos.get('reduce_reconciliation_required'))

                # Updated live broker snapshot after 1-lot fill (4 -> 3 remaining).
                market_after_1 = self._reduce_test_market(CONTRACT, long_qty=3, standalone_external_model=True)
                routes, reason = ctrl._reduction_routes_with_reason(state, pos, market_after_1, 4)
                self.assertIsNone(reason)
                self.assertEqual(routes, [{'native_offset': 'CLOSETODAY', 'quantity': 3}])
                with journal.transaction():
                    planned = ctrl.plan(state, state['symbols'][CONTRACT], market_after_1, 100.0)
                    journal.save(state)
                self.assertEqual(len(planned), 1)
                self.assertEqual(planned[0]['quantity'], 3)
                ctrl.dispatch(state, planned)
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        CONTRACT,
                        child_order_id=planned[0]['child_order_id'],
                        native_order_id='nat-lt-2',
                        native_trade_id='trd-lt-2',
                        native_offset='CLOSETODAY',
                        quantity=3,
                        price='7799',
                    ))
                    journal.save(state)

                market_flat = self._reduce_test_market(CONTRACT, long_qty=0, standalone_external_model=True)
                with journal.transaction():
                    planned_flat = ctrl.plan(state, state['symbols'][CONTRACT], market_flat, 101.0)
                    journal.save(state)
                self.assertEqual(planned_flat, [])
                self.assertIsNone(state['symbols'][CONTRACT]['position'])
                self.assertEqual(state['retired_positions']['pos-lt-1']['owned'], 1)
                self.assertEqual(len(self._journal_events(journal, 'POSITION_RETIRED_BROKER_ZERO')), 1)
            finally:
                journal.close()

    def test_unallocated_reduce_position_buckets_error_preserves_real_fill_and_resumes_close(self) -> None:
        scope = {'account_key': 'DEV:p2-bucket-err', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        pos = {
            'id': 'pos-err-1', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
            'entry_notional': '39000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = pos
        market = self._reduce_test_market(CONTRACT, long_qty=3, standalone_external_model=True)
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)
                with journal.transaction():
                    eff = ctrl.new_order(state, pos, market, 'REDUCE', 2, '7799', 'CLOSETODAY')
                    journal.save(state)
                ctrl.dispatch(state, [eff])

                with patch.object(
                    ctrl,
                    'position_buckets',
                    side_effect=TraderError('E_OWNERSHIP', 'simulated bucket failure'),
                ):
                    with journal.transaction():
                        ctrl.accept_native(state, self._reduce_fill_facts(
                            CONTRACT,
                            child_order_id=eff['child_order_id'],
                            native_order_id='nat-err-1',
                            native_trade_id='trd-err-1',
                            native_offset='CLOSETODAY',
                            quantity=2,
                            price='7799',
                        ))
                        journal.save(state)

                order = state['orders'][eff['child_order_id']]
                self.assertEqual(order['filled_qty'], 2)
                trades = self._journal_native_trades(journal)
                self.assertEqual(len(trades), 1)
                self.assertEqual(trades[0]['quantity'], 2)
                self.assertEqual(pos['owned'], 3)
                self.assertEqual(pos['fills'], [])
                self.assertFalse(pos.get('reduce_reconciliation_required'))

                # Updated live broker snapshot reflects the 2-lot fill (3 -> 1 remaining).
                market_after_2 = self._reduce_test_market(CONTRACT, long_qty=1, standalone_external_model=True)
                routes, reason = ctrl._reduction_routes_with_reason(state, pos, market_after_2, 3)
                self.assertIsNone(reason)
                self.assertEqual(routes, [{'native_offset': 'CLOSETODAY', 'quantity': 1}])
                with journal.transaction():
                    planned = ctrl.plan(state, state['symbols'][CONTRACT], market_after_2, 100.0)
                    journal.save(state)
                self.assertEqual(len(planned), 1)
                self.assertEqual(planned[0]['quantity'], 1)
                ctrl.dispatch(state, planned)
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        CONTRACT,
                        child_order_id=planned[0]['child_order_id'],
                        native_order_id='nat-err-2',
                        native_trade_id='trd-err-2',
                        native_offset='CLOSETODAY',
                        quantity=1,
                        price='7799',
                    ))
                    journal.save(state)

                market_flat = self._reduce_test_market(CONTRACT, long_qty=0, standalone_external_model=True)
                with journal.transaction():
                    planned_flat = ctrl.plan(state, state['symbols'][CONTRACT], market_flat, 101.0)
                    journal.save(state)
                self.assertEqual(planned_flat, [])
                self.assertIsNone(state['symbols'][CONTRACT]['position'])
                self.assertEqual(state['retired_positions']['pos-err-1']['owned'], 2)
                self.assertEqual(len(self._journal_events(journal, 'POSITION_RETIRED_BROKER_ZERO')), 1)
            finally:
                journal.close()

    def test_reduce_lifecycle_manual_isolation_and_broker_zero_retirement(self) -> None:
        dce_contract = 'DCE.m2705'
        scope = {'account_key': 'DEV:p1-manual-iso', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [dce_contract])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)

                def _make_pos(pid: str, owned: int) -> dict:
                    return {
                        'id': pid, 'contract_id': dce_contract, 'direction': 'LONG',
                        'quantity': owned, 'owned': owned, 'entry_filled': owned, 'legacy_owned': owned,
                        'entry_notional': '15000', 'exit_target': 0,
                        'entry_stopped': True, 'preserve_open_on_stop': False,
                        'children': [], 'fills': [], 'open_day': DAY, 'theory': '3000', 'stop': '20', 'profit': '40',
                    }

                # 1) Ledger=5, Broker=3, Manual=0 -> closes only 3, then retires on broker=0.
                state['symbols'][dce_contract]['position'] = _make_pos('pos-no-manual', 5)
                mkt_3 = self._reduce_test_market(dce_contract, long_qty=3, manual_long=0)
                with journal.transaction():
                    effs = ctrl.plan(state, state['symbols'][dce_contract], mkt_3, 100.0)
                    journal.save(state)
                self.assertEqual(len(effs), 1)
                self.assertEqual(effs[0]['quantity'], 3)
                ctrl.dispatch(state, effs)
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        dce_contract,
                        child_order_id=effs[0]['child_order_id'],
                        native_order_id='nat-nm-1',
                        native_trade_id='trd-nm-1',
                        native_offset='CLOSE',
                        quantity=3,
                        price='2999',
                    ))
                    journal.save(state)
                mkt_0 = self._reduce_test_market(dce_contract, long_qty=0, manual_long=0)
                with journal.transaction():
                    self.assertEqual(ctrl.plan(state, state['symbols'][dce_contract], mkt_0, 101.0), [])
                    journal.save(state)
                self.assertIsNone(state['symbols'][dce_contract]['position'])
                self.assertEqual(state['retired_positions']['pos-no-manual']['owned'], 2)

                # 2) Ledger=5, Broker=3, Manual=2 -> closes only 1, then retires preserving 2 manual lots.
                state['symbols'][dce_contract]['position'] = _make_pos('pos-with-manual', 5)
                mkt_3_m2 = self._reduce_test_market(dce_contract, long_qty=3, manual_long=2)
                with journal.transaction():
                    effs_m = ctrl.plan(state, state['symbols'][dce_contract], mkt_3_m2, 102.0)
                    journal.save(state)
                self.assertEqual(len(effs_m), 1)
                self.assertEqual(effs_m[0]['quantity'], 1)
                # While the 1-lot close is still pending, available strategy budget is 0 (no second order).
                routes_pending, reason_pending = ctrl._reduction_routes_with_reason(
                    state, state['symbols'][dce_contract]['position'], mkt_3_m2, 4,
                )
                self.assertEqual(routes_pending, [])
                self.assertEqual(reason_pending, 'CLOSE_BUDGET_EXHAUSTED')
                ctrl.dispatch(state, effs_m)
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        dce_contract,
                        child_order_id=effs_m[0]['child_order_id'],
                        native_order_id='nat-wm-1',
                        native_trade_id='trd-wm-1',
                        native_offset='CLOSE',
                        quantity=1,
                        price='2999',
                    ))
                    journal.save(state)
                # Broker now holds only the 2 manual lots -> strategy position retires without touching manual.
                mkt_2_m2 = self._reduce_test_market(dce_contract, long_qty=2, manual_long=2)
                with journal.transaction():
                    self.assertEqual(ctrl.plan(state, state['symbols'][dce_contract], mkt_2_m2, 103.0), [])
                    journal.save(state)
                self.assertIsNone(state['symbols'][dce_contract]['position'])
                retired_m = state['retired_positions']['pos-with-manual']
                self.assertEqual(retired_m['owned'], 4)
                self.assertEqual(retired_m['legacy_owned'], 5)

                # 3) Normal completion: owned=0, broker=0 -> retires normally without broker-zero audit event.
                before_events = len(self._journal_events(journal, 'POSITION_RETIRED_BROKER_ZERO'))
                pos_norm = _make_pos('pos-normal', 2)
                state['symbols'][dce_contract]['position'] = pos_norm
                mkt_2 = self._reduce_test_market(dce_contract, long_qty=2, manual_long=0)
                with journal.transaction():
                    effs_n = ctrl.plan(state, state['symbols'][dce_contract], mkt_2, 104.0)
                    journal.save(state)
                self.assertEqual(effs_n[0]['quantity'], 2)
                ctrl.dispatch(state, effs_n)
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        dce_contract,
                        child_order_id=effs_n[0]['child_order_id'],
                        native_order_id='nat-norm-1',
                        native_trade_id='trd-norm-1',
                        native_offset='CLOSE',
                        quantity=2,
                        price='2999',
                    ))
                    journal.save(state)
                with journal.transaction():
                    self.assertEqual(ctrl.plan(state, state['symbols'][dce_contract], mkt_0, 105.0), [])
                    journal.save(state)
                self.assertIsNone(state['symbols'][dce_contract]['position'])
                self.assertEqual(state['retired_positions']['pos-normal']['owned'], 0)
                self.assertEqual(len(self._journal_events(journal, 'POSITION_RETIRED_BROKER_ZERO')), before_events)

                # 4) Closing force close (manual_force_close=True): manual lots are allowed to close.
                state['symbols'][dce_contract]['position'] = _make_pos('pos-force', 2)
                mkt_force = self._reduce_test_market(
                    dce_contract, long_qty=2, manual_long=2, manual_force_close=True,
                )
                with journal.transaction():
                    effs_f = ctrl.plan(state, state['symbols'][dce_contract], mkt_force, 106.0)
                    journal.save(state)
                self.assertEqual(len(effs_f), 1)
                self.assertEqual(effs_f[0]['quantity'], 2)
                ctrl.dispatch(state, effs_f)
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        dce_contract,
                        child_order_id=effs_f[0]['child_order_id'],
                        native_order_id='nat-force-1',
                        native_trade_id='trd-force-1',
                        native_offset='CLOSE',
                        quantity=2,
                        price='2999',
                    ))
                    journal.save(state)
                with journal.transaction():
                    self.assertEqual(ctrl.plan(state, state['symbols'][dce_contract], mkt_0, 106.5), [])
                    journal.save(state)
                self.assertIsNone(state['symbols'][dce_contract]['position'])

                # 5) Unconfirmed manual attribution (manual_long=None): treated as 0 (non-manual).
                state['symbols'][dce_contract]['position'] = _make_pos('pos-unconfirmed', 3)
                mkt_unconfirmed = self._reduce_test_market(dce_contract, long_qty=3, manual_long=None)
                with journal.transaction():
                    effs_u = ctrl.plan(state, state['symbols'][dce_contract], mkt_unconfirmed, 107.0)
                    journal.save(state)
                self.assertEqual(len(effs_u), 1)
                self.assertEqual(effs_u[0]['quantity'], 3)
            finally:
                journal.close()

    def test_reduce_lifecycle_shfe_manual_deducted_only_from_today_and_settle_guards(self) -> None:
        scope = {'account_key': 'DEV:p1-shfe-manual', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        pos = {
            'id': 'pos-shfe-1', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
            'entry_notional': '39000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = pos
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)

                # SHFE: today=3, historical=2, manual_long=2 -> 1 CLOSETODAY + 2 CLOSE (manual deducted from today only).
                mkt_split = self._reduce_test_market(
                    CONTRACT, long_qty=5, long_today=3, long_historical=2, manual_long=2,
                )
                routes, reason = ctrl._reduction_routes_with_reason(state, pos, mkt_split, 5)
                self.assertIsNone(reason)
                self.assertEqual(
                    routes,
                    [{'native_offset': 'CLOSETODAY', 'quantity': 1}, {'native_offset': 'CLOSE', 'quantity': 2}],
                )

                # Round 1: closes 1 CLOSETODAY.
                with journal.transaction():
                    eff1 = ctrl.plan(state, state['symbols'][CONTRACT], mkt_split, 100.0)
                    journal.save(state)
                self.assertEqual([(e['native_offset'], e['quantity']) for e in eff1], [('CLOSETODAY', 1)])
                ctrl.dispatch(state, eff1)
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        CONTRACT,
                        child_order_id=eff1[0]['child_order_id'],
                        native_order_id='nat-shfe-1',
                        native_trade_id='trd-shfe-1',
                        native_offset='CLOSETODAY',
                        quantity=1,
                        price='7799',
                    ))
                    journal.save(state)

                # Round 2: broker updated to today=2, historical=2, manual_long=2 -> closes 2 CLOSE (historical).
                mkt_after_1 = self._reduce_test_market(
                    CONTRACT, long_qty=4, long_today=2, long_historical=2, manual_long=2,
                )
                with journal.transaction():
                    eff2 = ctrl.plan(state, state['symbols'][CONTRACT], mkt_after_1, 101.0)
                    journal.save(state)
                self.assertEqual([(e['native_offset'], e['quantity']) for e in eff2], [('CLOSE', 2)])
                ctrl.dispatch(state, eff2)
                with journal.transaction():
                    ctrl.accept_native(state, self._reduce_fill_facts(
                        CONTRACT,
                        child_order_id=eff2[0]['child_order_id'],
                        native_order_id='nat-shfe-2',
                        native_trade_id='trd-shfe-2',
                        native_offset='CLOSE',
                        quantity=2,
                        price='7799',
                    ))
                    journal.save(state)

                # Guardrails before retirement: unsynchronized / position_known=False / inconsistent buckets / close_request_at must NOT retire.
                mkt_manual_only = self._reduce_test_market(
                    CONTRACT, long_qty=2, long_today=2, long_historical=0, manual_long=2,
                )
                state['synchronized'] = False
                ctrl.settle(state, state['symbols'][CONTRACT], mkt_manual_only)
                self.assertIsNotNone(state['symbols'][CONTRACT]['position'])
                state['synchronized'] = True

                ctrl.settle(
                    state,
                    state['symbols'][CONTRACT],
                    self._reduce_test_market(CONTRACT, long_qty=2, long_today=2, long_historical=0, manual_long=2, position_known=False),
                )
                self.assertIsNotNone(state['symbols'][CONTRACT]['position'])

                ctrl.settle(
                    state,
                    state['symbols'][CONTRACT],
                    self._reduce_test_market(CONTRACT, long_qty=2, long_today=2, long_historical=0, manual_long=2, position_buckets_inconsistent=True),
                )
                self.assertIsNotNone(state['symbols'][CONTRACT]['position'])

                pos['close_request_at'] = '2026-04-14T01:06:00Z'
                ctrl.settle(state, state['symbols'][CONTRACT], mkt_manual_only)
                self.assertIsNotNone(state['symbols'][CONTRACT]['position'])
                pos.pop('close_request_at')

                # Round 3: synchronized broker shows only 2 manual today lots -> retires strategy position, preserving manual.
                with journal.transaction():
                    eff3 = ctrl.plan(state, state['symbols'][CONTRACT], mkt_manual_only, 102.0)
                    journal.save(state)
                self.assertEqual(eff3, [])
                self.assertIsNone(state['symbols'][CONTRACT]['position'])
                self.assertEqual(state['retired_positions']['pos-shfe-1']['owned'], 2)
                events = self._journal_events(journal, 'POSITION_RETIRED_BROKER_ZERO')
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]['protected_manual_qty'], 2)

                # Even if manual_long exceeds today (today=1, manual=2), historical=2 is NEVER deducted.
                pos_hist = {
                    'id': 'pos-shfe-hist', 'contract_id': CONTRACT, 'direction': 'LONG',
                    'quantity': 3, 'owned': 3, 'entry_filled': 3, 'legacy_owned': 3,
                    'entry_notional': '23400', 'exit_target': 0,
                    'entry_stopped': True, 'preserve_open_on_stop': False,
                    'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
                }
                mkt_over_manual = self._reduce_test_market(
                    CONTRACT, long_qty=3, long_today=1, long_historical=2, manual_long=2,
                )
                routes_hist, reason_hist = ctrl._reduction_routes_with_reason(state, pos_hist, mkt_over_manual, 3)
                self.assertIsNone(reason_hist)
                self.assertEqual(routes_hist, [{'native_offset': 'CLOSE', 'quantity': 2}])
            finally:
                journal.close()

    def test_workbench_log_classifies_reduce_allocation_unaligned_as_warning_not_block(self) -> None:
        from online_trader.desktop.workbench_ui.run_log_source import RunLogSource

        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            blocking_log = run_dir / 'order-blocking-log.jsonl'
            blocking_log.write_text(
                '\n'.join([
                    json.dumps({
                        'at': f'{DAY}T01:05:00Z',
                        'event': 'REDUCE_ALLOCATION_UNALIGNED',
                        'contract_id': CONTRACT,
                        'reason': 'OFFSET_BUCKET_UNALLOCATED',
                    }),
                    json.dumps({
                        'at': f'{DAY}T01:05:05Z',
                        'event': 'POSITION_RETIRED_BROKER_ZERO',
                        'contract_id': CONTRACT,
                        'reason': 'BROKER_AVAILABLE_ZERO',
                    }),
                ]) + '\n',
                encoding='utf-8',
            )
            source = RunLogSource(lambda: None)
            source.log_binding = (None, None, None, (), None)
            lines = source.executor_log(run_dir)
            self.assertEqual(len(lines), 2)
            self.assertIn('[成交核对]', lines[0].text)
            self.assertNotIn('[阻挡]', lines[0].text)
            self.assertEqual(lines[0].category, 'warning')
            self.assertIn('[核对]', lines[1].text)
            self.assertNotIn('[阻挡]', lines[1].text)
            self.assertIsNone(lines[1].category)

    def test_unallocated_reduce_offset_mismatch_preserves_native_fact_without_rewriting(self) -> None:
        combined_contract = 'DCE.m2705'
        scope = {'account_key': 'DEV:p2-offset-mismatch', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT, combined_contract])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        pos = {
            'id': 'pos-mis-1', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
            'entry_notional': '39000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        comb_pos = {
            'id': 'pos-dce-1', 'contract_id': combined_contract, 'direction': 'LONG',
            'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
            'entry_notional': '15000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '3000', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = pos
        state['symbols'][combined_contract]['position'] = comb_pos
        market = self._reduce_test_market(CONTRACT, long_qty=3)
        comb_market = self._reduce_test_market(combined_contract, long_qty=3)
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)
                with journal.transaction():
                    eff = ctrl.new_order(state, pos, market, 'REDUCE', 2, '7799', 'CLOSE')
                    eff_dce = ctrl.new_order(state, comb_pos, comb_market, 'REDUCE', 2, '2999', 'CLOSETODAY')
                    journal.save(state)
                ctrl.dispatch(state, [eff, eff_dce])
                with journal.transaction():
                    ctrl.accept_native(state, [
                        {
                            'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL',
                            'native_offset': 'CLOSE', 'child_order_id': eff['child_order_id'],
                            'native_order_id': 'nat-mis-1', 'native_trade_id': 'trd-mis-1',
                            'quantity': 2, 'price': '7799', 'trading_day': DAY, 'fill_day': DAY,
                        },
                        {
                            'kind': 'TRADE', 'contract_id': combined_contract, 'direction': 'SELL',
                            'native_offset': 'CLOSETODAY', 'child_order_id': eff_dce['child_order_id'],
                            'native_order_id': 'nat-dce-1', 'native_trade_id': 'trd-dce-1',
                            'quantity': 2, 'price': '2999', 'trading_day': DAY, 'fill_day': DAY,
                        },
                    ])
                    journal.save(state)

                # Native order offsets remain untouched; no rewritten synthetic fills fabricated.
                self.assertEqual(state['orders'][eff['child_order_id']]['native_offset'], 'CLOSE')
                self.assertEqual(state['orders'][eff['child_order_id']]['filled_qty'], 2)
                self.assertEqual(pos['owned'], 3)
                self.assertEqual(pos['fills'], [])
                self.assertFalse(pos.get('reduce_reconciliation_required'))

                self.assertEqual(state['orders'][eff_dce['child_order_id']]['native_offset'], 'CLOSETODAY')
                self.assertEqual(state['orders'][eff_dce['child_order_id']]['filled_qty'], 2)
                self.assertEqual(comb_pos['owned'], 3)
                self.assertEqual(comb_pos['fills'], [])
                self.assertFalse(comb_pos.get('reduce_reconciliation_required'))

                # Subsequent closing continues normally from live broker snapshots.
                with journal.transaction():
                    planned_shfe = ctrl.plan(state, state['symbols'][CONTRACT], market, 100.0)
                    planned_dce = ctrl.plan(state, state['symbols'][combined_contract], comb_market, 100.0)
                    journal.save(state)
                self.assertEqual(len(planned_shfe), 1)
                self.assertEqual(planned_shfe[0]['quantity'], 3)
                self.assertEqual(len(planned_dce), 1)
                self.assertEqual(planned_dce[0]['native_offset'], 'CLOSE')
                self.assertEqual(planned_dce[0]['quantity'], 3)
            finally:
                journal.close()

    def test_unallocated_reduce_duplicate_late_trade_deduplicated(self) -> None:
        scope = {'account_key': 'DEV:p2-dup-late', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        pos = {
            'id': 'pos-dup-1', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
            'entry_notional': '39000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = pos
        market = self._reduce_test_market(CONTRACT, long_qty=5)
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)
                with journal.transaction():
                    eff = ctrl.new_order(state, pos, market, 'REDUCE', 2, '7799', 'CLOSE')
                    journal.save(state)
                ctrl.dispatch(state, [eff])
                trade = {
                    'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL',
                    'native_offset': 'CLOSE', 'child_order_id': eff['child_order_id'],
                    'native_order_id': 'nat-dup-1', 'native_trade_id': 'trd-dup-1',
                    'quantity': 2, 'price': '7799', 'trading_day': DAY, 'fill_day': DAY,
                }
                for _ in range(2):
                    with journal.transaction():
                        ctrl.accept_native(state, [trade])
                        journal.save(state)

                order = state['orders'][eff['child_order_id']]
                self.assertEqual(order['filled_qty'], 2)
                self.assertEqual(len(self._journal_native_trades(journal)), 1)
                self.assertEqual(pos['owned'], 3)
                self.assertEqual(pos['fills'], [])
            finally:
                journal.close()

    def test_unallocated_reduce_over_owned_qty_never_goes_negative_or_allocates_excess(self) -> None:
        scope = {'account_key': 'DEV:p2-over-owned', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        pos = {
            'id': 'pos-over-1', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 2, 'owned': 2, 'entry_filled': 2, 'legacy_owned': 2,
            'entry_notional': '15600', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = pos
        market = self._reduce_test_market(CONTRACT, long_qty=2)
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)
                with journal.transaction():
                    eff = ctrl.new_order(state, pos, market, 'REDUCE', 3, '7799', 'CLOSETODAY')
                    journal.save(state)
                ctrl.dispatch(state, [eff])
                with journal.transaction():
                    ctrl.accept_native(state, [{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL',
                        'native_offset': 'CLOSETODAY', 'child_order_id': eff['child_order_id'],
                        'native_order_id': 'nat-over-qty-1', 'native_trade_id': 'trd-over-qty-1',
                        'quantity': 3, 'price': '7799', 'trading_day': DAY, 'fill_day': DAY,
                    }])
                    journal.save(state)

                order = state['orders'][eff['child_order_id']]
                # Full broker fill qty (3) is preserved on order and in journal.
                self.assertEqual(order['filled_qty'], 3)
                trades = self._journal_native_trades(journal)
                self.assertEqual(len(trades), 1)
                self.assertEqual(trades[0]['quantity'], 3)
                # Position owned clamps at 0 (never negative) and no synthetic fill is fabricated.
                self.assertEqual(pos['owned'], 0)
                self.assertEqual(pos['fills'], [])
                self.assertFalse(pos.get('reduce_reconciliation_required'))
            finally:
                journal.close()

    def test_inconsistent_internal_ledger_allows_view_manual_close_and_strategy_auto_close(self) -> None:
        profile = self._single_contract_profile(order_volume=5, open_offset='30', stop_offset='20', profit_offset='60')
        sent: list[dict] = []
        port = SimpleNamespace(send=lambda eff: sent.append(dict(eff)), cancel=lambda _eff: None)
        with TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / 'j.sqlite',
                account_key='DEV:inconsistent-ledger-closes',
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=port,
            )
            try:
                # Seed an active position whose internal ledger (legacy_owned=7) disagrees with owned=5.
                pos = {
                    'id': 'pos-inc-1', 'target_id': 'tgt-inc-1', 'target_revision': 1,
                    'target_reason': 'NORMAL_ENTRY', 'target_fact_sequence': 0,
                    'contract_id': CONTRACT, 'direction': 'LONG',
                    'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 7,
                    'entry_notional': '39000', 'theory': '7800', 'cap': '7805',
                    'stop': '20', 'profit': '60', 'mode': 'ACTIVE',
                    'order_ms': '1000', 'submitted_at': '1000', 'context_at': '1000',
                    'children': [], 'entry_stopped': True, 'preserve_open_on_stop': False,
                    'entry_slip_checked': True, 'inferred_from_startup': False,
                    'awaiting_start_arm': False, 'activated_in_boot': True,
                    'peak': '0', 'protected': False, 'half_stage': 0,
                    'exit_target': None, 'open_day': DAY, 'fills': [],
                    'entry_kind': 'NORMAL_ENTRY', 'multiplier': '15',
                }
                session._state['symbols'][CONTRACT]['position'] = pos
                session.command({'id': 'cmd-start', 'action': 'START'})

                # 1) View manual REDUCE for 2 lots succeeds despite inconsistent internal ledger.
                session.command({
                    'id': 'cmd-view-reduce-2', 'action': 'REDUCE',
                    'contract_id': CONTRACT, 'quantity': 2,
                    'expected_target_revision': 1,
                })
                session.apply_round(self._round_frame(
                    1, wall_time=f'{DAY}T01:10:00Z', last='7795', day_low='7790', day_high='7802',
                    candle_id='bar-1', long_qty=5, long_today=5, long_historical=0,
                ))
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0]['native_offset'], 'CLOSETODAY')
                self.assertEqual(sent[0]['quantity'], 2)
                manual_child = sent[0]['child_order_id']

                # 2) Broker confirms 2-lot fill (unallocated fallback because legacy_owned=7 != owned=5),
                #    leaving 3 lots at broker; price breaches stop-loss (7750 <= 7780).
                #    Strategy automatic stop-loss MUST close remaining 3 lots from live broker snapshot!
                r2 = session.apply_round(self._round_frame(
                    2, wall_time=f'{DAY}T01:11:00Z', last='7750', day_low='7750', day_high='7802',
                    candle_id='bar-2', long_qty=3, long_today=3, long_historical=0,
                    native=[
                        {'kind': 'ORDER', 'child_order_id': manual_child, 'native_order_id': 'nat-view-1',
                         'status': 'FILLED', 'filled_qty': 2},
                        {'kind': 'TRADE', 'child_order_id': manual_child, 'native_order_id': 'nat-view-1',
                         'native_trade_id': 'trd-view-1', 'quantity': 2, 'price': '7795'},
                    ],
                ))
                self.assertTrue(any(d.get('reason') == 'STOP_LOSS' for d in r2['decisions']))
                self.assertEqual(len(sent), 2)
                self.assertEqual(sent[1]['native_offset'], 'CLOSETODAY')
                self.assertEqual(sent[1]['quantity'], 3)
                snap2 = session.snapshot()
                self.assertEqual(snap2['symbols'][CONTRACT]['position']['owned'], 3)
                self.assertFalse(snap2['symbols'][CONTRACT]['position'].get('reduce_reconciliation_required'))
            finally:
                session.close()

        # Stale internal owned (5) > broker actual (3) with target=0 still closes exact broker qty (3).
        scope = {'account_key': 'DEV:stale-owned-cap', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        stale_pos = {
            'id': 'pos-stale-5', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
            'entry_notional': '39000', 'exit_target': 0,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        state['symbols'][CONTRACT]['position'] = stale_pos
        broker_3 = self._reduce_test_market(CONTRACT, long_qty=3, long_today=3, long_historical=0)
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j2.sqlite', scope, state)
            try:
                ctrl = ExplicitOrderController(scope, journal, SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None))
                with journal.transaction():
                    planned = ctrl.plan(state, state['symbols'][CONTRACT], broker_3, 100.0)
                    journal.save(state)
                self.assertEqual(len(planned), 1)
                self.assertEqual(planned[0]['quantity'], 3)
                self.assertEqual(planned[0]['native_offset'], 'CLOSETODAY')
            finally:
                journal.close()

    def test_overnight_residual_shfe_split_and_manual_attribution_rules(self) -> None:
        scope = {'account_key': 'DEV:conv-rules', 'provider': 'OFFLINE', 'trading_day': DAY}
        base_market = {
            'contract_id': CONTRACT,
            'tick': {
                'native_time': f'{DAY}T01:10:00Z', 'last': '7800', 'bid1': '7799', 'ask1': '7800',
                'tick_size': '1', 'lower_limit': '7300', 'upper_limit': '8300',
            },
            'ticks': [{
                'native_time': f'{DAY}T01:10:00Z', 'last': '7800', 'bid1': '7799', 'ask1': '7800',
                'tick_size': '1', 'lower_limit': '7300', 'upper_limit': '8300',
            }],
            'session_open': f'{DAY}T01:00:00Z',
            'session_close': f'{DAY}T07:00:00Z',
            'position_known': True,
            'standalone_external_model': True,
            'short_qty': 0,
            'short_today': 0,
            'short_historical': 0,
            'manual_long': 0,
            'manual_short': 0,
        }
        wall_iso = f'{DAY}T01:10:00Z'

        # 1) Cross-day residual 5 lots, strategy target 0 -> closes 5 lots after START.
        state = initial_state(DAY, [CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j1.sqlite', scope, state)
            try:
                ctrl = ExplicitOrderController(scope, journal, SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None))
                mkt_hist5 = base_market | {'long_qty': 5, 'long_today': 0, 'long_historical': 5}
                with journal.transaction():
                    effects, _, _ = ctrl.plan_convergence(
                        state, {CONTRACT: mkt_hist5}, [], [], 100.0, wall_iso=wall_iso,
                    )
                    journal.save(state)
                self.assertEqual(len(effects), 1)
                self.assertEqual(effects[0]['native_offset'], 'CLOSE')
                self.assertEqual(effects[0]['quantity'], 5)
            finally:
                journal.close()

        # 2) Cross-day residual 5 lots, strategy target 2 -> closes excess 3 lots.
        state2 = initial_state(DAY, [CONTRACT])
        state2['running'] = True
        state2['auth_mode'] = 'TRADING'
        state2['symbols'][CONTRACT]['position'] = {
            'id': 'pos-tgt-2', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 2, 'owned': 2, 'entry_filled': 2, 'legacy_owned': 0, 'legacy_historical_owned': 2,
            'entry_notional': '15600', 'exit_target': None,
            'entry_stopped': True, 'preserve_open_on_stop': False,
            'children': [], 'fills': [], 'open_day': '2026-12-02', 'theory': '7800', 'stop': '20', 'profit': '40',
        }
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j2.sqlite', scope, state2)
            try:
                ctrl = ExplicitOrderController(scope, journal, SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None))
                mkt_hist5 = base_market | {'long_qty': 5, 'long_today': 0, 'long_historical': 5}
                with journal.transaction():
                    effects, _, _ = ctrl.plan_convergence(
                        state2, {CONTRACT: mkt_hist5}, [], [], 100.0, wall_iso=wall_iso,
                    )
                    journal.save(state2)
                self.assertEqual(len(effects), 1)
                self.assertEqual(effects[0]['native_offset'], 'CLOSE')
                self.assertEqual(effects[0]['quantity'], 3)
            finally:
                journal.close()

        # 3) SHFE broker facts today=2, historical=3, strategy target=0 -> closes 3 CLOSE + 2 CLOSETODAY.
        state3 = initial_state(DAY, [CONTRACT])
        state3['running'] = True
        state3['auth_mode'] = 'TRADING'
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j3.sqlite', scope, state3)
            try:
                ctrl = ExplicitOrderController(scope, journal, SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None))
                mkt_shfe_split = base_market | {'long_qty': 5, 'long_today': 2, 'long_historical': 3}
                with journal.transaction():
                    eff_round1, _, _ = ctrl.plan_convergence(
                        state3, {CONTRACT: mkt_shfe_split}, [], [], 100.0, wall_iso=wall_iso,
                    )
                    journal.save(state3)
                ctrl.dispatch(state3, eff_round1)
                with journal.transaction():
                    eff_round2, _, _ = ctrl.plan_convergence(
                        state3, {CONTRACT: mkt_shfe_split}, [], [], 101.0, wall_iso=wall_iso,
                    )
                    journal.save(state3)
                self.assertEqual(len(eff_round1), 1)
                self.assertEqual(eff_round1[0]['native_offset'], 'CLOSE')
                self.assertEqual(eff_round1[0]['quantity'], 3)
                self.assertEqual(len(eff_round2), 1)
                self.assertEqual(eff_round2[0]['native_offset'], 'CLOSETODAY')
                self.assertEqual(eff_round2[0]['quantity'], 2)
            finally:
                journal.close()

        # 4) Same-day local manual open 5 lots -> protected (0 close orders);
        #    unconfirmed source 5 lots -> treated as non-manual and closed (5 lots).
        state4 = initial_state(DAY, [CONTRACT])
        state4['running'] = True
        state4['auth_mode'] = 'TRADING'
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j4.sqlite', scope, state4)
            try:
                ctrl = ExplicitOrderController(scope, journal, SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None))
                mkt_manual5 = base_market | {'long_qty': 5, 'long_today': 5, 'long_historical': 0, 'manual_long': 5}
                with journal.transaction():
                    eff_protected, _, _ = ctrl.plan_convergence(
                        state4, {CONTRACT: mkt_manual5}, [], [], 100.0, wall_iso=wall_iso,
                    )
                    journal.save(state4)
                self.assertEqual(eff_protected, [])

                mkt_unconfirmed5 = base_market | {'long_qty': 5, 'long_today': 5, 'long_historical': 0, 'manual_long': 0}
                with journal.transaction():
                    eff_close5, _, _ = ctrl.plan_convergence(
                        state4, {CONTRACT: mkt_unconfirmed5}, [], [], 101.0, wall_iso=wall_iso,
                    )
                    journal.save(state4)
                self.assertEqual(len(eff_close5), 1)
                self.assertEqual(eff_close5[0]['native_offset'], 'CLOSETODAY')
                self.assertEqual(eff_close5[0]['quantity'], 5)
            finally:
                journal.close()

    def test_manual_inventory_normal_protection_close_degrade_and_force_close(self) -> None:
        origins = {
            'ord-man-open': (CONTRACT, 'BUY', 'OPEN', 'MANUAL_OPEN'),
            'ord-man-close': (CONTRACT, 'SELL', 'CLOSETODAY', 'MANUAL_CLOSE'),
        }
        trades = [
            {'order_id': 'ord-man-open', 'direction': 'BUY', 'offset': 'OPEN', 'quantity': 3,
             'attribution': ATTRIBUTION_CONFIRMED_TODAY, 'source_time_ns': '100'},
            {'order_id': 'ord-man-close', 'direction': 'SELL', 'offset': 'CLOSETODAY', 'quantity': 1,
             'attribution': ATTRIBUTION_CONFIRMED_TODAY, 'source_time_ns': '200'},
            {'order_id': 'ord-unknown', 'direction': 'BUY', 'offset': 'OPEN', 'quantity': 2,
             'attribution': ATTRIBUTION_UNCONFIRMED, 'source_time_ns': None},
        ]
        retained, strat_trades = classify_manual_inventory(trades, origins, contract=CONTRACT)
        self.assertEqual(retained, {'LONG': 2, 'SHORT': 0})
        self.assertEqual(len(strat_trades), 1)
        self.assertEqual(strat_trades[0]['order_id'], 'ord-unknown')

        # Normal protection preserves 2 manual lots; force-close overrides manual protection to 0.
        self.assertEqual(account_position_target(None, {'manual_long': 2, 'manual_short': 0}), (2, 0))
        self.assertEqual(
            account_position_target(None, {'manual_long': 2, 'manual_short': 0, 'manual_force_close': True}),
            (0, 0),
        )
        # Missing origins degrade all lots to non-manual without blocking.
        degraded, all_strat = classify_manual_inventory(trades, {}, contract=CONTRACT)
        self.assertEqual(degraded, {'LONG': 0, 'SHORT': 0})
        self.assertEqual(len(all_strat), 3)

    def test_pending_manual_close_never_double_deducts_strategy_or_convergence_budget(self) -> None:
        dce_contract = 'DCE.m2705'
        scope = {'account_key': 'DEV:manual-close-no-double-deduct', 'provider': 'OFFLINE', 'trading_day': DAY}
        state = initial_state(DAY, [dce_contract, CONTRACT])
        state['running'] = True
        state['auth_mode'] = 'TRADING'
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'j.sqlite', scope, state)
            try:
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)

                # 1) Combined exchange (DCE): 5 total (3 strategy + 2 manual), 2-lot manual close pending.
                dce_pos = {
                    'id': 'pos-dce-strat', 'contract_id': dce_contract, 'direction': 'LONG',
                    'quantity': 3, 'owned': 3, 'entry_filled': 3, 'legacy_owned': 3,
                    'entry_notional': '9000', 'exit_target': 0,
                    'entry_stopped': True, 'preserve_open_on_stop': False,
                    'children': [], 'fills': [], 'open_day': DAY, 'theory': '3000', 'stop': '20', 'profit': '40',
                }
                dce_mkt = self._reduce_test_market(dce_contract, long_qty=5, manual_long=2)
                with journal.transaction():
                    req_dce = ctrl.new_convergence_order(
                        state, dce_contract, 'LONG', dce_mkt, 2, '3000', 'CLOSE',
                        order_source='MANUAL_PENDING_CLOSE', disposal_command_id='cmd-man-dce',
                    )
                    state['orders'][req_dce['child_order_id']]['inventory_source'] = 'MANUAL'
                    state['orders'][req_dce['child_order_id']]['send_state'] = 'CALL_RETURNED'
                    state['orders'][req_dce['child_order_id']]['broker_state'] = 'ALIVE'
                    state['orders'][req_dce['child_order_id']]['native_id'] = 'nat-man-dce-1'
                    journal.save(state)

                routes_dce, reason_dce = ctrl._reduction_routes_with_reason(state, dce_pos, dce_mkt, 3)
                self.assertIsNone(reason_dce)
                self.assertEqual(routes_dce, [{'native_offset': 'CLOSE', 'quantity': 3}])

                free_t_dce, free_h_dce, _ = ctrl._available_account_close(
                    state, dce_mkt, (), [], 'LONG', inventory_source=None,
                )
                self.assertEqual((free_t_dce, free_h_dce), (0, 3))

                # Partial fill (1 lot filled): broker=4, manual_long=1, pending manual close=1 -> still 3 available.
                state['orders'][req_dce['child_order_id']]['filled_qty'] = 1
                dce_mkt_partial = self._reduce_test_market(dce_contract, long_qty=4, manual_long=1)
                routes_part, reason_part = ctrl._reduction_routes_with_reason(state, dce_pos, dce_mkt_partial, 3)
                self.assertIsNone(reason_part)
                self.assertEqual(routes_part, [{'native_offset': 'CLOSE', 'quantity': 3}])

                # 2) SHFE split-close: 5 today (3 strategy + 2 manual), 2-lot CLOSETODAY manual close pending.
                shfe_pos = {
                    'id': 'pos-shfe-strat', 'contract_id': CONTRACT, 'direction': 'LONG',
                    'quantity': 3, 'owned': 3, 'entry_filled': 3, 'legacy_owned': 3,
                    'entry_notional': '23400', 'exit_target': 0,
                    'entry_stopped': True, 'preserve_open_on_stop': False,
                    'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
                }
                shfe_mkt = self._reduce_test_market(
                    CONTRACT, long_qty=5, long_today=5, long_historical=0, manual_long=2,
                )
                with journal.transaction():
                    req_shfe = ctrl.new_convergence_order(
                        state, CONTRACT, 'LONG', shfe_mkt, 2, '7800', 'CLOSETODAY',
                        order_source='MANUAL_PENDING_CLOSE', disposal_command_id='cmd-man-shfe',
                    )
                    state['orders'][req_shfe['child_order_id']]['inventory_source'] = 'MANUAL'
                    state['orders'][req_shfe['child_order_id']]['send_state'] = 'CALL_RETURNED'
                    state['orders'][req_shfe['child_order_id']]['broker_state'] = 'ALIVE'
                    state['orders'][req_shfe['child_order_id']]['native_id'] = 'nat-man-shfe-1'
                    journal.save(state)

                routes_shfe, reason_shfe = ctrl._reduction_routes_with_reason(state, shfe_pos, shfe_mkt, 3)
                self.assertIsNone(reason_shfe)
                self.assertEqual(routes_shfe, [{'native_offset': 'CLOSETODAY', 'quantity': 3}])

                free_t_shfe, free_h_shfe, _ = ctrl._available_account_close(
                    state, shfe_mkt, (), [], 'LONG', inventory_source=None,
                )
                self.assertEqual((free_t_shfe, free_h_shfe), (3, 0))
            finally:
                journal.close()


    def test_unallocated_reduce_fill_projects_once_and_never_raises_ownership_on_snapshot_or_close(self) -> None:
        import threading
        from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
        from online_trader.dsv_runtime.standalone_projection import workbench_view
        from online_trader.runtime.instance import AccountLock, RuntimeLock

        acct_key = 'DEV:p0-101-owner'
        acct_lock = AccountLock.__new__(AccountLock)
        acct_lock._handle = 1
        acct_lock.account_key = acct_key
        acct_lock.owner_thread = threading.get_ident()
        rt_lock = RuntimeLock.__new__(RuntimeLock)
        rt_lock._lock = acct_lock
        rt_lock.owner_thread = threading.get_ident()
        binding = StandaloneOwnerBinding('boot-p0-101', acct_key, 'OFFLINE', rt_lock, acct_lock)

        profile = self._single_contract_profile(order_volume=5, open_offset='30', stop_offset='20', profit_offset='60')
        sent: list[dict] = []
        port = SimpleNamespace(send=lambda eff: sent.append(dict(eff)), cancel=lambda _eff: None)

        def _make_session(db_path: Path) -> DsvSession:
            return DsvSession(
                db_path,
                account_key=acct_key,
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=port,
                _execution_lock=acct_lock,
                _owner_binding=binding,
            )

        def _seed_today_pos(session: DsvSession, pos_id: str) -> dict:
            pos = {
                'id': pos_id, 'target_id': 'tgt-' + pos_id, 'target_revision': 1,
                'target_reason': 'NORMAL_ENTRY', 'target_fact_sequence': 0,
                'contract_id': CONTRACT, 'direction': 'LONG',
                'quantity': 5, 'owned': 5, 'entry_filled': 5, 'legacy_owned': 5,
                'entry_notional': '39000', 'theory': '7800', 'cap': '7805',
                'stop': '20', 'profit': '60', 'mode': 'ACTIVE',
                'order_ms': '1000', 'submitted_at': '1000', 'context_at': '1000',
                'children': [], 'entry_stopped': True, 'preserve_open_on_stop': False,
                'entry_slip_checked': True, 'inferred_from_startup': False,
                'awaiting_start_arm': False, 'activated_in_boot': True,
                'peak': '0', 'protected': False, 'half_stage': 0,
                'exit_target': None, 'open_day': DAY, 'fills': [],
                'entry_kind': 'NORMAL_ENTRY', 'multiplier': '15',
            }
            session._state['symbols'][CONTRACT]['position'] = pos
            session._state['synchronized'] = True
            return pos

        # Path 1: Manual REDUCE receives unallocated CLOSE fill -> Workbench displays once,
        # next snapshot() succeeds, and subsequent manual REDUCE caps at remaining 3 broker lots.
        with TemporaryDirectory() as tmp1:
            session = _make_session(Path(tmp1) / 'j1.sqlite')
            try:
                self.assertTrue(session._standalone_convergence)
                pos = _seed_today_pos(session, 'pos-p0-101-manual')
                session.command({'id': 'cmd-start-1', 'action': 'START'})
                session.command({
                    'id': 'cmd-man-reduce-2', 'action': 'REDUCE',
                    'contract_id': CONTRACT, 'quantity': 2, 'expected_target_revision': 1,
                })
                f1 = self._round_frame(
                    1, wall_time=f'{DAY}T01:10:00Z', last='7799',
                    long_qty=5, long_today=0, long_historical=5,
                )
                session.apply_round(f1)
                self.assertEqual(len(sent), 1)
                eff_id = sent[0]['child_order_id']

                f2 = self._round_frame(
                    2, wall_time=f'{DAY}T01:10:05Z', last='7799',
                    long_qty=3, long_today=3, long_historical=0,
                    native=[{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL',
                        'native_offset': 'CLOSE', 'child_order_id': eff_id,
                        'native_order_id': 'nat-101-1', 'native_trade_id': 'trd-101-1',
                        'quantity': 2, 'price': '7799', 'trading_day': DAY, 'fill_day': DAY,
                    }, {
                        'kind': 'ORDER', 'contract_id': CONTRACT, 'direction': 'SELL',
                        'native_offset': 'CLOSE', 'child_order_id': eff_id,
                        'native_order_id': 'nat-101-1', 'status': 'FILLED', 'filled_qty': 2,
                        'trading_day': DAY,
                    }],
                )
                session.apply_round(f2)
                snap = session.snapshot()
                live_pos = snap['symbols'][CONTRACT]['position']
                self.assertEqual(live_pos['fills'], [])
                self.assertEqual(len(live_pos.get('unallocated_fills', ())), 1)
                self.assertEqual(snap['symbols'][CONTRACT]['position']['owned'], 3)
                self.assertEqual(snap['scope']['runtime_boot_id'], 'boot-p0-101')

                adapter_stub = SimpleNamespace(
                    connection=SimpleNamespace(broker_connected=True),
                    synchronized=True,
                    dispatch_market={CONTRACT: f2['market'][0]},
                    quote_observations={},
                    grant=SimpleNamespace(value={'calendar_hash': 'cal-hash-test'}),
                )
                view = workbench_view(snap, profile=profile, configuration_revision='1', adapter=adapter_stub)
                account = next(row for row in view['connection']['account_positions'] if row['contract_id'] == CONTRACT)
                self.assertEqual(account['actual_long'], 3)
                matched = [t for t in view['trades'] if t.get('native_trade_id') == 'trd-101-1']
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]['quantity'], 2)
                self.assertEqual(matched[0]['offset_kind'], 'CLOSE')

                # Requesting 5-lot manual REDUCE when only 3 lots remain must be rejected;
                # requesting 3-lot manual REDUCE emits exact 3-lot CLOSETODAY.
                sent.clear()
                rev = live_pos['target_revision']
                with self.assertRaises(TraderError):
                    session.command({
                        'id': 'cmd-man-reduce-over', 'action': 'REDUCE',
                        'contract_id': CONTRACT, 'quantity': 5, 'expected_target_revision': rev,
                    })
                session.command({
                    'id': 'cmd-man-reduce-rem', 'action': 'REDUCE',
                    'contract_id': CONTRACT, 'quantity': 3, 'expected_target_revision': rev,
                })
                session.apply_round(self._round_frame(
                    3, wall_time=f'{DAY}T01:10:10Z', last='7799',
                    long_qty=3, long_today=3, long_historical=0,
                ))
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0]['quantity'], 3)
                self.assertEqual(sent[0]['native_offset'], 'CLOSETODAY')
            finally:
                session.close()

        # Path 2: Protective exit after unallocated reduce fill also caps at remaining 3 broker lots.
        sent.clear()
        with TemporaryDirectory() as tmp2:
            session = _make_session(Path(tmp2) / 'j2.sqlite')
            try:
                pos = _seed_today_pos(session, 'pos-p0-101-prot')
                pos['exit_target'] = 3
                session.command({'id': 'cmd-start-2', 'action': 'START'})
                session.apply_round(self._round_frame(
                    1, wall_time=f'{DAY}T01:15:00Z', last='7799',
                    long_qty=5, long_today=0, long_historical=5,
                ))
                self.assertEqual(len(sent), 1)
                eff_id = sent[0]['child_order_id']

                sent.clear()
                session.apply_round(self._round_frame(
                    2, wall_time=f'{DAY}T01:15:05Z', last='7770',
                    long_qty=3, long_today=3, long_historical=0,
                    native=[{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL',
                        'native_offset': 'CLOSE', 'child_order_id': eff_id,
                        'native_order_id': 'nat-101-2', 'native_trade_id': 'trd-101-2',
                        'quantity': 2, 'price': '7799', 'trading_day': DAY, 'fill_day': DAY,
                    }, {
                        'kind': 'ORDER', 'contract_id': CONTRACT, 'direction': 'SELL',
                        'native_offset': 'CLOSE', 'child_order_id': eff_id,
                        'native_order_id': 'nat-101-2', 'status': 'FILLED', 'filled_qty': 2,
                        'trading_day': DAY,
                    }],
                ))
                snap2 = session.snapshot()
                live_pos2 = snap2['symbols'][CONTRACT]['position']
                self.assertEqual(live_pos2['owned'], 3)
                self.assertEqual(live_pos2['fills'], [])
                self.assertEqual(len(live_pos2.get('unallocated_fills', ())), 1)
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0]['quantity'], 3)
                self.assertEqual(sent[0]['native_offset'], 'CLOSETODAY')
            finally:
                session.close()

if __name__ == '__main__':
    unittest.main()
