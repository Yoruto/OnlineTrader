"""Generator for compact multi-day auxiliary MARKET_REPLAY_FIXTURE/1 database (2026-12-04/07/08)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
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

from online_trader.domain.values import decimal_text
from qa.market_data.builder import build_sessions_from_trading_time, write_market_fixture
from qa.market_data.schema import BEIJING_TZ, SCHEMA_VERSION
from qa.market_data.validate import verify_fixture

MULTIDAY_DIR = ROOT / "qa" / "fixtures" / "multiday" / "2026-12-rollover-v1"

CONTRACTS = (
    ("SHFE.ag2702", "SHFE", "ag2702", Decimal("1"), "15", Decimal("10100"), Decimal("0.06"), True, "02:30:00", 5),
    ("DCE.p2701", "DCE", "p2701", Decimal("1"), "10", Decimal("8320"), Decimal("0.06"), True, "23:00:00", 1),
    ("CZCE.TA701", "CZCE", "TA701", Decimal("2"), "5", Decimal("5000"), Decimal("0.04"), True, "23:00:00", 1),
    ("CFFEX.IF2701", "CFFEX", "IF2701", Decimal("0.2"), "300", Decimal("4000.0"), Decimal("0.10"), False, None, 5),
)


def _cst_ns(day_str: str, hhmmss: str) -> int:
    hh, mm, ss = (int(x) for x in hhmmss.split(":"))
    dt = datetime.combine(date.fromisoformat(day_str), datetime.min.time(), tzinfo=BEIJING_TZ).replace(
        hour=hh, minute=mm, second=ss
    )
    return int(dt.timestamp()) * 1_000_000_000


def generate_multiday_market_fixture(output_dir: Path = MULTIDAY_DIR) -> dict[str, Any]:
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    db_path = output_dir / "market_fixture.sqlite3"
    manifest_path = output_dir / "manifest.json"

    day_configs = (
        ("2026-12-04", "2026-12-03"),
        ("2026-12-07", "2026-12-04"),
        ("2026-12-08", "2026-12-07"),
    )

    instruments: list[dict[str, Any]] = []
    sessions: list[dict[str, Any]] = []
    raw_ticks: list[dict[str, Any]] = []
    raw_klines: list[dict[str, Any]] = []

    for sym, ex, ins, tick, mult, base, lim_pct, has_night, night_end, depth_lvls in CONTRACTS:
        lower = ((base * (Decimal("1") - lim_pct)) / tick).to_integral_value() * tick
        upper = ((base * (Decimal("1") + lim_pct)) / tick).to_integral_value() * tick
        instruments.append({
            "symbol": sym,
            "trading_day": "2026-12-08",
            "exchange_id": ex,
            "instrument_id": ins,
            "price_tick": decimal_text(tick),
            "volume_multiple": mult,
            "upper_limit": decimal_text(upper),
            "lower_limit": decimal_text(lower),
            "pre_close": decimal_text(base),
            "pre_settlement": decimal_text(base),
            "expire_datetime_ns": _cst_ns("2027-01-15", "15:00:00"),
        })

        for tday, nday in day_configs:
            tt = (
                {"night": [], "day": [["09:30:00", "11:30:00"], ["13:00:00", "15:00:00"]]}
                if ex == "CFFEX"
                else {
                    "night": [["21:00:00", night_end]] if has_night and night_end else [],
                    "day": [["09:00:00", "10:15:00"], ["10:30:00", "11:30:00"], ["13:30:00", "15:00:00"]],
                }
            )
            sym_sessions = build_sessions_from_trading_time(sym, tday, tt, night_date=nday)
            sessions.extend(sym_sessions)

            # Emit representative ticks inside every session window (every 30s)
            cum_vol = 100
            for s in sym_sessions:
                cur_ns = int(s["open_ns"])
                end_ns = int(s["close_ns"])
                step = 0
                while cur_ns < end_ns:
                    px = base + tick * ((step % 7) - 3)
                    cum_vol += 5
                    row: dict[str, Any] = {
                        "symbol": sym,
                        "source_timestamp_ns": cur_ns,
                        "source_sequence": step + 1,
                        "received_at_ns": cur_ns + 4_000_000,
                        "last_price": decimal_text(px),
                        "open_price": decimal_text(base),
                        "highest": decimal_text(base + tick * 3),
                        "lowest": decimal_text(base - tick * 3),
                        "average": decimal_text(px),
                        "volume": cum_vol,
                        "amount": decimal_text(px * Decimal(cum_vol) * Decimal(mult)),
                        "open_interest": 30000,
                        "upper_limit": decimal_text(upper),
                        "lower_limit": decimal_text(lower),
                        "pre_close": decimal_text(base),
                        "pre_settlement": decimal_text(base),
                    }
                    for lvl in range(1, depth_lvls + 1):
                        row[f"bid_price{lvl}"] = decimal_text(px - tick * lvl)
                        row[f"bid_volume{lvl}"] = 20
                        row[f"ask_price{lvl}"] = decimal_text(px + tick * lvl)
                        row[f"ask_volume{lvl}"] = 20
                    raw_ticks.append(row)
                    if step % 2 == 0:
                        raw_klines.append({
                            "symbol": sym,
                            "duration_seconds": 60,
                            "datetime_ns": (cur_ns // 60_000_000_000) * 60_000_000_000,
                            "kline_id": step + 1,
                            "open": decimal_text(px),
                            "high": decimal_text(px + tick),
                            "low": decimal_text(px - tick),
                            "close": decimal_text(px),
                            "volume": 10,
                            "open_oi": 30000,
                            "close_oi": 30000,
                        })
                    cur_ns += 30 * 1_000_000_000
                    step += 1

    metadata = {
        "schema_version": SCHEMA_VERSION,
        "dataset_id": "ot-multiday-2026-12-rollover-market-v1",
        "trading_day": "2026-12-08",
        "coverage_scope": "MULTI_DAY_ROLLOVER_AUX",
        "source": {
            "provider": "OnlineTrader Multi-Day Rollover Auxiliary Generator",
            "method": "generate_multiday_market_fixture",
            "trading_days": ["2026-12-04", "2026-12-07", "2026-12-08"],
        },
        "known_gaps": [
            "Compact 30-second cadence fixture designed specifically for multi-day attribution and rollover tests."
        ],
        "license_notice": "QA-only multi-day rollover fixture; zero credentials or live accounts.",
    }
    manifest = write_market_fixture(
        db_path=db_path,
        manifest_path=manifest_path,
        dataset_id=str(metadata["dataset_id"]),
        trading_day="2026-12-08",
        instruments=instruments,
        sessions=sessions,
        raw_ticks=raw_ticks,
        raw_klines=raw_klines,
        metadata=metadata,
    )
    check = verify_fixture(db_path, manifest_path=manifest_path, max_gap_report_seconds=35.0)
    if not check["ok"]:
        raise RuntimeError(f"Multiday market fixture failed validation: {check['errors']}")
    return {"ok": True, "table_counts": manifest["table_counts"], "database_sha256": manifest["database_sha256"]}


if __name__ == "__main__":
    print(json.dumps(generate_multiday_market_fixture(), ensure_ascii=False, indent=2))
