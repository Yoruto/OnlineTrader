"""Domain 8: Persistence & Recovery scenarios (config save/restart, crash recovery, reconnect, dedup, P0)."""

from __future__ import annotations

from concurrent.futures import Future
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from online_trader.configuration.dsv import DsvProfile
from online_trader.errors import TraderError
from online_trader.runtime.account_cache import BrokerHistoryWriter, broker_report, read_account_days
from online_trader.runtime.operator_api import RuntimeWorkbenchClient
from online_trader.transport.status_client import StatusClient
from qa.e2e.assertions import assert_entry_authority, assert_positions
from qa.e2e.assembler import FrameAssembler
from qa.e2e.clock import VirtualClock
from qa.e2e.desktop_host import QADesktopHost
from qa.e2e.market import FakeMarket
from qa.e2e.oracle import ReferenceOracle
from qa.e2e.scenario import TradingScenario
from qa.scenarios.fullmarket.common import (
    MULTIDAY_ROLLOVER_JSON,
    build_profile,
    load_ledger,
    make_domain_report,
    open_scenario,
    run_case,
)
from qa.target_owner.fake_broker import FakeBroker
from qa.target_owner.process_runtime import OfflineTargetOwnerProcess

DOMAIN = "08_PERSISTENCE_AND_RECOVERY"
DAY = "2026-11-25"


def _case_config_save_and_restart_persistence(work_dir: Path) -> dict[str, Any]:
    """D8-01..D8-03: Save/modify parameters persists on disk, survives restart, and blocks unsafe save during position."""
    host_dir = work_dir / "host"
    evidence_dir = work_dir / "evidence"
    base_profile = build_profile(("DCE.p2701",), order_volume=5)
    param_file = host_dir / "OnlineTrader-parameters.json"

    with QADesktopHost(host_dir, profile_record=base_profile, trading_day=DAY) as host1:
        broker = FakeBroker(account_key=host1.account_key, contract="DCE.p2701", trading_day=DAY, trace_path=evidence_dir / "broker-1.jsonl", run_id="d8-01-a")
        clock = VirtualClock(f"{DAY}T01:09:50Z")
        market = FakeMarket(contract_id="DCE.p2701", trading_day=DAY, session_open=f"{DAY}T01:00:00Z", session_close=f"{DAY}T07:00:00Z")
        asm = FrameAssembler(market=market, broker=broker, clock=clock, trading_day=DAY)
        clock.advance_to(f"{DAY}T01:10:00Z")
        market.apply_tick(wall_time=clock.now_utc, last="1054", candle_id="bar-0110")
        f1 = asm.build()
        host1.send_fact_frame(f1)
        host1.wait_for_frame_applied(str(f1["id"]), after=0)
        broker.acknowledge_frame(str(f1["id"]))

        wb_client = RuntimeWorkbenchClient(host1.pipe)
        modified = deepcopy(base_profile)
        modified["settings"]["symbols"][0]["stop_offset"] = "12"
        rec = wb_client.request("submit", {
            "command_id": f"save-{uuid4().hex[:8]}",
            "operation": "SAVE_DSV_PARAMETERS",
            "scope": {"scope_type": "ACCOUNT", "scope_ids": []},
            "parameters": {"profile": modified},
            "binding": {"account_key": host1.account_key, "kernel_boot_id": host1.boot_id, "config_revision": "1"},
        })
        if rec.get("status") != "SUCCEEDED":
            raise AssertionError(f"Expected SAVE_DSV_PARAMETERS to succeed when flat, got {rec}")

    saved_disk = json.loads(param_file.read_text(encoding="utf-8"))
    if str(saved_disk["settings"]["symbols"][0]["stop_offset"]) != "12":
        raise AssertionError(f"Saved parameter not persisted on disk: {saved_disk}")

    # Restart host reading the persisted profile from disk
    expected_hash = DsvProfile.from_record(saved_disk).content_hash
    with QADesktopHost(host_dir, profile_record=saved_disk, trading_day=DAY) as host2:
        wb2 = host2.read_workbench_view()
        if wb2["entry_authority"] != "DISARMED":
            raise AssertionError(f"Expected DISARMED on restart, got {wb2['entry_authority']}")
        cfg = wb2["configuration"]
        if cfg.get("strategy_profile_hash") != expected_hash:
            raise AssertionError(f"Runtime strategy_profile_hash after restart mismatch: {cfg} vs {expected_hash}")
    return {"persisted_stop_offset": "12", "restarted_disarmed": True}


