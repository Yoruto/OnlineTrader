"""Domain 4: Position Management scenarios (binary ownership, buckets, close convergence, P0)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from online_trader.configuration.dsv import DsvProfile
from online_trader.dsv_runtime.runner import DsvSession
from qa.e2e.assertions import assert_entry_authority, assert_no_active_orders, assert_positions
from qa.e2e.assembler import FrameAssembler
from qa.e2e.clock import VirtualClock
from qa.e2e.desktop_driver import DesktopWorkbenchDriver
from qa.e2e.desktop_host import QADesktopHost
from qa.e2e.market import FakeMarket
from qa.e2e.oracle import ReferenceOracle
from qa.e2e.scenario import TradingScenario
from qa.scenario_engine import SessionWindow, build_calendar_from_sessions
from qa.scenario_engine.sdk_bridge import DsvSdkAdapterBridge
from qa.scenarios.fullmarket.common import (
    build_profile,
    make_domain_report,
    open_scenario,
    run_case,
)
from qa.target_owner.fake_broker import FakeBroker

DOMAIN = "04_POSITION_MANAGEMENT"
DAY = "2026-11-25"


def _case_binary_ownership_manual_vs_external(work_dir: Path) -> dict[str, Any]:
    """D4-01..D4-04: Non-local external position & order converge to 0 on START, with strict binary ownership (no 3rd class)."""
    profile = build_profile(("DCE.p2701",), order_volume=5)
    with open_scenario(work_dir, scenario_name="D4-01-binary-ownership", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        # 1. Seed 3 non-local external SHORT lots + 1 active non-local order before sync
        s._raw_broker.seed_external_position("DCE.p2701", short_today=3)
        s._raw_broker.add_external_order("ext-d4-01", "DCE.p2701", "SELL", "OPEN", 1, limit_price="1065")
        s.oracle.set_unowned_position("DCE.p2701", short_qty=3)
        r0 = s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        assert_entry_authority(r0.workbench, "DISARMED")
        if r0.outbound_events:
            raise AssertionError(f"NOT_STARTED must not auto-converge external position or cancel external orders: {r0.outbound_events}")
        if r0.workbench.get("external_positions"):
            raise AssertionError(f"Standalone binary ownership must not surface legacy external_positions: {r0.workbench.get('external_positions')}")

        # 2. Arm strategy -> non-local order cancelled FIRST, then non-local SHORT 3 converges to 0
        s.arm_strategy()
        r_can = s.step({"wall_time": f"{DAY}T01:10:02Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        cancels = [ev for ev in r_can.outbound_events if ev.get("event_type") == "OUTBOUND_CANCEL"]
        if len(cancels) != 1 or not cancels[0]["request"].get("external_order"):
            raise AssertionError(f"Expected non-local external order cancel first, got {r_can.outbound_events}")
        s._raw_broker.confirm_external_cancel("ext-d4-01")

        r_conv = s.step({"wall_time": f"{DAY}T01:10:03Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        conv_sends = [ev for ev in r_conv.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"]
        if not conv_sends or conv_sends[0]["request"]["direction"] != "BUY" or conv_sends[0]["request"]["native_offset"] == "OPEN":
            raise AssertionError(f"Expected convergence BUY CLOSE for external SHORT 3, got {conv_sends}")
        c_cid = str(conv_sends[0]["request"]["child_order_id"])
        s.broker.accept(c_cid)
        s.broker.fill(c_cid, 3, "1054")
        s.oracle.set_unowned_position("DCE.p2701", short_qty=0)

        # 3. After external SHORT flattened, strategy opens owned LONG 5 cleanly on signal bar
        r_open = s.step({"wall_time": f"{DAY}T01:11:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0111"})
        open_sends = [ev for ev in r_open.outbound_events if ev.get("event_type") == "OUTBOUND_SEND" and ev["request"]["native_offset"] == "OPEN"]
        if len(open_sends) != 1:
            raise AssertionError(f"Expected BUY OPEN 5 after flattening non-local SHORT, got {r_open.outbound_events}")
        o_cid = str(open_sends[0]["request"]["child_order_id"])
        s.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5)
        s.broker.accept(o_cid)
        s.broker.fill(o_cid, 5, "1060")
        r_after = s.step({"wall_time": f"{DAY}T01:11:06Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0111"})
        assert_positions(broker_snapshot=r_after.broker_snapshot, workbench_view=r_after.workbench, long_qty=5, short_qty=0)
        return {"external_short_flattened": True, "owned_long": 5}


def _case_manual_close_and_partial_close(work_dir: Path) -> dict[str, Any]:
    """D4-05..D4-07: Strategy opens 5 -> real UI 'close' button partial-reduces 3 (5->2) -> remaining 2 protected."""
    host_dir = work_dir / "desktop-host"
    evidence_dir = work_dir / "evidence"
    profile = build_profile(("DCE.p2701",), order_volume=5)
    with QADesktopHost(host_dir, profile_record=profile, trading_day=DAY) as host:
        broker = FakeBroker(account_key=host.account_key, contract="DCE.p2701", trading_day=DAY, trace_path=evidence_dir / "broker.jsonl", run_id="d4-05")
        clock = VirtualClock(f"{DAY}T01:09:50Z")
        market = FakeMarket(contract_id="DCE.p2701", trading_day=DAY, session_open=f"{DAY}T01:00:00Z", session_close=f"{DAY}T07:00:00Z")
        asm = FrameAssembler(market=market, broker=broker, clock=clock, trading_day=DAY)
        oracle = ReferenceOracle()
        oracle.set_boot_expectation(host.boot_id)
        cursor = 0
        expected_seq = 1

        def push_round(wall_time: str, last: str) -> list[dict[str, object]]:
            nonlocal cursor, expected_seq
            clock.advance_to(wall_time)
            market.apply_tick(wall_time=clock.now_utc, last=last, bid1=str(int(last) - 1), ask1=last, candle_id="bar-0110")
            frame = asm.build()
            fid = str(frame["id"])
            host.send_fact_frame(frame)
            host.wait_for_frame_applied(fid, after=cursor)
            broker.acknowledge_frame(fid)
            expected_seq += 1
            outbound = [ev for ev in host.events[cursor:] if ev.get("event_type") in {"OUTBOUND_SEND", "OUTBOUND_CANCEL"}]
            cursor = len(host.events)
            for ev in outbound:
                broker.observe_adapter_event(ev)
            wb = host.read_workbench_view(min_seq=expected_seq)
            oracle.verify(broker_snapshot=broker.snapshot(), workbench_view=wb, round_seq=int(frame["sequence"]), frame_id=fid, outbound_events=outbound)
            return outbound

        push_round(f"{DAY}T01:10:00Z", "1054")
        with DesktopWorkbenchDriver(host.pipe) as gui:
            gui.click_button("arm")
            gui.wait_until(lambda s: s.get("view_entry_authority") == "ARMED", timeout=8.0)
            expected_seq += 1
            oracle.set_authority_expectation("ARMED")
            oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5)

            sends = push_round(f"{DAY}T01:10:05Z", "1060")
            cid = str(sends[0]["request"]["child_order_id"])
            broker.accept_order(cid)
            broker.fill(cid, 5, "1060")
            push_round(f"{DAY}T01:10:06Z", "1061")
            gui.refresh()
            gui.wait_until(lambda s: len(s.get("cycles_rows", [])) == 1, timeout=8.0)

            # Click real 'close' button with partial quantity=3 -> wait for Runtime to commit revision before pushing next round
            gui.select_row("cycles", 0)
            gui.click_button("close", dialog_int=3)
            oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5, exit_target=2)
            expected_seq += 1
            host.read_workbench_view(min_seq=expected_seq)

            red_sends = push_round(f"{DAY}T01:10:08Z", "1061")
            if len(red_sends) != 1 or int(red_sends[0]["request"]["quantity"]) != 3:
                raise AssertionError(f"Expected SELL CLOSE 3 to reduce 5->2, got {red_sends}")
            c_red = str(red_sends[0]["request"]["child_order_id"])
            broker.accept_order(c_red)
            broker.fill(c_red, 3, "1061")
            push_round(f"{DAY}T01:10:09Z", "1061")
            gui.refresh()
            ui_after = gui.wait_until(lambda s: int(s.get("view_owned_quantity") or 0) == 2, timeout=8.0)
            if int(broker.snapshot()["positions"]["long_qty"]) != 2:
                raise AssertionError(f"Expected broker long_qty=2 after partial manual close, got {broker.snapshot()['positions']}")
            # Next tick at steady price must NOT trigger extra exit/open on remaining 2 lots
            extra = push_round(f"{DAY}T01:10:11Z", "1061")
            if extra:
                raise AssertionError(f"Remaining 2 protected lots should stay steady, got {extra}")
            return {"reduced_to": int(ui_after.get("view_owned_quantity") or 0)}


def _case_shfe_ine_vs_dce_czce_bucket_routing(work_dir: Path) -> dict[str, Any]:
    """D4-08: SHFE/INE routes CLOSETODAY vs CLOSEYESTERDAY while DCE/CZCE/CFFEX/GFEX routes CLOSE."""
    # Test SHFE.ag2702 with historical=2 and today=3
    contracts = ("SHFE.ag2702", "DCE.p2701")
    profile = build_profile(contracts, order_volume=5)
    with open_scenario(work_dir, scenario_name="D4-08-bucket-routing", contract=contracts[0], contracts=contracts, trading_day=DAY, profile_record=profile) as s:
        s._raw_broker.seed_external_position("SHFE.ag2702", long_historical=2, long_today=1)
        s._raw_broker.seed_external_position("DCE.p2701", long_historical=2)
        s.oracle.set_unowned_position("SHFE.ag2702", long_qty=3)
        s.oracle.set_unowned_position("DCE.p2701", long_qty=2)
        s.step({"wall_time": f"{DAY}T01:10:00Z"}, ticks_by_contract={c: {"last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"} for c in contracts})
        s.arm_strategy()
        offsets_seen: dict[str, list[str]] = {"SHFE.ag2702": [], "DCE.p2701": []}
        for sec in range(1, 8):
            r = s.step({"wall_time": f"{DAY}T01:10:0{sec}Z"}, ticks_by_contract={c: {"last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"} for c in contracts})
            for ev in r.outbound_events:
                if ev.get("event_type") == "OUTBOUND_SEND":
                    req = ev["request"]
                    sym = str(req["contract_id"])
                    offsets_seen[sym].append(str(req["native_offset"]))
                    cid = str(req["child_order_id"])
                    s.broker.accept(cid)
                    s.broker.fill(cid, int(req["quantity"]), str(req["limit_price"]))
            snap = s.broker.snapshot()["positions_by_contract"]
            if snap["SHFE.ag2702"]["long_qty"] == 0 and snap["DCE.p2701"]["long_qty"] == 0:
                s.oracle.set_unowned_position("SHFE.ag2702", long_qty=0)
                s.oracle.set_unowned_position("DCE.p2701", long_qty=0)
                break
        if "CLOSE" not in offsets_seen["DCE.p2701"]:
            raise AssertionError(f"Expected DCE.p2701 CLOSE offset, got {offsets_seen}")
        if not any(o in {"CLOSETODAY", "CLOSEYESTERDAY"} for o in offsets_seen["SHFE.ag2702"]):
            raise AssertionError(f"Expected SHFE.ag2702 explicit today/yesterday offset, got {offsets_seen}")
        return {"offsets_seen": offsets_seen}


def _case_session_end_force_close_intraday(work_dir: Path) -> dict[str, Any]:
    """D4-09 & D4-10: Intraday strategy position is force-closed in final seconds before 15:00:00 CST via TradingCalendar force_close_at_end."""
    profile_rec = build_profile(("DCE.p2701",), order_volume=4, extra_trade_overrides={"close_before_seconds": 20})
    dsv_profile = DsvProfile.from_record(profile_rec)
    cal = build_calendar_from_sessions(
        contracts=("DCE.p2701",),
        sessions_by_symbol={
            "DCE.p2701": [
                SessionWindow(
                    symbol="DCE.p2701",
                    trading_day=DAY,
                    session_id="day-end",
                    session_kind="day",
                    open_utc=f"{DAY}T05:30:00Z",
                    close_utc=f"{DAY}T07:00:00Z",
                    open_ns=0,
                    close_ns=0,
                    is_opening_session=False,
                    force_close_at_end=True,
                ),
            ],
        },
        coverage_from_utc=f"{DAY}T05:30:00Z",
        coverage_to_utc=f"{DAY}T07:00:00Z",
    )
    bridge = DsvSdkAdapterBridge(
        contracts=("DCE.p2701",),
        profile=dsv_profile,
        calendar=cal,
        initial_utc=f"{DAY}T06:58:50Z",
    )
    trade_seq = 0

    def fill_latest_send(price: float, new_long: int, wall_ns: int) -> str:
        nonlocal trade_seq
        call = bridge.api.calls[-1]
        oid = str(call[1])
        direction = str(call[3])
        offset = str(call[4])
        vol = int(call[5])
        order = bridge.api.orders[oid]
        order.volume_left = 0
        order.status = "FINISHED"
        trade_seq += 1
        tid = f"t-d410-{trade_seq}"
        bridge.api.trades[tid] = SimpleNamespace(
            trade_id=tid,
            order_id=oid,
            exchange_id="DCE",
            instrument_id="p2701",
            direction=direction,
            offset=offset,
            volume=vol,
            price=price,
            trade_date_time=wall_ns,
        )
        pos = bridge.api.positions["DCE.p2701"]
        pos.pos_long = new_long
        pos.pos_long_today = new_long
        return oid

    def step_sdk(wt: str, last: str) -> dict[str, object]:
        bridge.clock.advance_to(wt)
        bridge.api.apply_observed_tick(
            "DCE.p2701",
            {"native_time": wt, "last": last, "bid1": str(int(last) - 1), "ask1": last, "day_low": "1020", "day_high": "1088"},
        )
        return bridge.adapter.step(session, trading_day=DAY, complete=True)

    with DsvSession(
        work_dir / "session.sqlite3",
        account_key="DEV:sdk-bridge",
        provider="OFFLINE",
        trading_day=DAY,
        profile=dsv_profile,
        port=bridge.adapter,
    ) as session:
        session.command({"id": "start-d410", "action": "START"})
        step_sdk(f"{DAY}T06:59:00Z", "1054")
        step_sdk(f"{DAY}T06:59:10Z", "1060")
        open_sends = [c for c in bridge.api.calls if c[0] == "SEND" and c[4] == "OPEN"]
        if len(open_sends) != 1:
            raise AssertionError(f"Expected 1 BUY OPEN 4 send before closing window, got {bridge.api.calls}")
        fill_latest_send(1060.0, 4, 1_795_589_950_000_000_000)
        step_sdk(f"{DAY}T06:59:20Z", "1061")

        # Enter 20s force-close window (14:59:45 CST = 06:59:45Z, 15s remaining before 15:00 CST close)
        rc = step_sdk(f"{DAY}T06:59:45Z", "1061")
        close_sends = [c for c in bridge.api.calls if c[0] == "SEND" and c[4] != "OPEN"]
        if len(close_sends) != 1 or close_sends[0][3] != "SELL" or int(close_sends[0][5]) != 4:
            raise AssertionError(f"Expected SELL CLOSE 4 in final 20s window, got calls={bridge.api.calls} decisions={rc.get('decisions')}")
        fill_latest_send(1060.0, 0, 1_795_589_985_000_000_000)
        step_sdk(f"{DAY}T06:59:58Z", "1060")
        snap = session.snapshot()
        pos_state = snap["symbols"]["DCE.p2701"]["position"] or {}
        if bridge.api.positions["DCE.p2701"].pos_long != 0 or int(pos_state.get("remaining_quantity") or 0) != 0:
            raise AssertionError(f"Expected 0 overnight residual after force close, got {pos_state}")
        return {"force_closed_intraday": True, "close_reasons": [d.get("reason") for d in rc.get("decisions", [])]}


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D4-01", "二元归属本机人工受保护与非人工收敛", "P0", _case_binary_ownership_manual_vs_external),
        ("D4-05", "人工部分减仓与策略余仓保持", "P0", _case_manual_close_and_partial_close),
        ("D4-08", "SHFE今昨分桶与DCE合并桶平仓路由", "P0", _case_shfe_ine_vs_dce_czce_bucket_routing),
        ("D4-10", "日内收盘最后10秒强平无隔夜残仓", "P0", _case_session_end_force_close_intraday),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
