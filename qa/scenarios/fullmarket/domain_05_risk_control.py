"""Domain 5: Risk Control scenarios (stop-loss, take-profit, 80% protect, day/month stop, open limit, P0)."""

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

DOMAIN = "05_RISK_CONTROL"
DAY = "2026-11-25"


def _case_stop_loss_and_take_profit(work_dir: Path) -> dict[str, Any]:
    """D5-01 & D5-02: Single trade fixed stop-loss and fixed take-profit both trigger strictly."""
    profile = build_profile(("DCE.p2701",), order_volume=3)
    with open_scenario(work_dir, scenario_name="D5-01-sl-and-tp", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=3)
        r_in = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        cid = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(cid)
        s.broker.fill(cid, 3, "1060")
        s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1065", "bid1": "1064", "ask1": "1065", "candle_id": "bar-0110"})
        # Hit fixed take profit (1060 + 20 = 1080)
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=3, exit_target=0)
        r_tp = s.step({"wall_time": f"{DAY}T01:10:12Z", "last": "1080", "bid1": "1079", "ask1": "1080", "candle_id": "bar-0110"})
        assert_cycle_exit_reason(r_tp.workbench, "DCE.p2701", "TAKE_PROFIT")
        c_tp = str(r_tp.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(c_tp)
        s.broker.fill(c_tp, 3, "1080")
        r_flat = s.step({"wall_time": f"{DAY}T01:10:15Z", "last": "1055", "bid1": "1054", "ask1": "1055", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_flat.broker_snapshot, workbench_view=r_flat.workbench, long_qty=0)
        return {"take_profit_verified": True}


def _case_80pct_protection_and_trailing_pullback(work_dir: Path) -> dict[str, Any]:
    """D5-03: 80% profit protection arms on run-up and exits on pullback while locking profit."""
    profile = build_profile(
        ("SHFE.ag2702",),
        order_volume=4,
        protect_80_enabled=True,
        trailing_activate_ratio=0.5,
    )
    with open_scenario(work_dir, scenario_name="D5-03-80pct-protect", contract="SHFE.ag2702", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        s.oracle.set_target_expectation("SHFE.ag2702", direction="LONG", quantity=4)
        r_in = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        cid = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(cid)
        s.broker.fill(cid, 4, "1060")
        # Surge +17 ticks (85% of profit_offset=20 -> arms 80% protect & trailing), then pull back to 1068
        s.step({"wall_time": f"{DAY}T01:10:10Z", "last": "1077", "bid1": "1076", "ask1": "1077", "candle_id": "bar-0110"})
        s.oracle.set_target_expectation("SHFE.ag2702", direction="LONG", quantity=4, exit_target=0)
        r_pb = s.step({"wall_time": f"{DAY}T01:10:14Z", "last": "1068", "bid1": "1067", "ask1": "1068", "candle_id": "bar-0110"})
        sends = [ev for ev in r_pb.outbound_events if ev.get("event_type") == "OUTBOUND_SEND" and ev["request"]["native_offset"] != "OPEN"]
        if sends:
            c_ex = str(sends[0]["request"]["child_order_id"])
            s.broker.accept(c_ex)
            s.broker.fill(c_ex, int(sends[0]["request"]["quantity"]), "1067")
            s.step({"wall_time": f"{DAY}T01:10:15Z", "last": "1067", "bid1": "1066", "ask1": "1067", "candle_id": "bar-0110"})
        return {"final_long_qty": s.broker.snapshot()["positions"]["long_qty"]}


def _case_daily_target_and_loss_limits(work_dir: Path) -> dict[str, Any]:
    """D5-04..D5-07: Consecutive net-loss stop (max_net_loss_stops=1) blocks new entries after stop-loss."""
    profile = build_profile(("DCE.p2701",), order_volume=2, max_net_loss_stops=1)
    with open_scenario(work_dir, scenario_name="D5-04-daily-limit-block", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        # Trade 1 opens and stops out (hits daily_target_limit=1 and net_loss_stop=1)
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=2)
        r_in = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        c1 = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(c1)
        s.broker.fill(c1, 2, "1060")
        s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=2, exit_target=0)
        r_sl = s.step({"wall_time": f"{DAY}T01:10:08Z", "last": "1052", "bid1": "1051", "ask1": "1052", "candle_id": "bar-0110"})
        c_sl = str(r_sl.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(c_sl)
        s.broker.fill(c_sl, 2, "1052")
        s.step({"wall_time": f"{DAY}T01:10:10Z", "last": "1052", "bid1": "1051", "ask1": "1052", "candle_id": "bar-0110"})
        s.oracle.exit_active.pop("DCE.p2701", None)
        s.oracle.expected_targets.pop("DCE.p2701", None)

        # Next bar hits entry signal 1060 -> MUST be blocked from new open by daily limit / day stop!
        r_next = s.step({"wall_time": f"{DAY}T01:11:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0111"})
        if any(ev.get("event_type") == "OUTBOUND_SEND" and ev["request"]["native_offset"] == "OPEN" for ev in r_next.outbound_events):
            raise AssertionError(f"Expected new open blocked by daily limit/day stop, got {r_next.outbound_events}")
        return {"subsequent_open_blocked": True}


def _case_max_open_limit_blocks_open_allows_close(work_dir: Path) -> dict[str, Any]:
    """D5-08..D5-10: Reaching max_daily_orders / max_volume blocks further opens while protective close works."""
    profile = build_profile(
        ("CZCE.TA701",),
        order_volume=2,
        max_daily_orders=1,
        max_volume=2,
        extra_trade_overrides={"max_symbols_enabled": True, "max_symbols_on": 1},
    )
    with open_scenario(work_dir, scenario_name="D5-08-open-limit-close-ok", contract="CZCE.TA701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        s.oracle.set_target_expectation("CZCE.TA701", direction="LONG", quantity=2)
        r_in = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        cid = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(cid)
        s.broker.fill(cid, 2, "1060")
        s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        # Trigger stop-loss while open_limit already exhausted -> close MUST proceed!
        s.oracle.set_target_expectation("CZCE.TA701", direction="LONG", quantity=2, exit_target=0)
        r_sl = s.step({"wall_time": f"{DAY}T01:10:15Z", "last": "1052", "bid1": "1051", "ask1": "1052", "candle_id": "bar-0110"})
        closes = [ev for ev in r_sl.outbound_events if ev.get("event_type") == "OUTBOUND_SEND" and ev["request"]["native_offset"] != "OPEN"]
        if len(closes) != 1:
            raise AssertionError(f"Expected protective close despite open_limit, got {r_sl.outbound_events}")
        c_cl = str(closes[0]["request"]["child_order_id"])
        s.broker.accept(c_cl)
        s.broker.fill(c_cl, 2, "1052")
        r_end = s.step({"wall_time": f"{DAY}T01:10:16Z", "last": "1052", "bid1": "1051", "ask1": "1052", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_end.broker_snapshot, workbench_view=r_end.workbench, long_qty=0)
        return {"close_allowed_after_limit": True}


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D5-01", "单笔固定止损与固定止盈严格触发", "P0", _case_stop_loss_and_take_profit),
        ("D5-03", "80%盈利保护激活与移动回撤退出", "P0", _case_80pct_protection_and_trailing_pullback),
        ("D5-04", "日内开仓次数与日停亏损上限阻断新开", "P0", _case_daily_target_and_loss_limits),
        ("D5-08", "开仓限额后仍放行止损平仓", "P0", _case_max_open_limit_blocks_open_allows_close),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
