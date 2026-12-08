"""Domain 2: Strategy Lifecycle scenarios (10 P0 cases)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from qa.e2e.assertions import assert_cycle_exit_reason, assert_no_active_orders, assert_positions
from qa.e2e.scenario import TradingScenario
from qa.scenarios.fullmarket.common import (
    build_profile,
    make_domain_report,
    open_scenario,
    run_case,
)

DOMAIN = "02_STRATEGY_LIFECYCLE"
DAY = "2026-11-25"


def _case_normal_entry_and_no_signal_flat(work_dir: Path) -> dict[str, Any]:
    """D2-01 & D2-02: No signal inside reference range -> 0 orders; breakout triggers clean BUY OPEN."""
    profile = build_profile(("DCE.p2701",), order_volume=3)
    with open_scenario(work_dir, scenario_name="D2-01-signal-vs-no-signal", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        # Inside [1020+40, 1088-40] = (1048, 1060) -> no signal
        for sec, px in ((1, "1054"), (2, "1056"), (3, "1050")):
            r_mid = s.step({"wall_time": f"{DAY}T01:10:0{sec}Z", "last": px, "bid1": str(int(px) - 1), "ask1": px, "candle_id": "bar-0110"})
            if r_mid.outbound_events:
                raise AssertionError(f"Expected 0 orders without signal at {px}, got {r_mid.outbound_events}")
        # Trigger entry at 1060
        r_sig = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        if len(r_sig.outbound_events) != 1:
            raise AssertionError(f"Expected 1 BUY OPEN at 1060, got {r_sig.outbound_events}")
        cid = str(r_sig.outbound_events[0]["request"]["child_order_id"])
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=3)
        s.broker.accept(cid)
        s.broker.fill(cid, 3, "1060")
        r_done = s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_done.broker_snapshot, workbench_view=r_done.workbench, long_qty=3)
        return {"no_signal_rounds": 3, "entry_qty": 3}


def _case_same_bar_opportunity_consumed(work_dir: Path) -> dict[str, Any]:
    """D2-03: Repeated entry prices within the same minute bar do not fire duplicate entries after flat."""
    profile = build_profile(("CZCE.TA701",), order_volume=2)
    with open_scenario(work_dir, scenario_name="D2-03-minute-opportunity-consumed", contract="CZCE.TA701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        r1 = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        cid = str(r1.outbound_events[0]["request"]["child_order_id"])
        s.oracle.set_target_expectation("CZCE.TA701", direction="LONG", quantity=2)
        s.broker.accept(cid)
        s.broker.fill(cid, 2, "1060")
        s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        # Immediate stop loss @ 1052 inside same minute bar-0110
        s.oracle.set_target_expectation("CZCE.TA701", direction="LONG", quantity=2, exit_target=0)
        r_sl = s.step({"wall_time": f"{DAY}T01:10:15Z", "last": "1052", "bid1": "1051", "ask1": "1052", "candle_id": "bar-0110"})
        cid_sl = str(r_sl.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(cid_sl)
        s.broker.fill(cid_sl, 2, "1052")
        s.step({"wall_time": f"{DAY}T01:10:16Z", "last": "1052", "bid1": "1051", "ask1": "1052", "candle_id": "bar-0110"})
        s.oracle.exit_active.pop("CZCE.TA701", None)
        s.oracle.expected_targets.pop("CZCE.TA701", None)
        # Re-hit 1060 within SAME bar-0110 -> minute opportunity already consumed, must not re-open
        r_re = s.step({"wall_time": f"{DAY}T01:10:25Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        if r_re.outbound_events:
            raise AssertionError(f"Same minute bar re-opened after opportunity consumed: {r_re.outbound_events}")
        return {"same_bar_reentry_blocked": True}


def _case_immediate_reversal_stop_loss(work_dir: Path) -> dict[str, Any]:
    """D2-04 & D2-06: Signal followed by immediate price drop triggers strict STOP_LOSS exit."""
    profile = build_profile(("SHFE.ag2702",), order_volume=4)
    with open_scenario(work_dir, scenario_name="D2-04-immediate-reversal", contract="SHFE.ag2702", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        r_in = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        cid = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.oracle.set_target_expectation("SHFE.ag2702", direction="LONG", quantity=4)
        s.broker.accept(cid)
        s.broker.fill(cid, 4, "1060")
        s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        # Immediate drop to 1051 -> STOP_LOSS
        s.oracle.set_target_expectation("SHFE.ag2702", direction="LONG", quantity=4, exit_target=0)
        r_out = s.step({"wall_time": f"{DAY}T01:10:08Z", "last": "1051", "bid1": "1051", "ask1": "1052", "candle_id": "bar-0110"})
        assert_cycle_exit_reason(r_out.workbench, "SHFE.ag2702", "STOP_LOSS")
        c_out = str(r_out.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(c_out)
        s.broker.fill(c_out, 4, "1051")
        r_end = s.step({"wall_time": f"{DAY}T01:10:09Z", "last": "1051", "bid1": "1050", "ask1": "1051", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_end.broker_snapshot, workbench_view=r_end.workbench, long_qty=0)
        return {"exit_reason": "STOP_LOSS"}


def _case_held_position_loose_top_up(work_dir: Path) -> dict[str, Any]:
    """D2-05: Holding 2 lots same-direction (after 2-lot partial + cancel): off-signal stays 2, valid signal tops up +3 -> 5."""
    profile = build_profile(("DCE.p2701",), order_volume=5)
    with open_scenario(work_dir, scenario_name="D2-05-loose-topup", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5)
        # Bar 1: open 5, fill 2, cancel remaining 3 -> holding 2 lots
        r_in = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        cid1 = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(cid1)
        s.broker.fill(cid1, 2, "1060")
        s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        # Off-signal bar at 1056 -> must NOT chase while off entry point; expire/cancel remaining 3 lots
        r_off = s.step({"wall_time": f"{DAY}T01:11:00Z", "last": "1056", "bid1": "1055", "ask1": "1056", "candle_id": "bar-0111"})
        cancelled_any = False
        for ev in r_off.outbound_events:
            if ev.get("event_type") == "OUTBOUND_CANCEL":
                s.broker.confirm_cancel(str(ev["request"]["child_order_id"]))
                cancelled_any = True
        if not cancelled_any and cid1 in r_off.broker_snapshot["active_children"]:
            # Broker IOC/bar-end expires unfilled remainder -> holding 2 lots
            s.broker.report_order(cid1, "CANCELLED", 2)
        r_mid = s.step({"wall_time": f"{DAY}T01:11:01Z", "last": "1056", "bid1": "1055", "ask1": "1056", "candle_id": "bar-0111"})
        if r_mid.outbound_events or r_mid.broker_snapshot["positions"]["long_qty"] != 2:
            raise AssertionError(f"Expected steady 2 lots off-signal without chase, got events={r_mid.outbound_events} pos={r_mid.broker_snapshot['positions']}")
        # Re-enter valid entry point 1060 on new bar -> tops up remaining 3 -> 5
        r_top = s.step({"wall_time": f"{DAY}T01:12:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0112"})
        sends_top = [ev for ev in r_top.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"]
        if len(sends_top) != 1 or int(sends_top[0]["request"]["quantity"]) != 3:
            raise AssertionError(f"Expected 3-lot top-up BUY OPEN at valid entry point, got {sends_top}")
        req = sends_top[0]["request"]
        cid2 = str(req["child_order_id"])
        s.broker.accept(cid2)
        s.broker.fill(cid2, 3, str(req["limit_price"]))
        r_after = s.step({"wall_time": f"{DAY}T01:12:06Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0112"})
        assert_positions(broker_snapshot=r_after.broker_snapshot, workbench_view=r_after.workbench, long_qty=5)
        assert_no_active_orders(broker_snapshot=r_after.broker_snapshot, workbench_view=r_after.workbench)
        return {"final_long_qty": r_after.broker_snapshot["positions"]["long_qty"]}


def _case_strategy_direction_reversal(work_dir: Path) -> dict[str, Any]:
    """D2-07: Strategy closes opposite unowned/stale position first, then opens target direction."""
    profile = build_profile(("DCE.p2701",), order_volume=4)
    with open_scenario(work_dir, scenario_name="D2-07-direction-reversal", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        s._raw_broker.seed_external_position("DCE.p2701", short_today=3)
        s.oracle.set_unowned_position("DCE.p2701", short_qty=3)
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        r_close = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        close_sends = [ev for ev in r_close.outbound_events if ev["request"]["native_offset"] != "OPEN"]
        if len(close_sends) != 1 or close_sends[0]["request"]["direction"] != "BUY":
            raise AssertionError(f"Expected BUY CLOSE 3 first, got {r_close.outbound_events}")
        c_cid = str(close_sends[0]["request"]["child_order_id"])
        s.broker.accept(c_cid)
        s.broker.fill(c_cid, 3, "1060")
        s.oracle.set_unowned_position("DCE.p2701", short_qty=0)
        # New bar opens LONG 4
        r_open = s.step({"wall_time": f"{DAY}T01:11:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0111"})
        open_sends = [ev for ev in r_open.outbound_events if ev["request"]["native_offset"] == "OPEN"]
        if len(open_sends) != 1 or open_sends[0]["request"]["direction"] != "BUY":
            raise AssertionError(f"Expected BUY OPEN 4 after flattening SHORT, got {r_open.outbound_events}")
        o_cid = str(open_sends[0]["request"]["child_order_id"])
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=4)
        s.broker.accept(o_cid)
        s.broker.fill(o_cid, 4, "1060")
        r_done = s.step({"wall_time": f"{DAY}T01:11:06Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0111"})
        assert_positions(broker_snapshot=r_done.broker_snapshot, workbench_view=r_done.workbench, long_qty=4, short_qty=0)
        return {"reversed_short_to_long": True}


def _case_multi_contract_simultaneous_signals(work_dir: Path) -> dict[str, Any]:
    """D2-08: Multiple contracts across exchanges trigger entry signals in the same round."""
    contracts = ("SHFE.ag2702", "DCE.p2701", "CZCE.TA701", "CFFEX.IF2701")
    profile = build_profile(contracts, order_volume=2)
    with open_scenario(work_dir, scenario_name="D2-08-multi-contract-signals", contract=contracts[0], contracts=contracts, trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z"}, ticks_by_contract={c: {"last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"} for c in contracts})
        s.arm_strategy()
        for c in contracts:
            s.oracle.set_target_expectation(c, direction="LONG", quantity=2)
        r_sig = s.step({"wall_time": f"{DAY}T01:10:05Z"}, ticks_by_contract={c: {"last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"} for c in contracts})
        opened = {ev["request"]["contract_id"]: str(ev["request"]["child_order_id"]) for ev in r_sig.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"}
        if set(opened) != set(contracts):
            raise AssertionError(f"Expected all 4 contracts to emit BUY OPEN, got {opened}")
        for cid in opened.values():
            s.broker.accept(cid)
            s.broker.fill(cid, 2, "1060")
        r_done = s.step({"wall_time": f"{DAY}T01:10:06Z"}, ticks_by_contract={c: {"last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"} for c in contracts})
        for c in contracts:
            if r_done.broker_snapshot["positions_by_contract"][c]["long_qty"] != 2:
                raise AssertionError(f"Missing filled position on {c}")
        return {"simultaneous_contracts": len(opened)}


def _case_incomplete_quote_and_non_tradable_contract(work_dir: Path) -> dict[str, Any]:
    """D2-09 & D2-10: Missing book/stale quote or closed contract skips entry cleanly without crashing or blocking."""
    contracts = ("GFEX.lc2701", "INE.sc2701")
    profile = build_profile(contracts, order_volume=1, max_quote_age_seconds=5)
    with open_scenario(work_dir, scenario_name="D2-09-incomplete-and-closed", contract=contracts[0], contracts=contracts, trading_day=DAY, profile_record=profile, max_quote_age_seconds=5, fallback_book_to_last=False) as s:
        s.step(
            {"wall_time": f"{DAY}T01:10:00Z"},
            ticks_by_contract={
                "GFEX.lc2701": {"last": "1054", "bid1": None, "ask1": None, "candle_id": "bar-0110"},
                "INE.sc2701": {"last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"},
            },
        )
        s.arm_strategy()
        r = s.step(
            {"wall_time": f"{DAY}T01:10:05Z"},
            ticks_by_contract={
                "GFEX.lc2701": {"last": "1060", "bid1": None, "ask1": None, "candle_id": "bar-0110", "market_session_active": False},
                "INE.sc2701": {"last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"},
            },
        )
        sends = [ev for ev in r.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"]
        if len(sends) != 1 or sends[0]["request"]["contract_id"] != "INE.sc2701":
            raise AssertionError(f"Expected only INE.sc2701 to open, got {sends}")
        cid = str(sends[0]["request"]["child_order_id"])
        s.oracle.set_target_expectation("INE.sc2701", direction="LONG", quantity=1)
        s.broker.accept(cid)
        s.broker.fill(cid, 1, "1060")
        s.step(
            {"wall_time": f"{DAY}T01:10:06Z"},
            ticks_by_contract={
                "GFEX.lc2701": {"last": "1060", "bid1": None, "ask1": None, "candle_id": "bar-0110", "market_session_active": False},
                "INE.sc2701": {"last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"},
            },
        )
        return {"blocked_incomplete": "GFEX.lc2701", "opened": "INE.sc2701"}


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D2-01", "正常开仓信号与无信号静默", "P0", _case_normal_entry_and_no_signal_flat),
        ("D2-03", "同分钟信号消费防重复开仓", "P0", _case_same_bar_opportunity_consumed),
        ("D2-04", "信号后立即反向触发止损平仓", "P0", _case_immediate_reversal_stop_loss),
        ("D2-05", "已有同向持仓开仓宽松补仓", "P0", _case_held_position_loose_top_up),
        ("D2-07", "策略反向先平清旧方向再开新仓", "P0", _case_strategy_direction_reversal),
        ("D2-08", "多合约同轮同时触发开仓信号", "P0", _case_multi_contract_simultaneous_signals),
        ("D2-09", "盘口缺失与休市合约单边隔离不阻塞", "P0", _case_incomplete_quote_and_non_tradable_contract),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
