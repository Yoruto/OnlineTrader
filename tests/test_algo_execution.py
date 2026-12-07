"""Unit and runtime integration tests for optional algorithmic execution (Phase 0-2)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.configuration.dsv import DsvProfile
from online_trader.dsv_core.price_rules import strategy_price
from online_trader.dsv_runtime.controller import ExplicitOrderController
from online_trader.dsv_runtime.runner import DsvSession, initial_state
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_storage.journal import Journal
from online_trader.errors import TraderError
from online_trader.execution.algorithm_loader import (
    AlgorithmExecutionSupervisor,
    load_optional_algorithm_engine,
)
from online_trader.execution.algorithm_metrics import AlgorithmExecutionMetricsTracker
from online_trader.execution.algorithm_port import (
    ALGORITHM_API_VERSION,
    ALGO_EXECUTION_CONFIG_FILENAME,
    AlgorithmContractOverride,
    AlgorithmExecutionConfig,
    ExecutionProposal,
    ExecutionSnapshot,
    ResolvedContractAlgorithmConfig,
    TickObservation,
    load_algo_execution_config,
    parse_algo_execution_section,
    save_algo_execution_config,
    validate_execution_proposal,
)


CODE = 'SHFE.ag2701'
DAY = '2026-11-30'
WALL = DAY + 'T01:05:00Z'
WALL_TS = datetime.fromisoformat(WALL).timestamp()


def _load_real_engine():
    result = load_optional_algorithm_engine(enabled=True)
    assert result.status == 'READY' and result.engine is not None, result
    return result.engine


def _make_snapshot(**overrides) -> ExecutionSnapshot:
    cfg = overrides.pop(
        'config',
        ResolvedContractAlgorithmConfig(
            enabled=True,
            algorithm='DIRECT',
            adaptive_enabled=True,
            aggressive_offset_ticks=3,
            max_child_qty=None,
            deadline_seconds=None,
            min_reprice_interval_ms=1_000,
            price_velocity_window_ms=3_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=3_000,
            twap_duration_seconds=120,
            twap_slices=4,
            twap_min_slice_qty=1,
            source='GLOBAL',
        ),
    )
    base = dict(
        target_id='target-1',
        target_revision=1,
        contract_id=CODE,
        direction='BUY',
        effect='OPEN',
        execution_category='ORDINARY_OPEN',
        target_qty=10,
        confirmed_qty=0,
        pending_qty=0,
        needed_qty=10,
        uncertain_qty=0,
        has_cancel_pending=False,
        active_orders=(),
        tick_size='1',
        bid1='5000',
        ask1='5001',
        last='5001',
        lower_limit='4500',
        upper_limit='5500',
        quote_fresh=True,
        quote_revision='rev-1',
        continuous_matching=True,
        allow_new_order=True,
        theory_price='5000',
        strategy_price_cap='5010',
        plan_initial_remaining_qty=10,
        plan_started_mono_ns=1_000_000_000,
        now_mono_ns=1_000_000_000,
        min_order_qty=1,
        max_order_qty=100,
        config=cfg,
        active_elapsed_ms=0,
        recent_ticks=(),
        trading_day=DAY,
        session_id='DAY',
    )
    base.update(overrides)
    return ExecutionSnapshot(**base)


class _DummyPort:
    def send(self, effect):
        return {'send_state': 'SENT'}

    def cancel(self, effect):
        return {'cancel_status': 'CALL_RETURNED'}


class AlgoOptionalityAndConfigTests(unittest.TestCase):
    def test_disabled_loader_never_imports_optional_package(self):
        saved = {
            name: sys.modules.pop(name)
            for name in list(sys.modules)
            if name == 'online_trader_algo_execution' or name.startswith('online_trader_algo_execution.')
        }
        try:
            res = load_optional_algorithm_engine(enabled=False)
            self.assertEqual(res.status, 'DISABLED')
            self.assertEqual(res.reason_code, 'ALGO_DISABLED')
            self.assertIsNone(res.engine)
            self.assertNotIn('online_trader_algo_execution', sys.modules)
        finally:
            sys.modules.update(saved)

    def test_missing_package_fails_closed_to_native_without_exception(self):
        saved = {
            name: sys.modules.pop(name)
            for name in list(sys.modules)
            if name == 'online_trader_algo_execution' or name.startswith('online_trader_algo_execution.')
        }
        saved_path = list(sys.path)
        sys.path[:] = [p for p in sys.path if 'algo_execution' not in p]
        try:
            with patch.dict(os.environ, {'ONLINE_TRADER_DISABLE_DEV_ALGO_DISCOVERY': '1'}):
                res = load_optional_algorithm_engine(enabled=True)
            self.assertEqual(res.status, 'MISSING')
            self.assertEqual(res.reason_code, 'ALGO_PACKAGE_NOT_INSTALLED')
            self.assertIsNone(res.engine)

            sup = AlgorithmExecutionSupervisor(AlgorithmExecutionConfig(enabled=True), load_result=res)
            self.assertFalse(sup.active)
            summary = sup.status_summary()
            self.assertEqual(summary['load_status'], 'MISSING')
            self.assertEqual(summary['reason_code'], 'ALGO_PACKAGE_NOT_INSTALLED')
        finally:
            sys.path[:] = saved_path
            sys.modules.update(saved)

    def test_incompatible_api_and_init_error_are_isolated(self):
        bad_api_mod = SimpleNamespace(API_VERSION=999, PACKAGE_VERSION='9.0.0', create_engine=lambda: None)
        with patch('importlib.import_module', return_value=bad_api_mod):
            res = load_optional_algorithm_engine(enabled=True, allow_dev_src=False)
        self.assertEqual(res.status, 'INCOMPATIBLE')
        self.assertEqual(res.reason_code, 'ALGO_API_VERSION_MISMATCH')

        def _boom():
            raise RuntimeError('init exploded')

        bad_init_mod = SimpleNamespace(
            API_VERSION=ALGORITHM_API_VERSION,
            PACKAGE_VERSION='0.2.0',
            create_engine=_boom,
        )
        with patch('importlib.import_module', return_value=bad_init_mod):
            res2 = load_optional_algorithm_engine(enabled=True, allow_dev_src=False)
        self.assertEqual(res2.status, 'LOAD_ERROR')
        self.assertEqual(res2.reason_code, 'ALGO_INIT_FAILED')

    def test_config_roundtrip_and_contract_override_precedence(self):
        cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='TWAP',
            adaptive_enabled=True,
            aggressive_offset_ticks=3,
            max_child_qty=5,
            twap_duration_seconds=180,
            twap_slices=6,
            contracts={
                CODE: AlgorithmContractOverride(
                    algorithm='DIRECT',
                    aggressive_offset_ticks=2,
                    adaptive_enabled=False,
                ),
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = save_algo_execution_config(tmp, cfg)
            self.assertEqual(path.name, ALGO_EXECUTION_CONFIG_FILENAME)
            loaded, meta = load_algo_execution_config(tmp)
        self.assertEqual(meta['status'], 'LOADED')
        self.assertEqual(meta['source'], 'STANDALONE_FILE')

        resolved_override = loaded.resolve_for_contract(CODE)
        self.assertEqual(resolved_override.source, 'CONTRACT_OVERRIDE')
        self.assertTrue(resolved_override.enabled)
        self.assertEqual(resolved_override.algorithm, 'DIRECT')
        self.assertFalse(resolved_override.adaptive_enabled)
        self.assertEqual(resolved_override.aggressive_offset_ticks, 2)
        self.assertEqual(resolved_override.max_child_qty, 5)

        resolved_global = loaded.resolve_for_contract('DCE.p2701')
        self.assertEqual(resolved_global.source, 'GLOBAL')
        self.assertEqual(resolved_global.algorithm, 'TWAP')
        self.assertTrue(resolved_global.adaptive_enabled)
        self.assertEqual(resolved_global.aggressive_offset_ticks, 3)

    def test_reserved_unimplemented_vwap_pov_and_invalid_config_fail_closed(self):
        for reserved in ('VWAP', 'POV'):
            with self.assertRaises(ValueError):
                parse_algo_execution_section({'enabled': True, 'algorithm': reserved})
            cfg, meta = load_algo_execution_config(embedded_section={'enabled': True, 'algorithm': reserved})
            self.assertFalse(cfg.enabled)
            self.assertEqual(meta['status'], 'INVALID_DISABLED')
            self.assertEqual(meta['reason_code'], 'ALGO_CONFIG_INVALID')

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ALGO_EXECUTION_CONFIG_FILENAME).write_text(
                json.dumps({'schema_version': 'UNKNOWN/9', 'algo_execution': {'enabled': True}}),
                encoding='utf-8',
            )
            cfg, meta = load_algo_execution_config(tmp)
            self.assertFalse(cfg.enabled)
            self.assertEqual(meta['status'], 'INVALID_DISABLED')

    def test_pyinstaller_spec_excludes_optional_algo_by_default(self):
        spec_text = (Path(__file__).resolve().parents[1] / 'release' / 'OnlineTrader.spec').read_text(encoding='utf-8')
        self.assertIn('ONLINE_TRADER_INCLUDE_ALGO_EXECUTION', spec_text)
        self.assertIn("excludes=optional_excludes", spec_text)
        self.assertIn("'online_trader_algo_execution'", spec_text)


class AdaptivePricingAndValidationTests(unittest.TestCase):
    def setUp(self):
        self.engine = _load_real_engine()

    def test_adaptive_tiers_across_tick_sizes_and_directions(self):
        # PATIENT on BUY with tick_size=0.2 -> bid1
        snap_patient = _make_snapshot(
            direction='BUY', tick_size='0.2', bid1='3000.2', ask1='3000.6', last='3000.4',
            lower_limit='2800.0', upper_limit='3200.0', strategy_price_cap='3010.0',
        )
        prop = self.engine.propose(snap_patient)
        val = validate_execution_proposal(snap_patient, prop)
        self.assertTrue(val.accepted)
        self.assertEqual(val.urgency, 'PATIENT')
        self.assertEqual(val.price_intent, 'PASSIVE')
        self.assertEqual(val.limit_price, '3000.2')

        # NORMAL after patience timeout -> opponent ask1
        snap_normal = _make_snapshot(
            direction='BUY', tick_size='0.2', bid1='3000.2', ask1='3000.6', last='3000.4',
            lower_limit='2800.0', upper_limit='3200.0', strategy_price_cap='3010.0',
            now_mono_ns=5_000_000_000,
        )
        val_normal = validate_execution_proposal(snap_normal, self.engine.propose(snap_normal))
        self.assertTrue(val_normal.accepted)
        self.assertEqual(val_normal.urgency, 'NORMAL')
        self.assertEqual(val_normal.price_intent, 'ACTIVE')
        self.assertEqual(val_normal.limit_price, '3000.6')

        # AGGRESSIVE on velocity escalation (default N=3 * tick 0.2 = +0.6 -> 3001.2)
        recent = (
            TickObservation(mono_ns=1_000_000_000, last='3000.0', bid1='2999.8', ask1='3000.0'),
            TickObservation(mono_ns=2_000_000_000, last='3000.6', bid1='3000.4', ask1='3000.6'),
        )
        snap_aggr = _make_snapshot(
            direction='BUY', tick_size='0.2', bid1='3000.4', ask1='3000.6', last='3000.6',
            lower_limit='2800.0', upper_limit='3200.0', strategy_price_cap='3010.0',
            now_mono_ns=2_000_000_000, recent_ticks=recent,
        )
        val_aggr = validate_execution_proposal(snap_aggr, self.engine.propose(snap_aggr))
        self.assertTrue(val_aggr.accepted)
        self.assertEqual(val_aggr.urgency, 'AGGRESSIVE')
        self.assertEqual(val_aggr.price_intent, 'AGGRESSIVE')
        self.assertEqual(val_aggr.limit_price, '3001.2')

        # SELL AGGRESSIVE with tick_size=5 -> bid1 - 3*5 = 4985
        recent_sell = (
            TickObservation(mono_ns=1_000_000_000, last='5015', bid1='5015', ask1='5020'),
            TickObservation(mono_ns=2_000_000_000, last='5000', bid1='5000', ask1='5005'),
        )
        snap_sell = _make_snapshot(
            direction='SELL', tick_size='5', bid1='5000', ask1='5005', last='5000',
            lower_limit='4500', upper_limit='5500', strategy_price_cap='4980',
            now_mono_ns=2_000_000_000, recent_ticks=recent_sell,
        )
        val_sell = validate_execution_proposal(snap_sell, self.engine.propose(snap_sell))
        self.assertTrue(val_sell.accepted)
        self.assertEqual(val_sell.urgency, 'AGGRESSIVE')
        self.assertEqual(val_sell.limit_price, '4985')

    def test_aggressive_zero_offset_and_strategy_price_cap_clamp(self):
        cfg_zero = ResolvedContractAlgorithmConfig(
            enabled=True, algorithm='DIRECT', adaptive_enabled=True, aggressive_offset_ticks=0,
            max_child_qty=None, deadline_seconds=10, min_reprice_interval_ms=0,
            price_velocity_window_ms=3000, velocity_aggressive_ticks=2, patience_timeout_ms=3000,
            twap_duration_seconds=120, twap_slices=4, twap_min_slice_qty=1, source='GLOBAL',
        )
        snap_zero = _make_snapshot(config=cfg_zero, now_mono_ns=10_000_000_000)
        val_zero = validate_execution_proposal(snap_zero, self.engine.propose(snap_zero))
        self.assertTrue(val_zero.accepted)
        self.assertEqual(val_zero.urgency, 'AGGRESSIVE')
        self.assertEqual(val_zero.price_intent, 'ACTIVE')
        self.assertEqual(val_zero.limit_price, '5001')

        # Strategy cap strictly blocks aggressive 3-tick chase from exceeding cap
        cfg_3 = ResolvedContractAlgorithmConfig(
            enabled=True, algorithm='DIRECT', adaptive_enabled=True, aggressive_offset_ticks=3,
            max_child_qty=None, deadline_seconds=10, min_reprice_interval_ms=0,
            price_velocity_window_ms=3000, velocity_aggressive_ticks=2, patience_timeout_ms=3000,
            twap_duration_seconds=120, twap_slices=4, twap_min_slice_qty=1, source='GLOBAL',
        )
        snap_capped = _make_snapshot(
            config=cfg_3, ask1='5005', bid1='5004', last='5005',
            strategy_price_cap='5006', now_mono_ns=10_000_000_000,
        )
        val_capped = validate_execution_proposal(snap_capped, self.engine.propose(snap_capped))
        self.assertTrue(val_capped.accepted)
        self.assertEqual(val_capped.limit_price, '5006')

    def test_invalid_tick_size_is_rejected_and_never_guesses_one(self):
        for bad_tick in (None, '0', '-1', 'NaN', 'abc'):
            snap = _make_snapshot(tick_size=bad_tick)
            prop = self.engine.propose(snap)
            val = validate_execution_proposal(snap, prop)
            self.assertFalse(val.accepted, f'tick_size={bad_tick!r} must be rejected')
            self.assertEqual(val.reason_code, 'ADAPTIVE_TICK_OR_LIMIT_INVALID')

    def test_core_validator_enforces_safety_invariants(self):
        good = ExecutionProposal(
            cumulative_release_qty=10, candidate_limit_price='5001',
            urgency='NORMAL', algorithm='DIRECT', reason_code='OK', plan_revision=1,
        )
        for cat in ('PROTECTIVE_EXIT', 'SCHEDULED_CLOSE', 'GAP_EXIT', 'MANUAL_CLOSE', 'CONVERGENCE'):
            res = validate_execution_proposal(_make_snapshot(execution_category=cat), good)
            self.assertFalse(res.accepted)
            self.assertEqual(res.reason_code, 'EXECUTION_CATEGORY_DISALLOWED')

        self.assertEqual(
            validate_execution_proposal(_make_snapshot(target_revision=2), good).reason_code,
            'PLAN_REVISION_MISMATCH',
        )
        self.assertEqual(
            validate_execution_proposal(_make_snapshot(uncertain_qty=3), good).reason_code,
            'PENDING_RECONCILIATION_ACTIVE',
        )
        self.assertEqual(
            validate_execution_proposal(_make_snapshot(has_cancel_pending=True), good).reason_code,
            'PENDING_RECONCILIATION_ACTIVE',
        )
        self.assertEqual(
            validate_execution_proposal(_make_snapshot(quote_fresh=False), good).reason_code,
            'MARKET_OR_PERMISSION_BLOCKED',
        )
        bad_vwap = ExecutionProposal(
            cumulative_release_qty=0, candidate_limit_price=None,
            urgency='NORMAL', algorithm='VWAP', reason_code='ALGO_SCHEDULE_NOT_IMPLEMENTED_VWAP',
            plan_revision=1,
        )
        res_vwap = validate_execution_proposal(_make_snapshot(), bad_vwap)
        self.assertFalse(res_vwap.accepted)
        self.assertEqual(res_vwap.reason_code, 'ALGO_SCHEDULE_NOT_IMPLEMENTED_VWAP')

        # Legitimate TWAP schedule wait (delta_allowed == 0 and candidate_limit_price is None) is accepted
        wait_prop = ExecutionProposal(
            cumulative_release_qty=2, candidate_limit_price=None,
            urgency='NORMAL', algorithm='TWAP', reason_code='TWAP_WAIT', plan_revision=1,
        )
        snap_committed = _make_snapshot(plan_initial_remaining_qty=10, needed_qty=8)
        res_wait = validate_execution_proposal(snap_committed, wait_prop)
        self.assertTrue(res_wait.accepted)
        self.assertIsNone(res_wait.limit_price)
        self.assertEqual(res_wait.release_qty, 0)

    def test_adaptive_velocity_does_not_use_stale_sample_after_feed_gap(self):
        # Feed gap of 10s (t=0s: 5000 -> t=10s: 5003) with 3s window must NOT trigger
        # short-window velocity AGGRESSIVE, because only 1 sample falls inside [7s, 10s].
        stale_ticks = (
            TickObservation(mono_ns=0, last='5000', bid1='4999', ask1='5000'),
            TickObservation(mono_ns=10_000_000_000, last='5003', bid1='5002', ask1='5003'),
        )
        snap_after_gap = _make_snapshot(
            plan_started_mono_ns=10_000_000_000,
            now_mono_ns=10_000_000_000,
            bid1='5002', ask1='5003', last='5003',
            recent_ticks=stale_ticks,
        )
        prop_after_gap = self.engine.propose(snap_after_gap)
        self.assertEqual(prop_after_gap.urgency, 'PATIENT')
        self.assertNotIn('ADAPTIVE_VELOCITY_AGGRESSIVE', prop_after_gap.reason_code)

        # Once a second fresh sample arrives within the 3s window (t=10s -> t=11s, +3 ticks),
        # true short-window adverse velocity triggers AGGRESSIVE.
        fresh_ticks = stale_ticks + (
            TickObservation(mono_ns=11_000_000_000, last='5006', bid1='5005', ask1='5006'),
        )
        snap_fresh = _make_snapshot(
            plan_started_mono_ns=10_000_000_000,
            now_mono_ns=11_000_000_000,
            bid1='5005', ask1='5006', last='5006',
            recent_ticks=fresh_ticks,
        )
        prop_fresh = self.engine.propose(snap_fresh)
        self.assertEqual(prop_fresh.urgency, 'AGGRESSIVE')
        self.assertIn('ADAPTIVE_VELOCITY_AGGRESSIVE', prop_fresh.reason_code)

    def test_legacy_aggr1_close_rule_remains_1_tick(self):
        self.assertEqual(
            strategy_price(
                'BUY', 'AGGR1',
                opponent=Decimal('5002'), tick=Decimal('2'),
                limit=Decimal('5500'), reference=Decimal('5000'),
            ),
            Decimal('5004'),
        )
        self.assertEqual(
            strategy_price(
                'SELL', 'AGGR1',
                opponent=Decimal('5000'), tick=Decimal('2'),
                limit=Decimal('4500'), reference=Decimal('5002'),
            ),
            Decimal('4998'),
        )


class TwapScheduleTests(unittest.TestCase):
    def test_twap_release_progression_and_pause_resume(self):
        engine = _load_real_engine()
        cfg = ResolvedContractAlgorithmConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=False, aggressive_offset_ticks=3,
            max_child_qty=None, deadline_seconds=None, min_reprice_interval_ms=0,
            price_velocity_window_ms=3000, velocity_aggressive_ticks=2, patience_timeout_ms=3000,
            twap_duration_seconds=120, twap_slices=4, twap_min_slice_qty=1, source='GLOBAL',
        )
        # 10 lots / 4 slices across full 120s span -> t=0s:2, t=40s:5, t=80s:7, t=120s:10
        expected = [
            (0, 2),
            (39_999, 2),
            (40_000, 5),
            (79_999, 5),
            (80_000, 7),
            (119_999, 7),
            (120_000, 10),
        ]
        for elapsed_ms, want in expected:
            snap = _make_snapshot(config=cfg, plan_initial_remaining_qty=10, needed_qty=10, active_elapsed_ms=elapsed_ms)
            prop = engine.propose(snap)
            self.assertEqual(prop.cumulative_release_qty, want, f'elapsed_ms={elapsed_ms}')
        self.assertIn('TWAP_FINAL_TAIL', engine.propose(
            _make_snapshot(config=cfg, plan_initial_remaining_qty=10, needed_qty=10, active_elapsed_ms=120_000)
        ).reason_code)

        # Supervisor active_elapsed_ms pauses when can_advance=False and caps jump on resume
        sup = AlgorithmExecutionSupervisor(AlgorithmExecutionConfig(enabled=True, algorithm='TWAP'), engine=engine)
        sup.ensure_plan_tracking('t-1', 1, now_mono_ns=0, initial_remaining_qty=10)
        e1 = sup.advance_active_elapsed_ms('t-1', 1, now_mono_ns=1_000_000_000, can_advance=True, max_step_ms=5_000)
        self.assertEqual(e1, 1_000)
        # Market closed for 10 minutes
        e2 = sup.advance_active_elapsed_ms('t-1', 1, now_mono_ns=601_000_000_000, can_advance=False, max_step_ms=5_000)
        self.assertEqual(e2, 1_000)
        # Resume 1 second later -> advances by 1_000ms only, not 600_000ms
        e3 = sup.advance_active_elapsed_ms('t-1', 1, now_mono_ns=602_000_000_000, can_advance=True, max_step_ms=5_000)
        self.assertEqual(e3, 2_000)

    def test_twap_respects_exchange_min_order_qty(self):
        engine = _load_real_engine()
        cfg = ResolvedContractAlgorithmConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=False, aggressive_offset_ticks=3,
            max_child_qty=None, deadline_seconds=None, min_reprice_interval_ms=0,
            price_velocity_window_ms=3000, velocity_aggressive_ticks=2, patience_timeout_ms=3000,
            twap_duration_seconds=120, twap_slices=4, twap_min_slice_qty=1, source='GLOBAL',
        )
        # Exchange min_order_qty=5 with total=10 -> collapses 4 slices into 2 valid 5-lot slices
        snap0 = _make_snapshot(
            config=cfg, plan_initial_remaining_qty=10, needed_qty=10,
            min_order_qty=5, active_elapsed_ms=0,
        )
        prop0 = engine.propose(snap0)
        val0 = validate_execution_proposal(snap0, prop0)
        self.assertTrue(val0.accepted)
        self.assertEqual(prop0.cumulative_release_qty, 5)
        self.assertEqual(val0.release_qty, 5)

        snap_end = _make_snapshot(
            config=cfg, plan_initial_remaining_qty=10, needed_qty=5,
            min_order_qty=5, active_elapsed_ms=120_000,
        )
        prop_end = engine.propose(snap_end)
        val_end = validate_execution_proposal(snap_end, prop_end)
        self.assertTrue(val_end.accepted)
        self.assertEqual(prop_end.cumulative_release_qty, 10)
        self.assertEqual(val_end.release_qty, 5)


class AlgoControllerAndRuntimeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.scope = {'account_key': 'DEV:algo-test', 'provider': 'OFFLINE', 'trading_day': DAY}
        self.state = initial_state(DAY, [CODE])
        self.state['running'] = True
        self.state['monotonic_ms'] = 1000
        self.journal = Journal(Path(self.tmp.name) / 'journal.sqlite', self.scope, self.state)
        self.addCleanup(self.journal.close)
        self.row = self.state['symbols'][CODE]
        self.row['position'] = {
            'id': 'pos-1', 'target_id': 'target-pos-1', 'target_revision': 1,
            'contract_id': CODE, 'direction': 'LONG',
            'quantity': 4, 'owned': 0, 'entry_filled': 0, 'entry_notional': '0',
            'entry_slip_checked': False, 'entry_stopped': False, 'children': [],
            'exit_target': None, 'exit_revision': 0, 'mode': 'PASSIVE', 'cap': '5010',
            'context_at': '0', 'theory': '5000', 'stop': '20', 'profit': '100',
            'peak': '0', 'protected': False, 'half_stage': 0,
            'submitted_at': str(datetime.fromisoformat(WALL).timestamp()),
            'entry_kind': 'NORMAL_ENTRY', 'open_day': DAY, 'fills': [],
        }
        self.market = {
            'contract_id': CODE, 'long_qty': 0, 'short_qty': 0,
            'long_today': 0, 'long_hist': 0, 'short_today': 0, 'short_hist': 0,
            'allow_new_entry': True, 'allow_new_order': True, 'allow_cancel': True,
            'min_order_qty': 1, 'max_order_qty': 100,
            'market_permission': {'continuous_matching': True},
            'quote_observation': {'age_quality': 'VALID'},
            'tick': {
                'last': '5001', 'bid1': '5000', 'ask1': '5001',
                'tick_size': '1', 'lower_limit': '4500', 'upper_limit': '5500',
                'native_time': WALL, 'native_quote_stamp': '2026-11-30 09:05:00.000000',
            },
        }

    def test_twap_controller_slices_wait_and_metrics_completion(self):
        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=True,
            aggressive_offset_ticks=3, twap_duration_seconds=120, twap_slices=4,
            min_reprice_interval_ms=2_000,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        # Slice 1 at t=1s: releases 1 lot at passive bid1='5000'
        effects = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(effects), 1)
        self.assertEqual(effects[0]['quantity'], 1)
        self.assertEqual(effects[0]['limit_price'], '5000')
        self.assertEqual(effects[0]['price_intent'], 'PASSIVE')
        self.assertTrue(self.row['position']['algo_execution_active'])

        # Simulate child 1 filled at 5000
        cid1 = effects[0]['child_order_id']
        order1 = self.state['orders'][cid1]
        order1.update(send_state='SENT', broker_state='FILLED', filled_qty=1)
        self.row['position'].update(
            owned=1,
            entry_filled=1,
            entry_notional='5000',
            fills=[{
                'contract_id': CODE, 'direction': 'LONG', 'trade_key': ('trade', '1'),
                'trading_day': DAY, 'effect': 'OPEN', 'quantity': 1, 'event_seq': 1,
            }],
        )
        self.market['long_qty'] = 1
        self.market['long_today'] = 1

        # Still inside slice 1 at t=2s -> must wait (ALGO_SCHEDULE_WAIT)
        self.state['monotonic_ms'] = 2_000
        effects2 = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(effects2, [])
        self.assertEqual(self.row['position']['execution_reason'], 'ALGO_SCHEDULE_WAIT')

        # Protective exit triggers (target_revision bumps from 1 -> 2):
        # algorithm is bypassed and prior ACTIVE plan is finalized cleanly in metrics
        self.row['position']['exit_target'] = 0
        self.row['position']['target_revision'] = 2
        self.state['monotonic_ms'] = 3_000
        ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertFalse(self.row['position']['algo_execution_active'])
        plan_rec = sup.metrics.get('target-pos-1', 1)
        self.assertIsNotNone(plan_rec)
        self.assertEqual(plan_rec.status, 'STOPPED_PARTIAL')
        self.assertEqual(plan_rec.filled_qty, 1)
        self.assertEqual(plan_rec.to_summary_dict()['unfilled_qty'], 3)
        self.assertEqual(plan_rec.to_summary_dict()['slippage_ticks'], '0')

    def test_unknown_and_cancel_pending_do_not_duplicate_or_clear_algo_active(self):
        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='DIRECT', adaptive_enabled=True, min_reprice_interval_ms=0,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        eff = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(eff), 1)
        cid = eff[0]['child_order_id']
        self.state['orders'][cid]['send_state'] = 'UNKNOWN'

        # While UNKNOWN, controller must not send another child, must not inflate
        # rejected_proposal_count, and must keep algo_execution_active intact.
        self.state['monotonic_ms'] = 2_000
        eff2 = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(eff2, [])
        self.assertTrue(self.row['position']['algo_execution_active'])
        self.assertEqual(sup.metrics.get('target-pos-1', 1).rejected_proposal_count, 0)

    def test_engine_runtime_exception_isolates_plan_and_falls_back(self):
        class _ExplodingEngine:
            api_version = ALGORITHM_API_VERSION
            package_version = '0.2.0'

            def propose(self, snapshot):
                raise RuntimeError('algo crashed')

        cfg = AlgorithmExecutionConfig(enabled=True, algorithm='DIRECT', adaptive_enabled=True)
        sup = AlgorithmExecutionSupervisor(cfg, engine=_ExplodingEngine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        effects = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        # Fault is isolated and native controller still handles execution
        self.assertEqual(len(effects), 1)
        self.assertEqual(sup.is_plan_faulted('target-pos-1', 1), 'RuntimeError: algo crashed')
        self.assertFalse(self.row['position']['algo_execution_active'])
        self.assertEqual(sup.metrics.get('target-pos-1', 1).status, 'FAULTED')

    def test_malformed_proposal_and_metrics_error_are_fully_isolated(self):
        class _MalformedProposalEngine:
            api_version = ALGORITHM_API_VERSION
            package_version = '0.2.0'

            def propose(self, snapshot):
                if snapshot.contract_id == CODE:
                    return ExecutionProposal(
                        cumulative_release_qty=0,
                        candidate_limit_price=None,
                        urgency='NORMAL',
                        algorithm='DIRECT',
                        reason_code=123,  # non-str must not raise AttributeError in validator
                        plan_revision=snapshot.target_revision,
                    )
                return ExecutionProposal(
                    cumulative_release_qty=snapshot.plan_initial_remaining_qty,
                    candidate_limit_price=snapshot.ask1,
                    urgency='NORMAL',
                    algorithm='DIRECT',
                    reason_code='OK',
                    plan_revision=snapshot.target_revision,
                )

        cfg = AlgorithmExecutionConfig(enabled=True, algorithm='DIRECT', adaptive_enabled=True)
        sup = AlgorithmExecutionSupervisor(cfg, engine=_MalformedProposalEngine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        # Malformed proposal must not escape evaluate(), must mark this plan FAULTED,
        # and native controller still places the order safely.
        effects = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(effects), 1)
        self.assertIsNotNone(sup.is_plan_faulted('target-pos-1', 1))
        self.assertEqual(sup.metrics.get('target-pos-1', 1).status, 'FAULTED')
        self.assertFalse(self.row['position']['algo_execution_active'])

        # Other contracts/plans remain unaffected by the faulted plan.
        other_snap = _make_snapshot(target_id='target-other', contract_id='SHFE.au2702', ask1='5001')
        other_val = sup.evaluate(other_snap)
        self.assertTrue(other_val.accepted)
        self.assertIsNone(sup.is_plan_faulted('target-other', 1))

        # Unhashable field values (e.g. list) also fail closed without raising TypeError.
        bad_unhashable = ExecutionProposal(
            cumulative_release_qty=1, candidate_limit_price='5001',
            urgency=['NORMAL'], algorithm='DIRECT', reason_code='OK', plan_revision=1,
        )
        res_unhashable = validate_execution_proposal(_make_snapshot(), bad_unhashable)
        self.assertFalse(res_unhashable.accepted)
        self.assertEqual(res_unhashable.reason_code, 'INVALID_URGENCY')

        # Even if metrics.record_proposal raises unexpectedly, evaluate() isolates it and marks FAULTED.
        sup2 = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        sup2.metrics.record_proposal = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('metrics boom'))
        res_metrics_err = sup2.evaluate(_make_snapshot(target_id='t-metrics-err'))
        self.assertFalse(res_metrics_err.accepted)
        self.assertEqual(res_metrics_err.reason_code, 'ALGO_RUNTIME_EXCEPTION')
        self.assertIsNotNone(sup2.is_plan_faulted('t-metrics-err', 1))
        self.assertEqual(sup2.metrics.get('t-metrics-err', 1).status, 'FAULTED')

    def test_restart_partial_fill_uses_baseline_for_metrics_and_slippage(self):
        # Simulate Runtime restart where 8 of 10 lots were already filled before this boot.
        self.row['position'].update(
            quantity=10,
            owned=8,
            entry_filled=8,
            entry_notional='40000',  # 8 lots @ 5000 before restart
            theory='5000',
            cap='5030',
            fills=[{
                'event_seq': 1,
                'contract_id': CODE,
                'child_order_id': 'pre-restart-child',
                'direction': 'LONG',
                'trade_key': [DAY, 'pre-ord-1', 'pre-trd-1'],
                'trading_day': DAY,
                'quantity': 8,
                'price': '5000',
                'effect': 'OPEN',
                'offset_kind': 'OPEN',
            }],
        )
        self.market.update(long_qty=8, long_today=8, long_historical=0)
        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='DIRECT', adaptive_enabled=False, min_reprice_interval_ms=0,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        eff1 = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(eff1), 1)
        self.assertEqual(eff1[0]['quantity'], 2)
        cid = eff1[0]['child_order_id']
        rec = sup.metrics.get('target-pos-1', 1)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.target_qty, 2)
        self.assertEqual(rec.baseline_filled_qty, 8)
        self.assertEqual(rec.filled_qty, 0)
        self.assertEqual(rec.status, 'ACTIVE')

        # Before any new fill, sync must keep filled_qty=0 (never 8/2 = 400%!).
        self.state['monotonic_ms'] = 2_000
        ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        summary0 = rec.to_summary_dict()
        self.assertEqual(summary0['filled_qty'], 0)
        self.assertEqual(summary0['fill_rate'], '0')
        self.assertEqual(summary0['status'], 'ACTIVE')
        self.assertIsNone(summary0['avg_fill_price'])

        # 1 of the 2 remaining lots fills at 5010 -> delta filled=1, avg=5010, fill_rate=0.5.
        self.state['orders'][cid].update(send_state='NATIVE_SEEN', native_id='nat-1', filled_qty=1)
        self.row['position'].update(owned=9, entry_filled=9, entry_notional='45010')
        self.row['position']['fills'].append({
            'event_seq': 2, 'contract_id': CODE, 'child_order_id': cid, 'direction': 'LONG',
            'trade_key': [DAY, 'nat-1', 'trd-9'], 'trading_day': DAY, 'quantity': 1,
            'price': '5010', 'effect': 'OPEN', 'offset_kind': 'OPEN',
        })
        self.market.update(long_qty=9, long_today=9)
        self.state['monotonic_ms'] = 3_000
        ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        summary1 = rec.to_summary_dict()
        self.assertEqual(summary1['filled_qty'], 1)
        self.assertEqual(summary1['fill_rate'], '0.5')
        self.assertEqual(summary1['avg_fill_price'], '5010')
        self.assertEqual(summary1['status'], 'ACTIVE')

        # 2nd remaining lot fills at 5020 -> delta filled=2, avg=5015, slippage=+15 (+15 ticks), FILLED.
        self.state['orders'][cid].update(
            filled_qty=2, reported_fill_qty=2, broker_state='FILLED', terminal_confirmed=True,
        )
        self.row['position'].update(owned=10, entry_filled=10, entry_notional='50030')
        self.row['position']['fills'].append({
            'event_seq': 3, 'contract_id': CODE, 'child_order_id': cid, 'direction': 'LONG',
            'trade_key': [DAY, 'nat-1', 'trd-10'], 'trading_day': DAY, 'quantity': 1,
            'price': '5020', 'effect': 'OPEN', 'offset_kind': 'OPEN',
        })
        self.market.update(long_qty=10, long_today=10)
        self.state['monotonic_ms'] = 4_000
        ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        summary2 = rec.to_summary_dict()
        self.assertEqual(summary2['filled_qty'], 2)
        self.assertEqual(summary2['unfilled_qty'], 0)
        self.assertEqual(summary2['fill_rate'], '1')
        self.assertEqual(summary2['avg_fill_price'], '5015')
        self.assertEqual(summary2['slippage_price'], '15')
        self.assertEqual(summary2['slippage_ticks'], '15')
        self.assertEqual(summary2['status'], 'FILLED')

    def test_runner_multi_fill_cumulative_slippage_abort_is_idempotent(self):
        runtime = DsvSession.__new__(DsvSession)
        runtime._trade = DsvProfile.from_dsv_json('{"symbols":[]}').to_record()['settings']['trade']
        runtime._trade.update(
            entry_slip_abort=True, entry_slip_abort_ratio='0.5', entry_slip_abort_stop_day=True,
            protect_80_enabled=False, half_close_enabled=False, stale_force_close_seconds='0',
            stop_day_on_profit=False,
        )
        runtime._sdk_port = None
        spec = {'open_offset': '60', 'stop_offset': '20', 'profit_offset': '100',
                'half_close_ratio': '0.4', 'hysteresis_points': '0', 'order_volume': 4}
        frame = {'wall_time': WALL, 'monotonic_ms': '1000'}
        pos = self.row['position']
        self.market['session_open'] = DAY + 'T01:00:00Z'
        self.market['session_close'] = DAY + 'T07:00:00Z'

        # Fill 1: 1 lot at 5005 -> avg slip = 5 <= cap 10 (no abort)
        pos.update(owned=1, entry_filled=1, entry_notional='5005')
        events1 = runtime._maintain_position(self.row, pos, self.market, frame, spec)
        self.assertFalse(any(e.get('reason') == 'ADVERSE_SLIPPAGE' for e in events1))
        self.assertEqual(pos['entry_slip_checked_qty'], 1)
        self.assertFalse(pos.get('entry_slip_aborted'))

        # Fill 2: +1 lot at 5025 -> cumulative avg = 5015, slip = 15 > cap 10 -> abort once!
        pos.update(owned=2, entry_filled=2, entry_notional='10030')
        events2 = runtime._maintain_position(self.row, pos, self.market, frame, spec)
        self.assertEqual(events2[-1]['reason'], 'ADVERSE_SLIPPAGE')
        self.assertTrue(pos['entry_slip_aborted'])
        self.assertEqual(pos['exit_target'], 0)
        net_loss_after = self.row['net_loss']

        # Fill 3 late fill -> idempotent, must NOT re-trigger ADVERSE_SLIPPAGE or double-count net_loss
        pos.update(owned=3, entry_filled=3, entry_notional='15060')
        events3 = runtime._maintain_position(self.row, pos, self.market, frame, spec)
        self.assertFalse(any(e.get('reason') == 'ADVERSE_SLIPPAGE' for e in events3))
        self.assertEqual(self.row['net_loss'], net_loss_after)

    def test_directional_slippage_metrics_handles_missing_inputs_as_none(self):
        tracker = AlgorithmExecutionMetricsTracker()
        tracker.ensure_plan(
            target_id='t-sell', target_revision=1, contract_id=CODE, direction='SELL',
            execution_category='ORDINARY_OPEN', algorithm='DIRECT', adaptive_enabled=True,
            aggressive_offset_ticks=3, package_version='0.2.0', api_version=1,
            theory_reference_price='5000', initial_opponent_price='4999', tick_size='2',
            target_qty=2, started_mono_ns=1_000_000_000,
        )
        # Filled 2 lots at avg 4996 -> SELL adverse slippage = 5000 - 4996 = +4 (+2 ticks)
        tracker.sync_progress(
            't-sell', 1, filled_qty=2, pending_qty=0, entry_notional='9992',
            stopped=False, now_mono_ns=2_000_000_000,
        )
        summary = tracker.get('t-sell', 1).to_summary_dict()
        self.assertEqual(summary['status'], 'FILLED')
        self.assertEqual(summary['slippage_price'], '4')
        self.assertEqual(summary['slippage_ticks'], '2')
        self.assertEqual(summary['fill_rate'], '1')

        # Verify IPC canonical_bytes + WorkbenchSnapshot schema accepts algorithm_execution payload
        from online_trader.contracts.codec import content_hash
        from online_trader.contracts.validation import validate_message
        from online_trader.transport.status_client import StatusClient

        sup = AlgorithmExecutionSupervisor(AlgorithmExecutionConfig(enabled=True, algorithm='TWAP'), engine=_load_real_engine())
        sup.metrics = tracker
        payload = {
            'view_schema': 'workbench/1',
            'account_key': 'DEV:algo-ipc',
            'kernel_boot_id': 'boot-algo-1',
            'checkpoint_event_seq': '1',
            'entry_authority': 'DISARMED',
            'execution_scope': 'DISARMED',
            'connection': {},
            'configuration': {},
            'markets': [],
            'cycles': [],
            'orders': [],
            'trades': [],
            'blocks': [],
            'commands': [],
            'policies': [],
            'truncated': False,
            'algorithm_execution': sup.status_summary(),
        }
        validate_message(StatusClient._message('WorkbenchSnapshot', {'payload': payload, 'content_hash': content_hash(payload)}))

        # Missing tick_size must report slippage_ticks=None (never 0)
        tracker.ensure_plan(
            target_id='t-missing', target_revision=1, contract_id=CODE, direction='BUY',
            execution_category='ORDINARY_OPEN', algorithm='DIRECT', adaptive_enabled=False,
            aggressive_offset_ticks=3, package_version='0.2.0', api_version=1,
            theory_reference_price='5000', initial_opponent_price='5001', tick_size=None,
            target_qty=1, started_mono_ns=1_000_000_000,
        )
        tracker.sync_progress(
            't-missing', 1, filled_qty=1, pending_qty=0, entry_notional='5002',
            stopped=False, now_mono_ns=2_000_000_000,
        )
        self.assertIsNone(tracker.get('t-missing', 1).to_summary_dict()['slippage_ticks'])

    def test_sdk_adapter_passive_price_intent_pre_send_revision_check(self):
        from datetime import timezone
        from online_trader.dsv_runtime.sdk_adapter import SendNotAttempted

        inserted = []

        class _FakeApi:
            def insert_order(self, **kwargs):
                inserted.append(kwargs)

        class _FakeDiag:
            def emit(self, *args, **kwargs):
                pass

        clock_utc = datetime(2026, 11, 30, 1, 5, 1, tzinfo=timezone.utc)
        sample = SimpleNamespace(utc=clock_utc, now_utc=clock_utc, monotonic_ns=1_000_000_000)

        def _make_adapter(live_tick):
            adapter = DsvSdkAdapter.__new__(DsvSdkAdapter)
            adapter.api = _FakeApi()
            adapter.account = 'ACC'
            adapter.grant = None
            adapter.calendar = object()
            adapter._health = {'reference_status': 'OK', 'trusted': True}
            adapter.clock = SimpleNamespace(health=lambda _: adapter._health)
            adapter.profile = DsvProfile.from_dsv_json('{"symbols":[]}')
            adapter.metrics = {}
            adapter._seen_effects = set()
            adapter._local_returns = set()
            adapter._continuity = SimpleNamespace(compare=lambda _: {'reason': None})
            adapter._authorized = lambda effect, kind: 'native-ord-1'
            adapter._protection_clock_ready = lambda: True
            adapter._clock_sample = lambda: sample
            adapter._calendar_for = lambda cid: adapter.calendar
            adapter._current_permission = lambda cid, clk, has_valid_quote=True: {
                'can_open': True, 'can_close': True, 'wait_reason': None,
            }
            adapter._quote_time = lambda q: clock_utc
            adapter._tick = lambda cid, q, sess, src: live_tick
            adapter._diag = lambda: _FakeDiag()
            adapter.dispatch_market = {
                CODE: {
                    'ticks': [{
                        'bid1': '5000', 'ask1': '5001', 'last': '5001', 'tick_size': '1',
                        'lower_limit': '4500', 'upper_limit': '5500',
                        'native_quote_stamp': '2026-11-30 09:05:00.000000',
                    }],
                    'external_orders': False,
                    'calendar_session_id': 'S1',
                },
            }
            adapter.quotes = {CODE: SimpleNamespace(datetime='2026-11-30 09:05:01.000000')}
            return adapter

        phase_win = {'is_trading': True, 'trading_day': DAY, 'session': {'session_id': 'S1'}}
        live_tick_ok = {
            'bid1': '5000', 'ask1': '5001', 'last': '5001', 'tick_size': '1',
            'lower_limit': '4500', 'upper_limit': '5500',
            'native_quote_stamp': '2026-11-30 09:05:01.000000',
        }
        live_tick_dropped = dict(live_tick_ok, bid1='4998', ask1='4999', last='4999')
        base_effect = {
            'id': 'eff-1', 'child_order_id': 'child-1', 'contract_id': CODE,
            'direction': 'BUY', 'native_offset': 'OPEN', 'quantity': 1,
            'limit_price': '5000', 'trading_day': DAY,
        }

        with patch('online_trader.dsv_runtime.sdk_adapter._session_phase_query', return_value=phase_win):
            # 1. Native (non-PASSIVE) rejects passive bid1='5000' when live ask1='5001'
            res_active = _make_adapter(live_tick_ok).send(dict(base_effect))
            self.assertIsInstance(res_active, SendNotAttempted)
            self.assertEqual(res_active.rejection_reason, 'QUOTE_REVISION_CHANGED', res_active)
            self.assertEqual(len(inserted), 0)

            # 2. PASSIVE intent allows submission when live ask1='5001' >= limit '5000'
            _make_adapter(live_tick_ok).send(dict(base_effect, id='eff-2', price_intent='PASSIVE'))
            self.assertEqual(len(inserted), 1)
            self.assertEqual(inserted[0]['limit_price'], 5000.0)

            # 3. PASSIVE intent rejects when live ask1 drops below limit ('4999' < '5000')
            res_drop = _make_adapter(live_tick_dropped).send(dict(base_effect, id='eff-3', price_intent='PASSIVE'))
            self.assertIsInstance(res_drop, SendNotAttempted)
            self.assertEqual(res_drop.rejection_reason, 'QUOTE_REVISION_CHANGED')
            self.assertEqual(len(inserted), 1)

    def test_adaptive_sampling_multi_contract_repeated_quote_does_not_evict_velocity_anchor(self):
        contracts = ['CFFEX.IF2612', 'CFFEX.IH2612', 'CFFEX.IC2612', 'CFFEX.IM2612']
        state = initial_state(DAY, contracts)
        state['running'] = True
        state['monotonic_ms'] = 1_000
        journal = Journal(Path(self.tmp.name) / 'multi_journal.sqlite', self.scope, state)
        self.addCleanup(journal.close)

        if_code = contracts[0]
        if_row = state['symbols'][if_code]
        if_row['position'] = {
            'id': 'pos-if', 'target_id': 'target-if', 'target_revision': 1,
            'contract_id': if_code, 'direction': 'LONG',
            'quantity': 2, 'owned': 0, 'entry_filled': 0, 'entry_notional': '0',
            'entry_slip_checked': False, 'entry_stopped': False, 'children': [],
            'exit_target': None, 'exit_revision': 0, 'mode': 'PASSIVE', 'cap': '4010.0',
            'theory': '4000.0', 'stop': '20', 'profit': '100',
            'peak': '0', 'protected': False, 'half_stage': 0,
            'submitted_at': str(WALL_TS), 'context_at': str(WALL_TS), 'entry_kind': 'NORMAL_ENTRY', 'open_day': DAY, 'fills': [],
        }
        cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='DIRECT',
            adaptive_enabled=True,
            aggressive_offset_ticks=3,
            price_velocity_window_ms=3_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=10_000,
            min_reprice_interval_ms=0,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, journal, _DummyPort(), algo_supervisor=sup)

        def _make_if_market(price_str: str, bid_str: str) -> dict:
            return {
                'contract_id': if_code, 'long_qty': 0, 'short_qty': 0,
                'long_today': 0, 'long_hist': 0, 'short_today': 0, 'short_hist': 0,
                'allow_new_entry': True, 'allow_new_order': True, 'allow_cancel': True,
                'min_order_qty': 1, 'max_order_qty': 20,
                'market_permission': {'continuous_matching': True},
                'quote_observation': {'age_quality': 'VALID'},
                'tick': {
                    'last': price_str, 'bid1': bid_str, 'ask1': price_str,
                    'tick_size': '0.2', 'lower_limit': '3600.0', 'upper_limit': '4400.0',
                    'native_time': WALL, 'native_quote_stamp': f'stamp-{state["monotonic_ms"]}',
                },
            }

        # t=1000ms: IF starts at 4000.0 -> PATIENT
        first_market = _make_if_market('4000.0', '3999.8')
        accounting = ctrl.target_accounting(state, if_row['position'], 'OPEN')
        prop0, _, _ = ctrl._evaluate_algo_open(state, if_row['position'], first_market, accounting, [], WALL_TS)
        self.assertIsNotNone(prop0)
        self.assertEqual(prop0.urgency, 'PATIENT')

        # t=1500ms: IF moves +3 ticks to 4000.6, then IH/IC/IM drive 60 runtime loops
        # over the next 1800ms while IF quote remains unchanged at 4000.6.
        for step in range(60):
            now_ms = 1_500 + step * 30
            state['monotonic_ms'] = now_ms
            for other_idx, other_code in enumerate(contracts[1:], start=1):
                px = f'{5000 + other_idx * 100 + step * 0.2:.1f}'
                sup.record_tick(
                    other_code,
                    TickObservation(mono_ns=now_ms * 1_000_000, last=px, bid1=px, ask1=px),
                    window_ms=3_000,
                )
            if_market = _make_if_market('4000.6', '4000.4')
            prop, _, _ = ctrl._evaluate_algo_open(state, if_row['position'], if_market, accounting, [], WALL_TS)
            self.assertIsNotNone(prop)
            self.assertEqual(prop.urgency, 'AGGRESSIVE')
            self.assertIn('ADAPTIVE_VELOCITY_AGGRESSIVE', prop.reason_code)

        # Flat-run compression keeps IF's buffer tiny while retaining the t=1000ms anchor.
        if_bucket = sup.recent_ticks(if_code)
        self.assertLessEqual(len(if_bucket), 3)
        self.assertEqual(if_bucket[0].ask1, '4000.0')
        self.assertEqual(if_bucket[-1].ask1, '4000.6')

    def test_adaptive_sampling_retains_more_than_32_price_changes_within_window(self):
        cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='DIRECT',
            adaptive_enabled=True,
            price_velocity_window_ms=3_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=10_000,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        engine = _load_real_engine()
        if_code = 'CFFEX.IF2612'

        # 50 distinct price changes in 2000ms (> legacy 32-item limit):
        # 4000.0 -> 4000.0..4000.2 oscillating, ending +3 ticks higher at 4000.6.
        recent = ()
        for i in range(50):
            ts_ns = (1_000 + i * 40) * 1_000_000
            if i == 0:
                ask = Decimal('4000.0')
            elif i == 49:
                ask = Decimal('4000.6')
            else:
                # Oscillate by 0.2/0.4 every tick so every adjacent quote differs
                ask = Decimal('4000.2') if (i % 2 == 1) else Decimal('4000.4')
            bid = ask - Decimal('0.2')
            recent = sup.record_tick(
                if_code,
                TickObservation(mono_ns=ts_ns, last=str(ask), bid1=str(bid), ask1=str(ask)),
                window_ms=3_000,
            )

        self.assertEqual(len(recent), 50)
        self.assertEqual(recent[0].ask1, '4000.0')
        self.assertEqual(recent[-1].ask1, '4000.6')

        last_ns = (1_000 + 49 * 40) * 1_000_000
        snap = _make_snapshot(
            contract_id=if_code,
            direction='BUY',
            tick_size='0.2',
            bid1='4000.4',
            ask1='4000.6',
            last='4000.6',
            lower_limit='3600.0',
            upper_limit='4400.0',
            strategy_price_cap='4010.0',
            plan_started_mono_ns=1_000 * 1_000_000,
            now_mono_ns=last_ns,
            recent_ticks=recent,
            config=cfg.resolve_for_contract(if_code),
        )
        prop = engine.propose(snap)
        self.assertEqual(prop.urgency, 'AGGRESSIVE')
        self.assertIn('ADAPTIVE_VELOCITY_AGGRESSIVE', prop.reason_code)

        # Advancing beyond window_ms automatically prunes expired entries.
        pruned = sup.record_tick(
            if_code,
            TickObservation(mono_ns=6_000 * 1_000_000, last='4000.6', bid1='4000.4', ask1='4000.6'),
            window_ms=3_000,
        )
        self.assertEqual(len(pruned), 1)
        self.assertEqual(pruned[0].mono_ns, 6_000 * 1_000_000)

    def test_adaptive_sampling_flat_run_preserves_pre_jump_anchor_across_window_boundary(self):
        cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='DIRECT',
            adaptive_enabled=True,
            price_velocity_window_ms=3_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=10_000,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        engine = _load_real_engine()
        if_code = 'CFFEX.IF2612'

        # Flat at 4000.0 from t=0ms through t=2900ms, then jump +3 ticks at t=3100ms.
        for ms in (0, 1_000, 2_000, 2_900):
            sup.record_tick(
                if_code,
                TickObservation(mono_ns=ms * 1_000_000, last='4000.0', bid1='3999.8', ask1='4000.0'),
                window_ms=3_000,
            )
        recent_jump = sup.record_tick(
            if_code,
            TickObservation(mono_ns=3_100 * 1_000_000, last='4000.6', bid1='4000.4', ask1='4000.6'),
            window_ms=3_000,
        )
        # t=0ms aged out, but t=2900ms pre-jump anchor stayed inside [100ms, 3100ms].
        self.assertEqual([obs.mono_ns for obs in recent_jump], [2_900 * 1_000_000, 3_100 * 1_000_000])
        snap_jump = _make_snapshot(
            contract_id=if_code,
            direction='BUY',
            tick_size='0.2',
            bid1='4000.4',
            ask1='4000.6',
            last='4000.6',
            lower_limit='3600.0',
            upper_limit='4400.0',
            strategy_price_cap='4010.0',
            plan_started_mono_ns=2_900 * 1_000_000,
            now_mono_ns=3_100 * 1_000_000,
            recent_ticks=recent_jump,
            config=cfg.resolve_for_contract(if_code),
        )
        prop_jump = engine.propose(snap_jump)
        self.assertEqual(prop_jump.urgency, 'AGGRESSIVE')
        self.assertIn('ADAPTIVE_VELOCITY_AGGRESSIVE', prop_jump.reason_code)

        # Holding flat at 4000.6 past t=6200ms (>3000ms after jump) cools velocity back to 0.
        recent_cool = sup.record_tick(
            if_code,
            TickObservation(mono_ns=6_200 * 1_000_000, last='4000.6', bid1='4000.4', ask1='4000.6'),
            window_ms=3_000,
        )
        snap_cool = _make_snapshot(
            contract_id=if_code,
            direction='BUY',
            tick_size='0.2',
            bid1='4000.4',
            ask1='4000.6',
            last='4000.6',
            lower_limit='3600.0',
            upper_limit='4400.0',
            strategy_price_cap='4010.0',
            plan_started_mono_ns=6_000 * 1_000_000,
            now_mono_ns=6_200 * 1_000_000,
            recent_ticks=recent_cool,
            config=cfg.resolve_for_contract(if_code),
        )
        prop_cool = engine.propose(snap_cool)
        self.assertEqual(prop_cool.urgency, 'PATIENT')
        self.assertNotIn('ADAPTIVE_VELOCITY_AGGRESSIVE', prop_cool.reason_code)

    def test_adaptive_sampling_ignores_stale_or_non_continuous_quotes(self):
        cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='DIRECT',
            adaptive_enabled=True,
            price_velocity_window_ms=3_000,
            velocity_aggressive_ticks=2,
            patience_timeout_ms=10_000,
            min_reprice_interval_ms=0,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)
        accounting = ctrl.target_accounting(self.state, self.row['position'], 'OPEN')

        # t=1000ms: record initial fresh quote at ask1='5001'
        self.state['monotonic_ms'] = 1_000
        prop0, _, _ = ctrl._evaluate_algo_open(self.state, self.row['position'], self.market, accounting, [], WALL_TS)
        self.assertIsNotNone(prop0)
        self.assertEqual([obs.mono_ns for obs in sup.recent_ticks(CODE)], [1_000 * 1_000_000])

        # t=3500ms (stale quote) & t=3800ms (auction / non-continuous):
        # stale quote marks reset pending so recent_ticks hides pre-gap samples and neither refreshes timestamp
        self.state['monotonic_ms'] = 3_500
        stale_market = dict(self.market, quote_observation={'age_quality': 'STALE'})
        prop_stale, _, _ = ctrl._evaluate_algo_open(
            self.state, self.row['position'], stale_market, accounting, [], WALL_TS,
        )
        self.assertIsNone(prop_stale)
        self.assertEqual([obs.mono_ns for obs in sup.recent_ticks(CODE)], [])

        self.state['monotonic_ms'] = 3_800
        paused_market = dict(self.market, market_permission={'continuous_matching': False})
        prop_paused, _, _ = ctrl._evaluate_algo_open(
            self.state, self.row['position'], paused_market, accounting, [], WALL_TS,
        )
        self.assertIsNone(prop_paused)
        self.assertEqual([obs.mono_ns for obs in sup.recent_ticks(CODE)], [])

        # t=5000ms (4s after last fresh sample > 3s window): feed resumes at +4 ticks (5005).
        # Must NOT misclassify the cross-gap jump as short-window velocity.
        self.state['monotonic_ms'] = 5_000
        resumed_tick = dict(self.market['tick'], last='5005', bid1='5004', ask1='5005')
        resumed_market = dict(self.market, tick=resumed_tick)
        prop_resumed, _, _ = ctrl._evaluate_algo_open(
            self.state, self.row['position'], resumed_market, accounting, [], WALL_TS,
        )
        self.assertIsNotNone(prop_resumed)
        self.assertEqual(prop_resumed.urgency, 'PATIENT')
        self.assertNotIn('ADAPTIVE_VELOCITY_AGGRESSIVE', prop_resumed.reason_code)


class Dev50AlgoSafetyBoundaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.scope = {'account_key': 'DEV:algo-dev50', 'provider': 'OFFLINE', 'trading_day': DAY}
        self.state = initial_state(DAY, [CODE])
        self.state['monotonic_ms'] = 1_000
        self.state['running'] = True
        self.journal = Journal(Path(self._tmp.name) / 'journal.sqlite', self.scope, self.state)
        self.addCleanup(self.journal.close)
        self.row = self.state['symbols'][CODE]
        self.row['position'] = {
            'id': 'pos-dev50', 'target_id': 'target-dev50', 'target_revision': 1,
            'contract_id': CODE, 'direction': 'LONG', 'quantity': 10, 'owned': 0,
            'entry_filled': 0, 'entry_notional': '0', 'children': [], 'entry_stopped': False,
            'exit_target': None, 'mode': 'PASSIVE', 'theory': '5000', 'cap': '5010',
            'stop': '30', 'profit': '60', 'peak': '0', 'protected': False, 'half_stage': 0,
            'submitted_at': str(WALL_TS), 'context_at': str(WALL_TS), 'entry_kind': 'NORMAL_ENTRY', 'open_day': DAY, 'fills': [],
        }
        self.market = {
            'contract_id': CODE,
            'long_qty': 0, 'short_qty': 0, 'long_today': 0, 'long_yesterday': 0,
            'short_today': 0, 'short_yesterday': 0, 'position_known': True,
            'allow_new_order': True, 'allow_new_entry': True, 'allow_cancel': True,
            'min_order_qty': 1, 'max_order_qty': 100,
            'market_permission': {'continuous_matching': True, 'can_open': True, 'can_close': True, 'can_cancel': True},
            'quote_observation': {'observed_mono_ns': 1_000_000_000, 'source_epoch': 1},
            'tick': {
                'last': '5001', 'bid1': '5000', 'ask1': '5001',
                'lower_limit': '4500', 'upper_limit': '5500', 'tick_size': '1',
                'native_quote_stamp': 'q-1', 'native_time': WALL,
            },
        }

    def test_continuation_entry_and_startup_plan_b_bypass_algo_execution(self):
        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=True,
            twap_duration_seconds=120, twap_slices=4,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        for non_ordinary in ('CONTINUATION_ENTRY', 'STARTUP_PLAN_B_PROVED'):
            self.row['position']['entry_kind'] = non_ordinary
            self.row['position']['mode'] = 'ACTIVE'
            decision = ctrl._decide_algo_open(
                self.state, self.row['position'], self.market,
                ctrl.target_accounting(self.state, self.row['position'], 'OPEN'), [], WALL_TS,
            )
            self.assertEqual(decision.outcome, 'NATIVE')
            self.assertFalse(self.row['position']['algo_execution_active'])

        # Full planning for CONTINUATION_ENTRY sends full native 10-lot order, not 2-lot TWAP slice
        self.row['position']['entry_kind'] = 'CONTINUATION_ENTRY'
        effects = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(effects), 1)
        self.assertEqual(effects[0]['quantity'], 10)
        self.assertFalse(self.row['position']['algo_execution_active'])

    def test_twap_large_target_exceeding_max_order_qty_splits_safely(self):
        from online_trader.dsv_core.transition import _open_quantity_issue

        market_limited = dict(self.market, max_order_qty=10, open_max_order_qty=10, open_limit=30, today_open_volume=0)
        # Native rejects 20 > max_order_qty(10); algo split allows 20 <= open_limit(30)
        self.assertEqual(_open_quantity_issue(market_limited, 20, allow_split=False), 'ORDER_QUANTITY_UNSUPPORTED')
        self.assertIsNone(_open_quantity_issue(market_limited, 20, allow_split=True))
        # Daily open_limit is still strictly enforced even with allow_split=True
        self.assertEqual(
            _open_quantity_issue(dict(market_limited, today_open_volume=15), 20, allow_split=True),
            'OPEN_LIMIT_EXCEEDED',
        )

        self.row['position']['quantity'] = 20
        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=True,
            twap_duration_seconds=120, twap_slices=4, max_child_qty=5,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        effects = ctrl.plan_priced_effects(self.state, self.row, market_limited, WALL_TS)
        self.assertEqual(len(effects), 1)
        self.assertEqual(effects[0]['quantity'], 5)
        self.assertFalse(self.row['position']['entry_stopped'])

    def test_max_child_qty_below_min_order_qty_stops_with_conflict_reason(self):
        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=True,
            twap_duration_seconds=120, twap_slices=4, max_child_qty=1,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)
        market_min2 = dict(self.market, min_order_qty=2, open_min_order_qty=2)

        effects = ctrl.plan_priced_effects(self.state, self.row, market_min2, WALL_TS)
        self.assertEqual(effects, [])
        self.assertTrue(self.row['position']['entry_stopped'])
        self.assertFalse(self.row['position'].get('preserve_open_on_stop', True))
        self.assertEqual(self.row['position']['execution_reason'], 'ALGO_MAX_CHILD_BELOW_MIN_ORDER')
        self.assertEqual(self.row['position']['algo_execution_reason'], 'ALGO_MAX_CHILD_BELOW_MIN_ORDER')

    def test_non_executable_remainder_below_min_order_qty_stops_without_overfill(self):
        self.row['position'].update(
            quantity=5, owned=2, entry_filled=2, entry_notional='10000',
            fills=[{
                'event_seq': 1, 'contract_id': CODE, 'child_order_id': 'c-init', 'direction': 'LONG',
                'trade_key': [DAY, 'nat-0', 'trd-0'], 'trading_day': DAY, 'quantity': 2,
                'price': '5000', 'effect': 'OPEN', 'offset_kind': 'OPEN',
            }],
        )
        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=True,
            twap_duration_seconds=120, twap_slices=4, max_child_qty=2,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)
        market_min2 = dict(self.market, min_order_qty=2, open_min_order_qty=2, long_qty=2, long_today=2)

        # While a 2-lot child is working (confirmed=2, pending=2, needed=1 < min=2),
        # controller must NOT cancel the working order or stop the position prematurely.
        working = ctrl.new_order(self.state, self.row['position'], market_min2, 'OPEN', 2, '5000', 'OPEN')
        cid = working['child_order_id']
        self.state['orders'][cid]['send_state'] = 'NATIVE_SEEN'
        eff_while_working = ctrl.plan_priced_effects(self.state, self.row, market_min2, WALL_TS)
        self.assertEqual(eff_while_working, [])
        self.assertFalse(self.row['position']['entry_stopped'])

        # Once that 2-lot child fills (confirmed=4, pending=0, needed=1 < min=2),
        # controller stops remaining with ALGO_REMAINDER_BELOW_MIN_ORDER and preserves 4-lot fill.
        self.state['orders'][cid].update(filled_qty=2, broker_state='FILLED', terminal_confirmed=True)
        self.row['position'].update(
            owned=4, entry_filled=4, entry_notional='20000',
            fills=[
                {
                    'event_seq': 1, 'contract_id': CODE, 'child_order_id': 'c-init', 'direction': 'LONG',
                    'trade_key': [DAY, 'nat-0', 'trd-0'], 'trading_day': DAY, 'quantity': 2,
                    'price': '5000', 'effect': 'OPEN', 'offset_kind': 'OPEN',
                },
                {
                    'event_seq': 2, 'contract_id': CODE, 'child_order_id': cid, 'direction': 'LONG',
                    'trade_key': [DAY, 'nat-1', 'trd-1'], 'trading_day': DAY, 'quantity': 2,
                    'price': '5000', 'effect': 'OPEN', 'offset_kind': 'OPEN',
                },
            ],
        )
        market_min2['long_qty'] = 4
        market_min2['long_today'] = 4
        eff_tail = ctrl.plan_priced_effects(self.state, self.row, market_min2, WALL_TS)
        self.assertEqual(eff_tail, [])
        self.assertTrue(self.row['position']['entry_stopped'])
        self.assertEqual(self.row['position']['execution_reason'], 'ALGO_REMAINDER_BELOW_MIN_ORDER')
        self.assertEqual(self.row['position']['owned'], 4)

    def test_twap_mid_flight_exception_stops_remaining_cancels_working_and_preserves_exit(self):
        class _CrashAfterFirstEngine:
            api_version = ALGORITHM_API_VERSION
            package_version = '0.2.0'

            def __init__(self):
                self.calls = 0

            def propose(self, snapshot):
                self.calls += 1
                if self.calls == 1:
                    return ExecutionProposal(
                        cumulative_release_qty=3,
                        candidate_limit_price='5000',
                        urgency='PATIENT',
                        algorithm='TWAP',
                        price_intent='PASSIVE',
                        reason_code='TWAP_SLICE_1',
                        plan_revision=snapshot.target_revision,
                    )
                raise RuntimeError('twap mid-flight crash')

        self.row['position'].update(
            quantity=20, owned=5, entry_filled=5, entry_notional='25000',
            fills=[{
                'event_seq': 1, 'contract_id': CODE, 'child_order_id': 'c-init', 'direction': 'LONG',
                'trade_key': [DAY, 'nat-0', 'trd-0'], 'trading_day': DAY, 'quantity': 5,
                'price': '5000', 'effect': 'OPEN', 'offset_kind': 'OPEN',
            }],
        )
        self.market.update(long_qty=5, long_today=5)
        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=True,
            twap_duration_seconds=120, twap_slices=4,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_CrashAfterFirstEngine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        # Slice 1 places a 3-lot working child (5 filled + 3 working = 8)
        eff1 = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(eff1), 1)
        self.assertEqual(eff1[0]['quantity'], 3)
        cid = eff1[0]['child_order_id']
        self.state['orders'][cid].update(send_state='NATIVE_SEEN', native_id='nat-twap-1')

        # Next tick: engine crashes mid-TWAP -> must NOT dump remaining 12 lots via native fallback!
        # Must stop remaining opening AND request cancel on the 3-lot working child.
        self.state['monotonic_ms'] = 35_000
        eff2 = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertTrue(self.row['position']['entry_stopped'])
        self.assertFalse(self.row['position'].get('preserve_open_on_stop', True))
        self.assertFalse(self.row['position']['algo_execution_active'])
        self.assertEqual(len(eff2), 1)
        self.assertEqual(eff2[0]['kind'], 'CANCEL')
        self.assertEqual(eff2[0]['child_order_id'], cid)

        # Cancel completes; protective exit on the 5-lot owned position still executes natively.
        self.state['orders'][cid].update(broker_state='CANCELLED', terminal_confirmed=True)
        self.row['position']['exit_target'] = 0
        self.row['position']['target_revision'] = 2
        eff_exit = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(eff_exit), 1)
        self.assertEqual(eff_exit[0]['kind'], 'SEND')
        self.assertEqual(self.state['orders'][eff_exit[0]['child_order_id']]['effect'], 'REDUCE')
        self.assertEqual(eff_exit[0]['quantity'], 5)

    def test_temporary_algo_market_wait_does_not_fallback_or_trigger_native_reprice(self):
        class _CapRejectAfterFirstEngine:
            api_version = ALGORITHM_API_VERSION
            package_version = '0.2.0'

            def __init__(self):
                self.calls = 0

            def propose(self, snapshot):
                self.calls += 1
                if self.calls == 1:
                    return ExecutionProposal(
                        cumulative_release_qty=5,
                        candidate_limit_price='5000',
                        urgency='PATIENT',
                        algorithm='TWAP',
                        price_intent='PASSIVE',
                        reason_code='TWAP_SLICE_1',
                        plan_revision=snapshot.target_revision,
                    )
                # Propose a price above strategy cap -> temporary rejection (not a protocol fault)
                return ExecutionProposal(
                    cumulative_release_qty=5,
                    candidate_limit_price='5020',
                    urgency='AGGRESSIVE',
                    algorithm='TWAP',
                    price_intent='AGGRESSIVE',
                    reason_code='ADAPTIVE_AGGRESSIVE',
                    plan_revision=snapshot.target_revision,
                )

        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=True,
            twap_duration_seconds=120, twap_slices=4,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_CapRejectAfterFirstEngine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        eff1 = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(eff1), 1)
        cid = eff1[0]['child_order_id']
        self.state['orders'][cid].update(send_state='NATIVE_SEEN', native_id='nat-wait-1')

        # Market moves up so native _desired() would want 5005 > 5000 (triggering native REPRICE cancel),
        # while algo proposal is temporarily rejected by strategy cap. Controller must WAIT without
        # falling back to native pricing or cancelling the working child.
        self.state['monotonic_ms'] = 5_000
        self.row['position']['mode'] = 'CAP'
        self.market['tick'] = dict(self.market['tick'], last='5005', bid1='5004', ask1='5005', native_quote_stamp='q-2')
        eff2 = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(eff2, [])
        self.assertEqual(self.row['position']['execution_reason'], 'ALGO_MARKET_WAIT')
        self.assertFalse(self.row['position']['entry_stopped'])

    def test_grant_risk_budget_max_target_qty_not_bypassed_by_algo_split(self):
        from types import SimpleNamespace
        from online_trader.dsv_core.transition import _open_quantity_issue
        from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter

        adapter = DsvSdkAdapter.__new__(DsvSdkAdapter)
        adapter.grant = SimpleNamespace(
            value={
                'risk_budget': '2000',
                'max_order_quantity': 50,
                'opening_attempts': 10,
            },
            daily_targets_per_contract=None,
        )
        adapter.opening_window = lambda trading_day, now: True

        market = dict(
            self.market,
            multiplier='10',
            min_order_qty=1,
            max_order_qty=50,
            open_min_order_qty=1,
            open_max_order_qty=50,
        )
        state = {
            'trading_day': DAY,
            'sdk_scope_targets': 0,
            'symbols': {CODE: {'target_count': 0, 'position': None}},
            'orders': {},
        }
        spec = {'stop_offset': '20'}  # per_lot = 20 * 10 = 200 -> budget 2000 allows max 10 lots

        reason = adapter.opening_limit(state, market, spec, now=None)
        self.assertIsNone(reason)
        self.assertEqual(market['max_target_qty'], 10)
        # Algo split MUST NOT bypass risk-budget max_target_qty (20 > 10)
        self.assertEqual(_open_quantity_issue(market, 20, allow_split=True), 'ORDER_QUANTITY_UNSUPPORTED')
        self.assertEqual(_open_quantity_issue(market, 20, allow_split=False), 'ORDER_QUANTITY_UNSUPPORTED')
        # Within budget (10 <= 10) is permitted even if per-order cap is smaller (e.g., 5)
        market_split_ok = dict(market, max_order_qty=5, open_max_order_qty=5)
        self.assertIsNone(_open_quantity_issue(market_split_ok, 10, allow_split=True))

    def test_disabled_or_missing_algo_clears_stale_algo_execution_active_flag(self):
        # Case 1: supervisor absent / uninstalled -> NATIVE clears stale flag
        self.row['position']['algo_execution_active'] = True
        ctrl_none = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=None)
        eff1 = ctrl_none.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(eff1), 1)
        self.assertFalse(self.row['position']['algo_execution_active'])

        # Case 2: supervisor active globally, but contract override disabled -> NATIVE clears stale flag
        self.state['orders'].clear()
        self.row['position']['children'].clear()
        self.row['position']['algo_execution_active'] = True
        from online_trader.execution.algorithm_port import AlgorithmContractOverride
        cfg = AlgorithmExecutionConfig(
            enabled=True,
            algorithm='TWAP',
            contracts={CODE: AlgorithmContractOverride(enabled=False)},
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl_override_off = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)
        eff2 = ctrl_override_off.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(eff2), 1)
        self.assertFalse(self.row['position']['algo_execution_active'])

    def test_protocol_fault_reasons_fault_plan_while_market_errors_remain_wait(self):
        class _WrongRevisionEngine:
            api_version = ALGORITHM_API_VERSION
            package_version = '0.2.0'

            def propose(self, snapshot):
                return ExecutionProposal(
                    cumulative_release_qty=5,
                    candidate_limit_price='5000',
                    urgency='PATIENT',
                    algorithm='TWAP',
                    price_intent='PASSIVE',
                    reason_code='TWAP_SLICE_1',
                    plan_revision=snapshot.target_revision + 99,
                )

        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=True,
            twap_duration_seconds=120, twap_slices=4,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_WrongRevisionEngine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)
        eff = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(eff, [])
        self.assertTrue(self.row['position']['entry_stopped'])
        self.assertFalse(self.row['position']['algo_execution_active'])
        self.assertEqual(self.row['position']['algo_execution_reason'], 'PLAN_REVISION_MISMATCH')
        self.assertIsNotNone(sup.is_plan_faulted(self.row['position']['target_id'], 1))

        # Market-side tick_size invalid must still be treated as temporary WAIT, not a plan fault
        self.row['position'].update(
            entry_stopped=False, algo_execution_active=True, target_revision=2,
            execution_reason=None, algo_execution_reason=None,
        )
        sup_real = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl_real = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup_real)
        market_bad_tick = dict(self.market, tick=dict(self.market['tick'], tick_size='0'))
        eff_wait = ctrl_real.plan_priced_effects(self.state, self.row, market_bad_tick, WALL_TS)
        self.assertEqual(eff_wait, [])
        self.assertFalse(self.row['position']['entry_stopped'])
        self.assertEqual(self.row['position']['algo_execution_reason'], 'ADAPTIVE_TICK_OR_LIMIT_INVALID')
        self.assertIsNone(sup_real.is_plan_faulted(self.row['position']['target_id'], 2))

    def test_twap_interaction_with_entry_confirm_timeout(self):
        runtime = DsvSession.__new__(DsvSession)
        runtime._trade = DsvProfile.from_dsv_json('{"symbols":[]}').to_record()['settings']['trade']
        runtime._trade.update(
            entry_confirm_timeout=10,
            entry_slip_abort=False,
            protect_80_enabled=False,
            half_close_enabled=False,
            stale_force_close_seconds='0',
            stop_day_on_profit=False,
        )
        runtime._sdk_port = None
        spec = {
            'open_offset': '60', 'stop_offset': '20', 'profit_offset': '100',
            'half_close_ratio': '0.4', 'hysteresis_points': '0', 'order_volume': 10,
        }
        self.market['session_open'] = DAY + 'T01:00:00Z'
        self.market['session_close'] = DAY + 'T07:00:00Z'
        cfg = AlgorithmExecutionConfig(
            enabled=True, algorithm='TWAP', adaptive_enabled=True,
            twap_duration_seconds=120, twap_slices=4,
        )
        sup = AlgorithmExecutionSupervisor(cfg, engine=_load_real_engine())
        ctrl = ExplicitOrderController(self.scope, self.journal, _DummyPort(), algo_supervisor=sup)

        # (a) First TWAP slice is working and unfilled; entry_confirm_timeout fires before slice 2
        eff1 = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS)
        self.assertEqual(len(eff1), 1)
        cid1 = eff1[0]['child_order_id']
        self.state['orders'][cid1].update(send_state='NATIVE_SEEN', native_id='nat-twap-to-1')
        self.assertTrue(self.row['position']['algo_execution_active'])

        self.row['position']['submitted_at'] = '1776214800.0'  # 2026-04-15T01:00:00Z
        frame_after_timeout = {'wall_time': DAY + 'T01:00:15Z', 'monotonic_ms': '15000'}
        events_timeout = runtime._maintain_position(self.row, self.row['position'], self.market, frame_after_timeout, spec)
        self.assertEqual(events_timeout[0]['reason'], 'ENTRY_CONFIRM_TIMEOUT')
        self.assertTrue(self.row['position']['entry_stopped'])

        # Maintenance phase cancels the working TWAP child order after entry_stopped=True
        self.state['monotonic_ms'] = 15_000
        eff_cancel = ctrl.plan_maintenance(self.state, self.row, self.market, wall_time=WALL_TS + 15.0)
        self.assertEqual(len(eff_cancel), 1)
        self.assertEqual(eff_cancel[0]['kind'], 'CANCEL')
        self.assertEqual(eff_cancel[0]['child_order_id'], cid1)

        # (b) If first slice HAS filled before timeout, entry_confirm_timeout does NOT stop TWAP
        self.state['orders'].clear()
        self.row['position'].update(
            children=[],
            entry_stopped=False,
            algo_execution_active=True,
            owned=3,
            entry_filled=3,
            entry_notional='15000',
            target_revision=2,
            fills=[{
                'event_seq': 1, 'contract_id': CODE, 'child_order_id': 'c-fill-1', 'direction': 'LONG',
                'trade_key': [DAY, 'nat-f1', 'trd-f1'], 'trading_day': DAY, 'quantity': 3,
                'price': '5000', 'effect': 'OPEN', 'offset_kind': 'OPEN',
            }],
        )
        self.market.update(long_qty=3, long_today=3)
        events_filled = runtime._maintain_position(self.row, self.row['position'], self.market, frame_after_timeout, spec)
        self.assertFalse(any(e.get('reason') == 'ENTRY_CONFIRM_TIMEOUT' for e in events_filled))
        self.assertFalse(self.row['position']['entry_stopped'])
        self.state['monotonic_ms'] = 45_000
        eff_next = ctrl.plan_priced_effects(self.state, self.row, self.market, WALL_TS + 45.0)
        self.assertEqual(len(eff_next), 1)
        self.assertEqual(eff_next[0]['kind'], 'SEND')
        self.assertTrue(self.row['position']['algo_execution_active'])


class AlgoExecutionPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_panel_only_exposes_implemented_algorithms_and_persists_config(self):
        from online_trader.desktop.algo_execution_panel import AlgoExecutionPanel

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            panel = AlgoExecutionPanel(runtime_root_resolver=lambda: root)
            self.addCleanup(panel.close)

            items = [panel.algorithm_combo.itemData(i) for i in range(panel.algorithm_combo.count())]
            self.assertEqual(items, ['DIRECT', 'TWAP'])

            panel.enabled_check.setChecked(True)
            panel.algorithm_combo.setCurrentIndex(1)  # TWAP
            panel.adaptive_check.setChecked(True)
            panel.aggressive_ticks_spin.setValue(4)
            panel._save_to_disk()

            loaded, meta = load_algo_execution_config(root)
            self.assertEqual(meta['status'], 'LOADED')
            self.assertTrue(loaded.enabled)
            self.assertEqual(loaded.algorithm, 'TWAP')
            self.assertTrue(loaded.adaptive_enabled)
            self.assertEqual(loaded.aggressive_offset_ticks, 4)

            panel.apply_runtime_status(
                {
                    'load_status': 'READY',
                    'active': True,
                    'algorithm': 'TWAP',
                    'adaptive_enabled': True,
                    'aggressive_offset_ticks': 4,
                    'config_source': 'STANDALONE_FILE',
                    'package_version': '0.2.0',
                    'api_version': 1,
                    'metrics': {
                        'total_plans': 1,
                        'active_plans': 0,
                        'completed_plans': 1,
                        'total_target_qty': 4,
                        'total_filled_qty': 4,
                        'total_unfilled_qty': 0,
                        'overall_fill_rate': 1.0,
                        'avg_slippage_ticks': '0.5',
                        'slippage_sample_count': 1,
                        'total_child_orders': 4,
                        'total_reprice_cancels': 1,
                        'recent_plans': [{
                            'contract_id': CODE, 'direction': 'BUY', 'algorithm': 'TWAP',
                            'adaptive_enabled': True, 'aggressive_offset_ticks': 4,
                            'target_qty': 4, 'filled_qty': 4, 'unfilled_qty': 0,
                            'fill_rate': 1.0, 'theory_reference_price': '5000',
                            'avg_fill_price': '5000.5', 'slippage_ticks': '0.5',
                            'reprice_cancel_count': 1, 'child_order_count': 4,
                            'status': 'FILLED', 'duration_ms': 12000,
                        }],
                    },
                },
                contracts=[CODE],
            )
            self.assertEqual(panel.metrics_table.rowCount(), 1)
            self.assertIn('0.5 Tick', panel.metrics_summary_label.text())


if __name__ == '__main__':
    unittest.main()
