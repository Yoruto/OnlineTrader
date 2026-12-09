"""Domain 7: Trading Day Rollover & Multi-Day Attribution scenarios (P0)."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from qa.e2e.assertions import assert_entry_authority, assert_no_active_orders, assert_positions
from qa.e2e.scenario import TradingScenario
from qa.scenarios.fullmarket.common import (
    MULTIDAY_DB,
    MULTIDAY_ROLLOVER_JSON,
    build_profile,
    make_domain_report,
    run_case,
)
from qa.scenario_engine.replay_source import RecordedReplaySource
from qa.scenarios.fullmarket.weekend_report import run_weekend_report

DOMAIN = "07_TRADING_DAY_ROLLOVER"


def _case_multiday_attribution_dec4_dec7_night_dec8(work_dir: Path) -> dict[str, Any]:
    """D7-01 & D7-02: Dec 7 night orders belong to Dec 8; Dec 4 orders strictly excluded from Dec 8."""
    doc = json.loads(MULTIDAY_ROLLOVER_JSON.read_text(encoding="utf-8"))
    dec4_trades = doc["days"]["2026-12-04"]["trades"]
    dec7_trades = doc["days"]["2026-12-07"]["trades"]
    dec8_trades = doc["days"]["2026-12-08"]["trades"]

    # Group strictly by authoritative explicit trading_day
    by_day: dict[str, list[dict[str, Any]]] = {}
    for t in (*dec4_trades, *dec7_trades, *dec8_trades):
        by_day.setdefault(str(t["trading_day"]), []).append(t)

    dec8_ids = {t["native_trade_id"] for t in by_day.get("2026-12-08", [])}
    if "trd-1207-night-001" not in dec8_ids:
        raise AssertionError(f"Dec 7 night trade missing from 2026-12-08 bucket: {dec8_ids}")
    for old_id in ("trd-1204-001", "trd-1204-002", "trd-1207-001", "trd-1207-002"):
        if old_id in dec8_ids:
            raise AssertionError(f"Prior day trade {old_id} leaked into 2026-12-08: {dec8_ids}")

    # Verify multiday market fixture also contains 2026-12-07 night session under trading_day=2026-12-08
    src = RecordedReplaySource(MULTIDAY_DB)
    dec8_sessions = [
        s for s in src.sessions_by_symbol.get("CZCE.TA701", [])
        if s.trading_day == "2026-12-08" and s.session_kind == "night"
    ]
    if not dec8_sessions or not dec8_sessions[0].open_utc.startswith("2026-12-07T13:00:00Z"):
        raise AssertionError(f"Expected 2026-12-07 21:00 CST night session mapped to trading_day=2026-12-08, got {dec8_sessions}")
    return {"dec8_trade_count": len(dec8_ids), "dec4_isolated": True, "dec7_night_in_dec8": True}


def _case_natural_midnight_not_rollover(work_dir: Path) -> dict[str, Any]:
    """D7-03: Crossing 00:00 CST (2026-12-07 23:55 -> 2026-12-08 00:05 CST) keeps trading_day=2026-12-08."""
    profile = build_profile(("SHFE.ag2702",), order_volume=2)
    with TradingScenario(
        work_dir,
        scenario_name="D7-03-natural-midnight-no-rollover",
        contract="SHFE.ag2702",
        trading_day="2026-12-08",
        initial_utc="2026-12-07T15:54:50Z",
        session_open="2026-12-07T13:00:00Z",
        session_close="2026-12-07T18:30:00Z",
        profile_record=profile,
    ) as s:
        s.step({"wall_time": "2026-12-07T15:55:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-2355"})
        s.arm_strategy()
        # Cross 00:00 CST (16:00:00Z) on same trading_day=2026-12-08
        r_mid = s.step({"wall_time": "2026-12-07T16:05:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0005"})
        assert_entry_authority(r_mid.workbench, "ARMED")
        return {"stayed_armed_across_midnight": True}


def _case_rollover_forces_not_started_and_clears_manual_protection(work_dir: Path) -> dict[str, Any]:
    """D7-04..D7-08: True rollover 12-07->12-08 forces DISARMED (0 auto orders), clears prior Day-1 protection/ownership, START converges overnight."""
    day1, day2 = "2026-12-07", "2026-12-08"
    profile = build_profile(("SHFE.ag2702",), order_volume=2)
    with TradingScenario(
        work_dir,
        scenario_name="D7-04-rollover-disarm-and-converge",
        contract="SHFE.ag2702",
        trading_day=day1,
        initial_utc=f"{day1}T01:09:50Z",
        session_open=f"{day1}T01:00:00Z",
        session_close=f"{day1}T07:00:00Z",
        profile_record=profile,
    ) as s:
        s.step({"wall_time": f"{day1}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0910"})
        s.arm_strategy()
        s.oracle.set_target_expectation("SHFE.ag2702", direction="LONG", quantity=2)
        r_in = s.step({"wall_time": f"{day1}T01:10:02Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0910"})
        cid = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(cid)
        s.broker.fill(cid, 2, "1060")
        r_d1 = s.step({"wall_time": f"{day1}T01:10:03Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0910"})
        assert_positions(broker_snapshot=r_d1.broker_snapshot, workbench_view=r_d1.workbench, long_qty=2)

        # Roll trading day 2026-12-07 -> 2026-12-08
        s.roll_trading_day(day2, session_open=f"{day2}T01:00:00Z", session_close=f"{day2}T07:00:00Z")
        r_d2 = s.step({"wall_time": f"{day2}T01:10:00Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-d2-0910"})
        assert_entry_authority(r_d2.workbench, "DISARMED")
        if r_d2.outbound_events:
            raise AssertionError(f"NOT_STARTED iron law violated on rollover: {r_d2.outbound_events}")
        if int(r_d2.broker_snapshot["positions"]["long_historical"]) != 2:
            raise AssertionError(f"Expected 2 long_historical after rollover: {r_d2.broker_snapshot['positions']}")
        day2_owned = int((r_d2.workbench.get("current_responsibility") or {}).get("owned_quantity", 0))
        if day2_owned != 0:
            raise AssertionError(f"Expected Day-1 ownership reset to 0 after rollover, got {day2_owned}")

        # User clicks START (ARM) on Day 2 -> Day-1 residual is treated as unowned and converges to 0 via CLOSE/CLOSEYESTERDAY
        s.oracle.set_unowned_position("SHFE.ag2702", long_qty=2)
        s.arm_strategy()
        r_conv = s.step({"wall_time": f"{day2}T01:10:05Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-d2-0910"})
        conv_sends = [ev for ev in r_conv.outbound_events if ev.get("event_type") == "OUTBOUND_SEND" and ev["request"]["native_offset"] != "OPEN"]
        if len(conv_sends) != 1:
            raise AssertionError(f"Expected overnight convergence close on Day-2 START, got {r_conv.outbound_events}")
        c_cid = str(conv_sends[0]["request"]["child_order_id"])
        s.broker.accept(c_cid)
        s.broker.fill(c_cid, 2, "1053")
        s.oracle.set_unowned_position("SHFE.ag2702", long_qty=0)
        r_flat = s.step({"wall_time": f"{day2}T01:10:06Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-d2-0910"})
        assert_positions(broker_snapshot=r_flat.broker_snapshot, workbench_view=r_flat.workbench, long_qty=0)
        assert_no_active_orders(broker_snapshot=r_flat.broker_snapshot, workbench_view=r_flat.workbench)
        return {"rollover_disarmed": True, "overnight_converged_after_start": True}


def _case_prior_day_late_trade_and_alive_overnight(work_dir: Path) -> dict[str, Any]:
    """D7-06: Overnight pre-existing ALIVE broker order stays untouched in NOT_STARTED after rollover and cancels cleanly after START."""
    day1, day2 = "2026-12-07", "2026-12-08"
    profile = build_profile(("CZCE.TA701",), order_volume=2)
    with TradingScenario(
        work_dir,
        scenario_name="D7-06-alive-overnight-and-late-fact",
        contract="CZCE.TA701",
        trading_day=day1,
        initial_utc=f"{day1}T01:09:50Z",
        session_open=f"{day1}T01:00:00Z",
        session_close=f"{day1}T07:00:00Z",
        profile_record=profile,
    ) as s:
        s.step({"wall_time": f"{day1}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0910"})
        s.arm_strategy()
        s.oracle.set_target_expectation("CZCE.TA701", direction="LONG", quantity=2)
        r_in = s.step({"wall_time": f"{day1}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0910"})
        cid = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(cid)
        s.broker.fill(cid, 2, "1060")
        s.oracle.set_target_expectation("CZCE.TA701", direction="LONG", quantity=2, exit_target=0)
        r_sl = s.step({"wall_time": f"{day1}T01:10:08Z", "last": "1051", "bid1": "1050", "ask1": "1051", "candle_id": "bar-0910"})
        c_sl = str([ev for ev in r_sl.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"][0]["request"]["child_order_id"])
        s.broker.accept(c_sl)
        s.broker.fill(c_sl, 2, "1051")
        s.step({"wall_time": f"{day1}T01:10:10Z", "last": "1051", "bid1": "1050", "ask1": "1051", "candle_id": "bar-0910"})

        # Roll over and surface an overnight working ALIVE broker order in Day-2 snapshot
        s.roll_trading_day(day2, session_open=f"{day2}T01:00:00Z", session_close=f"{day2}T07:00:00Z")
        s._raw_broker.add_external_order("ext-overnight-alive-1", "CZCE.TA701", "BUY", "OPEN", 2, limit_price="1052")
        r_d2 = s.step({"wall_time": f"{day2}T01:10:00Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-d2-0910"})
        assert_entry_authority(r_d2.workbench, "DISARMED")
        if r_d2.outbound_events:
            raise AssertionError(f"NOT_STARTED must not auto-cancel ALIVE overnight order: {r_d2.outbound_events}")
        if r_d2.workbench.get("cycles"):
            raise AssertionError(f"Day-1 flat cycle must not resurrect on Day 2: {r_d2.workbench.get('cycles')}")
        # User starts strategy on Day 2 -> unified convergence cancels stale overnight ALIVE order
        s.arm_strategy()
        r_start = s.step({"wall_time": f"{day2}T01:10:02Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-d2-0910"})
        cancels = [ev for ev in r_start.outbound_events if ev.get("event_type") == "OUTBOUND_CANCEL"]
        if len(cancels) != 1 or not cancels[0]["request"].get("external_order"):
            raise AssertionError(f"Expected 1 cancel for stale overnight ALIVE order on START, got {r_start.outbound_events}")
        s._raw_broker.confirm_external_cancel("ext-overnight-alive-1")
        r_clean = s.step({"wall_time": f"{day2}T01:10:03Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-d2-0910"})
        assert_no_active_orders(broker_snapshot=r_clean.broker_snapshot, workbench_view=r_clean.workbench)
        return {"overnight_alive_order_resolved_cleanly": True}


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D7-REPORT", "周末后活动委托与实际日报文件逐笔对照", "P0", run_weekend_report),
        ("D7-01", "12-07夜盘归属12-08且12-04历史不串日", "P0", _case_multiday_attribution_dec4_dec7_night_dec8),
        ("D7-03", "跨自然日00:00不触发错误换日", "P0", _case_natural_midnight_not_rollover),
        ("D7-04", "真正换日强制NOT_STARTED并清空昨日人工保护", "P0", _case_rollover_forces_not_started_and_clears_manual_protection),
        ("D7-06", "跨日遗留ALIVE委托按完整快照裁决释放", "P0", _case_prior_day_late_trade_and_alive_overnight),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
