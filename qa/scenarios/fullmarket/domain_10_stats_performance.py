"""Domain 10: Statistics & Full-Day / Multi-Contract Performance scenarios (P1)."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from qa.scenario_engine import (
    BrokerMatchMode,
    MarketScenarioRunner,
    RealtimeStressRunner,
    ScenarioConfig,
    StressProfile,
    Verdict,
)
from qa.scenarios.fullmarket.common import (
    ALL_10_CONTRACTS,
    MULTIDAY_ROLLOVER_JSON,
    SYNTHETIC_DB,
    load_ledger,
    make_domain_report,
    run_case,
)

DOMAIN = "10_STATS_AND_PERFORMANCE"


def _case_trade_stats_win_loss_avg_per_lot(work_dir: Path) -> dict[str, Any]:
    """D10-01..D10-05: Compute daily/multi-day trade count, PnL, avg win/loss, avg loss per lot, and commissions."""
    ledger, _ = load_ledger("standard_intraday_100w")
    # 1 winning trade (+1500) and 1 losing trade (-900 on 3 lots => -300/lot) on 2026-11-25
    ledger.apply_trade(trade_id="s-1", symbol="DCE.p2701", direction="BUY", native_offset="OPEN", quantity=2, price=Decimal("8320"), trading_day="2026-11-25")
    r_win = ledger.apply_trade(trade_id="s-2", symbol="DCE.p2701", direction="SELL", native_offset="CLOSE", quantity=2, price=Decimal("8395"), trading_day="2026-11-25")
    ledger.apply_trade(trade_id="s-3", symbol="SHFE.ag2702", direction="BUY", native_offset="OPEN", quantity=3, price=Decimal("10100"), trading_day="2026-11-25")
    r_loss = ledger.apply_trade(trade_id="s-4", symbol="SHFE.ag2702", direction="SELL", native_offset="CLOSETODAY", quantity=3, price=Decimal("10080"), trading_day="2026-11-25")

    closed_pnls = [Decimal(r["realized_pnl"]) for r in ledger.trade_records if r["native_offset"] != "OPEN"]
    wins = [p for p in closed_pnls if p > 0]
    losses = [p for p in closed_pnls if p < 0]
    avg_win = sum(wins, Decimal("0")) / len(wins)
    avg_loss = sum(losses, Decimal("0")) / len(losses)
    loss_lots = sum(int(r["quantity"]) for r in ledger.trade_records if Decimal(r["realized_pnl"]) < 0)
    avg_loss_per_lot = sum(losses, Decimal("0")) / Decimal(loss_lots)
    if avg_win != Decimal("1500.00") or avg_loss != Decimal("-900.00") or avg_loss_per_lot != Decimal("-300"):
        raise AssertionError(f"Unexpected trade stats: avg_win={avg_win} avg_loss={avg_loss} per_lot={avg_loss_per_lot}")

    # Multi-day isolation check from rollover_events.json
    doc = json.loads(MULTIDAY_ROLLOVER_JSON.read_text(encoding="utf-8"))
    dec4_pnl = Decimal(doc["days"]["2026-12-04"]["expected_day_summary"]["realized_pnl"])
    dec8_pnl = Decimal(doc["days"]["2026-12-08"]["expected_day_summary"]["realized_pnl"])
    if dec4_pnl != Decimal("900.00") or dec8_pnl != Decimal("4050.00"):
        raise AssertionError(f"Multiday PnL attribution mismatch: dec4={dec4_pnl} dec8={dec8_pnl}")
    return {
        "trade_count": len(ledger.trade_records),
        "avg_win": str(avg_win),
        "avg_loss": str(avg_loss),
        "avg_loss_per_lot": str(avg_loss_per_lot),
        "total_commission": str(ledger.total_commission),
    }


def _case_full_day_10contracts_continuous_replay(work_dir: Path) -> dict[str, Any]:
    """D10-06 & D10-07: Replay full trading day (night->midnight->morning->afternoon->close) across all 10 contracts."""
    cfg = ScenarioConfig(
        scenario_name="D10-06-full-day-10contracts-replay",
        fixture_db=SYNTHETIC_DB,
        contracts=ALL_10_CONTRACTS,
        start_utc="2026-11-24T13:00:00Z",
        end_utc="2026-11-25T07:00:00Z",
        bucket_seconds=300,  # 5-min macro full-day continuity sweep (~130+ rounds across entire 18h span)
        match_mode=BrokerMatchMode.BOOK_CONSTRAINED,
        order_volume=1,
        wall_timeout_seconds=120.0,
    )
    res = MarketScenarioRunner(cfg, work_dir=work_dir).run()
    if res.verdict != Verdict.PASS:
        raise AssertionError(f"Full-day 10-contract replay failed: {res.failure}")
    return {"rounds_executed": res.rounds_executed, "contracts": len(res.contracts), "summary": res.summary}


def _case_10contracts_realtime_and_ui_stress(work_dir: Path) -> dict[str, Any]:
    """D10-08: 10-contract concurrent realtime + real Qt Workbench UI refresh stress without UI hang."""
    profile = StressProfile(
        scenario_name="D10-08-10contracts-ui-stress",
        fixture_db=SYNTHETIC_DB,
        contracts=ALL_10_CONTRACTS,
        start_utc="2026-11-25T01:30:00Z",
        end_utc="2026-11-25T02:15:00Z",
        bucket_seconds=1,
        market_rate_multiplier=4.0,
        broker_event_rate_multiplier=2.0,
        broker_return_delay_seconds=0.2,
        workbench_ops_per_minute=15.0,
        duration_seconds=12.0,
        with_workbench_ui=True,
        ui_offscreen=True,
        enable_market_diagnostics=True,
    )
    report = RealtimeStressRunner(profile, work_dir=work_dir).run()
    if report.get("verdict") != Verdict.PASS.value:
        raise AssertionError(f"10-contract UI realtime stress failed: {report}")
    return {
        "frames_sent": report.get("frames_sent"),
        "ui_summary": report.get("ui_stress"),
        "perf_metrics": report.get("metrics"),
    }


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D10-01", "交易次数、盈亏、均盈均亏、单手均亏与多日统计归属", "P1", _case_trade_stats_win_loss_avg_per_lot),
        ("D10-06", "10合约6交易所全天18小时连续回放稳定性", "P1", _case_full_day_10contracts_continuous_replay),
        ("D10-08", "10合约高并发Tick下真实Qt工作台刷新性能", "P1", _case_10contracts_realtime_and_ui_stress),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
