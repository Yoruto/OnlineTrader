"""Deterministic full-day 10-contract 6-exchange synthetic market fixture generator.

Builds ``qa/fixtures/market/synthetic/2026-11-25-fullmarket-v1/market_fixture.sqlite3``
(conforming to ``MARKET_REPLAY_FIXTURE/1``) along with ``recipe.json``, ``segments.json``,
and ``manifest.json`` from:

1. The immutable real-recorded baseline ``qa/fixtures/market/recorded/2026-11-25/`` (6 contracts).
2. Verified official exchange specifications + confirmed reference base prices for 4 added
   contracts (``CZCE.TA701``, ``CFFEX.IF2701``, ``INE.sc2701``, ``GFEX.lc2701``).
3. Deterministic tick-aligned regime overlays (trends, chop, morning gap, sharp reversal,
   wide spread + thin liquidity, limit-up/down one-sided book, multi-contract resonance,
   and full call-auction / closing windows).

Note: Channel faults (drop/delay/duplicate/reorder) are intentionally NOT baked into this
normal market truth dataset; they are injected dynamically at replay time via MarketChannel.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import random
import sqlite3
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
for entry in (str(ROOT), str(SRC_ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from online_trader.domain.values import decimal_text
from qa.market_data.builder import build_sessions_from_trading_time, write_market_fixture
from qa.market_data.schema import BEIJING_TZ, SCHEMA_VERSION, ns_to_beijing_iso, ns_to_utc_iso
from qa.market_data.validate import compute_sha256, verify_fixture

TRADING_DAY = "2026-11-25"
NIGHT_DATE = "2026-11-24"
DATASET_ID = "ot-synthetic-2026-11-25-10contracts-6exchanges-v1"
DEFAULT_SEED = 2026112501
DEFAULT_PARENT_DB = (
    ROOT / "qa" / "fixtures" / "market" / "recorded" / "2026-11-25" / "market_fixture.sqlite3"
)
DEFAULT_OUTPUT_DIR = (
    ROOT / "qa" / "fixtures" / "market" / "synthetic" / "2026-11-25-fullmarket-v1"
)


@dataclass(frozen=True)
class AddedContractSpec:
    symbol: str
    exchange_id: str
    instrument_id: str
    price_tick: Decimal
    volume_multiple: str
    base_price: Decimal
    limit_pct: Decimal
    depth_levels: int
    has_night: bool
    night_end: str | None
    cadence_ms: int
    expire_date: str
    spec_source: str


ADDED_CONTRACTS: tuple[AddedContractSpec, ...] = (
    AddedContractSpec(
        symbol="CZCE.TA701",
        exchange_id="CZCE",
        instrument_id="TA701",
        price_tick=Decimal("2"),
        volume_multiple="5",
        base_price=Decimal("5000"),
        limit_pct=Decimal("0.04"),
        depth_levels=1,
        has_night=True,
        night_end="23:00:00",
        cadence_ms=500,
        expire_date="2027-01-15",
        spec_source="CZCE PTA official contract rules: tick=2, mult=5t/lot, limit=+-4%, night 21:00-23:00, L1",
    ),
    AddedContractSpec(
        symbol="CFFEX.IF2701",
        exchange_id="CFFEX",
        instrument_id="IF2701",
        price_tick=Decimal("0.2"),
        volume_multiple="300",
        base_price=Decimal("4000.0"),
        limit_pct=Decimal("0.10"),
        depth_levels=5,
        has_night=False,
        night_end=None,
        cadence_ms=500,
        expire_date="2027-01-15",
        spec_source="CFFEX CSI300 IF official contract rules: tick=0.2, mult=300/pt, limit=+-10%, day 09:30-11:30/13:00-15:00, L5",
    ),
    AddedContractSpec(
        symbol="INE.sc2701",
        exchange_id="INE",
        instrument_id="sc2701",
        price_tick=Decimal("0.1"),
        volume_multiple="1000",
        base_price=Decimal("540.0"),
        limit_pct=Decimal("0.04"),
        depth_levels=5,
        has_night=True,
        night_end="02:30:00",
        cadence_ms=500,
        expire_date="2027-01-15",
        spec_source="INE Crude Oil SC official contract rules: tick=0.1, mult=1000bbl/lot, limit=+-4%, night 21:00-02:30, L5",
    ),
    AddedContractSpec(
        symbol="GFEX.lc2701",
        exchange_id="GFEX",
        instrument_id="lc2701",
        price_tick=Decimal("20"),
        volume_multiple="1",
        base_price=Decimal("78000"),
        limit_pct=Decimal("0.04"),
        depth_levels=1,
        has_night=False,
        night_end=None,
        cadence_ms=600,
        expire_date="2027-01-15",
        spec_source="GFEX Lithium Carbonate LC official contract rules (2024-12 tick=20): tick=20, mult=1t/lot, limit=+-4%, day only, L1",
    ),
)


def _cst_ns(day_str: str, hhmmss: str) -> int:
    hh, mm, ss = (int(x) for x in hhmmss.split(":"))
    dt = datetime.combine(date.fromisoformat(day_str), datetime.min.time(), tzinfo=BEIJING_TZ).replace(
        hour=hh, minute=mm, second=ss
    )
    return int(dt.timestamp()) * 1_000_000_000


def _align_tick(value: Decimal, tick: Decimal) -> Decimal:
    steps = (value / tick).to_integral_value(rounding=ROUND_HALF_UP)
    return steps * tick


def _to_grid(price_str: str, tick: Decimal) -> int:
    return int((Decimal(price_str) / tick).to_integral_value(rounding=ROUND_HALF_UP))


def _from_grid(grid: int, tick: Decimal) -> str:
    return decimal_text(Decimal(grid) * tick)


def _expire_ns(day_str: str) -> int:
    return _cst_ns(day_str, "15:00:00")


def _session_windows_for_added(spec: AddedContractSpec) -> dict[str, list[list[str]]]:
    if spec.exchange_id == "CFFEX":
        return {"night": [], "day": [["09:30:00", "11:30:00"], ["13:00:00", "15:00:00"]]}
    day_sessions = [["09:00:00", "10:15:00"], ["10:30:00", "11:30:00"], ["13:30:00", "15:00:00"]]
    if not spec.has_night:
        return {"night": [], "day": day_sessions}
    assert spec.night_end is not None
    return {"night": [["21:00:00", spec.night_end]], "day": day_sessions}


def _segment_specs() -> list[dict[str, Any]]:
    """Canonical regime windows across the full trading day."""
    return [
        {
            "segment_id": "SEG-01-NIGHT-AUCTION",
            "symbol": "CZCE.OI701",
            "regime_tag": "CALL_AUCTION",
            "session_kind": "night",
            "start_cst": "2026-11-24T20:55:00+08:00",
            "end_cst": "2026-11-24T21:00:00+08:00",
            "source_mode": "PRESERVED_RECORDED",
            "description": "Real CZCE night call auction pre-open quotes and 20:59 match tick.",
        },
        {
            "segment_id": "SEG-02-NIGHT-AUCTION-TA",
            "symbol": "CZCE.TA701",
            "regime_tag": "CALL_AUCTION",
            "session_kind": "night",
            "start_cst": "2026-11-24T20:55:00+08:00",
            "end_cst": "2026-11-24T21:00:00+08:00",
            "source_mode": "SYNTHETIC_SPEC",
            "description": "Synthetic CZCE.TA701 night call auction declaration + 20:59 match tick.",
        },
        {
            "segment_id": "SEG-03-NIGHT-TREND-UP-P",
            "symbol": "DCE.p2701",
            "regime_tag": "TREND_UP",
            "session_kind": "night",
            "start_cst": "2026-11-24T21:10:00+08:00",
            "end_cst": "2026-11-24T21:35:00+08:00",
            "source_mode": "RECORDED_DELTA_OVERLAY",
            "target_delta_ticks": 36,
            "description": "Steady upward trend overlay on DCE.p2701 preserving real microstructure.",
        },
        {
            "segment_id": "SEG-04-NIGHT-CHOP-L",
            "symbol": "DCE.l2701",
            "regime_tag": "LOW_VOL_SIDEWAYS",
            "session_kind": "night",
            "start_cst": "2026-11-24T22:20:00+08:00",
            "end_cst": "2026-11-24T22:50:00+08:00",
            "source_mode": "RECORDED_RANGE_CLAMP",
            "max_band_ticks": 4,
            "description": "Tight sideways range on DCE.l2701 (<= 4 ticks band) testing no-signal stillness.",
        },
        {
            "segment_id": "SEG-05-MIDNIGHT-CROSS-DAY-AG",
            "symbol": "SHFE.ag2612",
            "regime_tag": "MIDNIGHT_CONTINUOUS",
            "session_kind": "night",
            "start_cst": "2026-11-24T23:50:00+08:00",
            "end_cst": "2026-11-25T00:20:00+08:00",
            "source_mode": "PRESERVED_RECORDED",
            "description": "Cross-midnight continuous night session (same trading day 2026-11-25).",
        },
        {
            "segment_id": "SEG-06-NIGHT-REVERSAL-AG",
            "symbol": "SHFE.ag2702",
            "regime_tag": "SHARP_REVERSAL",
            "session_kind": "night",
            "start_cst": "2026-11-25T00:30:00+08:00",
            "end_cst": "2026-11-25T00:50:00+08:00",
            "source_mode": "RECORDED_DELTA_OVERLAY",
            "target_peak_ticks": 32,
            "target_end_ticks": -20,
            "description": "Rapid night rally followed by sharp reversal on SHFE.ag2702.",
        },
        {
            "segment_id": "SEG-07-DAY-GAP-OPEN-TA",
            "symbol": "CZCE.TA701",
            "regime_tag": "OPENING_GAP",
            "session_kind": "day",
            "start_cst": "2026-11-25T09:00:00+08:00",
            "end_cst": "2026-11-25T09:15:00+08:00",
            "source_mode": "SYNTHETIC_SPEC",
            "gap_ticks": 30,
            "description": "Upward morning opening gap (+60 CNY / +1.2%) + morning trend on CZCE.TA701.",
        },
        {
            "segment_id": "SEG-08-DAY-OPEN-IF",
            "symbol": "CFFEX.IF2701",
            "regime_tag": "NO_NIGHT_MORNING_OPEN",
            "session_kind": "day",
            "start_cst": "2026-11-25T09:30:00+08:00",
            "end_cst": "2026-11-25T09:50:00+08:00",
            "source_mode": "SYNTHETIC_SPEC",
            "description": "CFFEX.IF2701 no-night-session morning open discovery and trend impulse.",
        },
        {
            "segment_id": "SEG-09-MORNING-WIDE-CHOP-L",
            "symbol": "DCE.l2701",
            "regime_tag": "WIDE_CHOP",
            "session_kind": "day",
            "start_cst": "2026-11-25T09:40:00+08:00",
            "end_cst": "2026-11-25T10:10:00+08:00",
            "source_mode": "RECORDED_DELTA_OVERLAY",
            "description": "Repeated false-breakout oscillations on DCE.l2701.",
        },
        {
            "segment_id": "SEG-10-EXCHANGE-BREAK-STAGGER-IF",
            "symbol": "CFFEX.IF2701",
            "regime_tag": "STAGGERED_SESSION_ACTIVE",
            "session_kind": "day",
            "start_cst": "2026-11-25T10:15:00+08:00",
            "end_cst": "2026-11-25T10:30:00+08:00",
            "source_mode": "SYNTHETIC_SPEC",
            "description": "CFFEX.IF2701 actively trading while commodity exchanges are in 10:15-10:30 break.",
        },
        {
            "segment_id": "SEG-11-MORNING-V-REVERSAL-AG",
            "symbol": "SHFE.ag2702",
            "regime_tag": "SHARP_REVERSAL",
            "session_kind": "day",
            "start_cst": "2026-11-25T10:35:00+08:00",
            "end_cst": "2026-11-25T10:55:00+08:00",
            "source_mode": "RECORDED_DELTA_OVERLAY",
            "target_peak_ticks": 45,
            "target_end_ticks": -30,
            "description": "Sharp morning spike and V-reversal on SHFE.ag2702 triggering entry -> stop/trailing.",
        },
        {
            "segment_id": "SEG-12-MIDDAY-EARLY-RESUME-IF",
            "symbol": "CFFEX.IF2701",
            "regime_tag": "STAGGERED_SESSION_ACTIVE",
            "session_kind": "day",
            "start_cst": "2026-11-25T13:00:00+08:00",
            "end_cst": "2026-11-25T13:30:00+08:00",
            "source_mode": "SYNTHETIC_SPEC",
            "description": "CFFEX.IF2701 afternoon open 13:00-13:30 prior to commodity 13:30 resume.",
        },
        {
            "segment_id": "SEG-13-WIDE-SPREAD-THIN-LIQ-TA",
            "symbol": "CZCE.TA701",
            "regime_tag": "WIDE_SPREAD_THIN_LIQ",
            "session_kind": "day",
            "start_cst": "2026-11-25T13:40:00+08:00",
            "end_cst": "2026-11-25T14:00:00+08:00",
            "source_mode": "SYNTHETIC_SPEC",
            "description": "Wide 4-6 tick spread and thin L1 depth (1-2 lots) on CZCE.TA701.",
        },
        {
            "segment_id": "SEG-14-LIMIT-UP-LOCK-BU",
            "symbol": "SHFE.bu2701",
            "regime_tag": "LIMIT_UP_LOCK",
            "session_kind": "day",
            "start_cst": "2026-11-25T13:45:00+08:00",
            "end_cst": "2026-11-25T13:55:00+08:00",
            "source_mode": "RECORDED_LIMIT_OVERLAY",
            "description": "Limit-up ramp and one-sided book lock (ask empty, bid1=upper_limit) on SHFE.bu2701.",
        },
        {
            "segment_id": "SEG-15-LIMIT-DOWN-TEST-BU",
            "symbol": "SHFE.bu2701",
            "regime_tag": "LIMIT_DOWN_LOCK",
            "session_kind": "day",
            "start_cst": "2026-11-25T14:10:00+08:00",
            "end_cst": "2026-11-25T14:20:00+08:00",
            "source_mode": "RECORDED_LIMIT_OVERLAY",
            "description": "Limit-down plunge and one-sided book lock (bid empty, ask1=lower_limit) on SHFE.bu2701.",
        },
        {
            "segment_id": "SEG-16-MULTI-RESONANCE-SC",
            "symbol": "INE.sc2701",
            "regime_tag": "TREND_UP",
            "session_kind": "day",
            "start_cst": "2026-11-25T14:25:00+08:00",
            "end_cst": "2026-11-25T14:50:00+08:00",
            "source_mode": "SYNTHETIC_SPEC",
            "description": "Afternoon multi-contract directional resonance window (INE.sc2701).",
        },
        {
            "segment_id": "SEG-17-SESSION-CLOSE-WINDOW",
            "symbol": "DCE.p2701",
            "regime_tag": "SESSION_CLOSE_FORCE_WINDOW",
            "session_kind": "day",
            "start_cst": "2026-11-25T14:59:00+08:00",
            "end_cst": "2026-11-25T15:00:00+08:00",
            "source_mode": "PRESERVED_RECORDED",
            "description": "Final minute covering 10s / 5s force-close threshold ticks up to 14:59:59.",
        },
    ]


def _iso_cst_to_ns(iso_cst: str) -> int:
    return int(datetime.fromisoformat(iso_cst).timestamp()) * 1_000_000_000


def _load_recorded_baseline(parent_db: Path) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, list[dict[str, Any]]],
    list[dict[str, Any]],
    dict[str, list[int]],
]:
    uri = parent_db.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        instruments = [dict(r) for r in conn.execute("SELECT * FROM instruments ORDER BY symbol")]
        sessions = [dict(r) for r in conn.execute("SELECT * FROM trading_sessions ORDER BY symbol, open_ns")]
        ticks_by_symbol: dict[str, list[dict[str, Any]]] = {}
        for row in conn.execute("SELECT * FROM market_ticks ORDER BY sequence ASC"):
            d = dict(row)
            ticks_by_symbol.setdefault(d["symbol"], []).append(d)
        daily_klines = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM market_klines WHERE duration_seconds = 86400 ORDER BY symbol, datetime_ns"
            )
        ]
        daily_dates: dict[str, list[int]] = {}
        for k in daily_klines:
            daily_dates.setdefault(k["symbol"], []).append(int(k["datetime_ns"]))
    finally:
        conn.close()
    return instruments, sessions, ticks_by_symbol, daily_klines, daily_dates


def _apply_book_from_last(
    tick: dict[str, Any],
    *,
    last_grid: int,
    tick_size: Decimal,
    lower_grid: int,
    upper_grid: int,
    depth_levels: int,
    spread_ticks: int = 1,
    one_sided: str | None = None,
    rng: random.Random,
    thin_liq: bool = False,
) -> None:
    tick["last_price"] = _from_grid(last_grid, tick_size)
    if one_sided == "LIMIT_UP":
        tick["last_price"] = _from_grid(upper_grid, tick_size)
        for lvl in range(1, 6):
            if lvl <= depth_levels:
                bp = max(lower_grid, upper_grid - (lvl - 1))
                tick[f"bid_price{lvl}"] = _from_grid(bp, tick_size)
                tick[f"bid_volume{lvl}"] = 500 // lvl
            else:
                tick[f"bid_price{lvl}"] = None
                tick[f"bid_volume{lvl}"] = None
            tick[f"ask_price{lvl}"] = None
            tick[f"ask_volume{lvl}"] = None
        return
    if one_sided == "LIMIT_DOWN":
        tick["last_price"] = _from_grid(lower_grid, tick_size)
        for lvl in range(1, 6):
            tick[f"bid_price{lvl}"] = None
            tick[f"bid_volume{lvl}"] = None
            if lvl <= depth_levels:
                ap = min(upper_grid, lower_grid + (lvl - 1))
                tick[f"ask_price{lvl}"] = _from_grid(ap, tick_size)
                tick[f"ask_volume{lvl}"] = 500 // lvl
            else:
                tick[f"ask_price{lvl}"] = None
                tick[f"ask_volume{lvl}"] = None
        return

    half_spread = spread_ticks // 2
    bid1 = max(lower_grid, last_grid - max(0, half_spread))
    ask1 = min(upper_grid, bid1 + max(1, spread_ticks))
    if bid1 >= ask1:
        bid1 = max(lower_grid, ask1 - 1)
    for lvl in range(1, 6):
        if lvl <= depth_levels:
            bp = max(lower_grid, bid1 - (lvl - 1))
            ap = min(upper_grid, ask1 + (lvl - 1))
            tick[f"bid_price{lvl}"] = _from_grid(bp, tick_size)
            tick[f"ask_price{lvl}"] = _from_grid(ap, tick_size)
            if thin_liq:
                tick[f"bid_volume{lvl}"] = 1 if lvl == 1 else rng.randint(1, 3)
                tick[f"ask_volume{lvl}"] = 1 if lvl == 1 else rng.randint(1, 3)
            else:
                base_b = tick.get(f"bid_volume{lvl}")
                base_a = tick.get(f"ask_volume{lvl}")
                tick[f"bid_volume{lvl}"] = base_b if isinstance(base_b, int) and base_b > 0 else rng.randint(8, 45)
                tick[f"ask_volume{lvl}"] = base_a if isinstance(base_a, int) and base_a > 0 else rng.randint(8, 45)
        else:
            tick[f"bid_price{lvl}"] = None
            tick[f"bid_volume{lvl}"] = None
            tick[f"ask_price{lvl}"] = None
            tick[f"ask_volume{lvl}"] = None


def _overlay_recorded_symbol(
    symbol: str,
    ticks: list[dict[str, Any]],
    inst: dict[str, Any],
    rng: random.Random,
) -> list[dict[str, Any]]:
    """Apply localized, continuous, tick-aligned regime overlays onto recorded ticks."""
    tick_size = Decimal(inst["price_tick"])
    lower_q = _to_grid(inst["lower_limit"], tick_size)
    upper_q = _to_grid(inst["upper_limit"], tick_size)
    depth_levels = 5 if inst["exchange_id"] == "SHFE" else 1

    # Window definitions (CST -> ns)
    w_p_trend = (_iso_cst_to_ns("2026-11-24T21:10:00+08:00"), _iso_cst_to_ns("2026-11-24T21:35:00+08:00"))
    w_l_chop = (_iso_cst_to_ns("2026-11-24T22:20:00+08:00"), _iso_cst_to_ns("2026-11-24T22:50:00+08:00"))
    w_l_wide = (_iso_cst_to_ns("2026-11-25T09:40:00+08:00"), _iso_cst_to_ns("2026-11-25T10:10:00+08:00"))
    w_ag_n_rev = (_iso_cst_to_ns("2026-11-25T00:30:00+08:00"), _iso_cst_to_ns("2026-11-25T00:50:00+08:00"))
    w_ag_m_rev = (_iso_cst_to_ns("2026-11-25T10:35:00+08:00"), _iso_cst_to_ns("2026-11-25T10:55:00+08:00"))
    w_bu_up = (_iso_cst_to_ns("2026-11-25T13:45:00+08:00"), _iso_cst_to_ns("2026-11-25T13:55:00+08:00"))
    w_bu_dn = (_iso_cst_to_ns("2026-11-25T14:10:00+08:00"), _iso_cst_to_ns("2026-11-25T14:20:00+08:00"))

    def _in_win(ts: int, win: tuple[int, int]) -> bool:
        return win[0] <= ts < win[1]

    # Pre-index window lengths for smooth interpolation
    def _indices_in(win: tuple[int, int]) -> list[int]:
        return [i for i, t in enumerate(ticks) if _in_win(int(t["source_timestamp_ns"]), win) and t["last_price"] is not None]

    # Collect raw deltas before mutating
    raw_grids: list[int | None] = [
        _to_grid(t["last_price"], tick_size) if t["last_price"] is not None else None for t in ticks
    ]

    # Compute per-tick target grid offsets only within modified windows, smoothly decaying afterwards?
    # Better: locally blend within each window and ramp back gently over the next 2 minutes so the rest
    # of the real day stays aligned with real recorded prices!
    out: list[dict[str, Any]] = [dict(t) for t in ticks]
    n = len(out)
    offsets = [0] * n

    if symbol == "DCE.p2701":
        idxs = _indices_in(w_p_trend)
        if idxs:
            m = len(idxs)
            for k, i in enumerate(idxs):
                offsets[i] = round(36 * (k / max(1, m - 1)))
            # Smooth 3-minute return after 21:35 so real rest-of-day resumes cleanly
            ramp_end = w_p_trend[1] + 180 * 1_000_000_000
            r_idxs = [i for i, t in enumerate(out) if w_p_trend[1] <= int(t["source_timestamp_ns"]) < ramp_end]
            for k, i in enumerate(r_idxs):
                offsets[i] = round(36 * (1.0 - (k + 1) / max(1, len(r_idxs))))

    elif symbol == "DCE.l2701":
        idxs = _indices_in(w_l_chop)
        if idxs:
            anchor = raw_grids[idxs[0]] or 7850
            for k, i in enumerate(idxs):
                g = raw_grids[i]
                if g is not None:
                    # Clamp within [anchor - 2, anchor + 2]
                    clamped = max(anchor - 2, min(anchor + 2, g))
                    offsets[i] = clamped - g
            ramp_end = w_l_chop[1] + 120 * 1_000_000_000
            r_idxs = [i for i, t in enumerate(out) if w_l_chop[1] <= int(t["source_timestamp_ns"]) <= ramp_end]
            last_off = offsets[idxs[-1]]
            for k, i in enumerate(r_idxs):
                offsets[i] = round(last_off * (1.0 - (k + 1) / max(1, len(r_idxs))))
        widxs = _indices_in(w_l_wide)
        if widxs:
            m = len(widxs)
            for k, i in enumerate(widxs):
                # 3 oscillations +/- 18 ticks (false breakouts)
                phase = (k / max(1, m - 1)) * 3.0
                cyc = phase - int(phase)
                wave = (cyc * 4.0) if cyc < 0.25 else ((2.0 - cyc * 4.0) if cyc < 0.75 else ((cyc - 1.0) * 4.0))
                offsets[i] = round(18 * wave)

    elif symbol == "SHFE.ag2702":
        for win, peak, end_off in ((w_ag_n_rev, 32, -20), (w_ag_m_rev, 45, -30)):
            idxs = _indices_in(win)
            if idxs:
                m = len(idxs)
                half = max(1, m // 2)
                for k, i in enumerate(idxs):
                    if k <= half:
                        offsets[i] = round(peak * (k / half))
                    else:
                        frac = (k - half) / max(1, m - 1 - half)
                        offsets[i] = round(peak + (end_off - peak) * frac)
                ramp_end = win[1] + 180 * 1_000_000_000
                r_idxs = [i for i, t in enumerate(out) if win[1] <= int(t["source_timestamp_ns"]) < ramp_end]
                for k, i in enumerate(r_idxs):
                    offsets[i] = round(end_off * (1.0 - (k + 1) / max(1, len(r_idxs))))

    # Apply price offsets & limit overlays
    run_high: Decimal | None = None
    run_low: Decimal | None = None
    for i, t in enumerate(out):
        rg = raw_grids[i]
        if rg is None:
            continue
        ts = int(t["source_timestamp_ns"])
        one_sided: str | None = None
        g = max(lower_q, min(upper_q, rg + offsets[i]))

        if symbol == "SHFE.bu2701" and _in_win(ts, w_bu_up):
            idxs = _indices_in(w_bu_up)
            pos = (ts - w_bu_up[0]) / max(1, w_bu_up[1] - w_bu_up[0])
            if pos < 0.35:
                g = round(rg + (upper_q - rg) * (pos / 0.35))
            else:
                g = upper_q
                one_sided = "LIMIT_UP"
            # Ramp back down over 3 min after 13:55
        elif symbol == "SHFE.bu2701" and w_bu_up[1] <= ts < w_bu_up[1] + 180 * 1_000_000_000:
            pos = (ts - w_bu_up[1]) / (180 * 1_000_000_000)
            g = round(upper_q + (rg - upper_q) * pos)
        elif symbol == "SHFE.bu2701" and _in_win(ts, w_bu_dn):
            pos = (ts - w_bu_dn[0]) / max(1, w_bu_dn[1] - w_bu_dn[0])
            if pos < 0.35:
                g = round(rg + (lower_q - rg) * (pos / 0.35))
            else:
                g = lower_q
                one_sided = "LIMIT_DOWN"
        elif symbol == "SHFE.bu2701" and w_bu_dn[1] <= ts < w_bu_dn[1] + 180 * 1_000_000_000:
            pos = (ts - w_bu_dn[1]) / (180 * 1_000_000_000)
            g = round(lower_q + (rg - lower_q) * pos)

        g = max(lower_q, min(upper_q, g))
        modified = (offsets[i] != 0) or (
            symbol == "SHFE.bu2701"
            and (
                (w_bu_up[0] <= ts < w_bu_up[1] + 180 * 1_000_000_000)
                or (w_bu_dn[0] <= ts < w_bu_dn[1] + 180 * 1_000_000_000)
            )
        )
        if modified:
            _apply_book_from_last(
                t,
                last_grid=g,
                tick_size=tick_size,
                lower_grid=lower_q,
                upper_grid=upper_q,
                depth_levels=depth_levels,
                spread_ticks=1,
                one_sided=one_sided,
                rng=rng,
            )
        last_d = Decimal(t["last_price"])
        run_high = last_d if run_high is None else max(run_high, last_d)
        run_low = last_d if run_low is None else min(run_low, last_d)
        if t.get("highest") is not None:
            run_high = max(run_high, Decimal(t["highest"]))
        if t.get("lowest") is not None:
            run_low = min(run_low, Decimal(t["lowest"]))
        t["highest"] = decimal_text(run_high)
        t["lowest"] = decimal_text(run_low)

    return out


def _generate_added_contract_ticks(
    spec: AddedContractSpec,
    sessions: list[dict[str, Any]],
    rng: random.Random,
) -> list[dict[str, Any]]:
    """Generate full-day deterministic ticks (including call auction) for an added contract."""
    tick_size = spec.price_tick
    base_q = _to_grid(decimal_text(spec.base_price), tick_size)
    lower_d = _align_tick(spec.base_price * (Decimal("1") - spec.limit_pct), tick_size)
    upper_d = _align_tick(spec.base_price * (Decimal("1") + spec.limit_pct), tick_size)
    lower_q = _to_grid(decimal_text(lower_d), tick_size)
    upper_q = _to_grid(decimal_text(upper_d), tick_size)
    pre_close_s = decimal_text(spec.base_price)
    upper_s = decimal_text(upper_d)
    lower_s = decimal_text(lower_d)

    ticks: list[dict[str, Any]] = []
    step_ns = spec.cadence_ms * 1_000_000
    cur_q = base_q
    day_high_q = base_q
    day_low_q = base_q
    cum_vol = 0
    cum_amount = Decimal("0")
    mult_d = Decimal(spec.volume_multiple)
    oi = 42000
    seq_no = 1

    # Opening call auction before first session of the day
    if spec.has_night:
        auc_start = _cst_ns(NIGHT_DATE, "20:55:00")
        auc_match = _cst_ns(NIGHT_DATE, "20:59:00")
    elif spec.exchange_id == "CFFEX":
        auc_start = _cst_ns(TRADING_DAY, "09:25:00")
        auc_match = _cst_ns(TRADING_DAY, "09:29:00")
    else:
        auc_start = _cst_ns(TRADING_DAY, "08:55:00")
        auc_match = _cst_ns(TRADING_DAY, "08:59:00")

    for offset_s in (0, 30, 60, 120, 180):
        ts = auc_start + offset_s * 1_000_000_000
        ticks.append({
            "symbol": spec.symbol,
            "source_timestamp_ns": ts,
            "source_sequence": seq_no,
            "received_at_ns": ts + 5_000_000,
            "last_price": None,
            "open_price": None,
            "highest": None,
            "lowest": None,
            "average": None,
            "volume": 0,
            "amount": "0",
            "open_interest": oi,
            "upper_limit": upper_s,
            "lower_limit": lower_s,
            "pre_close": pre_close_s,
            "pre_settlement": pre_close_s,
        })
        seq_no += 1

    # Match tick at xx:59:00
    cum_vol = rng.randint(40, 180)
    cum_amount = Decimal(_from_grid(cur_q, tick_size)) * Decimal(cum_vol) * mult_d
    match_tick: dict[str, Any] = {
        "symbol": spec.symbol,
        "source_timestamp_ns": auc_match,
        "source_sequence": seq_no,
        "received_at_ns": auc_match + 5_000_000,
        "open_price": _from_grid(cur_q, tick_size),
        "highest": _from_grid(cur_q, tick_size),
        "lowest": _from_grid(cur_q, tick_size),
        "average": _from_grid(cur_q, tick_size),
        "volume": cum_vol,
        "amount": decimal_text(cum_amount),
        "open_interest": oi,
        "upper_limit": upper_s,
        "lower_limit": lower_s,
        "pre_close": pre_close_s,
        "pre_settlement": pre_close_s,
    }
    _apply_book_from_last(
        match_tick,
        last_grid=cur_q,
        tick_size=tick_size,
        lower_grid=lower_q,
        upper_grid=upper_q,
        depth_levels=spec.depth_levels,
        spread_ticks=1,
        rng=rng,
    )
    ticks.append(match_tick)
    seq_no += 1

    # Specific deterministic windows for added contracts
    ta_day_open_ns = _cst_ns(TRADING_DAY, "09:00:00")
    ta_wide_start = _cst_ns(TRADING_DAY, "13:40:00")
    ta_wide_end = _cst_ns(TRADING_DAY, "14:00:00")
    if_open_end = _cst_ns(TRADING_DAY, "09:50:00")
    if_rev_start = _cst_ns(TRADING_DAY, "10:40:00")
    if_rev_end = _cst_ns(TRADING_DAY, "11:05:00")
    sc_res_start = _cst_ns(TRADING_DAY, "14:25:00")
    sc_res_end = _cst_ns(TRADING_DAY, "14:50:00")

    ta_gapped = False
    open_px_str = _from_grid(cur_q, tick_size)

    for sess in sessions:
        open_ns = int(sess["open_ns"])
        close_ns = int(sess["close_ns"])
        ts = open_ns
        while ts < close_ns:
            spread_ticks = 2 if spec.exchange_id == "CFFEX" else 1
            thin_liq = False
            delta_q = 0

            if spec.symbol == "CZCE.TA701":
                if not ta_gapped and ts >= ta_day_open_ns:
                    ta_gapped = True
                    # Anchor morning gap cleanly +30 ticks above base_price (5000 -> 5060)
                    cur_q = base_q
                    delta_q = 30
                elif ts < ta_day_open_ns:
                    # Keep night session mean-reverting softly around base_q
                    pull = -1 if cur_q > base_q + 6 else (1 if cur_q < base_q - 6 else 0)
                    delta_q = pull if pull != 0 else rng.choices([-1, 0, 1], weights=[20, 60, 20])[0]
                elif ta_day_open_ns < ts < ta_day_open_ns + 15 * 60 * 1_000_000_000:
                    delta_q = rng.choices([-1, 0, 1, 2], weights=[18, 52, 22, 8])[0]
                elif ta_wide_start <= ts < ta_wide_end:
                    spread_ticks = 5
                    thin_liq = True
                    delta_q = rng.choices([-2, -1, 0, 1, 2], weights=[15, 20, 30, 20, 15])[0]
                else:
                    pull = -1 if cur_q > base_q + 40 else (1 if cur_q < base_q - 20 else 0)
                    delta_q = pull if (pull != 0 and rng.random() < 0.35) else rng.choices([-1, 0, 1], weights=[22, 56, 22])[0]
            elif spec.symbol == "CFFEX.IF2701":
                if ts < if_open_end:
                    delta_q = rng.choices([-1, 0, 1, 2], weights=[18, 42, 24, 16])[0]
                elif if_rev_start <= ts < if_rev_end:
                    mid = (if_rev_start + if_rev_end) // 2
                    delta_q = rng.choice((-2, -1, 0)) if ts < mid else rng.choice((0, 1, 2, 3))
                else:
                    delta_q = rng.choices([-2, -1, 0, 1, 2], weights=[12, 20, 38, 18, 12])[0]
            elif spec.symbol == "INE.sc2701":
                if sc_res_start <= ts < sc_res_end:
                    delta_q = rng.choices([-1, 0, 1, 2], weights=[8, 64, 22, 6])[0]
                else:
                    pull = -1 if cur_q > base_q + 80 else (1 if cur_q < base_q - 80 else 0)
                    delta_q = pull if (pull != 0 and rng.random() < 0.3) else rng.choices([-1, 0, 1], weights=[20, 60, 20])[0]
            else:  # GFEX.lc2701
                delta_q = rng.choices([-1, 0, 1], weights=[24, 52, 24])[0]

            cur_q = max(lower_q, min(upper_q, cur_q + delta_q))
            day_high_q = max(day_high_q, cur_q)
            day_low_q = min(day_low_q, cur_q)
            step_vol = rng.randint(1, 3) if thin_liq else rng.randint(1, 14)
            cum_vol += step_vol
            px_str = _from_grid(cur_q, tick_size)
            cum_amount += Decimal(px_str) * Decimal(step_vol) * mult_d
            oi = max(5000, oi + rng.choice((-2, -1, 0, 1, 2)))

            row: dict[str, Any] = {
                "symbol": spec.symbol,
                "source_timestamp_ns": ts,
                "source_sequence": seq_no,
                "received_at_ns": ts + 5_000_000,
                "open_price": open_px_str,
                "highest": _from_grid(day_high_q, tick_size),
                "lowest": _from_grid(day_low_q, tick_size),
                "average": px_str,
                "volume": cum_vol,
                "amount": decimal_text(cum_amount),
                "open_interest": oi,
                "upper_limit": upper_s,
                "lower_limit": lower_s,
                "pre_close": pre_close_s,
                "pre_settlement": pre_close_s,
            }
            _apply_book_from_last(
                row,
                last_grid=cur_q,
                tick_size=tick_size,
                lower_grid=lower_q,
                upper_grid=upper_q,
                depth_levels=spec.depth_levels,
                spread_ticks=spread_ticks,
                thin_liq=thin_liq,
                rng=rng,
            )
            ticks.append(row)
            seq_no += 1
            ts += step_ns

    return ticks


def _rebuild_minute_klines(
    symbol: str,
    ticks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Aggregate 1-minute (60s) OHLCV klines strictly from ticks."""
    buckets: dict[int, list[dict[str, Any]]] = {}
    for t in ticks:
        if t.get("last_price") is None:
            continue
        ts_ns = int(t["source_timestamp_ns"])
        bar_ns = (ts_ns // 60_000_000_000) * 60_000_000_000
        buckets.setdefault(bar_ns, []).append(t)

    klines: list[dict[str, Any]] = []
    prev_cum_vol = 0
    for idx, bar_ns in enumerate(sorted(buckets), start=1):
        rows = buckets[bar_ns]
        prices = [Decimal(str(r["last_price"])) for r in rows]
        last_vol = int(rows[-1].get("volume") or prev_cum_vol)
        bar_vol = max(0, last_vol - prev_cum_vol)
        prev_cum_vol = max(prev_cum_vol, last_vol)
        open_oi = rows[0].get("open_interest")
        close_oi = rows[-1].get("open_interest")
        klines.append({
            "symbol": symbol,
            "duration_seconds": 60,
            "datetime_ns": bar_ns,
            "kline_id": idx,
            "open": decimal_text(prices[0]),
            "high": decimal_text(max(prices)),
            "low": decimal_text(min(prices)),
            "close": decimal_text(prices[-1]),
            "volume": bar_vol,
            "open_oi": open_oi,
            "close_oi": close_oi,
        })
    return klines


def _build_historical_daily_klines(
    spec: AddedContractSpec,
    date_ns_list: list[int],
    rng: random.Random,
) -> list[dict[str, Any]]:
    """Generate deterministic 121 historical daily bars aligned to baseline date grid."""
    tick_size = spec.price_tick
    cur_q = _to_grid(decimal_text(spec.base_price), tick_size)
    rows: list[dict[str, Any]] = []
    # Walk backward or forward ending near base_price
    deltas = [rng.choice((-12, -6, 0, 6, 12)) for _ in date_ns_list]
    start_q = max(10, cur_q - sum(deltas[:-1]))
    q = start_q
    for idx, dt_ns in enumerate(date_ns_list, start=1):
        o_q = q
        step_d = deltas[idx - 1]
        c_q = max(10, o_q + step_d) if idx < len(date_ns_list) else cur_q
        h_q = max(o_q, c_q) + rng.randint(4, 18)
        l_q = max(5, min(o_q, c_q) - rng.randint(4, 18))
        rows.append({
            "symbol": spec.symbol,
            "duration_seconds": 86400,
            "datetime_ns": dt_ns,
            "kline_id": 1000 + idx,
            "open": _from_grid(o_q, tick_size),
            "high": _from_grid(h_q, tick_size),
            "low": _from_grid(l_q, tick_size),
            "close": _from_grid(c_q, tick_size),
            "volume": rng.randint(15000, 95000),
            "open_oi": 40000,
            "close_oi": 40500,
        })
        q = c_q
    return rows


def generate_fullmarket_synthetic(
    *,
    parent_db: Path = DEFAULT_PARENT_DB,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Generate full-day 10-contract 6-exchange synthetic fixture, recipe, segments & manifest."""
    parent_db = parent_db.resolve()
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    parent_sha256 = compute_sha256(parent_db)

    base_insts, base_sessions, base_ticks_by_sym, base_daily_klines, daily_dates = _load_recorded_baseline(parent_db)
    ref_daily_dates = sorted(next(iter(daily_dates.values())))

    rng = random.Random(seed)
    all_instruments: list[dict[str, Any]] = list(base_insts)
    all_sessions: list[dict[str, Any]] = list(base_sessions)
    all_ticks: list[dict[str, Any]] = []
    all_klines: list[dict[str, Any]] = list(base_daily_klines)

    # 1. Process 6 recorded baseline contracts with localized overlays
    for inst in base_insts:
        sym = inst["symbol"]
        sym_ticks = _overlay_recorded_symbol(sym, base_ticks_by_sym[sym], inst, rng)
        all_ticks.extend(sym_ticks)
        all_klines.extend(_rebuild_minute_klines(sym, sym_ticks))

    # 2. Generate 4 newly added contracts using verified official rules
    for spec in ADDED_CONTRACTS:
        lower_d = _align_tick(spec.base_price * (Decimal("1") - spec.limit_pct), spec.price_tick)
        upper_d = _align_tick(spec.base_price * (Decimal("1") + spec.limit_pct), spec.price_tick)
        inst_row = {
            "symbol": spec.symbol,
            "trading_day": TRADING_DAY,
            "exchange_id": spec.exchange_id,
            "instrument_id": spec.instrument_id,
            "price_tick": decimal_text(spec.price_tick),
            "volume_multiple": spec.volume_multiple,
            "upper_limit": decimal_text(upper_d),
            "lower_limit": decimal_text(lower_d),
            "pre_close": decimal_text(spec.base_price),
            "pre_settlement": decimal_text(spec.base_price),
            "expire_datetime_ns": _expire_ns(spec.expire_date),
        }
        all_instruments.append(inst_row)
        sym_sessions = build_sessions_from_trading_time(
            spec.symbol,
            TRADING_DAY,
            _session_windows_for_added(spec),
            night_date=NIGHT_DATE,
        )
        all_sessions.extend(sym_sessions)
        sym_ticks = _generate_added_contract_ticks(spec, sym_sessions, rng)
        all_ticks.extend(sym_ticks)
        all_klines.extend(_rebuild_minute_klines(spec.symbol, sym_ticks))
        all_klines.extend(_build_historical_daily_klines(spec, ref_daily_dates, rng))

    # 3. Build recipe.json first so its SHA-256 can be recorded into manifest/metadata
    segments_cfg = _segment_specs()
    recipe = {
        "schema_version": "ONLINE_TRADER_SYNTHETIC_RECIPE/1",
        "dataset_id": DATASET_ID,
        "trading_day": TRADING_DAY,
        "night_date": NIGHT_DATE,
        "generation_seed": seed,
        "parent_dataset": {
            "dataset_id": "ot-market-2026-11-25-6contracts-recorded",
            "database_path": "qa/fixtures/market/recorded/2026-11-25/market_fixture.sqlite3",
            "database_sha256": parent_sha256,
        },
        "added_contract_specs": [
            {
                "symbol": s.symbol,
                "exchange_id": s.exchange_id,
                "instrument_id": s.instrument_id,
                "price_tick": decimal_text(s.price_tick),
                "volume_multiple": s.volume_multiple,
                "base_price": decimal_text(s.base_price),
                "limit_pct": decimal_text(s.limit_pct),
                "depth_levels": s.depth_levels,
                "has_night": s.has_night,
                "night_end": s.night_end,
                "cadence_ms": s.cadence_ms,
                "expire_date": s.expire_date,
                "spec_source": s.spec_source,
            }
            for s in ADDED_CONTRACTS
        ],
        "segments": segments_cfg,
    }
    recipe_path = output_dir / "recipe.json"
    recipe_path.write_text(json.dumps(recipe, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    recipe_sha256 = compute_sha256(recipe_path)

    # 4. Write SQLite & manifest via canonical builder
    db_path = output_dir / "market_fixture.sqlite3"
    manifest_path = output_dir / "manifest.json"
    metadata = {
        "schema_version": SCHEMA_VERSION,
        "dataset_id": DATASET_ID,
        "trading_day": TRADING_DAY,
        "night_date": NIGHT_DATE,
        "coverage_scope": "FULL_TRADING_DAY",
        "parent_dataset_id": "ot-market-2026-11-25-6contracts-recorded",
        "parent_database_sha256": parent_sha256,
        "generation_seed": seed,
        "recipe_sha256": recipe_sha256,
        "segments_file": "segments.json",
        "source": {
            "provider": "OnlineTrader Synthetic Full-Market Generator (offline)",
            "method": "generate_fullmarket_synthetic",
            "seed": seed,
            "parent_database_sha256": parent_sha256,
            "recipe_sha256": recipe_sha256,
        },
        "time_semantics": {
            "source_timestamp_ns": "UTC epoch nanoseconds",
            "received_at_ns": "Simulated or recorded UTC epoch nanoseconds",
            "tie_break_order": "(source_timestamp_ns, source_sequence, symbol, input_order)",
        },
        "known_gaps": [
            "Channel impairments (drop/delay/duplicate/reorder) are excluded from market truth and injected via MarketChannel.",
        ],
        "license_notice": "QA-only full-day synthetic market fixture; contains zero user credentials, orders, or live accounts.",
    }
    manifest = write_market_fixture(
        db_path=db_path,
        manifest_path=manifest_path,
        dataset_id=DATASET_ID,
        trading_day=TRADING_DAY,
        instruments=all_instruments,
        sessions=all_sessions,
        raw_ticks=all_ticks,
        raw_klines=all_klines,
        metadata=metadata,
    )
    # Append lineage fields to manifest.json without altering validation compatibility
    manifest["parent_dataset_id"] = "ot-market-2026-11-25-6contracts-recorded"
    manifest["parent_database_sha256"] = parent_sha256
    manifest["generation_seed"] = seed
    manifest["recipe_sha256"] = recipe_sha256
    manifest["segments_file"] = "segments.json"
    manifest["contract_spec_sources"] = {s.symbol: s.spec_source for s in ADDED_CONTRACTS}
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 5. Compute verified segment metrics and write segments.json
    segments_out = _compute_segment_metrics(db_path, all_instruments, segments_cfg)
    segments_path = output_dir / "segments.json"
    segments_path.write_text(
        json.dumps(
            {
                "schema_version": "ONLINE_TRADER_MARKET_SEGMENTS/1",
                "dataset_id": DATASET_ID,
                "database_sha256": manifest["database_sha256"],
                "segments": segments_out,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    check = verify_fixture(db_path, manifest_path=manifest_path)
    if not check["ok"]:
        raise RuntimeError(f"Synthetic fixture failed base validation: {check['errors']}")
    return {
        "db_path": str(db_path),
        "manifest_path": str(manifest_path),
        "recipe_path": str(recipe_path),
        "segments_path": str(segments_path),
        "table_counts": manifest["table_counts"],
        "database_sha256": manifest["database_sha256"],
    }


def _compute_segment_metrics(
    db_path: Path,
    instruments: list[dict[str, Any]],
    segments_cfg: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    tick_by_sym = {i["symbol"]: Decimal(i["price_tick"]) for i in instruments}
    upper_by_sym = {i["symbol"]: Decimal(i["upper_limit"]) for i in instruments if i.get("upper_limit")}
    lower_by_sym = {i["symbol"]: Decimal(i["lower_limit"]) for i in instruments if i.get("lower_limit")}
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    enriched: list[dict[str, Any]] = []
    try:
        for seg in segments_cfg:
            sym = seg["symbol"]
            s_ns = _iso_cst_to_ns(seg["start_cst"])
            e_ns = _iso_cst_to_ns(seg["end_cst"])
            rows = conn.execute(
                "SELECT source_timestamp_ns, last_price, bid_price1, ask_price1, bid_volume1, ask_volume1 "
                "FROM market_ticks WHERE symbol = ? AND source_timestamp_ns >= ? AND source_timestamp_ns <= ? "
                "ORDER BY source_timestamp_ns ASC, sequence ASC",
                (sym, s_ns, e_ns),
            ).fetchall()
            tick_size = tick_by_sym[sym]
            prices = [Decimal(r[1]) for r in rows if r[1] is not None]
            spreads: list[int] = []
            max_step_ticks = 0
            for idx in range(1, len(prices)):
                max_step_ticks = max(max_step_ticks, int(abs(prices[idx] - prices[idx - 1]) / tick_size))
            one_sided_up = 0
            one_sided_down = 0
            for _, lp, b1, a1, _, _ in rows:
                if b1 is not None and a1 is not None:
                    spreads.append(int((Decimal(a1) - Decimal(b1)) / tick_size))
                elif b1 is not None and a1 is None and lp == decimal_text(upper_by_sym.get(sym, Decimal("0"))):
                    one_sided_up += 1
                elif a1 is not None and b1 is None and lp == decimal_text(lower_by_sym.get(sym, Decimal("0"))):
                    one_sided_down += 1

            entry = dict(seg)
            pre_close_s = next((i["pre_close"] for i in instruments if i["symbol"] == sym), None)
            gap_from_pre_close = (
                int((prices[0] - Decimal(pre_close_s)) / tick_size)
                if (prices and pre_close_s)
                else 0
            )
            entry.update({
                "start_utc": ns_to_utc_iso(s_ns),
                "end_utc": ns_to_utc_iso(e_ns),
                "tick_count": len(rows),
                "non_null_price_count": len(prices),
                "first_price": decimal_text(prices[0]) if prices else None,
                "last_price": decimal_text(prices[-1]) if prices else None,
                "min_price": decimal_text(min(prices)) if prices else None,
                "max_price": decimal_text(max(prices)) if prices else None,
                "range_ticks": int((max(prices) - min(prices)) / tick_size) if prices else 0,
                "gap_from_pre_close_ticks": gap_from_pre_close,
                "max_step_ticks": max_step_ticks,
                "max_spread_ticks": max(spreads) if spreads else 0,
                "one_sided_limit_up_ticks": one_sided_up,
                "one_sided_limit_down_ticks": one_sided_down,
            })
            enriched.append(entry)
    finally:
        conn.close()
    return enriched


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate full-day 10-contract synthetic market fixture.")
    parser.add_argument("--parent-db", type=Path, default=DEFAULT_PARENT_DB)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args(argv)
    res = generate_fullmarket_synthetic(
        parent_db=args.parent_db,
        output_dir=args.output_dir,
        seed=args.seed,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
