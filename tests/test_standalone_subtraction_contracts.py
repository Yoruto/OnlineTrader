"""Targeted regression tests for Stages 03-06 Standalone Subtraction contracts."""

from __future__ import annotations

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

    def test_runner_preview_external_stats_uses_per_contract_position_known(self) -> None:
        profile, _ = load_confirmed_baseline()
        contracts = [row['code'] for row in profile.to_settings()['symbols'][:2]]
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
                state['startup_recovery'] = {
                    contracts[0]: {'locked_by_boot': True},
                    contracts[1]: {'locked_by_boot': True},
                }
                # Account-wide positions incomplete because of an unconfigured contract,
                # while contracts[0] itself has position_known=True.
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
                self.assertEqual(state['symbols'][contracts[1]].get('external_open_count', 0), 0)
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

    def test_unproved_same_side_inventory_adopts_and_tops_up_at_entry_point_without_flattening(self) -> None:
        profile = self._single_contract_profile(
            order_volume=5, open_offset='30', stop_offset='20', profit_offset='60', max_daily_orders=2,
        )
        sent: list[dict] = []
        port = SimpleNamespace(send=lambda eff: sent.append(dict(eff)), cancel=lambda _eff: None)
        with TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / 'j.sqlite',
                account_key='DEV:topup-unproved',
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=port,
            )
            try:
                session.command({'id': 'cmd-start', 'action': 'START'})

                # Round 1: 2 unproved LONG lots, price NOT at entry point (7795 < 7800) -> CONVERGENCE_FLATTEN_PENDING.
                r1 = session.apply_round(self._round_frame(
                    1, wall_time=f'{DAY}T01:10:00Z', last='7795', day_low='7770', day_high='7798',
                    candle_id='bar-1', long_qty=2,
                ))
                self.assertEqual(r1['decisions'][0]['reason'], 'CONVERGENCE_FLATTEN_PENDING')
                self.assertEqual(sent, [])

                # Round 2: price IS at valid LONG entry point (7801 >= 7800, within cap) -> adopts 2 and buys 3!
                r2 = session.apply_round(self._round_frame(
                    2, wall_time=f'{DAY}T01:11:00Z', last='7801', day_low='7770', day_high='7802',
                    candle_id='bar-2', long_qty=2, long_today=1, long_historical=1,
                ))
                self.assertEqual(r2['decisions'][0]['reason'], 'NORMAL_ENTRY')
                self.assertEqual(len(sent), 1)
                open_child = sent[0]['child_order_id']
                self.assertEqual(session.snapshot()['orders'][open_child]['effect'], 'OPEN')
                self.assertEqual(sent[0]['direction'], 'BUY')
                self.assertEqual(sent[0]['quantity'], 3)
                pos = session.snapshot()['symbols'][CONTRACT]['position']
                self.assertEqual(pos['owned'], 2)
                self.assertEqual(pos['quantity'], 5)
                self.assertEqual(pos['today'], 1)
                self.assertEqual(pos['historical'], 1)
            finally:
                session.close()

        # Excess unproved same-side (7 lots) at valid entry point (wants 5) -> adopts 5 with 0 OPEN orders.
        sent_excess: list[dict] = []
        port_excess = SimpleNamespace(send=lambda eff: sent_excess.append(dict(eff)), cancel=lambda _eff: None)
        with TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / 'j2.sqlite',
                account_key='DEV:topup-unproved-excess',
                provider='OFFLINE',
                trading_day=DAY,
                profile=profile,
                port=port_excess,
            )
            try:
                session.command({'id': 'cmd-start', 'action': 'START'})
                r = session.apply_round(self._round_frame(
                    1, wall_time=f'{DAY}T01:11:00Z', last='7801', day_low='7770', day_high='7802',
                    candle_id='bar-1', long_qty=7, long_today=7, long_historical=0,
                ))
                self.assertEqual(r['decisions'][0]['reason'], 'NORMAL_ENTRY')
                self.assertEqual(sent_excess, [])
                pos = session.snapshot()['symbols'][CONTRACT]['position']
                self.assertEqual(pos['owned'], 5)
                self.assertEqual(pos['quantity'], 5)
                self.assertTrue(pos['entry_stopped'])
            finally:
                session.close()

    def test_unallocated_reduce_fill_keeps_owned_and_position_buckets_consistent(self) -> None:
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
                port = SimpleNamespace(send=lambda _e: None, cancel=lambda _e: None)
                ctrl = ExplicitOrderController(scope, journal, port)
                with journal.transaction():
                    eff_close = ctrl.new_order(state, pos, market, 'REDUCE', 2, '7799', 'CLOSE')
                    eff_today = ctrl.new_order(state, pos, market, 'REDUCE', 1, '7799', 'CLOSETODAY')
                    eff_over = ctrl.new_order(state, pos, market, 'REDUCE', 3, '7799', 'CLOSETODAY')
                    journal.save(state)
                ctrl.dispatch(state, [eff_close, eff_today, eff_over])

                # 1) SHFE offset mismatch: CLOSE (yesterday) fill on today-only position -> fallback reconciles buckets.
                close_trade = {
                    'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL', 'native_offset': 'CLOSE',
                    'child_order_id': eff_close['child_order_id'], 'native_order_id': 'nat-close-1',
                    'native_trade_id': 'trd-close-1', 'quantity': 2, 'price': '7799',
                    'trading_day': DAY, 'fill_day': DAY,
                }
                with journal.transaction():
                    ctrl.accept_native(state, [close_trade])
                    journal.save(state)
                buckets = ctrl.position_buckets(state, pos, CONTRACT)
                self.assertEqual(pos['owned'], 3)
                self.assertEqual(buckets, {'today': 3, 'historical': 0})
                self.assertEqual(sum(buckets.values()), pos['owned'])
                self.assertTrue(all(f['effect'] == 'REDUCE' for f in pos['fills']))

                # 2) Duplicate late delivery of same trade -> zero duplicate deduction.
                with journal.transaction():
                    ctrl.accept_native(state, [close_trade])
                    journal.save(state)
                self.assertEqual(pos['owned'], 3)
                self.assertEqual(ctrl.position_buckets(state, pos, CONTRACT), {'today': 3, 'historical': 0})

                # 3) Subsequent normal CLOSETODAY fill allocates cleanly via _allocate_reduce.
                with journal.transaction():
                    ctrl.accept_native(state, [{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL', 'native_offset': 'CLOSETODAY',
                        'child_order_id': eff_today['child_order_id'], 'native_order_id': 'nat-today-1',
                        'native_trade_id': 'trd-today-1', 'quantity': 1, 'price': '7799',
                        'trading_day': DAY, 'fill_day': DAY,
                    }])
                    journal.save(state)
                self.assertEqual(pos['owned'], 2)
                self.assertEqual(ctrl.position_buckets(state, pos, CONTRACT), {'today': 2, 'historical': 0})

                # 4) Over-quantity reduce fill (qty=3 > owned=2) clamps owned=0 AND keeps buckets=0.
                with journal.transaction():
                    ctrl.accept_native(state, [{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL', 'native_offset': 'CLOSETODAY',
                        'child_order_id': eff_over['child_order_id'], 'native_order_id': 'nat-over-1',
                        'native_trade_id': 'trd-over-1', 'quantity': 3, 'price': '7799',
                        'trading_day': DAY, 'fill_day': DAY,
                    }])
                    journal.save(state)
                self.assertEqual(pos['owned'], 0)
                self.assertEqual(ctrl.position_buckets(state, pos, CONTRACT), {'today': 0, 'historical': 0})

                # 5) SHFE split across today + historical buckets in a single fallback REDUCE fill.
                pos_split = {
                    'id': 'pos-p2-split', 'contract_id': CONTRACT, 'direction': 'LONG',
                    'quantity': 5, 'owned': 5, 'entry_filled': 5,
                    'legacy_owned': 2, 'legacy_historical_owned': 3,
                    'entry_notional': '39000', 'exit_target': 0,
                    'entry_stopped': True, 'preserve_open_on_stop': False,
                    'children': [], 'fills': [], 'open_day': DAY, 'theory': '7800', 'stop': '20', 'profit': '40',
                }
                state['symbols'][CONTRACT]['position'] = pos_split
                with journal.transaction():
                    eff_split = ctrl.new_order(state, pos_split, market, 'REDUCE', 4, '7799', 'CLOSETODAY')
                    journal.save(state)
                ctrl.dispatch(state, [eff_split])
                with journal.transaction():
                    ctrl.accept_native(state, [{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL', 'native_offset': 'CLOSETODAY',
                        'child_order_id': eff_split['child_order_id'], 'native_order_id': 'nat-split-1',
                        'native_trade_id': 'trd-split-1', 'quantity': 4, 'price': '7799',
                        'trading_day': DAY, 'fill_day': DAY,
                    }])
                    journal.save(state)
                self.assertEqual(pos_split['owned'], 1)
                self.assertEqual(ctrl.position_buckets(state, pos_split, CONTRACT), {'today': 0, 'historical': 1})
                self.assertTrue(all(f['effect'] == 'REDUCE' for f in pos_split['fills']))
            finally:
                journal.close()

    @staticmethod
    def _reduce_test_market(
        contract: str = CONTRACT,
        *,
        long_qty: int = 5,
        long_today: int | None = None,
        long_historical: int = 0,
        standalone_external_model: bool = True,
    ) -> dict:
        lt = long_qty if long_today is None else long_today
        return {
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
            'position_known': True,
            'standalone_external_model': standalone_external_model,
            'allow_protective_exit': True,
            'allow_new_order': True,
            'allow_cancel': True,
        }

    @staticmethod
    def _journal_native_trades(journal: Journal) -> list[dict]:
        rows = journal._db.execute('SELECT payload FROM native_trades ORDER BY rowid').fetchall()
        return [strict_loads(row[0]) for row in rows]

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
                    ctrl.accept_native(state, [{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL',
                        'native_offset': 'CLOSETODAY', 'child_order_id': eff['child_order_id'],
                        'native_order_id': 'nat-gt-1', 'native_trade_id': 'trd-gt-1',
                        'quantity': 2, 'price': '7799', 'trading_day': DAY, 'fill_day': DAY,
                    }])
                    journal.save(state)

                order = state['orders'][eff['child_order_id']]
                self.assertEqual(order['filled_qty'], 2)
                trades = self._journal_native_trades(journal)
                self.assertEqual(len(trades), 1)
                self.assertEqual(trades[0]['quantity'], 2)
                # Must NOT fabricate 4-lot synthetic fill or partially update owned.
                self.assertEqual(pos['fills'], [])
                self.assertEqual(pos['owned'], 5)
                self.assertEqual(ctrl.position_buckets(state, pos, CONTRACT), {'today': 7, 'historical': 0})
                self.assertTrue(pos.get('reduce_reconciliation_required'))

                # Invalidated buckets must NOT drive automatic REDUCE orders (standalone or strict).
                for standalone_mode in (True, False):
                    m_check = self._reduce_test_market(
                        CONTRACT, long_qty=3, standalone_external_model=standalone_mode,
                    )
                    routes, reason = ctrl._reduction_routes_with_reason(state, pos, m_check, 3)
                    self.assertEqual(routes, [])
                    self.assertEqual(reason, 'POSITION_BUCKETS_INCONSISTENT')
                    self.assertFalse(ctrl.proves_position(state, pos, m_check, for_effect='REDUCE'))
                    with journal.transaction():
                        planned = ctrl.plan(state, state['symbols'][CONTRACT], m_check, 100.0)
                        journal.save(state)
                    self.assertEqual(planned, [])

                # Healthy sibling contract remains completely unaffected.
                with journal.transaction():
                    other_planned = ctrl.plan(state, state['symbols'][other_contract], other_market, 100.0)
                    journal.save(state)
                self.assertEqual(len(other_planned), 1)
                self.assertEqual(other_planned[0]['contract_id'], other_contract)
                self.assertEqual(other_planned[0]['quantity'], 2)
            finally:
                journal.close()

    def test_unallocated_reduce_buckets_less_than_owned_no_partial_update(self) -> None:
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
                    ctrl.accept_native(state, [{
                        'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL',
                        'native_offset': 'CLOSETODAY', 'child_order_id': eff['child_order_id'],
                        'native_order_id': 'nat-lt-1', 'native_trade_id': 'trd-lt-1',
                        'quantity': 1, 'price': '7799', 'trading_day': DAY, 'fill_day': DAY,
                    }])
                    journal.save(state)

                order = state['orders'][eff['child_order_id']]
                self.assertEqual(order['filled_qty'], 1)
                trades = self._journal_native_trades(journal)
                self.assertEqual(len(trades), 1)
                self.assertEqual(trades[0]['quantity'], 1)
                # No half-completed update: owned stays 5 and fills stays untouched.
                self.assertEqual(pos['owned'], 5)
                self.assertEqual(pos['fills'], [])
                self.assertEqual(ctrl.position_buckets(state, pos, CONTRACT), {'today': 3, 'historical': 0})
                self.assertTrue(pos.get('reduce_reconciliation_required'))

                routes, reason = ctrl._reduction_routes_with_reason(state, pos, market, 4)
                self.assertEqual(routes, [])
                self.assertEqual(reason, 'POSITION_BUCKETS_INCONSISTENT')
                with journal.transaction():
                    planned = ctrl.plan(state, state['symbols'][CONTRACT], market, 100.0)
                    journal.save(state)
                self.assertEqual(planned, [])
            finally:
                journal.close()

    def test_unallocated_reduce_position_buckets_error_is_atomic_and_blocks_auto_close(self) -> None:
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
                        ctrl.accept_native(state, [{
                            'kind': 'TRADE', 'contract_id': CONTRACT, 'direction': 'SELL',
                            'native_offset': 'CLOSETODAY', 'child_order_id': eff['child_order_id'],
                            'native_order_id': 'nat-err-1', 'native_trade_id': 'trd-err-1',
                            'quantity': 2, 'price': '7799', 'trading_day': DAY, 'fill_day': DAY,
                        }])
                        journal.save(state)

                order = state['orders'][eff['child_order_id']]
                self.assertEqual(order['filled_qty'], 2)
                trades = self._journal_native_trades(journal)
                self.assertEqual(len(trades), 1)
                self.assertEqual(trades[0]['quantity'], 2)
                self.assertEqual(pos['owned'], 5)
                self.assertEqual(pos['fills'], [])
                self.assertTrue(pos.get('reduce_reconciliation_required'))

                routes, reason = ctrl._reduction_routes_with_reason(state, pos, market, 3)
                self.assertEqual(routes, [])
                self.assertEqual(reason, 'POSITION_BUCKETS_INCONSISTENT')
                with journal.transaction():
                    planned = ctrl.plan(state, state['symbols'][CONTRACT], market, 100.0)
                    journal.save(state)
                self.assertEqual(planned, [])
            finally:
                journal.close()

    def test_unallocated_reduce_offset_mismatch_reconciles_exact_fill_qty_and_combined_exchange(self) -> None:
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
        market = self._reduce_test_market(CONTRACT, long_qty=5)
        comb_market = self._reduce_test_market(combined_contract, long_qty=5)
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

                self.assertEqual(pos['owned'], 3)
                self.assertEqual(ctrl.position_buckets(state, pos, CONTRACT), {'today': 3, 'historical': 0})
                self.assertEqual(sum(f['quantity'] for f in pos['fills']), 2)
                self.assertFalse(pos.get('reduce_reconciliation_required'))

                self.assertEqual(comb_pos['owned'], 3)
                self.assertEqual(
                    ctrl.position_buckets(state, comb_pos, combined_contract),
                    {'today': 3, 'historical': 0},
                )
                self.assertEqual(sum(f['quantity'] for f in comb_pos['fills']), 2)
                self.assertEqual(comb_pos['fills'][0]['offset_kind'], 'CLOSE')
                self.assertFalse(comb_pos.get('reduce_reconciliation_required'))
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
                self.assertEqual(len(pos['fills']), 1)
                self.assertEqual(sum(f['quantity'] for f in pos['fills']), 2)
                self.assertEqual(ctrl.position_buckets(state, pos, CONTRACT), {'today': 3, 'historical': 0})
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
                # Position owned clamps at 0 (never negative) and allocates at most owned=2 (not extra 1).
                self.assertEqual(pos['owned'], 0)
                self.assertEqual(sum(f['quantity'] for f in pos['fills']), 2)
                self.assertEqual(ctrl.position_buckets(state, pos, CONTRACT), {'today': 0, 'historical': 0})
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


if __name__ == '__main__':
    unittest.main()
