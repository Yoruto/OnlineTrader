from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.dsv_core.transition import continuation_entry, ordinary_entry
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_runtime.startup_inference import infer_startup_symbol_state
from online_trader.runtime.startup_metadata import SDK_VERSION
from online_trader.scheduling.calendar import TradingCalendar


_BEIJING = timezone(timedelta(hours=8))


def _base_inputs():
    settings = load_confirmed_baseline()[0].to_settings()["trade"]
    spec = {"open_offset": "55", "stop_offset": "16", "profit_offset": "50", "order_volume": 1}
    state = {
        "position": None,
        "target_count": 0,
        "net_loss": "0",
        "day_stop": False,
        "last_signal_bar": None,
        "last_stop": None,
        "last_order_ms": None,
        "last_order_direction": None,
        "expiry_days_checked": 30,
        "night_had_open_fill": False,
    }
    market = {
        "opening_session": False,
        "session_open": "2026-11-09T09:00:00+08:00",
        "session_close": "2026-11-09T15:00:00+08:00",
        "available": 1000000,
        "margin_per_lot": 1000,
        "tick": {
            "native_time": "2026-11-09T09:05:00+08:00",
            "candle_id": "20261109-0905",
            "last": "1055",
            "open": "1055",
            "bid1": "1054",
            "ask1": "1055",
            "day_high": "1090",
            "day_low": "1000",
        },
    }
    frame = {"wall_time": "2026-11-09T09:05:00+08:00"}
    return state, frame, market, spec, settings


