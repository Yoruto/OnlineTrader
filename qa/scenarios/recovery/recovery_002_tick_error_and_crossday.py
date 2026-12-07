"""PR4 Scenario: Shared production execute_owner_tick error handling + cross-day rollover."""

from __future__ import annotations

import json
from pathlib import Path

from qa.e2e.assertions import assert_entry_authority, assert_positions
from qa.e2e.scenario import TradingScenario
from qa.target_owner.offline_runtime import CONTRACT, DAY


def run(work_dir: Path) -> dict[str, object]:
    next_day = "2026-11-16"
    with TradingScenario(
        work_dir,
        scenario_name="E2E-RECOVERY-002-tick-error-and-crossday",
        contract=CONTRACT,
        trading_day=DAY,
        use_production_tick_wrapper=True,
    ) as scenario:
        assert scenario.broker is not None

        # 1. Sync & Arm
        scenario.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        scenario.arm_strategy()

        # 2. Inject TRANSIENT_DISCONNECT via production execute_owner_tick -> authority preserved, phase=WAITING_FOR_NATIVE_SYNC
        ev_transient = scenario.inject_step_error("E_DSV_SDK_SYNC")
        diag = ev_transient["diagnostics"]
        if diag["error_category"] != "TRANSIENT_DISCONNECT":
            raise AssertionError(f"Expected TRANSIENT_DISCONNECT, got {diag}")
        if diag["authority_effect"] != "SYNCHRONIZATION_LOST_AUTHORITY_PRESERVED":
            raise AssertionError(f"Expected authority preserved on transient error, got {diag}")

        # Recover on next synchronized round -> phase READY, still ARMED
        r_rec = scenario.step({"wall_time": f"{DAY}T01:10:03Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        assert_entry_authority(r_rec.workbench, "ARMED")

        # 3. Open and fill 5 lots on DAY (long_today=5)
        scenario.oracle.set_target_expectation(CONTRACT, direction="LONG", quantity=5)
        r_open = scenario.step({"wall_time": f"{DAY}T01:10:05Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        child_id = str(r_open.outbound_events[0]["request"]["child_order_id"])
        scenario.broker.accept(child_id)
        scenario.step({"wall_time": f"{DAY}T01:10:06Z", "last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"})
        scenario.broker.fill(child_id, 5, "1060")
        r_day1 = scenario.step({"wall_time": f"{DAY}T01:10:07Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"})
        assert_positions(broker_snapshot=r_day1.broker_snapshot, workbench_view=r_day1.workbench, long_qty=5)

        # 4. Roll trading day -> FakeBroker converts long_today=5 -> long_historical=5
        scenario.roll_trading_day(
            next_day,
            session_open=f"{next_day}T01:00:00Z",
            session_close=f"{next_day}T02:15:00Z",
        )
        r_day2 = scenario.step({"wall_time": f"{next_day}T01:10:00Z", "last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-day2"})
        if int(r_day2.broker_snapshot["positions"]["long_historical"]) != 5:
            raise AssertionError(f"Expected long_historical=5 after rollover, got {r_day2.broker_snapshot['positions']}")
        if int(r_day2.broker_snapshot["positions"]["long_qty"]) != 5:
            raise AssertionError(f"Expected broker long_qty=5 after rollover, got {r_day2.broker_snapshot['positions']}")
        # Standalone resets Day-1 strategy ownership on rollover (CROSS_DAY_RESIDUAL_POSITION_RESET) and stays NOT_STARTED.
        day2_owned = int((r_day2.workbench.get("current_responsibility") or {}).get("owned_quantity", 0))
        if day2_owned != 0:
            raise AssertionError(f"Expected Workbench owned_quantity=0 after rollover reset, got {day2_owned}")

        # 5. Standalone non-blocking principle: E_DSV_NATIVE_FACT is classified TRANSIENT_DISCONNECT (no persistent disarm).
        ev_non_storage = scenario.inject_step_error("E_DSV_NATIVE_FACT")
        diag2 = ev_non_storage["diagnostics"]
        if diag2["error_category"] != "TRANSIENT_DISCONNECT":
            raise AssertionError(f"Expected TRANSIENT_DISCONNECT for E_DSV_NATIVE_FACT in Standalone, got {diag2}")
        assert_entry_authority(r_day2.workbench, "DISARMED")
        if r_day2.outbound_events:
            raise AssertionError(f"NOT_STARTED iron law violation on rollover: {r_day2.outbound_events}")

        return scenario.finish(passed=True)
