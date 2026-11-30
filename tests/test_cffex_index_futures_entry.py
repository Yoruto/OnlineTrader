"""CFFEX stock index futures (IF/IH/IC/IM) opening-capability integration tests.

Verifies real production DsvSdkAdapter -> DsvSession -> dsv_core.transition ->
ExplicitOrderController across 0.2 tick alignment, margin source observability
(QUOTE_INTERNAL vs ESTIMATED_15PCT), open-specific volume bounds, intraday
open_limit enforcement, broker rejection handling, partial-fill exchange cancel,
and unfilled open timeout.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from uuid import uuid4

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.dsv_runtime.order_diagnostics import (
    attach_order_blocking_log,
    classify_broker_rejection,
)
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.runtime.startup_metadata import SDK_VERSION
from online_trader.scheduling.calendar import TradingCalendar


DAY = "2026-11-13"
BEIJING = timezone(timedelta(hours=8))


class _FakeClock:
    def __init__(self, utc_iso, monotonic_ms=0):
        self.utc = datetime.fromisoformat(utc_iso)
        self.monotonic_ms = monotonic_ms

    def __call__(self):
        return self.utc, self.monotonic_ms

    def advance(self, milliseconds):
        self.utc += timedelta(milliseconds=milliseconds)
        self.monotonic_ms += milliseconds


class _CffexSdk:
    def __init__(
        self,
        contract,
        *,
        multiplier=300,
        last=4000.6,
        open_price=4000.4,
        day_low=3945.2,
        day_high=4010.0,
        margin=144000.0,
        available=1_000_000.0,
        min_vol=1,
        max_vol=20,
        open_min_vol=0,
        open_max_vol=0,
        open_limit=0,
    ):
        self.contract = contract
        self.quote = SimpleNamespace(
            datetime="",
            expired=False,
            last_price=last,
            open=open_price,
            highest=day_high,
            lowest=day_low,
            bid_price1=round(last - 0.2, 1),
            ask_price1=last,
            price_tick=0.2,
            lower_limit=round(int(last * 0.9 / 0.2) * 0.2, 1),
            upper_limit=round(int(last * 1.1 / 0.2) * 0.2, 1),
            volume_multiple=multiplier,
            margin=margin,
            min_limit_order_volume=min_vol,
            max_limit_order_volume=max_vol,
            open_min_limit_order_volume=open_min_vol,
            open_max_limit_order_volume=open_max_vol,
            open_limit=open_limit,
        )
        self.klines = SimpleNamespace(iloc=[{"datetime": 0, "open": open_price}])
        self.position = SimpleNamespace(
            pos_long=0,
            pos_long_today=0,
            pos_long_his=0,
            pos_short=0,
            pos_short_today=0,
            pos_short_his=0,
            margin=0,
        )
        self.funds = SimpleNamespace(
            available=available,
            balance=available,
            margin=0,
            frozen_margin=0,
            risk_ratio=0,
        )
        self.orders = {}
        self.trades = {}
        self.calls = []

    def update_quote(self, utc_iso, *, last=None, bid1=None, ask1=None):
        quote_time = datetime.fromisoformat(utc_iso)
        self.quote.datetime = quote_time.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S.%f")
        if last is not None:
            self.quote.last_price = last
            self.quote.ask_price1 = last if ask1 is None else ask1
            self.quote.bid_price1 = round(last - 0.2, 1) if bid1 is None else bid1
        self.klines.iloc[-1]["datetime"] = int(quote_time.timestamp()) // 60 * 60 * 10**9

    def get_quote(self, symbol):
        return self.quote

    def get_kline_serial(self, symbol, duration, *, data_length=500):
        return self.klines

    def get_position(self, symbol, *, account=None):
        return self.position

    def get_account(self, *, account=None):
        return self.funds

    def get_order(self, *, account=None):
        return self.orders

    def get_trade(self, *, account=None):
        return self.trades

    def wait_update(self, *, deadline=None):
        return False

    def insert_order(self, *, symbol, direction, offset, volume, limit_price, order_id, account):
        exchange, instrument = symbol.split(".")
        order = SimpleNamespace(
            order_id=order_id,
            exchange_id=exchange,
            instrument_id=instrument,
            direction=direction,
            offset=offset,
            volume_orign=volume,
            volume_left=volume,
            limit_price=limit_price,
            status="ALIVE",
            insert_date_time=0,
            is_error=False,
            last_msg="",
            _this_session=True,
        )
        self.orders[order_id] = order
        self.calls.append(("SEND", symbol, direction, offset, volume, limit_price, order_id))
        return order

    def cancel_order(self, order_id, *, account=None):
        self.calls.append(("CANCEL", order_id))


def _cffex_profile_and_calendar(
    contract,
    *,
    open_offset=55.1,
    stop_offset=16,
    profit_offset=50,
    order_volume=1,
    trade_overrides=None,
):
    base = load_confirmed_baseline()[0].to_settings()
    base["symbols"] = [
        base["symbols"][0]
        | {
            "code": contract,
            "open_offset": open_offset,
            "stop_offset": stop_offset,
            "profit_offset": profit_offset,
            "order_volume": order_volume,
        }
    ]
    base["trade"].update(
        {
            "continuation_entry": False,
            "no_chase_after_act": False,
            "no_open_after_open": False,
            "passive_entry_first": False,
            "max_quote_age_seconds": 0,
            "stale_force_close_seconds": 0,
            "close_before_seconds": 30,
        }
        | (trade_overrides or {})
    )
    calendar = TradingCalendar.from_record(
        {
            "schema_version": "TRADING_CALENDAR/1",
            "calendar_id": "cffex-test",
            "calendar_version": "1",
            "complete": True,
            "coverage_from_utc": DAY + "T00:00:00Z",
            "coverage_to_utc": DAY + "T08:00:00Z",
            "contracts": [
                {
                    "contract_id": contract,
                    "sessions": [
                        {
                            "session_id": f"{DAY}-day-0",
                            "trading_day": DAY,
                            "open_utc": DAY + "T01:30:00Z",
                            "close_utc": DAY + "T03:30:00Z",
                            "is_opening_session": True,
                            "force_close_at_end": False,
                        },
                        {
                            "session_id": f"{DAY}-day-1",
                            "trading_day": DAY,
                            "open_utc": DAY + "T05:00:00Z",
                            "close_utc": DAY + "T07:00:00Z",
                            "is_opening_session": False,
                            "force_close_at_end": True,
                        },
                    ],
                }
            ],
        }
    )
    return DsvProfile.from_settings(base), calendar


@unittest.skipUnless(sys.platform == "win32", "Uses the native Windows account owner lock")
class CffexIndexFuturesEntryTests(unittest.TestCase):
    def _boot(
        self,
        contract,
        *,
        utc_time="01:31:00",
        sdk_kwargs=None,
        profile_kwargs=None,
    ):
        clock = _FakeClock(f"{DAY}T{utc_time}Z")
        api = _CffexSdk(contract, **(sdk_kwargs or {}))
        api.update_quote(clock.utc.isoformat())
        profile, calendar = _cffex_profile_and_calendar(contract, **(profile_kwargs or {}))
        account = f"DEV:cffex-{uuid4().hex}"
        adapter = DsvSdkAdapter(
            api,
            object(),
            account_key=account,
            profile=profile,
            calendar=calendar,
            sdk_version=SDK_VERSION,
            clock=clock,
        )
        directory = self.enterContext(TemporaryDirectory())
        session = self.enterContext(
            DsvSession(
                Path(directory) / "facts.db",
                account_key=account,
                provider="OFFLINE",
                trading_day=DAY,
                profile=profile,
                port=adapter,
            )
        )
        session.command({"id": "start", "action": "START"})
        return clock, api, adapter, session, Path(directory)

    def test_if_ih_ic_im_02_tick_alignment_and_opening_entry(self):
        """All four CFFEX index contracts align 0.2 tick prices and dispatch legal OPEN orders."""
        cases = (
            ("CFFEX.IF2612", 300, 3945.2, 4000.6, 4000.4),
            ("CFFEX.IH2612", 300, 2645.2, 2700.6, 2700.4),
            ("CFFEX.IC2612", 200, 5845.2, 5900.6, 5900.4),
            ("CFFEX.IM2612", 200, 6145.2, 6200.6, 6200.4),
        )
        for contract, mult, low, last, open_px in cases:
            with self.subTest(contract=contract):
                # theory = low + 55.1 -> *.3 (not on 0.2 grid); passive mode aligns LONG down to *.2
                _clock, api, adapter, session, _dir = self._boot(
                    contract,
                    sdk_kwargs={
                        "multiplier": mult,
                        "day_low": low,
                        "day_high": low + 65.0,
                        "last": last,
                        "open_price": open_px,
                        "margin": 120000.0,
                    },
                    profile_kwargs={
                        "open_offset": 55.1,
                        "order_volume": 1,
                        "trade_overrides": {"passive_entry_first": True},
                    },
                )
                result = adapter.step(session, trading_day=DAY, complete=True)
                self.assertEqual(len(result["effects"]), 1)
                effect = result["effects"][0]
                self.assertEqual(effect["native_offset"], "OPEN")
                self.assertEqual(Decimal(effect["limit_price"]) % Decimal("0.2"), Decimal("0"))
                self.assertEqual(len(api.calls), 1)
                self.assertEqual(api.calls[0][0], "SEND")

    def test_if_margin_source_distinguishes_quote_internal_vs_15pct_fallback(self):
        """IF margin calculation records QUOTE_INTERNAL vs ESTIMATED_15PCT cleanly in diagnostics."""
        # 1) Quote.margin = 144,000 (< available 150,000) -> opens 1 lot with QUOTE_INTERNAL
        _clock, api_ok, adapter_ok, session_ok, _dir_ok = self._boot(
            "CFFEX.IF2612",
            sdk_kwargs={"multiplier": 300, "last": 4000.6, "open_price": 4000.4, "margin": 144000.0, "available": 150000.0},
            profile_kwargs={"open_offset": 55, "order_volume": 1},
        )
        res_ok = adapter_ok.step(session_ok, trading_day=DAY, complete=True)
        self.assertEqual(len(res_ok["effects"]), 1)
        self.assertEqual(len(api_ok.calls), 1)

        # 2) Quote.margin = NaN -> falls back to 15% (4000.6 * 300 * 0.15 = 180,027 > 150,000) -> INSUFFICIENT_MARGIN
        _clock, api_est, adapter_est, session_est, tmp_dir = self._boot(
            "CFFEX.IF2612",
            sdk_kwargs={"multiplier": 300, "last": 4000.6, "open_price": 4000.4, "margin": float("nan"), "available": 150000.0},
            profile_kwargs={"open_offset": 55, "order_volume": 1},
        )
        with attach_order_blocking_log(tmp_dir) as log_path:
            res_est = adapter_est.step(session_est, trading_day=DAY, complete=True)
        self.assertEqual(res_est["effects"], [])
        self.assertEqual([d["reason"] for d in res_est["decisions"]], ["INSUFFICIENT_MARGIN"])
        self.assertEqual(api_est.calls, [])
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        margin_events = [r for r in records if r.get("reason") == "INSUFFICIENT_MARGIN"]
        self.assertTrue(margin_events)
        self.assertIn("margin_source=ESTIMATED_15PCT", margin_events[0].get("detail", ""))

    def test_open_specific_volume_bounds_block_open_without_blocking_close(self):
        """open_min/max_limit_order_volume gate OPEN without overriding general CLOSE bounds."""
        # 1) order_volume=1 < open_min_limit_order_volume=2 -> ORDER_QUANTITY_UNSUPPORTED
        _clock, api_small, adapter_small, session_small, _dir = self._boot(
            "CFFEX.IF2612",
            sdk_kwargs={"min_vol": 1, "max_vol": 20, "open_min_vol": 2, "open_max_vol": 5},
            profile_kwargs={"open_offset": 55, "order_volume": 1},
        )
        res_small = adapter_small.step(session_small, trading_day=DAY, complete=True)
        self.assertEqual([d["reason"] for d in res_small["decisions"]], ["ORDER_QUANTITY_UNSUPPORTED"])
        self.assertEqual(api_small.calls, [])

        # 2) order_volume=6 > open_max_limit_order_volume=5 -> ORDER_QUANTITY_UNSUPPORTED
        _clock, api_big, adapter_big, session_big, _dir = self._boot(
            "CFFEX.IF2612",
            sdk_kwargs={"min_vol": 1, "max_vol": 20, "open_min_vol": 2, "open_max_vol": 5, "available": 2_000_000.0},
            profile_kwargs={"open_offset": 55, "order_volume": 6},
        )
        res_big = adapter_big.step(session_big, trading_day=DAY, complete=True)
        self.assertEqual([d["reason"] for d in res_big["decisions"]], ["ORDER_QUANTITY_UNSUPPORTED"])
        self.assertEqual(api_big.calls, [])

        # 3) order_volume=2 within [open_min=2, open_max=5] -> opens; partial close of 1 lot still allowed via min_vol=1
        clock, api_ok, adapter_ok, session_ok, _dir = self._boot(
            "CFFEX.IF2612",
            sdk_kwargs={"min_vol": 1, "max_vol": 20, "open_min_vol": 2, "open_max_vol": 5, "available": 2_000_000.0},
            profile_kwargs={"open_offset": 55, "stop_offset": 16, "profit_offset": 50, "order_volume": 2},
        )
        first = adapter_ok.step(session_ok, trading_day=DAY, complete=True)
        self.assertEqual(len(first["effects"]), 1)
        order_id = api_ok.calls[0][-1]
        order = api_ok.orders[order_id]
        ts = int(clock.utc.timestamp()) * 10**9
        order.insert_date_time = ts
        order.exchange_order_id = "cffex-open-1"
        order.volume_left = 1
        order.status = "FINISHED"
        api_ok.trades["fill-1"] = SimpleNamespace(
            trade_id="fill-1",
            order_id=order_id,
            exchange_id="CFFEX",
            instrument_id="IF2612",
            direction="BUY",
            offset="OPEN",
            volume=1,
            price=4000.6,
            trade_date_time=ts,
        )
        api_ok.position.pos_long = api_ok.position.pos_long_today = 1
        # Sync 1-lot partial fill (with remaining 1 cancelled) then trigger stop-loss -> closes 1 lot despite open_min=2
        clock.advance(1000)
        api_ok.update_quote(clock.utc.isoformat(), last=3980.0)
        exit_res = adapter_ok.step(session_ok, trading_day=DAY, complete=True)
        close_effects = [e for e in exit_res["effects"] if e["kind"] == "SEND" and e["native_offset"] == "CLOSE"]
        self.assertEqual(len(close_effects), 1)
        self.assertEqual(close_effects[0]["quantity"], 1)

    def test_cffex_intraday_open_limit_blocks_when_today_trades_plus_request_exceed(self):
        """Quote.open_limit combined with today's OPEN fills gates new entries cleanly."""
        clock, api, adapter, session, _dir = self._boot(
            "CFFEX.IC2612",
            utc_time="01:31:55",
            sdk_kwargs={
                "multiplier": 200,
                "day_low": 5845.2,
                "day_high": 5910.0,
                "last": 5900.6,
                "open_price": 5900.4,
                "margin": 140000.0,
                "available": 2_000_000.0,
                "open_limit": 10,
            },
            profile_kwargs={"open_offset": 55, "order_volume": 3},
        )
        ts = int(clock.utc.timestamp()) * 10**9
        # Broker already has 8 lots opened today (closed earlier so position is flat)
        api.trades["prior-open-8"] = SimpleNamespace(
            trade_id="prior-open-8",
            order_id="prior-ord-open",
            exchange_id="CFFEX",
            instrument_id="IC2612",
            direction="BUY",
            offset="OPEN",
            volume=8,
            price=5860.0,
            trade_date_time=ts - 30_000_000_000,
        )
        api.trades["prior-close-8"] = SimpleNamespace(
            trade_id="prior-close-8",
            order_id="prior-ord-close",
            exchange_id="CFFEX",
            instrument_id="IC2612",
            direction="SELL",
            offset="CLOSE",
            volume=8,
            price=5862.0,
            trade_date_time=ts - 20_000_000_000,
        )
        # 8 + 3 = 11 > 10 -> OPEN_LIMIT_EXCEEDED
        res_blocked = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual([d["reason"] for d in res_blocked["decisions"]], ["OPEN_LIMIT_EXCEEDED"])
        self.assertEqual(api.calls, [])

        # Raise open_limit to 11 on next minute -> 8 + 3 <= 11 -> opens cleanly
        api.quote.open_limit = 11
        clock.advance(6_000)
        api.update_quote(clock.utc.isoformat(), last=5900.6)
        res_allowed = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(res_allowed["effects"]), 1)
        self.assertEqual(res_allowed["effects"][0]["quantity"], 3)

    def test_cffex_broker_rejection_retires_unfilled_open_and_classifies_reason(self):
        """Broker rejection of a CFFEX open order classifies cleanly, stops retries, and retires position."""
        self.assertEqual(classify_broker_rejection("中金所：保证金不足，委托被拒绝"), ("STRUCTURAL", "INSUFFICIENT_FUNDS"))
        self.assertEqual(
            classify_broker_rejection("超出日内开仓限额，禁止开仓"),
            ("STRUCTURAL", "EXCHANGE_OPEN_OR_POSITION_LIMIT"),
        )
        self.assertEqual(classify_broker_rejection("委托存在自成交风险"), ("STRUCTURAL", "SELF_TRADE_PREVENTED"))
        self.assertEqual(
            classify_broker_rejection("报单手数超过最大下单限制"),
            ("STRUCTURAL", "INVALID_ORDER_PARAMETERS"),
        )

        clock, api, adapter, session, _dir = self._boot(
            "CFFEX.IF2612",
            profile_kwargs={"open_offset": 55, "order_volume": 2},
        )
        sent = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(sent["effects"]), 1)
        order_id = api.calls[0][-1]
        order = api.orders[order_id]
        order.insert_date_time = int(clock.utc.timestamp()) * 10**9
        order.status = "FINISHED"
        order.is_error = True
        order.last_msg = "中金所：保证金不足，委托被拒绝"

        clock.advance(1000)
        api.update_quote(clock.utc.isoformat(), last=4000.6)
        after_reject = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(after_reject["effects"], [])
        self.assertEqual(len(api.calls), 1)
        snap = session.snapshot()
        self.assertIsNone(snap["symbols"]["CFFEX.IF2612"]["position"])
        child = next(iter(snap["orders"].values()))
        self.assertEqual(child["broker_state"], "REJECTED")
        self.assertEqual(child["broker_rejection_category"], "STRUCTURAL")
        self.assertEqual(child["broker_rejection_detail"], "INSUFFICIENT_FUNDS")

    def test_cffex_partial_fill_then_exchange_cancel_stops_entry_and_keeps_protection(self):
        """Partial fill followed by exchange cancel locks entry_stopped and keeps filled lots protected."""
        clock, api, adapter, session, _dir = self._boot(
            "CFFEX.IM2612",
            sdk_kwargs={"multiplier": 200, "day_low": 6145.2, "day_high": 6210.0, "last": 6200.6, "open_price": 6200.4},
            profile_kwargs={"open_offset": 55, "stop_offset": 16, "profit_offset": 50, "order_volume": 2},
        )
        adapter.step(session, trading_day=DAY, complete=True)
        order_id = api.calls[0][-1]
        order = api.orders[order_id]
        ts = int(clock.utc.timestamp()) * 10**9
        order.insert_date_time = ts
        order.exchange_order_id = "cffex-im-1"
        order.volume_left = 1
        order.status = "FINISHED"
        api.trades["im-fill-1"] = SimpleNamespace(
            trade_id="im-fill-1",
            order_id=order_id,
            exchange_id="CFFEX",
            instrument_id="IM2612",
            direction="BUY",
            offset="OPEN",
            volume=1,
            price=6200.6,
            trade_date_time=ts,
        )
        api.position.pos_long = api.position.pos_long_today = 1

        clock.advance(1000)
        api.update_quote(clock.utc.isoformat(), last=6200.6)
        settled = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(settled["effects"], [])
        self.assertEqual(len(api.calls), 1)
        pos = session.snapshot()["symbols"]["CFFEX.IM2612"]["position"]
        self.assertIsNotNone(pos)
        self.assertEqual(pos["owned"], 1)
        self.assertTrue(pos["entry_stopped"])

        # Stop-loss triggers and closes the 1 filled lot with combined CFFEX offset CLOSE
        clock.advance(1000)
        api.update_quote(clock.utc.isoformat(), last=6180.0)
        closed = adapter.step(session, trading_day=DAY, complete=True)
        close_effects = [e for e in closed["effects"] if e["kind"] == "SEND"]
        self.assertEqual(len(close_effects), 1)
        self.assertEqual(close_effects[0]["native_offset"], "CLOSE")
        self.assertEqual(close_effects[0]["quantity"], 1)

    def test_cffex_unfilled_open_times_out_and_cancels_cleanly(self):
        """An unfilled CFFEX open order times out at entry_confirm_timeout, cancels, and retires cleanly."""
        clock, api, adapter, session, _dir = self._boot(
            "CFFEX.IH2612",
            sdk_kwargs={"multiplier": 300, "day_low": 2645.2, "day_high": 2710.0, "last": 2700.6, "open_price": 2700.4},
            profile_kwargs={"open_offset": 55, "order_volume": 1, "trade_overrides": {"entry_confirm_timeout": 10}},
        )
        sent = adapter.step(session, trading_day=DAY, complete=True)
        self.assertEqual(len(sent["effects"]), 1)
        order_id = api.calls[0][-1]
        order = api.orders[order_id]
        order.insert_date_time = int(clock.utc.timestamp()) * 10**9
        order.exchange_order_id = "cffex-ih-1"

        clock.advance(10_001)
        api.update_quote(clock.utc.isoformat(), last=2700.6)
        timed_out = adapter.step(session, trading_day=DAY, complete=True)
        self.assertIn("ENTRY_CONFIRM_TIMEOUT", [d["reason"] for d in timed_out["decisions"]])
        self.assertEqual([e["kind"] for e in timed_out["effects"]], ["CANCEL"])

        # Broker confirms cancellation -> position retires cleanly
        order.status = "FINISHED"
        clock.advance(1000)
        api.update_quote(clock.utc.isoformat(), last=2700.6)
        adapter.step(session, trading_day=DAY, complete=True)
        self.assertIsNone(session.snapshot()["symbols"]["CFFEX.IH2612"]["position"])


if __name__ == "__main__":
    unittest.main()