class DsvNewRequirementsTests(unittest.TestCase):
    def test_geometry_filter_blocks_on_exact_equality(self):
        """Rule 4: high - low >= 2 * opening - stop must block entry."""
        state, frame, market, spec, settings = _base_inputs()
        # 2 * 55 - 16 = 94; day_high=1094, day_low=1000 => range == 94
        market["tick"]["day_high"] = "1094"
        market["tick"]["day_low"] = "1000"
        market["tick"]["last"] = "1055"
        market["tick"]["ask1"] = "1055"
        res = ordinary_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertNotIn("target", res)
        self.assertTrue(res.get("geometry_block") or res["reason"] == "GEOMETRY_BLOCK")

    def test_empty_position_reaching_100pct_profit_is_blocked_by_geometry(self):
        """Rule 2: With default params, reaching 100% profit (range >= a + T = 105) blocks entry."""
        state, frame, market, spec, settings = _base_inputs()
        market["tick"]["day_high"] = "1105"
        market["tick"]["day_low"] = "1000"
        market["tick"]["last"] = "1055"
        res = ordinary_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertNotIn("target", res)
        self.assertTrue(res.get("geometry_block") or res["reason"] == "GEOMETRY_BLOCK")

    def test_morning_open_gap_over_3pct_without_night_fill_blocks_entry(self):
        """Rule 4: If night had no open fill, real morning open gap > 3% of open_offset blocks entry."""
        state, frame, market, spec, settings = _base_inputs()
        settings["no_open_after_open"] = False
        market["opening_session"] = True
        market["morning_open_price"] = "1057"
        market["tick"]["native_time"] = "2026-11-09T09:00:10+08:00"
        frame["wall_time"] = "2026-11-09T09:00:10+08:00"
        # theory LONG = 1000 + 55 = 1055; 3% of 55 = 1.65; open 1057 exceeds by 2 > 1.65 (<= 5% = 2.75)
        market["tick"]["last"] = "1057"
        market["tick"]["ask1"] = "1057"
        res = ordinary_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertEqual(res["reason"], "MORNING_OPEN_GAP_BLOCK")
        self.assertEqual(res.get("consume"), market["tick"]["candle_id"])
        self.assertNotIn("target", res)

        # If night had an open fill, 5% opening chase window still allows it
        state["night_had_open_fill"] = True
        res_with_fill = ordinary_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertIn("target", res_with_fill)

    def test_morning_open_gap_uses_real_open_price_not_last_price(self):
        """Real morning open within 3% must allow entry even when last moves beyond 3% (within 5% chase cap)."""
        state, frame, market, spec, settings = _base_inputs()
        settings["no_open_after_open"] = False
        market["opening_session"] = True
        market["session_open"] = "2026-11-09T09:30:00+08:00"
        market["session_close"] = "2026-11-09T11:30:00+08:00"
        market["morning_open_price"] = "4000.5"
        market["tick"].update(
            native_time="2026-11-09T09:30:20+08:00",
            candle_id="CFFEX.IF2612:20261109T0130",
            day_low="3945",
            day_high="4010",
            open="4000.5",
            last="4002",
            bid1="4001.8",
            ask1="4002",
        )
        frame["wall_time"] = "2026-11-09T09:30:20+08:00"
        # theory LONG = 3945 + 55 = 4000; open_gap = 0.5 <= 1.65; last - theory = 2 <= 3 (5% chase cap)
        res = ordinary_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertEqual(res["reason"], "NORMAL_ENTRY")
        self.assertIn("target", res)

    def test_missing_morning_open_price_waits_without_consuming_bar(self):
        """Missing morning open price must not fall back to last or night Quote.open, nor consume the bar."""
        state, frame, market, spec, settings = _base_inputs()
        settings["no_open_after_open"] = False
        market["opening_session"] = True
        market["session_open"] = "2026-11-09T09:30:00+08:00"
        market["session_close"] = "2026-11-09T11:30:00+08:00"
        market["tick"].pop("open", None)
        market["tick"]["native_time"] = "2026-11-09T09:30:10+08:00"
        frame["wall_time"] = "2026-11-09T09:30:10+08:00"
        market["tick"]["last"] = "1057"
        market["tick"]["ask1"] = "1057"
        res = ordinary_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertEqual(res["reason"], "MORNING_OPEN_PRICE_UNAVAILABLE")
        self.assertNotIn("consume", res)
        self.assertNotIn("target", res)

        # Explicit morning_open_price=None must not leak tick['open'] (e.g. night session Quote.open)
        market["morning_open_price"] = None
        market["tick"]["open"] = "1057"
        res_explicit_none = ordinary_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertEqual(res_explicit_none["reason"], "MORNING_OPEN_PRICE_UNAVAILABLE")
        self.assertNotIn("consume", res_explicit_none)
        self.assertNotIn("target", res_explicit_none)

    def test_morning_open_gap_not_blocked_after_chase_window(self):
        """Intraday rebound after morning chase window must not be blocked by morning open price."""
        state, frame, market, spec, settings = _base_inputs()
        settings["no_open_after_open"] = False
        market["opening_session"] = True
        market["session_open"] = "2026-11-09T09:30:00+08:00"
        market["session_close"] = "2026-11-09T11:30:00+08:00"
        market["morning_open_price"] = "4000"
        market["tick"].update(
            native_time="2026-11-09T10:30:00+08:00",
            candle_id="CFFEX.IF2612:20261109T0230",
            day_low="3940",
            day_high="4010",
            open="4000",
            last="3995",
            bid1="3994.8",
            ask1="3995",
        )
        frame["wall_time"] = "2026-11-09T10:30:00+08:00"
        # theory LONG = 3940 + 55 = 3995; morning_open - theory = 5 > 1.65, but 60m > 5m chase window
        res = ordinary_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertEqual(res["reason"], "NORMAL_ENTRY")
        self.assertIn("target", res)

    def test_night_opening_session_is_not_blocked_by_morning_open_gap(self):
        """Night opening session (21:00) must not be misclassified as morning open gap."""
        state, frame, market, spec, settings = _base_inputs()
        settings["no_open_after_open"] = False
        market["opening_session"] = True
        market["session_open"] = "2026-11-09T21:00:00+08:00"
        market["session_close"] = "2026-11-09T23:00:00+08:00"
        market["tick"].pop("open", None)
        market["tick"]["native_time"] = "2026-11-09T21:00:10+08:00"
        frame["wall_time"] = "2026-11-09T21:00:10+08:00"
        market["tick"]["last"] = "1057"
        market["tick"]["ask1"] = "1057"
        res = ordinary_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertNotIn(res["reason"], {"MORNING_OPEN_GAP_BLOCK", "MORNING_OPEN_PRICE_UNAVAILABLE"})
        self.assertIn("target", res)

    def test_continuation_geometry_filter_blocks_on_exact_equality(self):
        """Rule 4: continuation_entry must also block when high - low >= 2 * opening - stop."""
        state, frame, market, spec, settings = _base_inputs()
        settings["no_open_after_open"] = False
        market["opening_session"] = True
        market["morning_open_price"] = "1055"
        market["tick"]["native_time"] = "2026-11-09T09:00:10+08:00"
        frame["wall_time"] = "2026-11-09T09:00:10+08:00"
        market["tick"]["day_high"] = "1094"
        market["tick"]["day_low"] = "1000"
        market["tick"]["last"] = "1056"
        market["tick"]["ask1"] = "1056"
        state["night_reference"] = {"complete": True, "high": "1094", "low": "1000", "last": "1060"}
        res = continuation_entry(state, frame, market, spec, settings, active_symbols=0, open_symbols=0)
        self.assertIsNone(res)

    def test_startup_inference_sets_night_had_open_fill(self):
        """Standalone startup inference must preserve night_had_open_fill from today's night fills."""
        settings = load_confirmed_baseline()[0].to_settings()["trade"]
        spec = {"open_offset": "55", "stop_offset": "16", "profit_offset": "50", "order_volume": 1}
        market = {
            "opening_session": True,
            "session_open": "2026-11-10T01:00:00Z",
            "session_close": "2026-11-10T02:15:00Z",
            "long_qty": 0,
            "short_qty": 0,
            "long_today": 0,
            "long_historical": 0,
            "short_today": 0,
            "short_historical": 0,
        }
        windows = [
            {"trading_day": "2026-11-10", "open_utc": "2026-11-09T13:00:00Z", "close_utc": "2026-11-09T15:00:00Z"},
            {"trading_day": "2026-11-10", "open_utc": "2026-11-10T01:00:00Z", "close_utc": "2026-11-10T02:15:00Z"},
        ]
        night_trades = [
            {
                "trade_id": "t-open",
                "order_id": "o-open",
                "direction": "BUY",
                "offset": "OPEN",
                "quantity": 1,
                "price": "3500",
                "timestamp_utc": "2026-11-09T13:15:00Z",
                "trading_day": "2026-11-10",
            },
            {
                "trade_id": "t-close",
                "order_id": "o-close",
                "direction": "SELL",
                "offset": "CLOSETODAY",
                "quantity": 1,
                "price": "3510",
                "timestamp_utc": "2026-11-09T14:00:00Z",
                "trading_day": "2026-11-10",
            },
        ]
        res_night = infer_startup_symbol_state(
            contract_id="SHFE.rb2701",
            spec=spec,
            trade_settings=settings,
            trading_day="2026-11-10",
            market=market,
            today_trades=night_trades,
            session_windows=windows,
        )
        self.assertTrue(res_night["night_had_open_fill"])

        res_none = infer_startup_symbol_state(
            contract_id="CFFEX.IF2612",
            spec=spec,
            trade_settings=settings,
            trading_day="2026-11-10",
            market=market,
            today_trades=[],
            session_windows=windows[1:],
        )
        self.assertFalse(res_none["night_had_open_fill"])


