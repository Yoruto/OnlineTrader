"""Domain 9: Real Qt Workbench UI & User Operations scenarios (P0)."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from online_trader.runtime.operator_api import RuntimeWorkbenchClient
from qa.e2e import assert_offline_qa_environment
from qa.e2e.assembler import FrameAssembler
from qa.e2e.clock import VirtualClock
from qa.e2e.desktop_driver import DesktopWorkbenchDriver
from qa.e2e.desktop_host import QADesktopHost
from qa.e2e.market import FakeMarket
from qa.e2e.oracle import ReferenceOracle
from qa.scenarios.fullmarket.common import (
    build_profile,
    make_domain_report,
    run_case,
)
from qa.target_owner.fake_broker import FakeBroker

DOMAIN = "09_UI_AND_USER_ACTIONS"
DAY = "2026-11-25"


def _market_feed_warning(state: dict[str, Any]) -> str | None:
    return next(
        (
            str(text)
            for text in state.get("toolbar_status", ())
            if str(text).startswith("行情 ")
            and ("滞后" in str(text) or "待核对" in str(text))
        ),
        None,
    )


def _case_real_qt_workbench_trade_and_warning_closure(work_dir: Path) -> dict[str, Any]:
    """D9-01..D9-07: Real Qt Workbench verifies param consistency, orders/trades/cycles display, warning closure, and buttons."""
    assert_offline_qa_environment(block_tqsdk=True)
    host_dir = work_dir / "desktop-host"
    evidence_dir = work_dir / "evidence"
    profile = build_profile(("DCE.p2701", "SHFE.ag2702"), order_volume=5, max_quote_age_seconds=5)

    with QADesktopHost(host_dir, profile_record=profile, trading_day=DAY) as host:
        broker = FakeBroker(
            account_key=host.account_key,
            contract="DCE.p2701",
            contracts=("DCE.p2701", "SHFE.ag2702"),
            trading_day=DAY,
            trace_path=evidence_dir / "broker.jsonl",
            run_id="d9-01",
        )
        clock = VirtualClock(f"{DAY}T01:09:50Z")
        market = FakeMarket(
            contract_id="DCE.p2701",
            contracts=("DCE.p2701", "SHFE.ag2702"),
            trading_day=DAY,
            session_open=f"{DAY}T01:00:00Z",
            session_close=f"{DAY}T07:00:00Z",
        )
        asm = FrameAssembler(market=market, broker=broker, clock=clock, trading_day=DAY)
        oracle = ReferenceOracle()
        oracle.set_boot_expectation(host.boot_id)
        cursor = 0
        expected_seq = 1

        def push_round(wall_time: str, last_p: str | None, last_ag: str | None, *, drop_tick: bool = False) -> list[dict[str, Any]]:
            nonlocal cursor, expected_seq
            clock.advance_to(wall_time)
            market.apply_tick(wall_time=clock.now_utc, contract_id="DCE.p2701", last=last_p, candle_id="bar-0110", drop_tick=drop_tick)
            market.apply_tick(wall_time=clock.now_utc, contract_id="SHFE.ag2702", last=last_ag, candle_id="bar-0110", drop_tick=drop_tick)
            frame = asm.build()
            fid = str(frame["id"])
            host.send_fact_frame(frame)
            host.wait_for_frame_applied(fid, after=cursor)
            broker.acknowledge_frame(fid)
            expected_seq += 1
            events = host.events[cursor:]
            cursor = len(host.events)
            outbound = [ev for ev in events if ev.get("event_type") in {"OUTBOUND_SEND", "OUTBOUND_CANCEL"}]
            for ev in outbound:
                broker.observe_adapter_event(ev)
            wb = host.read_workbench_view(min_seq=expected_seq)
            oracle.verify(broker_snapshot=broker.snapshot(), workbench_view=wb, round_seq=int(frame["sequence"]), frame_id=fid, outbound_events=outbound)
            return outbound

        push_round(f"{DAY}T01:10:00Z", "1054", "1054")

        # 1. Hot-save parameter update & verify Runtime reflects it
        wb_client = RuntimeWorkbenchClient(host.pipe)
        updated = deepcopy(profile)
        updated["settings"]["symbols"][0]["profit_offset"] = "24"
        rec_save = wb_client.request("submit", {
            "command_id": f"d9-save-{uuid4().hex[:8]}",
            "operation": "SAVE_DSV_PARAMETERS",
            "scope": {"scope_type": "ACCOUNT", "scope_ids": []},
            "parameters": {"profile": updated},
            "binding": {"account_key": host.account_key, "kernel_boot_id": host.boot_id, "config_revision": "1"},
        })
        if rec_save.get("status") != "SUCCEEDED":
            raise AssertionError(f"Hot-save failed: {rec_save}")
        expected_seq += 1
        oracle.set_config_revision_expectation("2")

        with DesktopWorkbenchDriver(host.pipe) as gui:
            gui.refresh()
            ui0 = gui.wait_until(lambda s: len(s.get("markets_rows") or []) >= 2 and bool((s.get("button_enabled") or {}).get("arm")), timeout=8.0)

            # 2. Click real 'arm' button -> UI authority becomes ARMED
            gui.click_button("arm")
            gui.wait_until(lambda s: s.get("view_entry_authority") == "ARMED", timeout=8.0)
            expected_seq += 1
            oracle.set_authority_expectation("ARMED")

            # 3. Trigger BUY OPEN 5 on DCE.p2701 -> partial 2 -> fill 3 -> verify UI orders/trades/cycles
            oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5)
            sends = push_round(f"{DAY}T01:10:02Z", "1060", "1054")
            cid = str(sends[0]["request"]["child_order_id"])
            acc = broker.accept_order(cid)
            push_round(f"{DAY}T01:10:03Z", "1060", "1054")
            gui.refresh()
            gui.wait_until(lambda s: any(str(r[0]) == str(acc["native_order_id"]) for r in (s.get("orders_rows") or [])), timeout=8.0)

            broker.fill(cid, 2, "1060")
            push_round(f"{DAY}T01:10:04Z", "1060", "1054")
            broker.fill(cid, 3, "1060")
            push_round(f"{DAY}T01:10:05Z", "1061", "1054")
            gui.refresh()
            ui_held = gui.wait_until(lambda s: len(s.get("cycles_rows") or []) == 1 and len(s.get("trades_rows") or []) == 2, timeout=8.0)
            if int(ui_held.get("view_owned_quantity") or 0) != 5:
                raise AssertionError(f"Expected UI owned_quantity=5, got {ui_held}")

            # 4. Inject feed stall warning -> verify UI surfaces stall/warning -> fresh quote clears warning -> manual close via UI button
            push_round(f"{DAY}T01:10:12Z", None, None, drop_tick=True)
            gui.refresh()
            stalled_state = gui.wait_until(
                lambda s: _market_feed_warning(s) is not None,
                timeout=8.0,
            )
            stalled_warning = _market_feed_warning(stalled_state)
            if stalled_warning is None:
                raise AssertionError(f"Expected a visible market-feed warning, got {stalled_state.get('toolbar_status')}")

            # Recover the feed and verify that the same toolbar warning clears before the manual close.
            push_round(f"{DAY}T01:10:14Z", "1061", "1054")
            gui.refresh()
            recovered_state = gui.wait_until(
                lambda s: _market_feed_warning(s) is None and "行情 已更新" in (s.get("toolbar_status") or []),
                timeout=8.0,
            )
            recovered_market_status = next(
                (str(text) for text in recovered_state.get("toolbar_status", ()) if str(text).startswith("行情 ")),
                None,
            )
            warning_closure_verified = (
                stalled_warning not in (recovered_state.get("toolbar_status") or [])
                and _market_feed_warning(recovered_state) is None
                and recovered_market_status == "行情 已更新"
            )
            if not warning_closure_verified:
                raise AssertionError(
                    f"Market-feed warning did not clear: before={stalled_warning!r}, after={recovered_market_status!r}"
                )
            gui.wait_until(lambda s: len(s.get("cycles_rows") or []) == 1, timeout=8.0)
            gui.select_row("cycles", 0)
            gui.click_button("close", dialog_int=5)
            oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=5, exit_target=0)
            expected_seq += 1
            host.read_workbench_view(min_seq=expected_seq)

            cl_sends = push_round(f"{DAY}T01:10:15Z", "1061", "1054")
            c_cl = str(cl_sends[0]["request"]["child_order_id"])
            broker.accept_order(c_cl)
            push_round(f"{DAY}T01:10:16Z", "1061", "1054")
            broker.fill(c_cl, 5, "1061")
            push_round(f"{DAY}T01:10:17Z", "1061", "1054")
            gui.refresh()
            gui.wait_until(lambda s: int(s.get("view_owned_quantity") or 0) == 0 and len(s.get("trades_rows") or []) == 3, timeout=8.0)

            # 5. Click 'pause' -> DISARMED -> close cleanly
            gui.click_button("pause")
            gui.wait_until(lambda s: s.get("view_entry_authority") == "DISARMED", timeout=8.0)
            expected_seq += 1
            oracle.set_authority_expectation("DISARMED")
            gui.close(force=True)
        return {"markets_count": len(ui0.get("markets_rows") or []), "trades_displayed": 3,
                "warning_before": stalled_warning, "warning_after": recovered_market_status,
                "warning_closure_verified": warning_closure_verified}


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D9-01", "真实Qt工作台参数热保存、委成持仓同步、告警恢复与手动平仓闭环", "P0", _case_real_qt_workbench_trade_and_warning_closure),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
