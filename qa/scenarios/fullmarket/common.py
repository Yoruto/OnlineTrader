"""Shared helpers for the 10-domain full-market simulation scenario suite.

Strictly uses public QA interfaces (TradingScenario, RecordedReplaySource, FakeBroker,
FakeMarket, VirtualClock, ReferenceOracle, MarketChannel, OrderMatcher, QADesktopHost,
DesktopWorkbenchDriver, IndependentAccountLedger) without inspecting or coupling to
internal production implementation classes.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.domain.values import decimal_text
from qa.e2e.assertions import assert_entry_authority, assert_no_active_orders, assert_positions
from qa.e2e.scenario import TradingScenario
from qa.scenario_engine.replay_source import RecordedReplaySource
from qa.trading_events.ledger import IndependentAccountLedger, load_account_profile

ROOT = Path(__file__).resolve().parents[3]
SYNTHETIC_DIR = ROOT / "qa" / "fixtures" / "market" / "synthetic" / "2026-11-25-fullmarket-v1"
SYNTHETIC_DB = SYNTHETIC_DIR / "market_fixture.sqlite3"
SEGMENTS_JSON = SYNTHETIC_DIR / "segments.json"
EVENTS_DIR = ROOT / "qa" / "fixtures" / "trading_events"
MULTIDAY_DIR = ROOT / "qa" / "fixtures" / "multiday" / "2026-12-rollover-v1"
MULTIDAY_DB = MULTIDAY_DIR / "market_fixture.sqlite3"
MULTIDAY_ROLLOVER_JSON = MULTIDAY_DIR / "rollover_events.json"

ALL_10_CONTRACTS: tuple[str, ...] = (
    "SHFE.ag2612",
    "SHFE.ag2702",
    "SHFE.bu2701",
    "DCE.l2701",
    "DCE.p2701",
    "CZCE.OI701",
    "CZCE.TA701",
    "CFFEX.IF2701",
    "INE.sc2701",
    "GFEX.lc2701",
)

EXCHANGE_MATRIX_CONTRACTS: tuple[str, ...] = (
    "SHFE.ag2702",
    "DCE.p2701",
    "CZCE.TA701",
    "CFFEX.IF2701",
)


def load_segments() -> dict[str, dict[str, Any]]:
    doc = json.loads(SEGMENTS_JSON.read_text(encoding="utf-8"))
    return {s["segment_id"]: s for s in (doc.get("segments") or [])}


def load_ledger(profile_name: str = "standard_intraday_100w") -> tuple[IndependentAccountLedger, dict[str, Any]]:
    path = EVENTS_DIR / "account_profiles" / f"{profile_name}.json"
    init_bal, specs, doc = load_account_profile(path)
    ledger = IndependentAccountLedger(initial_balance=init_bal, contract_specs=specs)
    for sym, pos in (doc.get("initial_positions") or {}).items():
        if sym not in specs:
            continue
        avg_px = Decimal(str(pos["avg_price"]))
        if int(pos.get("long_today", 0)) + int(pos.get("long_historical", 0)) > 0:
            ledger.seed_position(
                sym,
                side="LONG",
                today_qty=int(pos.get("long_today", 0)),
                historical_qty=int(pos.get("long_historical", 0)),
                avg_price=avg_px,
            )
        if int(pos.get("short_today", 0)) + int(pos.get("short_historical", 0)) > 0:
            ledger.seed_position(
                sym,
                side="SHORT",
                today_qty=int(pos.get("short_today", 0)),
                historical_qty=int(pos.get("short_historical", 0)),
                avg_price=avg_px,
            )
    return ledger, doc


def build_profile(
    contracts: tuple[str, ...],
    *,
    offsets_by_contract: dict[str, dict[str, int]] | None = None,
    order_volume: int = 5,
    max_quote_age_seconds: int = 30,
    participate_auction: bool = False,
    protect_80_enabled: bool = False,
    trailing_activate_ratio: float = 0.0,
    max_net_loss_stops: int | None = None,
    max_daily_orders: int | None = None,
    max_volume: int | None = None,
    extra_trade_overrides: dict[str, Any] | None = None,
) -> dict[str, object]:
    settings = load_confirmed_baseline()[0].to_settings()
    template = settings["symbols"][0]
    symbols_cfg = []
    for code in contracts:
        off = (offsets_by_contract or {}).get(code) or {}
        symbols_cfg.append(
            template | {
                "code": code,
                "open_offset": off.get("open_offset", 40),
                "stop_offset": off.get("stop_offset", 8),
                "profit_offset": off.get("profit_offset", 20),
                "order_volume": order_volume,
            }
        )
    settings["symbols"] = symbols_cfg
    trade_updates: dict[str, Any] = {
        "continuation_entry": False,
        "no_chase_after_act": False,
        "no_open_after_open": False,
        "no_open_before_close_minutes": 0.0,
        "passive_entry_first": False,
        "participate_auction": participate_auction,
        "protect_80_enabled": protect_80_enabled,
        "trailing_activate_ratio": trailing_activate_ratio,
        "max_quote_age_seconds": max_quote_age_seconds,
    }
    if max_net_loss_stops is not None:
        trade_updates["max_net_loss_stops"] = max_net_loss_stops
    if max_daily_orders is not None:
        trade_updates["max_daily_orders"] = max_daily_orders
    if max_volume is not None:
        trade_updates["max_volume"] = max_volume
    if extra_trade_overrides:
        trade_updates.update(extra_trade_overrides)
    settings["trade"].update(trade_updates)
    return DsvProfile.from_settings(settings).to_record()


def open_scenario(
    work_dir: Path,
    *,
    scenario_name: str,
    contract: str,
    contracts: tuple[str, ...] | None = None,
    trading_day: str = "2026-11-25",
    initial_utc: str | None = None,
    session_open: str | None = None,
    session_close: str | None = None,
    day_low: str = "1020",
    day_high: str = "1088",
    profile_record: dict[str, object] | None = None,
    max_quote_age_seconds: int = 30,
    fallback_book_to_last: bool = True,
) -> TradingScenario:
    return TradingScenario(
        work_dir,
        scenario_name=scenario_name,
        contract=contract,
        contracts=contracts,
        trading_day=trading_day,
        initial_utc=initial_utc or f"{trading_day}T01:09:50Z",
        session_open=session_open or f"{trading_day}T01:00:00Z",
        session_close=session_close or f"{trading_day}T07:00:00Z",
        day_low=day_low,
        day_high=day_high,
        profile_record=profile_record,
        max_quote_age_seconds=max_quote_age_seconds,
        fallback_book_to_last=fallback_book_to_last,
    )


def configure_market_from_source(
    scenario: TradingScenario,
    source: RecordedReplaySource,
    contracts: tuple[str, ...],
    *,
    available: str = "1000000",
    first_prices: dict[str, Any] | None = None,
) -> None:
    for sym in contracts:
        inst = source.instruments[sym]
        st = scenario.market._contracts[sym]
        st.tick_size = decimal_text(inst.price_tick)
        st.multiplier = decimal_text(inst.volume_multiple)
        if inst.lower_limit is not None:
            st.lower_limit = inst.lower_limit
        if inst.upper_limit is not None:
            st.upper_limit = inst.upper_limit
        st.available = available
        if first_prices and sym in first_prices:
            ft = first_prices[sym]
            st.day_low = ft.day_low
            st.day_high = ft.day_high
            last_d = Decimal(ft.last)
            st.margin_per_lot = decimal_text(
                (last_d * inst.volume_multiple * Decimal("0.12")).quantize(Decimal("1"))
            )


def run_case(
    work_dir: Path,
    *,
    case_id: str,
    domain: str,
    title: str,
    priority: str,
    fn: Callable[[Path], dict[str, Any]],
) -> dict[str, Any]:
    case_dir = work_dir / case_id.lower()
    case_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        detail = fn(case_dir)
        elapsed = round(time.monotonic() - started, 3)
        return {
            "case_id": case_id,
            "domain": domain,
            "title": title,
            "priority": priority,
            "status": "PASS",
            "elapsed_seconds": elapsed,
            "detail": detail,
        }
    except Exception as exc:
        elapsed = round(time.monotonic() - started, 3)
        return {
            "case_id": case_id,
            "domain": domain,
            "title": title,
            "priority": priority,
            "status": "FAIL",
            "elapsed_seconds": elapsed,
            "error": f"{type(exc).__name__}: {exc}",
        }


def make_domain_report(domain: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    passed = sum(1 for r in results if r["status"] == "PASS")
    failed = sum(1 for r in results if r["status"] == "FAIL")
    return {
        "scenario": f"FULLMARKET-{domain}",
        "domain": domain,
        "status": "PASS" if failed == 0 and passed > 0 else "FAIL",
        "rounds_recorded": len(results),
        "counts": {"PASS": passed, "FAIL": failed, "TOTAL": len(results)},
        "cases": results,
        "failure": None if failed == 0 else [r for r in results if r["status"] == "FAIL"],
    }


def replay_segment_ticks(
    source: RecordedReplaySource,
    segment: dict[str, Any],
    *,
    bucket_seconds: int = 5,
    max_rounds: int = 60,
) -> list[tuple[int, str, dict[str, Any]]]:
    return list(
        source.iter_rounds(
            contracts=(segment["symbol"],),
            start_utc=segment["start_utc"],
            end_utc=segment["end_utc"],
            bucket_seconds=bucket_seconds,
            max_rounds=max_rounds,
        )
    )


def submit_manual_command(
    scenario: TradingScenario,
    operation: str,
    parameters: dict[str, Any],
    *,
    scope_type: str = "ACCOUNT",
    scope_ids: list[str] | None = None,
) -> dict[str, Any]:
    assert scenario.client is not None
    wb = scenario.workbench()
    config_rev = str((wb.get("configuration") or {}).get("config_revision", "1"))
    cmd_id = f"cmd-{operation.lower()}-{uuid4().hex[:8]}"
    receipt = scenario.client.command(
        operation,
        {"scope_type": scope_type, "scope_ids": list(scope_ids or [])},
        parameters,
        command_id=cmd_id,
        expected_config_revision=config_rev,
    )
    scenario._drain_outbound_events(command_id=cmd_id)
    return receipt


def iso_step(base_day: str, hh: int, mm: int, ss: int) -> tuple[str, str]:
    dt = datetime.fromisoformat(f"{base_day}T00:00:00+00:00") + timedelta(hours=hh, minutes=mm, seconds=ss)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z"), f"bar-{dt.strftime('%H%M')}"
