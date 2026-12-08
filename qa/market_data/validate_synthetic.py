"""Comprehensive read-only validator for full-day synthetic market fixtures.

Validates:
1. Base MARKET_REPLAY_FIXTURE/1 integrity via ``qa/market_data/validate.py``.
2. Immutable parent recorded baseline SHA-256 verification.
3. 10-contract / 6-exchange coverage & depth capability (SHFE/CFFEX/INE L5 vs DCE/CZCE/GFEX L1).
4. Strict 1-minute K-line OHLC consistency against underlying ticks.
5. Semantic regime segment metrics in ``segments.json`` (call auction, gap, reversal,
   wide spread + thin liquidity, limit-up/down one-sided book, midnight continuity, closing ticks).
"""

from __future__ import annotations

import argparse
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
for entry in (str(ROOT), str(SRC_ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from qa.market_data.validate import compute_sha256, verify_fixture

DEFAULT_PARENT_DB = (
    ROOT / "qa" / "fixtures" / "market" / "recorded" / "2026-11-25" / "market_fixture.sqlite3"
)
EXPECTED_PARENT_SHA256 = "7ad218c3bd8eea12df7ded0fbb695c78ce1c8c451c2d1fd4436cb39cfa9a4914"
DEFAULT_SYNTHETIC_DIR = (
    ROOT / "qa" / "fixtures" / "market" / "synthetic" / "2026-11-25-fullmarket-v1"
)
EXPECTED_CONTRACTS = {
    "CZCE.OI701",
    "CZCE.TA701",
    "DCE.l2701",
    "DCE.p2701",
    "SHFE.ag2612",
    "SHFE.ag2702",
    "SHFE.bu2701",
    "CFFEX.IF2701",
    "INE.sc2701",
    "GFEX.lc2701",
}


def verify_synthetic_dataset(
    synthetic_dir: Path = DEFAULT_SYNTHETIC_DIR,
    *,
    parent_db: Path = DEFAULT_PARENT_DB,
) -> dict[str, Any]:
    """Run base + synthetic-specific integrity checks and return structured report."""
    sdir = synthetic_dir.resolve()
    db_path = sdir / "market_fixture.sqlite3"
    manifest_path = sdir / "manifest.json"
    recipe_path = sdir / "recipe.json"
    segments_path = sdir / "segments.json"

    errors: list[str] = []
    warnings: list[str] = []

    for required in (db_path, manifest_path, recipe_path, segments_path):
        if not required.is_file():
            errors.append(f"Missing required synthetic artifact: {required}")
    if errors:
        return {"ok": False, "errors": errors, "warnings": warnings}

    parent_sha = compute_sha256(parent_db.resolve())
    if parent_sha != EXPECTED_PARENT_SHA256:
        errors.append(
            f"Parent baseline SHA-256 changed! expected={EXPECTED_PARENT_SHA256} actual={parent_sha}"
        )

    base_report = verify_fixture(db_path, manifest_path=manifest_path)
    errors.extend(base_report.get("errors") or [])
    warnings.extend(base_report.get("warnings") or [])

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    segments_doc = json.loads(segments_path.read_text(encoding="utf-8"))

    if compute_sha256(recipe_path) != manifest.get("recipe_sha256"):
        errors.append("recipe_sha256 mismatch between manifest.json and recipe.json")
    if manifest.get("database_sha256") != segments_doc.get("database_sha256"):
        errors.append("database_sha256 mismatch between manifest.json and segments.json")

    found_contracts = set(manifest.get("contracts") or [])
    if found_contracts != EXPECTED_CONTRACTS:
        errors.append(f"Contract set mismatch: expected={sorted(EXPECTED_CONTRACTS)} actual={sorted(found_contracts)}")

    depth_report = base_report.get("depth_report") or {}
    for sym in ("SHFE.ag2612", "SHFE.ag2702", "SHFE.bu2701", "CFFEX.IF2701", "INE.sc2701"):
        if (depth_report.get(sym) or {}).get("depth_capability") != "FIVE_LEVEL":
            errors.append(f"Expected FIVE_LEVEL depth on {sym}, got {depth_report.get(sym)}")
    for sym in ("DCE.l2701", "DCE.p2701", "CZCE.OI701", "CZCE.TA701", "GFEX.lc2701"):
        if (depth_report.get(sym) or {}).get("depth_capability") != "ONE_LEVEL_ONLY":
            errors.append(f"Expected ONE_LEVEL_ONLY depth on {sym}, got {depth_report.get(sym)}")

    # Verify 1-minute klines match ticks for all 10 contracts on 2026-11-25
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    kline_mismatches = 0
    try:
        for sym in sorted(EXPECTED_CONTRACTS):
            t_rows = conn.execute(
                "SELECT source_timestamp_ns, last_price FROM market_ticks "
                "WHERE symbol = ? AND last_price IS NOT NULL ORDER BY source_timestamp_ns ASC, sequence ASC",
                (sym,),
            ).fetchall()
            expected_bars: dict[int, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
            for ts_ns, lp in t_rows:
                bar_ns = (int(ts_ns) // 60_000_000_000) * 60_000_000_000
                px = Decimal(str(lp))
                if bar_ns not in expected_bars:
                    expected_bars[bar_ns] = (px, px, px, px)
                else:
                    o, h, l, _ = expected_bars[bar_ns]
                    expected_bars[bar_ns] = (o, max(h, px), min(l, px), px)

            k_rows = conn.execute(
                "SELECT datetime_ns, open, high, low, close FROM market_klines "
                "WHERE symbol = ? AND duration_seconds = 60",
                (sym,),
            ).fetchall()
            k_map = {
                int(r[0]): (Decimal(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4]))
                for r in k_rows
            }
            for bar_ns, ohlc in expected_bars.items():
                actual = k_map.get(bar_ns)
                if actual != ohlc:
                    kline_mismatches += 1
                    if kline_mismatches <= 5:
                        errors.append(f"1m kline mismatch {sym} bar={bar_ns}: expected={ohlc} actual={actual}")
    finally:
        conn.close()

    # Verify segment expectations
    segs = {s["segment_id"]: s for s in (segments_doc.get("segments") or [])}
    required_checks = {
        "SEG-04-NIGHT-CHOP-L": lambda s: s["range_ticks"] <= 4,
        "SEG-07-DAY-GAP-OPEN-TA": lambda s: abs(s["gap_from_pre_close_ticks"]) >= 25,
        "SEG-11-MORNING-V-REVERSAL-AG": lambda s: s["range_ticks"] >= 40,
        "SEG-13-WIDE-SPREAD-THIN-LIQ-TA": lambda s: s["max_spread_ticks"] >= 4,
        "SEG-14-LIMIT-UP-LOCK-BU": lambda s: s["one_sided_limit_up_ticks"] >= 10,
        "SEG-15-LIMIT-DOWN-TEST-BU": lambda s: s["one_sided_limit_down_ticks"] >= 10,
        "SEG-17-SESSION-CLOSE-WINDOW": lambda s: s["tick_count"] >= 30,
    }
    for sid, pred in required_checks.items():
        seg = segs.get(sid)
        if seg is None:
            errors.append(f"Missing segment {sid} in segments.json")
        elif not pred(seg):
            errors.append(f"Segment {sid} failed regime metric check: {seg}")

    return {
        "ok": not errors,
        "dataset_id": manifest.get("dataset_id"),
        "database_sha256": manifest.get("database_sha256"),
        "parent_database_sha256_verified": parent_sha == EXPECTED_PARENT_SHA256,
        "table_counts": base_report.get("table_counts"),
        "kline_mismatches": kline_mismatches,
        "segment_count": len(segs),
        "errors": errors,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate full-day synthetic market fixture.")
    parser.add_argument("--synthetic-dir", type=Path, default=DEFAULT_SYNTHETIC_DIR)
    parser.add_argument("--parent-db", type=Path, default=DEFAULT_PARENT_DB)
    args = parser.parse_args(argv)
    report = verify_synthetic_dataset(args.synthetic_dir, parent_db=args.parent_db)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