class DsvSdkAdapterMorningOpenTests(unittest.TestCase):
    def _build_adapter(self, contract, sessions, quote, kline_rows):
        base = load_confirmed_baseline()[0].to_settings()
        base["symbols"] = [base["symbols"][0] | {
            "code": contract, "open_offset": 55, "stop_offset": 16, "profit_offset": 50, "order_volume": 1,
        }]
        profile = DsvProfile.from_settings(base)
        calendar = TradingCalendar.from_record({
            "schema_version": "TRADING_CALENDAR/1",
            "calendar_id": "morning-open-test",
            "calendar_version": "1",
            "complete": True,
            "coverage_from_utc": "2026-11-09T12:00:00Z",
            "coverage_to_utc": "2026-11-10T08:00:00Z",
            "contracts": [{"contract_id": contract, "sessions": sessions}],
        })
        serial = SimpleNamespace(iloc=kline_rows)
        position = SimpleNamespace(
            pos_long=0, pos_long_today=0, pos_long_his=0,
            pos_short=0, pos_short_today=0, pos_short_his=0, margin=0,
        )
        funds = SimpleNamespace(available=1000000, balance=1000000, margin=0, frozen_margin=0, risk_ratio=0)
        api = SimpleNamespace(
            get_quote=lambda _c: quote,
            get_kline_serial=lambda _c, _d, data_length=500: serial,
            get_position=lambda _c, account=None: position,
            get_account=lambda account=None: funds,
        )
        adapter = DsvSdkAdapter(
            api, object(), account_key="DEV:morning-open", profile=profile,
            calendar=calendar, sdk_version=SDK_VERSION,
        )
        return adapter, funds

    def test_day_only_contract_passes_quote_open_as_morning_open_price(self):
        contract = "CFFEX.IF2612"
        sessions = [{
            "session_id": "2026-11-10-day-0",
            "trading_day": "2026-11-10",
            "open_utc": "2026-11-10T01:30:00Z",
            "close_utc": "2026-11-10T03:30:00Z",
            "is_opening_session": True,
            "force_close_at_end": False,
        }]
        bar_ns = int(datetime(2026, 11, 10, 1, 30, tzinfo=timezone.utc).timestamp()) * 10**9
        quote = SimpleNamespace(
            datetime="2026-11-10 09:30:10.000000", expired=False,
            last_price=4002.0, open=4000.6, highest=4010.0, lowest=3945.0,
            bid_price1=4001.8, ask_price1=4002.0, price_tick=0.2,
            lower_limit=3600.0, upper_limit=4400.0, volume_multiple=300, margin=150000.0,
        )
        adapter, funds = self._build_adapter(contract, sessions, quote, [{"datetime": bar_ns, "open": 4000.6}])
        now = datetime(2026, 11, 10, 1, 30, 10, tzinfo=timezone.utc)
        market = adapter._market(contract, "2026-11-10", now, funds, {}, False, {}, quote_time=now)
        self.assertEqual(market["morning_open_price"], "4000.6")
        self.assertEqual(market["ticks"][0]["open"], "4000.6")

        # Missing Quote.open -> explicit None (never falls back to last_price)
        quote.open = float("nan")
        market_missing = adapter._market(contract, "2026-11-10", now, funds, {}, False, {}, quote_time=now)
        self.assertIn("morning_open_price", market_missing)
        self.assertIsNone(market_missing["morning_open_price"])
        self.assertIsNone(market_missing["ticks"][0]["open"])

    def test_night_session_contract_uses_morning_first_bar_open_not_night_quote_open(self):
        contract = "SHFE.rb2701"
        sessions = [
            {
                "session_id": "2026-11-10-night-0",
                "trading_day": "2026-11-10",
                "open_utc": "2026-11-09T13:00:00Z",
                "close_utc": "2026-11-09T15:00:00Z",
                "is_opening_session": True,
                "force_close_at_end": False,
            },
            {
                "session_id": "2026-11-10-day-0",
                "trading_day": "2026-11-10",
                "open_utc": "2026-11-10T01:00:00Z",
                "close_utc": "2026-11-10T02:15:00Z",
                "is_opening_session": True,
                "force_close_at_end": False,
            },
        ]
        night_ns = int(datetime(2026, 11, 9, 13, 0, tzinfo=timezone.utc).timestamp()) * 10**9
        morning_ns = int(datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc).timestamp()) * 10**9
        # Quote.open holds the previous night's 21:00 open (3500), while 09:00 bar open is 3520.
        quote = SimpleNamespace(
            datetime="2026-11-10 09:00:10.000000", expired=False,
            last_price=3522.0, open=3500.0, highest=3540.0, lowest=3460.0,
            bid_price1=3521.0, ask_price1=3522.0, price_tick=1.0,
            lower_limit=3200.0, upper_limit=3800.0, volume_multiple=10, margin=4000.0,
        )
        rows = [{"datetime": night_ns, "open": 3500.0}]
        adapter, funds = self._build_adapter(contract, sessions, quote, rows)
        now = datetime(2026, 11, 10, 1, 0, 10, tzinfo=timezone.utc)

        # Before 09:00 1m bar arrives, morning_open_price must stay None (do not leak night Quote.open=3500)
        market_before_bar = adapter._market(contract, "2026-11-10", now, funds, {}, False, {}, quote_time=now)
        self.assertIn("morning_open_price", market_before_bar)
        self.assertIsNone(market_before_bar["morning_open_price"])
        self.assertEqual(market_before_bar["ticks"][0]["open"], "3500")

        # Once 09:00 1m bar arrives, morning_open_price uses the 09:00 bar's open (3520)
        rows.append({"datetime": morning_ns, "open": 3520.0})
        market_with_bar = adapter._market(contract, "2026-11-10", now, funds, {}, False, {}, quote_time=now)
        self.assertEqual(market_with_bar["morning_open_price"], "3520")
        self.assertEqual(market_with_bar["ticks"][0]["open"], "3500")

    def test_night_had_open_fill_ignores_prior_day_carryover_and_tracks_current_night_open_trade(self):
        from pathlib import Path
        import tempfile
        from online_trader.dsv_runtime.controller import ExplicitOrderController
        from online_trader.dsv_runtime.runner import DsvSession, initial_state
        from online_trader.dsv_storage.journal import Journal

        contract = "SHFE.rb2701"
        day1 = "2026-11-09"
        day2 = "2026-11-10"
        state = initial_state(day1, [contract])
        row = state["symbols"][contract]
        row["night_had_open_fill"] = True
        row["position"] = {
            "id": "pos-carry",
            "target_id": "target-carry",
            "target_revision": 1,
            "contract_id": contract,
            "direction": "LONG",
            "quantity": 1,
            "owned": 1,
            "entry_filled": 1,
            "entry_notional": "3500",
            "theory": "3500",
            "cap": "3510",
            "stop": "20",
            "profit": "50",
            "mode": "ACTIVE",
            "order_ms": 0,
            "submitted_at": str(datetime(2026, 11, 9, 1, 5, tzinfo=timezone.utc).timestamp()),
            "context_at": str(datetime(2026, 11, 9, 1, 5, tzinfo=timezone.utc).timestamp()),
            "children": [],
            "entry_stopped": False,
            "peak": "3500",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "open_day": day1,
            "fills": [{
                "event_seq": 1,
                "contract_id": contract,
                "child_order_id": "child-day1",
                "direction": "LONG",
                "trade_key": [day1, "ord-1", "trd-1"],
                "trading_day": day1,
                "quantity": 1,
                "price": "3500",
                "effect": "OPEN",
                "offset_kind": "OPEN",
            }],
        }

        runtime = DsvSession.__new__(DsvSession)
        runtime._trade = load_confirmed_baseline()[0].to_settings()["trade"]
        runtime._trade.update(
            entry_slip_abort=False, protect_80_enabled=False, half_close_enabled=False,
            stale_force_close_seconds="0", stop_day_on_profit=False,
        )
        runtime._sdk_port = None
        runtime._roll_day(state, day2)
        row = state["symbols"][contract]
        self.assertFalse(row["night_had_open_fill"])
        self.assertIsNotNone(row["position"])

        # Enter day2 night session with carryover position from day1 -> must stay False!
        night_market = {
            "contract_id": contract,
            "session_open": "2026-11-09T13:00:00Z",  # 21:00 Beijing (night session of day2)
            "session_close": "2026-11-09T15:00:00Z",
            "tick": {
                "native_time": "2026-11-09T13:05:00Z",
                "last": "3505", "bid1": "3504", "ask1": "3505",
                "day_high": "3510", "day_low": "3495",
                "lower_limit": "3200", "upper_limit": "3800", "tick_size": "1",
            },
        }
        frame = {"wall_time": "2026-11-09T13:05:00Z", "monotonic_ms": "1000"}
        spec = {"open_offset": "55", "stop_offset": "20", "profit_offset": "50",
                "half_close_ratio": "0.4", "hysteresis_points": "0", "order_volume": 1}
        runtime._maintain_position(row, row["position"], night_market, frame, spec, trading_day=day2)
        self.assertFalse(row["night_had_open_fill"])

        # Contrast: a genuine night OPEN fill on day2 sets night_had_open_fill=True immediately on trade accept
        with tempfile.TemporaryDirectory() as tmp:
            scope = {"account_key": "DEV:night-fill", "provider": "OFFLINE", "trading_day": day2}
            state2 = initial_state(day2, [contract])
            journal = Journal(Path(tmp) / "journal.sqlite", scope, state2)
            try:
                ctrl = ExplicitOrderController(scope, journal, SimpleNamespace())
                row2 = state2["symbols"][contract]
                row2["position"] = row["position"] | {
                    "id": "pos-night2", "owned": 0, "entry_filled": 0, "entry_notional": "0",
                    "open_day": day2, "fills": [], "children": [],
                }
                effect = ctrl.new_order(state2, row2["position"], night_market, "OPEN", 1, "3505", "OPEN")
                child_id = effect["child_order_id"]
                state2["orders"][child_id].update(send_state="NATIVE_SEEN", native_id="nat-night-1")
                night_fill_ns = int(datetime(2026, 11, 9, 13, 10, tzinfo=timezone.utc).timestamp()) * 10**9
                ctrl.accept_native(state2, [{
                    "kind": "TRADE",
                    "child_order_id": child_id,
                    "native_order_id": "nat-night-1",
                    "native_trade_id": "trd-night-1",
                    "quantity": 1,
                    "price": "3505",
                    "trading_day": day2,
                    "source_time_ns": str(night_fill_ns),
                }])
                self.assertTrue(row2["night_had_open_fill"])
            finally:
                journal.close()

    def test_delayed_night_open_fill_detected_in_morning_and_missing_timestamp_not_forced_true(self):
        from online_trader.dsv_runtime.runner import DsvSession

        day = "2026-11-10"
        morning_market = {
            "contract_id": "SHFE.rb2605",
            "session_open": "2026-11-10T01:00:00Z",  # 09:00 Beijing (day session)
            "session_close": "2026-11-10T03:30:00Z",
        }
        night_market = {
            "contract_id": "SHFE.rb2605",
            "session_open": "2026-11-09T13:00:00Z",  # 21:00 Beijing (night session)
            "session_close": "2026-11-09T15:00:00Z",
        }
        night_fill_ns = int(datetime(2026, 11, 9, 13, 15, tzinfo=timezone.utc).timestamp()) * 10**9
        # Delayed night fill evaluated during morning session must still be recognized as night open fill
        pos_delayed_night = {
            "entry_filled": 1,
            "open_day": day,
            "fills": [{"effect": "OPEN", "trading_day": day, "source_time_ns": str(night_fill_ns)}],
        }
        self.assertTrue(DsvSession._has_current_day_night_open_fill(pos_delayed_night, morning_market, day))

        # Missing or invalid source_time_ns must NOT blindly return True
        pos_missing_ts = {
            "entry_filled": 1,
            "open_day": day,
            "fills": [{"effect": "OPEN", "trading_day": day, "source_time_ns": None}],
        }
        self.assertFalse(DsvSession._has_current_day_night_open_fill(pos_missing_ts, night_market, day))
        self.assertFalse(DsvSession._has_current_day_night_open_fill(pos_missing_ts, morning_market, day))


if __name__ == "__main__":
    unittest.main()
