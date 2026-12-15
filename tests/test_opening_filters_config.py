"""Individual fake-data tests for every configurable opening/entry filter (enabled vs disabled)."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import unittest

from PySide6.QtWidgets import QApplication

from online_trader.configuration.dsv import DsvProfile, OPTIONAL_TRADE_DEFAULTS
from online_trader.configuration.repository import merge_settings, settings_diff
from online_trader.desktop.trade_parameters_panel import TradeParametersPanel
from online_trader.dsv_core.transition import continuation_entry, ordinary_entry
from online_trader.errors import TraderError


def _base_trade_settings(**overrides) -> dict:
    profile = DsvProfile.from_dsv_json('{}')
    trade = copy.deepcopy(profile.to_record()['settings']['trade'])
    trade['no_open_after_open'] = False
    trade['no_open_before_close_minutes'] = '0'
    trade['max_quote_age_seconds'] = '0'
    trade['entry_slip_ratio'] = '0.2'
    trade['chase_slip_ratio'] = '0.2'
    trade['chase_window_minutes'] = '5'
    trade['no_chase_after_act'] = False
    trade['open_jump_block_ratio'] = '0.8'
    trade.update(overrides)
    return trade


def _base_spec(**overrides) -> dict:
    spec = {
        'name': '豆油',
        'code': 'DCE.y2705',
        'open_offset': '100',
        'stop_offset': '20',
        'profit_offset': '80',
        'order_volume': 1,
        'half_close_ratio': '0.5',
        'hysteresis_points': '0',
    }
    spec.update(overrides)
    return spec


def _base_state(**overrides) -> dict:
    state = {
        'position': None,
        'target_count': 0,
        'net_loss': '0',
        'day_stop': False,
        'last_signal_bar': None,
        'last_stop': None,
        'last_order_ms': None,
        'last_order_direction': None,
        'night_had_open_fill': False,
        'stop_streak': 0,
        'continuation_stopped': False,
        'continuation_done': False,
    }
    state.update(overrides)
    return state


def _base_frame(now_utc: str = '2026-12-09T01:02:00Z') -> dict:
    return {'now_utc': now_utc, 'wall_time': now_utc, 'trading_day': '2026-12-09'}


def _base_market(
    *,
    last: str = '8105',
    day_high: str = '8110',
    day_low: str = '8000',
    ask1: str | None = None,
    bid1: str | None = None,
    upper_limit: str = '9000',
    lower_limit: str = '7000',
    tick_size: str = '2',
    native_time: str = '2026-12-09T01:02:00Z',
    session_open: str = '2026-12-09T01:00:00Z',
    session_close: str = '2026-12-09T07:00:00Z',
    opening_session: bool = True,
    morning_open_price: str | None = '8100',
    opening_obs_utc: str | None = None,
    night: dict | None = None,
) -> dict:
    tick = {
        'last': last,
        'day_high': day_high,
        'day_low': day_low,
        'ask1': ask1 or last,
        'bid1': bid1 or last,
        'upper_limit': upper_limit,
        'lower_limit': lower_limit,
        'tick_size': tick_size,
        'native_time': native_time,
        'candle_id': '2026-12-09-09:02',
    }
    wall_reads = {}
    if opening_obs_utc is not None:
        wall_reads['opening_observation'] = opening_obs_utc
    market = {
        'tick': tick,
        'session_open': session_open,
        'session_close': session_close,
        'opening_session': opening_session,
        'multiplier': '10',
        'margin_per_lot': '5000',
        'available': '1000000',
        'equity': '1000000',
        'risk_ratio': '0.1',
        'wall_reads': wall_reads,
    }
    if morning_open_price is not None:
        market['morning_open_price'] = morning_open_price
    if night is not None:
        market['night'] = night
    return market


class OpeningFiltersConfigTests(unittest.TestCase):
    # --- 1. Morning open gap block ---
    def test_1a_morning_open_gap_block_enabled_blocks_entry(self):
        # theory = 8000 + 100 = 8100; morning_open_price = 8105 -> gap = 5 > 100 * 0.03 (3)
        settings = _base_trade_settings(morning_open_gap_block_enabled=True, morning_open_gap_ratio='0.03')
        result = ordinary_entry(
            _base_state(), _base_frame(), _base_market(last='8105', morning_open_price='8105'),
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(result['reason'], 'MORNING_OPEN_GAP_BLOCK')

    def test_1b_morning_open_gap_block_disabled_allows_entry(self):
        settings = _base_trade_settings(morning_open_gap_block_enabled=False, morning_open_gap_ratio='0.03')
        result = ordinary_entry(
            _base_state(), _base_frame(), _base_market(last='8105', morning_open_price='8105'),
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(result['reason'], 'NORMAL_ENTRY')
        self.assertEqual(result['target']['direction'], 'LONG')

    def test_1c_morning_open_gap_ratio_custom_threshold(self):
        # gap = 5 (5% of open_offset 100): blocked at 0.03, allowed at 0.1
        settings = _base_trade_settings(morning_open_gap_block_enabled=True, morning_open_gap_ratio='0.1')
        result = ordinary_entry(
            _base_state(), _base_frame(), _base_market(last='8105', morning_open_price='8105'),
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(result['reason'], 'NORMAL_ENTRY')

    # --- 2. First-minute jump day-stop ---
    def test_2a_first_minute_jump_block_enabled_sets_day_stop(self):
        # theory LONG = 8100, profit = 80, open_jump_block_ratio = 0.8 -> jump >= 8164
        settings = _base_trade_settings(
            first_minute_jump_block_enabled=True,
            first_minute_observation_seconds='60',
            open_jump_block_ratio='0.8',
            morning_open_gap_block_enabled=False,
            entry_slip_ratio='0.9',
            chase_slip_ratio='0.9',
        )
        market = _base_market(
            last='8170', day_high='8170', day_low='8000',
            native_time='2026-12-09T01:00:30Z',
            opening_obs_utc='2026-12-09T01:00:30Z',
        )
        result = ordinary_entry(
            _base_state(), _base_frame('2026-12-09T01:00:30Z'), market,
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertTrue(result.get('day_stop'))
        self.assertEqual(result.get('day_stop_reason'), 'FIRST_MINUTE_JUMP_DAY_STOP')

    def test_2b_first_minute_jump_block_disabled_does_not_day_stop(self):
        settings = _base_trade_settings(
            first_minute_jump_block_enabled=False,
            first_minute_observation_seconds='60',
            open_jump_block_ratio='0.8',
            morning_open_gap_block_enabled=False,
            entry_slip_ratio='0.9',
            chase_slip_ratio='0.9',
        )
        market = _base_market(
            last='8170', day_high='8170', day_low='8000',
            native_time='2026-12-09T01:00:30Z',
            opening_obs_utc='2026-12-09T01:00:30Z',
        )
        result = ordinary_entry(
            _base_state(), _base_frame('2026-12-09T01:00:30Z'), market,
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertFalse(result.get('day_stop'))
        self.assertEqual(result['reason'], 'NORMAL_ENTRY')

    def test_2c_first_minute_observation_seconds_custom_window(self):
        # At t=45s: observation window=30s should NOT trigger jump day-stop
        settings = _base_trade_settings(
            first_minute_jump_block_enabled=True,
            first_minute_observation_seconds='30',
            open_jump_block_ratio='0.8',
            morning_open_gap_block_enabled=False,
            entry_slip_ratio='0.9',
            chase_slip_ratio='0.9',
        )
        market = _base_market(
            last='8170', day_high='8170', day_low='8000',
            native_time='2026-12-09T01:00:45Z',
            opening_obs_utc='2026-12-09T01:00:45Z',
        )
        result = ordinary_entry(
            _base_state(), _base_frame('2026-12-09T01:00:45Z'), market,
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertFalse(result.get('day_stop'))
        self.assertEqual(result['reason'], 'NORMAL_ENTRY')

    # --- 3. First-minute hysteresis lock ---
    def test_3a_first_minute_hysteresis_enabled_blocks_when_near_line(self):
        # day_low=8000, day_high=8102, O=100, S=20 -> 2O-S=180 > amp(102)
        # LONG=8100, last=8102 (1 tick <= 1.5 ticks), hysteresis_points=120 -> locks need_hyst
        settings = _base_trade_settings(
            first_minute_hysteresis_enabled=True,
            first_minute_hysteresis_ticks='1.5',
            first_minute_observation_seconds='60',
            morning_open_gap_block_enabled=False,
        )
        market = _base_market(
            last='8102', day_high='8102', day_low='8000', tick_size='2',
            native_time='2026-12-09T01:00:20Z',
            opening_obs_utc='2026-12-09T01:00:20Z',
        )
        state = _base_state()
        result = ordinary_entry(
            state, _base_frame('2026-12-09T01:00:20Z'), market,
            _base_spec(hysteresis_points='120'),
            settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(result['reason'], 'HYSTERESIS_NOT_READY')
        self.assertTrue(state['need_hyst'])

    def test_3b_first_minute_hysteresis_disabled_allows_entry_and_clears_lock(self):
        settings = _base_trade_settings(
            first_minute_hysteresis_enabled=False,
            first_minute_hysteresis_ticks='1.5',
            first_minute_observation_seconds='60',
            morning_open_gap_block_enabled=False,
        )
        market = _base_market(
            last='8102', day_high='8102', day_low='8000', tick_size='2',
            native_time='2026-12-09T01:00:20Z',
            opening_obs_utc='2026-12-09T01:00:20Z',
        )
        state = _base_state(opening_observation_start='2026-12-09T01:00:00Z', need_hyst=True)
        result = ordinary_entry(
            state, _base_frame('2026-12-09T01:00:20Z'), market,
            _base_spec(hysteresis_points='120'),
            settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(result['reason'], 'NORMAL_ENTRY')
        self.assertFalse(state['need_hyst'])

    def test_3c_first_minute_hysteresis_ticks_custom_threshold(self):
        # last=8104 (2 ticks from LONG=8100): passes at 1.5 ticks (3), locks at 2.5 ticks (5)
        market = _base_market(
            last='8104', day_high='8104', day_low='8000', tick_size='2',
            native_time='2026-12-09T01:00:20Z',
            opening_obs_utc='2026-12-09T01:00:20Z',
        )
        spec = _base_spec(hysteresis_points='120')
        s_loose = _base_trade_settings(
            first_minute_hysteresis_enabled=True,
            first_minute_hysteresis_ticks='1.5',
            morning_open_gap_block_enabled=False,
        )
        r_pass = ordinary_entry(
            _base_state(), _base_frame('2026-12-09T01:00:20Z'), market,
            spec, s_loose, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(r_pass['reason'], 'NORMAL_ENTRY')

        s_wide = _base_trade_settings(
            first_minute_hysteresis_enabled=True,
            first_minute_hysteresis_ticks='2.5',
            morning_open_gap_block_enabled=False,
        )
        r_lock = ordinary_entry(
            _base_state(), _base_frame('2026-12-09T01:00:20Z'), market,
            spec, s_wide, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(r_lock['reason'], 'HYSTERESIS_NOT_READY')

    # --- 4. Geometry amplitude filter (2O - S) ---
    def test_4a_geometry_filter_enabled_blocks_ordinary_continuation_and_startup_inference(self):
        # O=100, S=20 -> 2O-S=180; day_high-day_low = 8190 - 8000 = 190 >= 180
        settings = _base_trade_settings(geometry_filter_enabled=True, morning_open_gap_block_enabled=False)
        market = _base_market(
            last='8105', day_high='8190', day_low='8000',
            night={'complete': True, 'high': '8190', 'low': '8000', 'last': '8105', 'fallback': None},
        )
        r_ord = ordinary_entry(
            _base_state(), _base_frame(), market,
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(r_ord['reason'], 'GEOMETRY_BLOCK')
        r_cont = continuation_entry(
            _base_state(night_reference={'complete': True, 'high': '8190', 'low': '8000', 'last': '8105', 'fallback': None}),
            _base_frame(), market,
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertIsNone(r_cont)

    def test_4b_geometry_filter_disabled_allows_ordinary_and_continuation_entry(self):
        settings = _base_trade_settings(geometry_filter_enabled=False, morning_open_gap_block_enabled=False)
        market = _base_market(
            last='8105', day_high='8190', day_low='8000',
            night={'complete': True, 'high': '8190', 'low': '8000', 'last': '8105', 'fallback': None},
        )
        r_ord = ordinary_entry(
            _base_state(), _base_frame(), market,
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(r_ord['reason'], 'NORMAL_ENTRY')
        r_cont = continuation_entry(
            _base_state(night_reference={'complete': True, 'high': '8190', 'low': '8000', 'last': '8105', 'fallback': None}),
            _base_frame(), market,
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertIsNotNone(r_cont)

    # --- 5. Near limit-up/limit-down block ---
    def test_5a_near_limit_block_enabled_blocks_when_within_ratio(self):
        # upper_limit = 8150, last = 8105 -> (8150 - 8105) / 8150 = 0.00552 < 0.01
        settings = _base_trade_settings(
            near_limit_block_enabled=True,
            near_limit_ratio='0.01',
            take_profit_limit_block_enabled=False,
            morning_open_gap_block_enabled=False,
        )
        result = ordinary_entry(
            _base_state(), _base_frame(), _base_market(last='8105', upper_limit='8150'),
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(result['reason'], 'QUOTE_NEAR_LIMIT')

    def test_5b_near_limit_block_disabled_and_custom_ratio_allow_entry(self):
        s_off = _base_trade_settings(
            near_limit_block_enabled=False,
            near_limit_ratio='0.01',
            take_profit_limit_block_enabled=False,
            morning_open_gap_block_enabled=False,
        )
        r_off = ordinary_entry(
            _base_state(), _base_frame(), _base_market(last='8105', upper_limit='8150'),
            _base_spec(), s_off, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(r_off['reason'], 'NORMAL_ENTRY')

        s_narrow = _base_trade_settings(
            near_limit_block_enabled=True,
            near_limit_ratio='0.002',
            take_profit_limit_block_enabled=False,
            morning_open_gap_block_enabled=False,
        )
        r_narrow = ordinary_entry(
            _base_state(), _base_frame(), _base_market(last='8105', upper_limit='8150'),
            _base_spec(), s_narrow, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(r_narrow['reason'], 'NORMAL_ENTRY')

    # --- 6. Take-profit outside limit block ---
    def test_6a_take_profit_limit_block_enabled_blocks_entry(self):
        # theory LONG = 8100, profit = 80 -> tp = 8180 > upper_limit = 8170
        # Meanwhile (8170 - 8100) / 8170 = 0.00856 -> disable near_limit to isolate TP limit check
        settings = _base_trade_settings(
            take_profit_limit_block_enabled=True,
            near_limit_block_enabled=False,
            morning_open_gap_block_enabled=False,
        )
        result = ordinary_entry(
            _base_state(), _base_frame(), _base_market(last='8105', upper_limit='8170'),
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(result['reason'], 'TAKE_PROFIT_OUTSIDE_LIMIT')

    def test_6b_take_profit_limit_block_disabled_allows_entry(self):
        settings = _base_trade_settings(
            take_profit_limit_block_enabled=False,
            near_limit_block_enabled=False,
            morning_open_gap_block_enabled=False,
        )
        result = ordinary_entry(
            _base_state(), _base_frame(), _base_market(last='8105', upper_limit='8170'),
            _base_spec(), settings, active_symbols=1, open_symbols=0,
        )
        self.assertEqual(result['reason'], 'NORMAL_ENTRY')

    # --- 7. DsvProfile schema compatibility & validation ---
    def test_7_profile_preserves_legacy_hash_and_validates_new_optional_fields(self):
        legacy = DsvProfile.from_dsv_json('{}')
        legacy_trade = legacy.to_record()['settings']['trade']
        for key in OPTIONAL_TRADE_DEFAULTS:
            self.assertNotIn(key, legacy_trade)

        rec = copy.deepcopy(legacy.to_record())
        rec['settings']['trade'].update({
            'morning_open_gap_block_enabled': False,
            'morning_open_gap_ratio': '0.05',
            'first_minute_jump_block_enabled': False,
            'first_minute_observation_seconds': '45',
            'first_minute_hysteresis_enabled': False,
            'first_minute_hysteresis_ticks': '2.5',
            'geometry_filter_enabled': False,
            'near_limit_block_enabled': False,
            'near_limit_ratio': '0.005',
            'take_profit_limit_block_enabled': False,
        })
        updated = DsvProfile.from_record(rec)
        roundtrip = DsvProfile.from_json(updated.to_json())
        self.assertEqual(roundtrip.content_hash, updated.content_hash)
        self.assertFalse(roundtrip.to_record()['settings']['trade']['geometry_filter_enabled'])
        self.assertEqual(roundtrip.to_record()['settings']['trade']['morning_open_gap_ratio'], '0.05')

        # Reject invalid ratio > 1
        bad = copy.deepcopy(legacy.to_record())
        bad['settings']['trade']['morning_open_gap_ratio'] = '1.5'
        with self.assertRaises(TraderError):
            DsvProfile.from_record(bad)


class TradeParametersPanelOpeningFiltersUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_8_panel_loads_defaults_toggles_each_switch_and_persists_profile(self):
        legacy = DsvProfile.from_dsv_json('{}')
        panel = TradeParametersPanel(runtime_mode=True)
        try:
            panel.load_profile(legacy)
            # Legacy profile without optional keys must load defaults cleanly with zero dirty diff
            for key, default in OPTIONAL_TRADE_DEFAULTS.items():
                if isinstance(default, bool):
                    self.assertEqual(panel.parameter_switches[key].isChecked(), default, key)
                else:
                    self.assertEqual(panel.parameter_fields[key].text().strip(), str(default), key)
            self.assertEqual(panel.build_profile().content_hash, legacy.content_hash)

            # Shared observation window stays enabled until BOTH jump and hysteresis switches are unchecked
            panel.parameter_switches['first_minute_jump_block_enabled'].setChecked(False)
            self.assertFalse(panel.parameter_fields['open_jump_block_ratio'].isEnabled())
            self.assertTrue(panel.parameter_fields['first_minute_observation_seconds'].isEnabled())
            panel.parameter_switches['first_minute_hysteresis_enabled'].setChecked(False)
            self.assertFalse(panel.parameter_fields['first_minute_observation_seconds'].isEnabled())
            self.assertFalse(panel.parameter_fields['first_minute_hysteresis_ticks'].isEnabled())

            # Toggle consecutive-loss switch disables/enables companion integer field and validates bounds
            self.assertTrue(panel.parameter_switches['consecutive_loss_stop_enabled'].isChecked())
            self.assertEqual(panel.parameter_fields['max_consecutive_loss_stops'].text().strip(), '2')
            panel.parameter_switches['consecutive_loss_stop_enabled'].setChecked(False)
            self.assertFalse(panel.parameter_fields['max_consecutive_loss_stops'].isEnabled())
            panel.parameter_switches['consecutive_loss_stop_enabled'].setChecked(True)
            self.assertTrue(panel.parameter_fields['max_consecutive_loss_stops'].isEnabled())
            panel.parameter_switches['consecutive_loss_stop_enabled'].setChecked(False)
            panel.parameter_fields['max_consecutive_loss_stops'].setText('3')

            # Toggle remaining switches and custom values
            panel.parameter_switches['morning_open_gap_block_enabled'].setChecked(False)
            self.assertFalse(panel.parameter_fields['morning_open_gap_ratio'].isEnabled())
            panel.parameter_switches['geometry_filter_enabled'].setChecked(False)
            panel.parameter_switches['near_limit_block_enabled'].setChecked(False)
            self.assertFalse(panel.parameter_fields['near_limit_ratio'].isEnabled())
            panel.parameter_switches['take_profit_limit_block_enabled'].setChecked(False)

            built = panel.build_profile()
            trade = built.to_record()['settings']['trade']
            self.assertIs(trade['consecutive_loss_stop_enabled'], False)
            self.assertEqual(trade['max_consecutive_loss_stops'], 3)
            for sw in (
                'consecutive_loss_stop_enabled',
                'morning_open_gap_block_enabled',
                'first_minute_jump_block_enabled',
                'first_minute_hysteresis_enabled',
                'geometry_filter_enabled',
                'near_limit_block_enabled',
                'take_profit_limit_block_enabled',
            ):
                self.assertIs(trade[sw], False, sw)

            # Negative max_consecutive_loss_stops in DsvProfile and UI must both fail closed (0 means unlimited)
            bad_neg = copy.deepcopy(built.to_record())
            bad_neg['settings']['trade']['max_consecutive_loss_stops'] = -1
            with self.assertRaises(TraderError):
                DsvProfile.from_record(bad_neg)
            panel.parameter_switches['consecutive_loss_stop_enabled'].setChecked(True)
            panel.parameter_fields['max_consecutive_loss_stops'].setText('-1')
            with self.assertRaises(ValueError):
                panel.build_profile()
            panel.parameter_switches['consecutive_loss_stop_enabled'].setChecked(False)
            panel.parameter_fields['max_consecutive_loss_stops'].setText('3')

            # Reloading the built profile reflects all unchecked switches with zero dirty diff
            panel.load_profile(built, active_profile=built)
            self.assertEqual(panel._compute_changed_keys()[0], [])
        finally:
            panel.deleteLater()
            self.app.processEvents()

    def test_settings_diff_and_merge_roundtrip_optional_trade_keys(self) -> None:
        legacy = DsvProfile.from_dsv_json('{}')
        legacy_settings = legacy.to_record()['settings']
        for key in OPTIONAL_TRADE_DEFAULTS:
            self.assertNotIn(key, legacy_settings['trade'])

        desired_settings = copy.deepcopy(legacy_settings)
        desired_settings['trade']['morning_open_gap_block_enabled'] = False
        desired_settings['trade']['morning_open_gap_ratio'] = '0.05'
        desired_settings['trade']['geometry_filter_enabled'] = False
        desired_settings['trade']['take_profit_limit_block_enabled'] = False
        desired_settings['trade']['consecutive_loss_stop_enabled'] = False
        desired_settings['trade']['max_consecutive_loss_stops'] = 4
        desired = DsvProfile.from_record({'schema_version': 'DSV_SETTINGS/1', 'settings': desired_settings})

        overrides = settings_diff(legacy_settings, desired.to_record()['settings'])
        self.assertEqual(
            overrides,
            {
                'trade': {
                    'consecutive_loss_stop_enabled': False,
                    'geometry_filter_enabled': False,
                    'max_consecutive_loss_stops': 4,
                    'morning_open_gap_block_enabled': False,
                    'morning_open_gap_ratio': '0.05',
                    'take_profit_limit_block_enabled': False,
                },
            },
        )
        merged = merge_settings(legacy_settings, overrides)
        reloaded = DsvProfile.from_record({'schema_version': 'DSV_SETTINGS/1', 'settings': merged})
        self.assertEqual(reloaded.content_hash, desired.content_hash)

        # Unknown keys in trade must still be rejected by both diff and merge
        bad_desired = copy.deepcopy(legacy_settings)
        bad_desired['trade']['unknown_bogus_flag'] = True
        with self.assertRaises(TraderError) as ctx:
            settings_diff(legacy_settings, bad_desired)
        self.assertEqual(ctx.exception.code, 'E_RUNTIME_CONFIG')
        with self.assertRaises(ValueError):
            merge_settings(legacy_settings, {'trade': {'unknown_bogus_flag': True}})


if __name__ == '__main__':
    unittest.main()
