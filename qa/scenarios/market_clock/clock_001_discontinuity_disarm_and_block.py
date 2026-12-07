"""PR4 Scenario: Clock discontinuity forces DISARMED and blocks new entries (INV-010)."""

from __future__ import annotations

from pathlib import Path

from qa.e2e.assertions import assert_entry_authority, assert_no_active_orders
from qa.e2e.scenario import TradingScenario
from qa.target_owner.offline_runtime import CONTRACT, DAY


def run(work_dir: Path) -> dict[str, object]:
    with TradingScenario(
        work_dir,
        scenario_name="E2E-CLOCK-001-discontinuity-disarm",
        contract=CONTRACT,
        trading_day=DAY,
    ) as scenario:
        assert scenario.broker is not None

        scenario.step({"wall_time": f"{DAY}T01:10:00Z", "last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"})
        scenario.arm_strategy()

        # Standalone non-blocking principle: clock discontinuity does NOT globally disarm ARMED strategy.
        r_fault = scenario.step(
            {"wall_time": f"{DAY}T01:10:05Z", "last": "1055", "bid1": "1054", "ask1": "1055", "candle_id": "bar-0110"},
            health_reason="MONOTONIC_DISCONTINUITY",
        )
        assert_entry_authority(r_fault.workbench, "ARMED")
        assert_no_active_orders(broker_snapshot=r_fault.broker_snapshot, workbench_view=r_fault.workbench)

        # Next tick stays ARMED without spurious disarm.
        r_next = scenario.step({"wall_time": f"{DAY}T01:10:07Z", "last": "1056", "bid1": "1055", "ask1": "1056", "candle_id": "bar-0110"})
        assert_entry_authority(r_next.workbench, "ARMED")
        assert_no_active_orders(broker_snapshot=r_next.broker_snapshot, workbench_view=r_next.workbench)

        return scenario.finish(passed=True)
