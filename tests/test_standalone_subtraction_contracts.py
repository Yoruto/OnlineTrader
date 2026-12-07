"""Targeted regression tests for Stages 03-06 Standalone Subtraction contracts."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.dsv_runtime.controller import ExplicitOrderController
from online_trader.dsv_runtime.market_health import evaluate_market_health
from online_trader.dsv_runtime.market_permissions import evaluate_market_permissions
from online_trader.dsv_runtime.order_risk import execution_resolved, locally_ttl_expired, order_risk
from online_trader.dsv_runtime.runner import DsvSession, initial_state
from online_trader.dsv_runtime.sdk_market_snapshot import quote_age_quality
from online_trader.dsv_storage.journal import Journal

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


if __name__ == '__main__':
    unittest.main()
