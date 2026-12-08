"""Validate Layer B trading event timelines, account profiles, ledger math, and multiday fixtures."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
for entry in (str(ROOT), str(SRC_ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from qa.market_data.validate import verify_fixture
from qa.trading_events.ledger import IndependentAccountLedger, load_account_profile

EVENTS_DIR = ROOT / "qa" / "fixtures" / "trading_events"
MULTIDAY_DIR = ROOT / "qa" / "fixtures" / "multiday" / "2026-12-rollover-v1"


def validate_trading_events() -> dict[str, Any]:
    errors: list[str] = []
    timelines_checked = 0
    profiles_checked = 0

    for prof_path in sorted((EVENTS_DIR / "account_profiles").glob("*.json")):
        init_bal, specs, doc = load_account_profile(prof_path)
        if init_bal <= 0 or not specs:
            errors.append(f"Invalid account profile: {prof_path}")
        ledger = IndependentAccountLedger(initial_balance=init_bal, contract_specs=specs)
        for sym, pos in (doc.get("initial_positions") or {}).items():
            l_tot = int(pos.get("long_today", 0)) + int(pos.get("long_historical", 0))
            s_tot = int(pos.get("short_today", 0)) + int(pos.get("short_historical", 0))
            avg_px = Decimal(str(pos["avg_price"]))
            if l_tot:
                ledger.seed_position(sym, side="LONG", today_qty=int(pos.get("long_today", 0)), historical_qty=int(pos.get("long_historical", 0)), avg_price=avg_px)
            if s_tot:
                ledger.seed_position(sym, side="SHORT", today_qty=int(pos.get("short_today", 0)), historical_qty=int(pos.get("short_historical", 0)), avg_price=avg_px)
        snap = ledger.snapshot(mark_prices={})
        if Decimal(snap["balance"]) != init_bal:
            errors.append(f"Initial ledger balance mismatch on {prof_path}")
        profiles_checked += 1

    # Verify normal_partial_cancel_cycle exact arithmetic against IndependentAccountLedger
    norm_path = EVENTS_DIR / "timelines" / "normal_partial_cancel_cycle.json"
    norm_doc = json.loads(norm_path.read_text(encoding="utf-8"))
    init_bal, specs, _ = load_account_profile(EVENTS_DIR / norm_doc["account_profile"])
    ledger = IndependentAccountLedger(initial_balance=init_bal, contract_specs=specs)
    ledger.apply_trade(trade_id="t1", symbol="DCE.p2701", direction="BUY", native_offset="OPEN", quantity=2, price=Decimal("8330"), trading_day="2026-11-25")
    ledger.apply_trade(trade_id="t2", symbol="DCE.p2701", direction="BUY", native_offset="OPEN", quantity=1, price=Decimal("8332"), trading_day="2026-11-25")
    snap_mid = ledger.snapshot(mark_prices={"DCE.p2701": Decimal("8332")})
    if Decimal(snap_mid["total_commission"]) != Decimal("7.50"):
        errors.append(f"normal_partial_cancel_cycle mid commission expected 7.50, got {snap_mid['total_commission']}")
    ledger.apply_trade(trade_id="t3", symbol="DCE.p2701", direction="SELL", native_offset="CLOSE", quantity=3, price=Decimal("8360"), trading_day="2026-11-25")
    snap_end = ledger.snapshot(mark_prices={"DCE.p2701": Decimal("8360")})
    if Decimal(snap_end["realized_pnl"]) != Decimal("880.00"):
        errors.append(f"normal_partial_cancel_cycle realized_pnl expected 880.00, got {snap_end['realized_pnl']}")
    if Decimal(snap_end["total_commission"]) != Decimal("15.00"):
        errors.append(f"normal_partial_cancel_cycle total_commission expected 15.00, got {snap_end['total_commission']}")

    for tl_path in sorted((EVENTS_DIR / "timelines").glob("*.json")):
        doc = json.loads(tl_path.read_text(encoding="utf-8"))
        if doc.get("schema_version") != "ONLINE_TRADER_TRADING_EVENTS/1":
            errors.append(f"Bad schema_version in {tl_path}")
        if not (EVENTS_DIR / doc["account_profile"]).is_file():
            errors.append(f"Missing account_profile in {tl_path}: {doc['account_profile']}")
        timelines_checked += 1

    # Validate multiday auxiliary fixture
    roll_doc = json.loads((MULTIDAY_DIR / "rollover_events.json").read_text(encoding="utf-8"))
    dec8_trades = roll_doc["days"]["2026-12-08"]["trades"]
    if not any(t["native_trade_id"] == "trd-1207-night-001" and t["trading_day"] == "2026-12-08" for t in dec8_trades):
        errors.append("Dec 7 night trade missing from 2026-12-08 attribution")
    m_report = verify_fixture(MULTIDAY_DIR / "market_fixture.sqlite3", manifest_path=MULTIDAY_DIR / "manifest.json", max_gap_report_seconds=35.0)
    errors.extend(m_report.get("errors") or [])

    return {
        "ok": not errors,
        "profiles_checked": profiles_checked,
        "timelines_checked": timelines_checked,
        "multiday_market_counts": m_report.get("table_counts"),
        "errors": errors,
    }


if __name__ == "__main__":
    res = validate_trading_events()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    raise SystemExit(0 if res["ok"] else 1)