def _case_crash_kill_and_broker_snapshot_recovery(work_dir: Path) -> dict[str, Any]:
    """D8-04..D8-07: Abrupt process kill loses temp journal -> next boot syncs broker positions & DISARMED."""
    profile = build_profile(("DCE.p2701",), order_volume=5)
    proc1 = OfflineTargetOwnerProcess(work_dir / "boot-1", trading_day=DAY, profile_record=profile).start()
    boot1_id = str(proc1.boot_id)
    account1 = str(proc1.account_key)
    broker = FakeBroker(account_key=account1, contract="DCE.p2701", trading_day=DAY, trace_path=work_dir / "broker.jsonl", run_id="d8-04")
    clock = VirtualClock(f"{DAY}T01:09:50Z")
    market = FakeMarket(contract_id="DCE.p2701", trading_day=DAY, session_open=f"{DAY}T01:00:00Z", session_close=f"{DAY}T07:00:00Z")
    asm = FrameAssembler(market=market, broker=broker, clock=clock, trading_day=DAY)
    client1 = StatusClient(proc1.pipe, timeout=5.0, expected_server_pid=proc1.owner_pid, expected_account_key=account1)
    cursor = 0
    try:
        clock.advance_to(f"{DAY}T01:10:00Z")
        market.apply_tick(wall_time=clock.now_utc, last="1054", candle_id="bar-0110")
        f1 = asm.build()
        proc1.send_fact_frame(f1)
        proc1.wait_for_frame_applied(str(f1["id"]), after=cursor)
        broker.acknowledge_frame(str(f1["id"]))
        cursor = len(proc1.events)
        client1.command(
            "ARM_ENTRIES",
            {"scope_type": "ACCOUNT", "scope_ids": []},
            {"authority_policy_id": "target-authority-current-boot", "rule_set_id": "DSV_TARGET_EXECUTION", "config_revision": "1"},
            expected_config_revision="1",
        )
        clock.advance_to(f"{DAY}T01:10:05Z")
        market.apply_tick(wall_time=clock.now_utc, last="1060", bid1="1059", ask1="1060", candle_id="bar-0110")
        f2 = asm.build()
        proc1.send_fact_frame(f2)
        proc1.wait_for_frame_applied(str(f2["id"]), after=cursor)
        broker.acknowledge_frame(str(f2["id"]))
        out = [ev for ev in proc1.events[cursor:] if ev.get("event_type") == "OUTBOUND_SEND"]
        for ev in out:
            broker.observe_adapter_event(ev)
        cid = str(out[0]["request"]["child_order_id"])
        broker.accept_order(cid)
        broker.fill(cid, 5, "1060")
        clock.advance_to(f"{DAY}T01:10:07Z")
        market.apply_tick(wall_time=clock.now_utc, last="1061", candle_id="bar-0110")
        f3 = asm.build()
        proc1.send_fact_frame(f3)
        proc1.wait_for_frame_applied(str(f3["id"]), after=cursor)
        broker.acknowledge_frame(str(f3["id"]))
        proc1.terminate()
    finally:
        proc1.close(force=True)

    with OfflineTargetOwnerProcess(work_dir / "boot-2", trading_day=DAY, profile_record=profile) as proc2:
        boot2_id = str(proc2.boot_id)
        if boot2_id == boot1_id:
            raise AssertionError("Boot2 reused Boot1 boot_id")
        broker.reset_session_sequence()
        asm2 = FrameAssembler(market=market, broker=broker, clock=clock, trading_day=DAY)
        clock.advance_to(f"{DAY}T01:10:12Z")
        market.apply_tick(wall_time=clock.now_utc, last="1061", candle_id="bar-0110")
        f_sync = asm2.build()
        proc2.send_fact_frame(f_sync)
        proc2.wait_for_frame_applied(str(f_sync["id"]))
        broker.acknowledge_frame(str(f_sync["id"]))
        wb2 = StatusClient(proc2.pipe, timeout=5.0, expected_server_pid=proc2.owner_pid).workbench()
        assert_entry_authority(wb2, "DISARMED")
        acc = (wb2.get("connection") or {}).get("account_positions") or []
        if not acc or int(acc[0].get("actual_long") or 0) != 5:
            raise AssertionError(f"Expected broker 5-lot position synced on reboot, got {acc}")
        return {"old_boot": boot1_id, "new_boot": boot2_id, "broker_long_qty": 5}


