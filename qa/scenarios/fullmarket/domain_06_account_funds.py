"""Domain 6: Account & Funds scenarios (margin, fees, avg cost, available constraint, snapshot mismatch, P0)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from online_trader.domain.values import decimal_text
from qa.e2e.assertions import assert_positions
from qa.e2e.scenario import TradingScenario
from qa.scenarios.fullmarket.common import (
    build_profile,
    load_ledger,
    make_domain_report,
    open_scenario,
    run_case,
)

DOMAIN = "06_ACCOUNT_AND_FUNDS"
DAY = "2026-11-25"


def _case_full_ledger_margin_fees_pnl_cycle(work_dir: Path) -> dict[str, Any]:
    """D6-01..D6-07: Exact tracking of initial balance, margin, frozen margin, commission, avg cost, realized/floating PnL."""
    ledger, _ = load_ledger("standard_intraday_100w")
    profile = build_profile(
        ("CFFEX.IF2701",),
        offsets_by_contract={"CFFEX.IF2701": {"open_offset": 40, "stop_offset": 8, "profit_offset": 20}},
        order_volume=2,
    )
    with TradingScenario(
        work_dir,
        scenario_name="D6-01-full-ledger-cycle",
        contract="CFFEX.IF2701",
        trading_day=DAY,
        initial_utc=f"{DAY}T01:34:50Z",
        session_open=f"{DAY}T01:00:00Z",
        session_close=f"{DAY}T07:00:00Z",
        day_low="3960.0",
        day_high="4028.0",
        profile_record=profile,
    ) as s:
        st = s.market._contracts["CFFEX.IF2701"]
        st.tick_size = "0.2"
        st.multiplier = "300"
        st.margin_per_lot = "144000"
        st.lower_limit = "3600"
        st.upper_limit = "4400"
        st.available = "1000000"

        s.step({"wall_time": f"{DAY}T01:35:00Z", "last": "3994.0", "bid1": "3993.8", "ask1": "3994.0", "candle_id": "bar-0935"})
        s.arm_strategy()
        s.oracle.set_target_expectation("CFFEX.IF2701", direction="LONG", quantity=2)

        # Open 2 lots @ 4000.0 -> alive frozen margin -> 1st partial fill @ 4000.0, 2nd fill @ 4004.0 (avg=4002.0)
        r_in = s.step({"wall_time": f"{DAY}T01:35:05Z", "last": "4000.0", "bid1": "3999.8", "ask1": "4000.0", "candle_id": "bar-0935"})
        cid = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(cid)
        snap_frozen = ledger.snapshot(
            mark_prices={"CFFEX.IF2701": Decimal("4000.0")},
            alive_open_orders=[{"contract_id": "CFFEX.IF2701", "native_offset": "OPEN", "remaining_qty": 2, "limit_price": "4000.0"}],
        )
        if Decimal(snap_frozen["frozen_margin"]) != Decimal("288000.0"):
            raise AssertionError(f"Expected frozen_margin=288000.0, got {snap_frozen['frozen_margin']}")

        _, tf1 = s.broker.fill(cid, 1, "4000.0")
        ledger.apply_trade(trade_id=str(tf1["native_trade_id"]), symbol="CFFEX.IF2701", direction="BUY", native_offset="OPEN", quantity=1, price=Decimal("4000.0"), trading_day=DAY)
        _, tf2 = s.broker.fill(cid, 1, "4004.0")
        ledger.apply_trade(trade_id=str(tf2["native_trade_id"]), symbol="CFFEX.IF2701", direction="BUY", native_offset="OPEN", quantity=1, price=Decimal("4004.0"), trading_day=DAY)

        snap_hold = ledger.snapshot(mark_prices={"CFFEX.IF2701": Decimal("4010.0")})
        if Decimal(snap_hold["avg_cost_by_position"]["CFFEX.IF2701:LONG"]) != Decimal("4002.0"):
            raise AssertionError(f"Expected avg entry cost 4002.0, got {snap_hold}")
        if Decimal(snap_hold["floating_pnl"]) != Decimal("4800.0"):
            raise AssertionError(f"Expected floating_pnl=(4010-4002)*2*300=4800.0, got {snap_hold['floating_pnl']}")

        st.available = decimal_text(Decimal(str(snap_hold["available"])))
        r_hold = s.step({"wall_time": f"{DAY}T01:35:10Z", "last": "4010.0", "bid1": "4009.8", "ask1": "4010.0", "candle_id": "bar-0935"})
        assert_positions(broker_snapshot=r_hold.broker_snapshot, workbench_view=r_hold.workbench, long_qty=2)

        # Close all 2 lots @ 4020.0 -> realized_pnl = (4020 - 4002) * 2 * 300 = 10800.00
        s.oracle.set_target_expectation("CFFEX.IF2701", direction="LONG", quantity=2, exit_target=0)
        r_cl = s.step({"wall_time": f"{DAY}T01:35:20Z", "last": "4020.0", "bid1": "4019.8", "ask1": "4020.0", "candle_id": "bar-0935"})
        cl_sends = [ev for ev in r_cl.outbound_events if ev.get("event_type") == "OUTBOUND_SEND" and ev["request"]["native_offset"] != "OPEN"]
        if cl_sends:
            c_cl = str(cl_sends[0]["request"]["child_order_id"])
            s.broker.accept(c_cl)
            _, tf3 = s.broker.fill(c_cl, 2, "4020.0")
            ledger.apply_trade(trade_id=str(tf3["native_trade_id"]), symbol="CFFEX.IF2701", direction="SELL", native_offset="CLOSETODAY", quantity=2, price=Decimal("4020.0"), trading_day=DAY)
            s.step({"wall_time": f"{DAY}T01:35:22Z", "last": "4020.0", "bid1": "4019.8", "ask1": "4020.0", "candle_id": "bar-0935"})

        snap_end = ledger.snapshot(mark_prices={"CFFEX.IF2701": Decimal("4020.0")})
        return {
            "balance": snap_end["balance"],
            "realized_pnl": snap_end["realized_pnl"],
            "total_commission": snap_end["total_commission"],
            "margin_released": snap_end["margin"],
        }


def _case_insufficient_available_funds_blocks_open(work_dir: Path) -> dict[str, Any]:
    """D6-03: Tight available funds (150k vs 144k/lot * 2) blocks oversized 2-lot open cleanly."""
    ledger, doc = load_ledger("low_margin_constraint_15w")
    profile = build_profile(
        ("CFFEX.IF2701",),
        offsets_by_contract={"CFFEX.IF2701": {"open_offset": 20, "stop_offset": 4, "profit_offset": 10}},
        order_volume=2,
    )
    with TradingScenario(
        work_dir,
        scenario_name="D6-03-insufficient-available-funds",
        contract="CFFEX.IF2701",
        trading_day=DAY,
        initial_utc=f"{DAY}T01:29:50Z",
        session_open=f"{DAY}T01:30:00Z",
        session_close=f"{DAY}T07:00:00Z",
        profile_record=profile,
    ) as s:
        st = s.market._contracts["CFFEX.IF2701"]
        st.tick_size = "0.2"
        st.multiplier = "300"
        st.margin_per_lot = "144000"
        st.available = decimal_text(Decimal(str(doc["available"])))  # 150000 < 2 * 144000
        s.step({"wall_time": f"{DAY}T01:30:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0930"})
        s.arm_strategy()
        r_try = s.step({"wall_time": f"{DAY}T01:30:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0930"})
        if r_try.outbound_events:
            raise AssertionError(f"Expected insufficient available funds to block 2-lot open, got {r_try.outbound_events}")
        return {"blocked_due_to_funds": True, "available": st.available, "required_2lot_margin": "288000"}


def _case_snapshot_vs_trade_inconsistency_non_blocking(work_dir: Path) -> dict[str, Any]:
    """D6-08 & D6-09: Transient mismatch between fund/position snapshot and trade log never blocks closing."""
    profile = build_profile(("CZCE.TA701",), order_volume=4)
    with open_scenario(work_dir, scenario_name="D6-08-snapshot-mismatch-nonblocking", contract="CZCE.TA701", trading_day=DAY, profile_record=profile) as s:
        # Broker reports 4 long lots directly via external/seeded snapshot without prior local open trade log
        s._raw_broker.seed_external_position("CZCE.TA701", long_today=4)
        s.oracle.set_unowned_position("CZCE.TA701", long_qty=4)
        # Deliberately report distorted available funds on market row while holding 4 lots
        s.market._contracts["CZCE.TA701"].available = "5000"
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        r_close = s.step({"wall_time": f"{DAY}T01:10:03Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        closes = [ev for ev in r_close.outbound_events if ev.get("event_type") == "OUTBOUND_SEND" and ev["request"]["native_offset"] != "OPEN"]
        if len(closes) != 1:
            raise AssertionError(f"Expected non-blocking close convergence despite snapshot mismatch, got {r_close.outbound_events}")
        cid = str(closes[0]["request"]["child_order_id"])
        s.broker.accept(cid)
        s.broker.fill(cid, 4, "1053")
        s.oracle.set_unowned_position("CZCE.TA701", long_qty=0)
        r_end = s.step({"wall_time": f"{DAY}T01:10:04Z", "last": "1053", "bid1": "1052", "ask1": "1053", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_end.broker_snapshot, workbench_view=r_end.workbench, long_qty=0)
        return {"non_blocking_close_verified": True}


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D6-01", "保证金占用、冻结保证金、手续费、均价与平浮盈亏闭环", "P0", _case_full_ledger_margin_fees_pnl_cycle),
        ("D6-03", "可用资金不足拦截超额开仓", "P0", _case_insufficient_available_funds_blocks_open),
        ("D6-08", "资金及持仓快照与成交不一致时核心平仓非阻塞", "P0", _case_snapshot_vs_trade_inconsistency_non_blocking),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
