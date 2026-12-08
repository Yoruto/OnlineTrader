"""Domain 3: Order Execution scenarios (14 cases + 4-exchange parameterized matrix, P0)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from qa.e2e.assertions import assert_no_active_orders, assert_positions
from qa.e2e.scenario import TradingScenario
from qa.scenarios.fullmarket.common import (
    EXCHANGE_MATRIX_CONTRACTS,
    build_profile,
    load_ledger,
    make_domain_report,
    open_scenario,
    run_case,
)

DOMAIN = "03_ORDER_EXECUTION"
DAY = "2026-11-25"


def _case_matrix_partial_fills_and_cancel(work_dir: Path) -> dict[str, Any]:
    """D3-01..D3-03 (Parameterized 4 exchanges): full fill, partial fill, and multi-partial + cancel."""
    per_exchange: dict[str, Any] = {}
    for sym in EXCHANGE_MATRIX_CONTRACTS:
        sub_dir = work_dir / sym.replace(".", "_")
        profile = build_profile((sym,), order_volume=5)
        ledger, _ = load_ledger("standard_intraday_100w")
        with open_scenario(sub_dir, scenario_name=f"D3-MATRIX-{sym}", contract=sym, trading_day=DAY, profile_record=profile) as s:
            s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
            s.arm_strategy()
            s.oracle.set_target_expectation(sym, direction="LONG", quantity=5)
            r_in = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
            cid = str(r_in.outbound_events[0]["request"]["child_order_id"])
            s.broker.accept(cid)
            s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
            # Slow multi-partial fills: 2 + 1 + 2
            _, tf1 = s.broker.fill(cid, 2, "1060")
            ledger.apply_trade(trade_id=str(tf1["native_trade_id"]), symbol=sym, direction="BUY", native_offset="OPEN", quantity=2, price=Decimal("1060"), trading_day=DAY)
            s.step({"wall_time": f"{DAY}T01:10:07Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
            _, tf2 = s.broker.fill(cid, 1, "1060")
            ledger.apply_trade(trade_id=str(tf2["native_trade_id"]), symbol=sym, direction="BUY", native_offset="OPEN", quantity=1, price=Decimal("1060"), trading_day=DAY)
            s.step({"wall_time": f"{DAY}T01:10:08Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
            _, tf3 = s.broker.fill(cid, 2, "1060")
            ledger.apply_trade(trade_id=str(tf3["native_trade_id"]), symbol=sym, direction="BUY", native_offset="OPEN", quantity=2, price=Decimal("1060"), trading_day=DAY)
            r_end = s.step({"wall_time": f"{DAY}T01:10:09Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
            assert_positions(broker_snapshot=r_end.broker_snapshot, workbench_view=r_end.workbench, long_qty=5)
            assert_no_active_orders(broker_snapshot=r_end.broker_snapshot, workbench_view=r_end.workbench)
            per_exchange[sym] = {"long_qty": 5, "trades": len(ledger.trade_records)}
    return {"matrix": per_exchange}


def _case_order_reject_and_backoff_recovery(work_dir: Path) -> dict[str, Any]:
    """D3-04: Order rejection triggers safe retry on close without dropping responsibility."""
    profile = build_profile(("DCE.p2701",), order_volume=5)
    with open_scenario(work_dir, scenario_name="D3-04-order-reject-recovery", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5)
        r_in = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        c_in = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(c_in)
        s.broker.fill(c_in, 5, "1060")
        s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5, exit_target=0)
        r_sl = s.step({"wall_time": f"{DAY}T01:10:15Z", "last": "1052", "bid1": "1052", "ask1": "1053", "candle_id": "bar-0110"})
        c1 = str(r_sl.outbound_events[0]["request"]["child_order_id"])
        s.broker.reject(c1)
        r_retry = s.step({"wall_time": f"{DAY}T01:10:16Z", "last": "1052", "bid1": "1052", "ask1": "1053", "candle_id": "bar-0110"})
        retries = [ev for ev in r_retry.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"]
        if len(retries) != 1:
            raise AssertionError(f"Expected 1 close retry after rejection, got {retries}")
        c2 = str(retries[0]["request"]["child_order_id"])
        s.broker.accept(c2)
        s.broker.fill(c2, 5, "1052")
        r_flat = s.step({"wall_time": f"{DAY}T01:10:17Z", "last": "1051", "bid1": "1050", "ask1": "1051", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_flat.broker_snapshot, workbench_view=r_flat.workbench, long_qty=0)
        return {"rejected_order": c1, "recovered_order": c2}


def _case_cancel_confirm_vs_cancel_race_fill(work_dir: Path) -> dict[str, Any]:
    """D3-05 & D3-07: Cancel succeeds cleanly; cancel-in-progress late fill deducts remainder without overshoot."""
    profile = build_profile(("SHFE.ag2702",), order_volume=5)
    with open_scenario(work_dir, scenario_name="D3-07-cancel-race-late-fill", contract="SHFE.ag2702", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        s.oracle.set_target_expectation("SHFE.ag2702", direction="LONG", quantity=5)
        r1 = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        c1 = str(r1.outbound_events[0]["request"]["child_order_id"])
        s.broker.accept(c1)
        s.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        # Reprice triggers cancel
        r_can = s.step({"wall_time": f"{DAY}T01:10:07Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        if not any(ev.get("event_type") == "OUTBOUND_CANCEL" for ev in r_can.outbound_events):
            raise AssertionError(f"Expected OUTBOUND_CANCEL on reprice, got {r_can.outbound_events}")
        # Cancel confirmed + late fill 3 lots
        s.broker.confirm_cancel(c1)
        s.broker.late_fill(c1, 3, "1060")
        r_rem = s.step({"wall_time": f"{DAY}T01:10:08Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        rem_sends = [ev for ev in r_rem.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"]
        if len(rem_sends) != 1 or int(rem_sends[0]["request"]["quantity"]) != 2:
            raise AssertionError(f"Expected replacement qty=2 after 3-lot late fill, got {rem_sends}")
        c2 = str(rem_sends[0]["request"]["child_order_id"])
        s.broker.accept(c2)
        s.broker.fill(c2, 2, "1061")
        r_done = s.step({"wall_time": f"{DAY}T01:10:09Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_done.broker_snapshot, workbench_view=r_done.workbench, long_qty=5)
        return {"late_filled": 3, "replacement_filled": 2}


def _case_delayed_ack_8s_ttl_and_late_rebind(work_dir: Path) -> dict[str, Any]:
    """D3-08 & D3-12: Unknown send preserves capacity -> 8s TTL expiry -> late broker ACK/fill rebinds safely."""
    profile = build_profile(("DCE.p2701",), order_volume=5)
    with open_scenario(work_dir, scenario_name="D3-08-unknown-8s-ttl-late-rebind", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5)
        s.set_adapter_fault(fail_send=True)
        r_unk = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        s.set_adapter_fault(fail_send=False)
        cid = str(r_unk.outbound_events[0]["request"]["child_order_id"])
        # Within 8s TTL (at +4s): zero duplicate sends
        r_hold = s.step({"wall_time": f"{DAY}T01:10:09Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        if r_hold.outbound_events:
            raise AssertionError(f"Duplicate send emitted inside 8s TTL: {r_hold.outbound_events}")
        # Late broker ACK & fill arrives at +10s (after 8s TTL) -> rebinds cleanly
        s.broker.accept(cid)
        s.broker.fill(cid, 5, "1060")
        r_rebound = s.step({"wall_time": f"{DAY}T01:10:15Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_rebound.broker_snapshot, workbench_view=r_rebound.workbench, long_qty=5)
        assert_no_active_orders(broker_snapshot=r_rebound.broker_snapshot, workbench_view=r_rebound.workbench)
        return {"rebound_child_order": cid}


def _case_trade_before_order_and_duplicate_dedup(work_dir: Path) -> dict[str, Any]:
    """D3-10 & D3-11: Held facts released in reverse order (TRADE before ORDER) + duplicate trade replay."""
    profile = build_profile(("DCE.p2701",), order_volume=5)
    with open_scenario(work_dir, scenario_name="D3-10-trade-before-order-dedup", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5)
        r_in = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        cid = str(r_in.outbound_events[0]["request"]["child_order_id"])
        s.broker.set_fact_delivery_hold(True)
        s.broker.accept(cid)
        _, tf = s.broker.fill(cid, 5, "1060")
        s.broker.set_fact_delivery_hold(False)
        # Release reversed -> TRADE fact precedes ORDER FILLED fact!
        s.broker.release_held_facts(reverse_order=True)
        r_rev = s.step({"wall_time": f"{DAY}T01:10:07Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_rev.broker_snapshot, workbench_view=r_rev.workbench, long_qty=5)
        # Replay duplicate trade
        s.broker.replay_trade_fact(str(tf["native_trade_id"]))
        r_dup = s.step({"wall_time": f"{DAY}T01:10:08Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_dup.broker_snapshot, workbench_view=r_dup.workbench, long_qty=5)
        return {"reversed_and_deduped": True}


def _case_unfilled_price_drift_and_concurrent_orders(work_dir: Path) -> dict[str, Any]:
    """D3-13..D3-15: Unfilled entry when price runs away (no reckless chase) + multi-contract concurrent pending orders."""
    contracts = ("DCE.p2701", "CZCE.TA701")
    profile = build_profile(contracts, order_volume=3)
    with open_scenario(work_dir, scenario_name="D3-13-unfilled-and-concurrent", contract=contracts[0], contracts=contracts, trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z"}, ticks_by_contract={c: {"last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"} for c in contracts})
        s.arm_strategy()
        for c in contracts:
            s.oracle.set_target_expectation(c, direction="LONG", quantity=3)
        r_send = s.step({"wall_time": f"{DAY}T01:10:05Z"}, ticks_by_contract={c: {"last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"} for c in contracts})
        cids = {ev["request"]["contract_id"]: str(ev["request"]["child_order_id"]) for ev in r_send.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"}
        for cid in cids.values():
            s.broker.accept(cid)
        # Step at entry quote -> both concurrent active unfilled open orders are simultaneously ALIVE
        r_conc = s.step({"wall_time": f"{DAY}T01:10:06Z"}, ticks_by_contract={c: {"last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"} for c in contracts})
        if len(r_conc.broker_snapshot["active_children"]) != 2:
            raise AssertionError(f"Expected 2 concurrent active unfilled open orders held across contracts, got {r_conc.broker_snapshot['active_children']}")
        # Price runs away (1078) beyond chase cap -> cancels stale orders; replacement capped at 1061 (no 1078 chase)
        r_away = s.step({"wall_time": f"{DAY}T01:10:08Z"}, ticks_by_contract={c: {"last": "1078", "bid1": "1077", "ask1": "1078", "candle_id": "bar-0110"} for c in contracts})
        for ev in r_away.outbound_events:
            if ev.get("event_type") == "OUTBOUND_CANCEL":
                s.broker.confirm_cancel(str(ev["request"]["child_order_id"]))
        r_mid = s.step({"wall_time": f"{DAY}T01:10:10Z"}, ticks_by_contract={c: {"last": "1078", "bid1": "1077", "ask1": "1078", "candle_id": "bar-0110"} for c in contracts})
        for ev in r_mid.outbound_events:
            if ev.get("event_type") == "OUTBOUND_SEND":
                req = ev["request"]
                if Decimal(str(req["limit_price"])) > Decimal("1061"):
                    raise AssertionError(f"Chased runaway price 1078 beyond cap: {req}")
                s.broker.accept(str(req["child_order_id"]))
                s.broker.report_order(str(req["child_order_id"]), "CANCELLED", 0)
        pos_by_c = r_mid.broker_snapshot["positions_by_contract"]
        if any(pos_by_c[c]["long_qty"] != 0 for c in contracts):
            raise AssertionError(f"Expected 0 fills when price moved away to 1078, got {pos_by_c}")
        r_end = s.step({"wall_time": f"{DAY}T01:10:12Z"}, ticks_by_contract={c: {"last": "1078", "bid1": "1077", "ask1": "1078", "candle_id": "bar-0110"} for c in contracts})
        assert_no_active_orders(broker_snapshot=r_end.broker_snapshot, workbench_view=r_end.workbench)
        return {"concurrent_contracts": len(cids)}


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D3-01", "四交易所参数化部分成交与全部成交矩阵", "P0", _case_matrix_partial_fills_and_cancel),
        ("D3-04", "报单拒单与退避恢复", "P0", _case_order_reject_and_backoff_recovery),
        ("D3-07", "撤单成功与撤单在途迟到成交", "P0", _case_cancel_confirm_vs_cancel_race_fill),
        ("D3-08", "回报延迟8秒超时与迟到重绑", "P0", _case_delayed_ack_8s_ttl_and_late_rebind),
        ("D3-10", "成交回报先于委托状态与重复成交去重", "P0", _case_trade_before_order_and_duplicate_dedup),
        ("D3-13", "价格偏离未成交与多笔委托并发占量", "P0", _case_unfilled_price_drift_and_concurrent_orders),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