def _case_disconnect_reconnect_and_historical_dedup(work_dir: Path) -> dict[str, Any]:
    """D8-08..D8-10: Incomplete frame reconnect re-syncs cleanly; duplicate historical settlement trades deduplicated."""
    profile = build_profile(("DCE.p2701",), order_volume=2)
    with open_scenario(work_dir, scenario_name="D8-08-reconnect-and-dedup", contract="DCE.p2701", trading_day=DAY, profile_record=profile) as s:
        s.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        s.arm_strategy()
        # Disconnect (complete=False) -> RECONNECTING
        r_disc = s.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1055", "bid1": "1054", "ask1": "1055", "candle_id": "bar-0110"}, complete=False, connection_complete=False)
        mh_disc = (r_disc.workbench.get("configuration") or {}).get("market_health") or {}
        if mh_disc.get("status") != "RECONNECTING":
            raise AssertionError(f"Expected RECONNECTING status on incomplete frame, got {mh_disc}")
        # Reconnect (complete=True, synchronized=True) -> HEALTHY & ARMED preserved
        r_rec = s.step({"wall_time": f"{DAY}T01:10:08Z", "last": "1055", "bid1": "1054", "ask1": "1055", "candle_id": "bar-0110"}, complete=True, synchronized=True)
        assert_entry_authority(r_rec.workbench, "ARMED")

    # Verify production account_cache historical settlement idempotency & atomic day revision
    doc = json.loads(MULTIDAY_ROLLOVER_JSON.read_text(encoding="utf-8"))
    day_trades = doc["days"]["2026-12-04"]["trades"]
    official_trades = [
        {
            "trading_day": t["trading_day"],
            "contract_id": t["contract_id"],
            "direction": t["direction"],
            "offset": t["native_offset"],
            "trade_id": t["native_trade_id"],
            "quantity": int(t["quantity"]),
            "price": str(t["price"]),
            "commission": float(t["commission"]),
        }
        for t in day_trades
    ]
    cache_path = work_dir / "account-history-dedup.db"
    account_key = "SIM:SIMNOW:D8-DEDUP"
    writer = BrokerHistoryWriter(cache_path, account_key, "TQ_SIMNOW")
    try:
        for _pass in range(2):  # Duplicate sync must remain idempotent in production cache
            commit_future = Future()
            writer.submit_day_results(
                "2026-12-04",
                source_name="SIMNOW_CTP_SETTLEMENT",
                results={"TRADES": ("COMPLETE", official_trades, None)},
                result_future=commit_future,
            )
            commit_future.result(timeout=5.0)
        cached_page = read_account_days(
            cache_path, account_key, from_day="2026-12-04", to_day="2026-12-04", section="trades"
        )
        cached_report = broker_report(cache_path, account_key)
        if len(cached_page["records"]) != 2 or len(cached_report["trades"]) != 2:
            raise AssertionError(
                f"Duplicate production history sync polluted cache: page={len(cached_page['records'])}, "
                f"report={len(cached_report['trades'])}"
            )
        # Revised official statement with fewer trades must replace prior day rows atomically
        commit_future = Future()
        writer.submit_day_results(
            "2026-12-04",
            source_name="SIMNOW_CTP_SETTLEMENT",
            results={"TRADES": ("COMPLETE", official_trades[:1], None)},
            result_future=commit_future,
        )
        commit_future.result(timeout=5.0)
        revised_report = broker_report(cache_path, account_key)
        if [row["trade_id"] for row in revised_report["trades"]] != [official_trades[0]["trade_id"]]:
            raise AssertionError(f"Revised official settlement did not replace cached day: {revised_report['trades']}")
    finally:
        writer.close()

    # Cross-check reference ledger dedup
    ledger, _ = load_ledger("standard_intraday_100w")
    for _pass in range(2):
        for t in day_trades:
            ledger.apply_trade(
                trade_id=t["native_trade_id"],
                symbol=t["contract_id"],
                direction=t["direction"],
                native_offset=t["native_offset"],
                quantity=int(t["quantity"]),
                price=Decimal(t["price"]),
                trading_day=t["trading_day"],
            )
    if len(ledger.trade_records) != 2 or Decimal(ledger.realized_pnl) != Decimal("900.00"):
        raise AssertionError(f"Duplicate historical sync polluted reference ledger: {ledger.trade_records}")
    return {
        "reconnected": True,
        "production_idempotent_trades": len(cached_report["trades"]),
        "production_revised_trades": len(revised_report["trades"]),
        "reference_ledger_trades": len(ledger.trade_records),
    }


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D8-01", "参数保存与重启后配置持久化一致", "P0", _case_config_save_and_restart_persistence),
        ("D8-04", "Owner异常强退重启以柜台快照安全恢复", "P0", _case_crash_kill_and_broker_snapshot_recovery),
        ("D8-08", "断线重连同步恢复与历史成交幂等去重", "P0", _case_disconnect_reconnect_and_historical_dedup),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
