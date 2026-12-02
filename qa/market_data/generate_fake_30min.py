"""Deterministic 30-minute full-market fake fixture generator (all 6 domestic exchanges).

Produces a valid ``MARKET_REPLAY_FIXTURE/1`` SQLite database + manifest covering
SHFE (including silver & extended variety), DCE, CZCE (3-digit month), CFFEX
(0.2 tick), INE (0.1 tick), and GFEX (50 tick) over 30 minutes (09:30-10:00 CST)
with embedded uncommon microstructure regimes (quiet gap, limit-up one-sided
book lock, wide spread, zero-volume quote pulse, and sharp reversal).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import random
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
for entry in (str(ROOT), str(SRC_ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from online_trader.domain.values import decimal_text
from qa.market_data.builder import build_sessions_from_trading_time, write_market_fixture
from qa.market_data.schema import BEIJING_TZ, ns_to_utc_iso
from qa.market_data.validate import verify_fixture


@dataclass(frozen=True)
class FakeContractSpec:
    symbol: str
    exchange_id: str
    instrument_id: str
    price_tick: Decimal
    volume_multiple: str
    base_price: Decimal
    spread_ticks: int
    limit_pct: Decimal
    expire_date: str


FULL_MARKET_CONTRACTS: tuple[FakeContractSpec, ...] = (
    FakeContractSpec("SHFE.ag2702", "SHFE", "ag2702", Decimal("1"), "15", Decimal("7800"), 1, Decimal("0.06"), "2027-02-15"),
    FakeContractSpec("SHFE.br2701", "SHFE", "br2701", Decimal("5"), "5", Decimal("13500"), 1, Decimal("0.06"), "2027-01-15"),
    FakeContractSpec("DCE.p2701", "DCE", "p2701", Decimal("2"), "10", Decimal("9600"), 1, Decimal("0.06"), "2027-01-15"),
    FakeContractSpec("CZCE.OI701", "CZCE", "OI701", Decimal("1"), "10", Decimal("9100"), 1, Decimal("0.06"), "2027-01-15"),
    FakeContractSpec("CFFEX.IF2703", "CFFEX", "IF2703", Decimal("0.2"), "300", Decimal("3980.0"), 2, Decimal("0.10"), "2027-03-19"),
    FakeContractSpec("INE.sc2701", "INE", "sc2701", Decimal("0.1"), "1000", Decimal("540.0"), 1, Decimal("0.07"), "2027-01-15"),
    FakeContractSpec("GFEX.lc2701", "GFEX", "lc2701", Decimal("50"), "1", Decimal("76500"), 1, Decimal("0.07"), "2027-01-15"),
)


def _align_tick(value: Decimal, tick: Decimal) -> Decimal:
    steps = (value / tick).to_integral_value()
    return steps * tick


def _expire_ns(day_str: str) -> int:
    dt = datetime.combine(date.fromisoformat(day_str), datetime.min.time(), tzinfo=BEIJING_TZ) + timedelta(hours=15)
    return int(dt.timestamp()) * 1_000_000_000


def generate_30min_full_market_fixture(
    output_dir: str | Path,
    *,
    trading_day: str = "2026-12-02",
    duration_minutes: int = 30,
    tick_interval_ms: int = 500,
    seed: int = 20261202,
) -> dict[str, Any]:
    """Generate and validate a 30-minute 6-exchange fake market replay fixture."""
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "market_fixture.sqlite3"
    manifest_path = out_dir / "manifest.json"

    rng = random.Random(seed)
    start_cst = datetime.combine(date.fromisoformat(trading_day), datetime.min.time(), tzinfo=BEIJING_TZ).replace(
        hour=9, minute=30, second=0
    )
    start_ns = int(start_cst.timestamp()) * 1_000_000_000
    step_ns = tick_interval_ms * 1_000_000
    total_steps = int((duration_minutes * 60 * 1000) // tick_interval_ms)

    instruments: list[dict[str, Any]] = []
    sessions: list[dict[str, Any]] = []
    raw_ticks: list[dict[str, Any]] = []
    raw_klines: list[dict[str, Any]] = []

    for spec in FULL_MARKET_CONTRACTS:
        lower = _align_tick(spec.base_price * (Decimal("1") - spec.limit_pct), spec.price_tick)
        upper = _align_tick(spec.base_price * (Decimal("1") + spec.limit_pct), spec.price_tick)
        pre_close = spec.base_price
        pre_settle = spec.base_price

        instruments.append({
            "symbol": spec.symbol,
            "trading_day": trading_day,
            "exchange_id": spec.exchange_id,
            "instrument_id": spec.instrument_id,
            "price_tick": decimal_text(spec.price_tick),
            "volume_multiple": spec.volume_multiple,
            "upper_limit": decimal_text(upper),
            "lower_limit": decimal_text(lower),
            "pre_close": decimal_text(pre_close),
            "pre_settlement": decimal_text(pre_settle),
            "expire_datetime_ns": _expire_ns(spec.expire_date),
        })

        # Full day + night sessions matching Chinese futures structure
        trading_time = (
            {"night": [], "day": [["09:30:00", "11:30:00"], ["13:00:00", "15:00:00"]]}
            if spec.exchange_id == "CFFEX"
            else {"night": [["21:00:00", "23:00:00"]], "day": [["09:00:00", "10:15:00"], ["10:30:00", "11:30:00"], ["13:30:00", "15:00:00"]]}
        )
        sessions.extend(build_sessions_from_trading_time(spec.symbol, trading_day, trading_time))

        # Historical daily klines (previous 3 weekdays)
        base_day = date.fromisoformat(trading_day)
        for d_off in range(3, 0, -1):
            d_dt = datetime.combine(base_day - timedelta(days=d_off), datetime.min.time(), tzinfo=BEIJING_TZ)
            raw_klines.append({
                "symbol": spec.symbol,
                "duration_seconds": 86400,
                "datetime_ns": int(d_dt.timestamp()) * 1_000_000_000,
                "kline_id": 100 - d_off,
                "open": decimal_text(spec.base_price - spec.price_tick * 4),
                "high": decimal_text(spec.base_price + spec.price_tick * 12),
                "low": decimal_text(spec.base_price - spec.price_tick * 12),
                "close": decimal_text(spec.base_price),
                "volume": 12000 + d_off * 500,
                "open_oi": 50000,
                "close_oi": 50200,
            })

        cur_price = spec.base_price
        day_high = cur_price
        day_low = cur_price
        cum_vol = 0
        cum_amount = Decimal("0")
        oi = 50000
        vol_mult_d = Decimal(spec.volume_multiple)

        minute_buckets: dict[int, list[Decimal]] = {}
        minute_vols: dict[int, int] = {}

        for step in range(total_steps):
            ts_ns = start_ns + step * step_ns
            elapsed_sec = (step * tick_interval_ms) / 1000.0
            minute_idx = int(elapsed_sec // 60)

            # Uncommon regime 1: CZCE.OI701 silent for 35s between 10:00 and 10:35 elapsed min
            if spec.symbol == "CZCE.OI701" and 600.0 <= elapsed_sec < 635.0:
                continue

            # Uncommon regime 2: SHFE.ag2702 spikes to upper limit (one-sided book) at min 13..14, then reverses
            one_sided_limit_up = False
            zero_vol_pulse = False
            spread_ticks = spec.spread_ticks

            if spec.symbol == "SHFE.ag2702" and 780.0 <= elapsed_sec < 840.0:
                cur_price = upper
                one_sided_limit_up = True
            elif spec.symbol == "SHFE.ag2702" and 840.0 <= elapsed_sec < 960.0:
                # Sharp reversal from upper limit back down ~25 ticks
                cur_price = max(lower, cur_price - spec.price_tick * rng.choice((0, 1, 2)))
            elif spec.symbol == "CFFEX.IF2703" and 1260.0 <= elapsed_sec < 1275.0:
                # Wide 4-tick spread burst
                spread_ticks = 4
                delta_ticks = rng.choice((-2, -1, 0, 1, 2))
                cur_price = max(lower, min(upper, cur_price + spec.price_tick * delta_ticks))
            elif spec.symbol == "INE.sc2701" and abs(elapsed_sec - 1300.0) < 0.25:
                # Single-tick zero-volume L1 quote anomaly
                zero_vol_pulse = True
                delta_ticks = rng.choice((-1, 0, 1))
                cur_price = max(lower, min(upper, cur_price + spec.price_tick * delta_ticks))
            else:
                # Normal random walk around base with gentle drift wave
                wave = 1 if (minute_idx % 10) < 5 else -1
                if rng.random() < 0.35:
                    delta_ticks = rng.choice((0, wave, wave, -wave))
                else:
                    delta_ticks = 0
                cur_price = max(lower, min(upper, cur_price + spec.price_tick * delta_ticks))

            cur_price = _align_tick(cur_price, spec.price_tick)
            day_high = max(day_high, cur_price)
            day_low = min(day_low, cur_price)
            step_vol = rng.randint(1, 18) if not one_sided_limit_up else rng.randint(0, 2)
            cum_vol += step_vol
            cum_amount += cur_price * Decimal(step_vol) * vol_mult_d
            oi = max(1000, oi + rng.choice((-2, -1, 0, 1, 2)))

            minute_buckets.setdefault(minute_idx, []).append(cur_price)
            minute_vols[minute_idx] = minute_vols.get(minute_idx, 0) + step_vol

            tick: dict[str, Any] = {
                "symbol": spec.symbol,
                "source_timestamp_ns": ts_ns,
                "source_sequence": step + 1,
                "received_at_ns": ts_ns + 4_000_000,
                "last_price": decimal_text(cur_price),
                "open_price": decimal_text(spec.base_price),
                "highest": decimal_text(day_high),
                "lowest": decimal_text(day_low),
                "average": decimal_text(cur_price),
                "volume": cum_vol,
                "amount": decimal_text(cum_amount),
                "open_interest": oi,
                "upper_limit": decimal_text(upper),
                "lower_limit": decimal_text(lower),
                "pre_close": decimal_text(pre_close),
                "pre_settlement": decimal_text(pre_settle),
            }

            for lvl in range(1, 6):
                bid_p = max(lower, cur_price - spec.price_tick * (lvl - 1))
                ask_p = min(upper, cur_price + spec.price_tick * (spread_ticks + lvl - 1))
                if one_sided_limit_up:
                    # Limit-up one-sided book: ask book empty, bid1 at upper_limit
                    tick[f"bid_price{lvl}"] = decimal_text(max(lower, upper - spec.price_tick * (lvl - 1)))
                    tick[f"bid_volume{lvl}"] = 500 // lvl
                    tick[f"ask_price{lvl}"] = None
                    tick[f"ask_volume{lvl}"] = None
                else:
                    if bid_p >= ask_p:
                        ask_p = min(upper, bid_p + spec.price_tick * lvl)
                    tick[f"bid_price{lvl}"] = decimal_text(bid_p)
                    tick[f"bid_volume{lvl}"] = 0 if (zero_vol_pulse and lvl == 1) else (25 + lvl * 10)
                    tick[f"ask_price{lvl}"] = decimal_text(ask_p)
                    tick[f"ask_volume{lvl}"] = 20 + lvl * 10

            raw_ticks.append(tick)

        for m_idx, prices in sorted(minute_buckets.items()):
            k_ns = start_ns + m_idx * 60 * 1_000_000_000
            raw_klines.append({
                "symbol": spec.symbol,
                "duration_seconds": 60,
                "datetime_ns": k_ns,
                "kline_id": m_idx + 1,
                "open": decimal_text(prices[0]),
                "high": decimal_text(max(prices)),
                "low": decimal_text(min(prices)),
                "close": decimal_text(prices[-1]),
                "volume": minute_vols[m_idx],
                "open_oi": 50000,
                "close_oi": 50050,
            })

    metadata = {
        "schema_version": "MARKET_REPLAY_FIXTURE/1",
        "dataset_id": f"ot-fake-full-market-30min-{trading_day}",
        "trading_day": trading_day,
        "coverage_scope": "SYNTHETIC_FULL_MARKET_30MIN",
        "source": {
            "provider": "OnlineTrader QA Fake Market Generator (offline)",
            "method": "generate_fake_30min",
            "duration_minutes": duration_minutes,
            "tick_interval_ms": tick_interval_ms,
            "seed": seed,
            "start_utc": ns_to_utc_iso(start_ns),
            "end_utc": ns_to_utc_iso(start_ns + duration_minutes * 60 * 1_000_000_000),
        },
        "time_semantics": {
            "source_timestamp_ns": "UTC epoch nanoseconds",
            "received_at_ns": "Simulated client receipt (+4ms)",
        },
        "known_gaps": [
            "Synthetic 30-minute fixture for offline QA; includes intentional 35s quiet gap on CZCE.OI701 and limit-up lock on SHFE.ag2702.",
        ],
        "license_notice": "Synthetic QA fixture only; contains zero credentials, orders, or live accounts.",
    }

    manifest = write_market_fixture(
        db_path=db_path,
        manifest_path=manifest_path,
        dataset_id=str(metadata["dataset_id"]),
        trading_day=trading_day,
        instruments=instruments,
        sessions=sessions,
        raw_ticks=raw_ticks,
        raw_klines=raw_klines,
        metadata=metadata,
    )
    check = verify_fixture(db_path, manifest_path=manifest_path)
    if not check["ok"]:
        raise RuntimeError(f"Generated 30-min fake fixture failed validation: {check['errors']}")
    return {
        "db_path": str(db_path),
        "manifest_path": str(manifest_path),
        "manifest": manifest,
        "validation": check,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate 30-min 6-exchange fake market replay fixture.")
    parser.add_argument(
        "--output-dir",
        default=str(ROOT / "output" / "qa" / "fake_market_30min"),
        help="Destination directory for market_fixture.sqlite3 and manifest.json",
    )
    parser.add_argument("--trading-day", default="2026-12-02")
    parser.add_argument("--duration-minutes", type=int, default=30)
    parser.add_argument("--tick-interval-ms", type=int, default=500)
    parser.add_argument("--seed", type=int, default=20261202)
    args = parser.parse_args(argv)
    summary = generate_30min_full_market_fixture(
        args.output_dir,
        trading_day=args.trading_day,
        duration_minutes=args.duration_minutes,
        tick_interval_ms=args.tick_interval_ms,
        seed=args.seed,
    )
    print(json.dumps({
        "ok": summary["validation"]["ok"],
        "db_path": summary["db_path"],
        "manifest_path": summary["manifest_path"],
        "table_counts": summary["manifest"]["table_counts"],
        "database_sha256": summary["manifest"]["database_sha256"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
