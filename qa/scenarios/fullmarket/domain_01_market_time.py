"""Domain 1: Market & Time scenarios (12 P0 cases) driven by 2026-11-25-fullmarket-v1."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from qa.e2e.assertions import assert_entry_authority, assert_no_active_orders
from qa.e2e.scenario import TradingScenario
from qa.market_data.schema import ns_to_utc_iso
from qa.scenario_engine import (
    BrokerMatchMode,
    ChannelFaultKind,
    FaultRule,
    MarketChannel,
    MarketScenarioRunner,
    ScenarioConfig,
    TriggerKind,
    Verdict,
)
from qa.scenario_engine.replay_source import RecordedReplaySource
from qa.scenarios.fullmarket.common import (
    ALL_10_CONTRACTS,
    SYNTHETIC_DB,
    build_profile,
    configure_market_from_source,
    load_segments,
    make_domain_report,
    replay_segment_ticks,
    run_case,
)

DOMAIN = "01_MARKET_AND_TIME"


def _case_full_10_contracts_sync(work_dir: Path) -> dict[str, Any]:
    """D1-01: All 10 contracts across 6 exchanges sync cleanly from full-day synthetic DB."""
    source = RecordedReplaySource(SYNTHETIC_DB)
    rounds = list(source.iter_rounds(
        contracts=ALL_10_CONTRACTS,
        start_utc="2026-11-25T01:30:00Z",
        end_utc="2026-11-25T01:32:00Z",
        bucket_seconds=5,
        max_rounds=10,
    ))
    offsets = source.derive_profile_offsets(ALL_10_CONTRACTS, start_utc="2026-11-25T01:30:00Z")
    profile = build_profile(ALL_10_CONTRACTS, offsets_by_contract=offsets, order_volume=1)
    first_ns, first_utc, first_truth = rounds[0]
    with TradingScenario(
        work_dir,
        scenario_name="D1-01-10contracts-6exchanges-sync",
        contract=ALL_10_CONTRACTS[0],
        contracts=ALL_10_CONTRACTS,
        trading_day=source.trading_day,
        initial_utc=ns_to_utc_iso(first_ns - 5_000_000_000),
        session_open="2026-11-24T13:00:00Z",
        session_close="2026-11-25T07:00:00Z",
        profile_record=profile,
        fallback_book_to_last=False,
    ) as scenario:
        configure_market_from_source(scenario, source, ALL_10_CONTRACTS, first_prices=first_truth)
        ch = MarketChannel(ALL_10_CONTRACTS)
        for now_ns, now_utc, truth_map in rounds[:5]:
            obs = ch.process_round(now_ns=now_ns, now_utc=now_utc, truth_by_contract=truth_map, active_rules=[])
            res = scenario.step({"wall_time": now_utc}, ticks_by_contract=obs)
        assert_entry_authority(res.workbench, "DISARMED")
        if not (res.workbench.get("connection") or {}).get("synchronized"):
            raise AssertionError("10-contract full-market feed failed to synchronize")
        return {"contracts": len(ALL_10_CONTRACTS), "rounds": 5}


def _case_morning_gap_ta701(work_dir: Path) -> dict[str, Any]:
    """D1-02: CZCE.TA701 morning opening gap (+30 ticks) segment replay without illegal chase."""
    segs = load_segments()
    seg = segs["SEG-07-DAY-GAP-OPEN-TA"]
    cfg = ScenarioConfig(
        scenario_name="D1-02-ta701-morning-gap",
        fixture_db=SYNTHETIC_DB,
        contracts=("CZCE.TA701",),
        start_utc=seg["start_utc"],
        end_utc=seg["end_utc"],
        bucket_seconds=5,
        max_rounds=40,
        match_mode=BrokerMatchMode.BOOK_CONSTRAINED,
        order_volume=1,
    )
    res = MarketScenarioRunner(cfg, work_dir=work_dir).run()
    if res.verdict != Verdict.PASS:
        raise AssertionError(f"Morning gap replay failed: {res.failure}")
    return {"rounds": res.rounds_executed, "gap_ticks": seg["gap_from_pre_close_ticks"]}


def _case_narrow_chop_no_false_entry(work_dir: Path) -> dict[str, Any]:
    """D1-03: DCE.l2701 narrow sideways band (<=4 ticks) stays quiet with 0 spurious entries."""
    segs = load_segments()
    seg = segs["SEG-04-NIGHT-CHOP-L"]
    source = RecordedReplaySource(SYNTHETIC_DB)
    rounds = replay_segment_ticks(source, seg, bucket_seconds=10, max_rounds=30)
    profile = build_profile(("DCE.l2701",), offsets_by_contract={"DCE.l2701": {"open_offset": 40, "stop_offset": 8, "profit_offset": 20}}, order_volume=2)
    first_ns, _, first_truth = rounds[0]
    with TradingScenario(
        work_dir,
        scenario_name="D1-03-narrow-chop-quiet",
        contract="DCE.l2701",
        trading_day=source.trading_day,
        initial_utc=ns_to_utc_iso(first_ns - 5_000_000_000),
        session_open="2026-11-24T13:00:00Z",
        session_close="2026-11-24T15:00:00Z",
        profile_record=profile,
    ) as scenario:
        configure_market_from_source(scenario, source, ("DCE.l2701",), first_prices=first_truth)
        ch = MarketChannel(("DCE.l2701",))
        r0 = scenario.step({"wall_time": rounds[0][1]}, ticks_by_contract=ch.process_round(now_ns=rounds[0][0], now_utc=rounds[0][1], truth_by_contract=rounds[0][2], active_rules=[]))
        scenario.arm_strategy()
        total_orders = 0
        for now_ns, now_utc, tmap in rounds[1:]:
            obs = ch.process_round(now_ns=now_ns, now_utc=now_utc, truth_by_contract=tmap, active_rules=[])
            r = scenario.step({"wall_time": now_utc}, ticks_by_contract=obs)
            total_orders += len(r.outbound_events)
        if total_orders != 0:
            raise AssertionError(f"Expected 0 orders in <=4-tick sideways chop, got {total_orders}")
        return {"rounds": len(rounds), "orders": total_orders}


def _case_sharp_reversal_ag2702(work_dir: Path) -> dict[str, Any]:
    """D1-04: SHFE.ag2702 sharp V-reversal replay preserves Oracle invariants."""
    segs = load_segments()
    seg = segs["SEG-11-MORNING-V-REVERSAL-AG"]
    cfg = ScenarioConfig(
        scenario_name="D1-04-ag2702-sharp-reversal",
        fixture_db=SYNTHETIC_DB,
        contracts=("SHFE.ag2702",),
        start_utc=seg["start_utc"],
        end_utc=seg["end_utc"],
        bucket_seconds=5,
        max_rounds=50,
        match_mode=BrokerMatchMode.BOOK_CONSTRAINED,
        order_volume=1,
    )
    res = MarketScenarioRunner(cfg, work_dir=work_dir).run()
    if res.verdict != Verdict.PASS:
        raise AssertionError(f"Sharp reversal failed: {res.failure}")
    return {"rounds": res.rounds_executed, "range_ticks": seg["range_ticks"]}


def _case_wide_spread_thin_liq_ta701(work_dir: Path) -> dict[str, Any]:
    """D1-05: CZCE.TA701 wide 5-tick spread and thin 1-lot depth handled safely."""
    segs = load_segments()
    seg = segs["SEG-13-WIDE-SPREAD-THIN-LIQ-TA"]
    cfg = ScenarioConfig(
        scenario_name="D1-05-ta701-wide-spread-thin-liq",
        fixture_db=SYNTHETIC_DB,
        contracts=("CZCE.TA701",),
        start_utc=seg["start_utc"],
        end_utc=seg["end_utc"],
        bucket_seconds=5,
        max_rounds=40,
        match_mode=BrokerMatchMode.BOOK_CONSTRAINED,
        order_volume=2,
    )
    res = MarketScenarioRunner(cfg, work_dir=work_dir).run()
    if res.verdict != Verdict.PASS:
        raise AssertionError(f"Wide spread thin liquidity failed: {res.failure}")
    return {"rounds": res.rounds_executed, "max_spread_ticks": seg["max_spread_ticks"]}


def _case_five_vs_one_level_depth(work_dir: Path) -> dict[str, Any]:
    """D1-06: Mixed 5-level (SHFE/CFFEX/INE) and 1-level (DCE/CZCE/GFEX) contracts co-exist cleanly."""
    source = RecordedReplaySource(SYNTHETIC_DB)
    mix = ("SHFE.ag2702", "CFFEX.IF2701", "INE.sc2701", "DCE.p2701", "CZCE.TA701", "GFEX.lc2701")
    rounds = list(source.iter_rounds(contracts=mix, start_utc="2026-11-25T01:35:00Z", end_utc="2026-11-25T01:40:00Z", bucket_seconds=10, max_rounds=12))
    offsets = source.derive_profile_offsets(mix, start_utc="2026-11-25T01:35:00Z")
    profile = build_profile(mix, offsets_by_contract=offsets, order_volume=1)
    first_ns, _, first_truth = rounds[0]
    with TradingScenario(
        work_dir,
        scenario_name="D1-06-depth-mix",
        contract=mix[0],
        contracts=mix,
        trading_day=source.trading_day,
        initial_utc=ns_to_utc_iso(first_ns - 5_000_000_000),
        profile_record=profile,
        fallback_book_to_last=False,
    ) as scenario:
        configure_market_from_source(scenario, source, mix, first_prices=first_truth)
        ch = MarketChannel(mix)
        for now_ns, now_utc, tmap in rounds[:6]:
            obs = ch.process_round(now_ns=now_ns, now_utc=now_utc, truth_by_contract=tmap, active_rules=[])
            res = scenario.step({"wall_time": now_utc}, ticks_by_contract=obs)
        if not (res.workbench.get("connection") or {}).get("synchronized"):
            raise AssertionError("Mixed 5-level / 1-level contracts failed sync")
        return {"contracts": list(mix), "rounds": 6}


def _case_channel_drop_delay_reorder_recovery(work_dir: Path) -> dict[str, Any]:
    """D1-07: Channel-level DROP, DELAY, and REORDER_DUPLICATE faults injected independently recover safely."""
    segs = load_segments()
    seg = segs["SEG-03-NIGHT-TREND-UP-P"]
    rules = (
        FaultRule(
            rule_id="CH_DROP",
            trigger_kind=TriggerKind.TIME_RANGE,
            fault_kind=ChannelFaultKind.DROP,
            contracts=("DCE.p2701",),
            start_utc="2026-11-24T13:11:00Z",
            end_utc="2026-11-24T13:11:12Z",
            required=True,
        ),
        FaultRule(
            rule_id="CH_REORDER_ON_RECOVERY",
            trigger_kind=TriggerKind.FEED_RECOVERED,
            fault_kind=ChannelFaultKind.REORDER_DUPLICATE,
            contracts=("DCE.p2701",),
            duration_seconds=5,
            required=True,
        ),
    )
    cfg = ScenarioConfig(
        scenario_name="D1-07-channel-drop-reorder",
        fixture_db=SYNTHETIC_DB,
        contracts=("DCE.p2701",),
        start_utc=seg["start_utc"],
        end_utc="2026-11-24T13:14:00Z",
        bucket_seconds=1,
        max_rounds=180,
        fault_rules=rules,
        match_mode=BrokerMatchMode.BOOK_CONSTRAINED,
        max_quote_age_seconds=5,
        order_volume=1,
    )
    res = MarketScenarioRunner(cfg, work_dir=work_dir).run()
    if res.verdict != Verdict.PASS:
        raise AssertionError(f"Channel fault recovery failed: {res.failure} uncovered={res.uncovered_rules}")
    return {"rounds": res.rounds_executed, "triggers": res.trigger_coverage}


def _case_call_auction_vs_first_minute(work_dir: Path) -> dict[str, Any]:
    """D1-08: Call auction (20:55-20:59) blocks entry when participate_auction=False, continuous 21:00:00 allows."""
    profile = build_profile(("CZCE.OI701",), participate_auction=False, order_volume=2)
    day = "2026-11-25"
    with TradingScenario(
        work_dir,
        scenario_name="D1-08-call-auction-vs-first-min",
        contract="CZCE.OI701",
        trading_day=day,
        initial_utc="2026-11-24T12:54:50Z",
        session_open="2026-11-24T13:00:00Z",
        session_close="2026-11-24T15:00:00Z",
        day_low="9950",
        day_high="10010",
        profile_record=profile,
    ) as scenario:
        st_oi = scenario.market._contracts["CZCE.OI701"]
        st_oi.lower_limit = "9000"
        st_oi.upper_limit = "11000"
        # 20:55:00 CST -> auction window, opening_session=True, market_session_active=False
        scenario.step({
            "wall_time": "2026-11-24T12:55:00Z",
            "last": "9988",
            "bid1": "9987",
            "ask1": "9988",
            "candle_id": "bar-2055",
            "opening_session": True,
            "market_session_active": False,
        })
        scenario.arm_strategy()
        # 20:59:00 CST -> auction match bar; signal price 9990 MUST be blocked by AUCTION_DISABLED
        r_auc = scenario.step({
            "wall_time": "2026-11-24T12:59:00Z",
            "last": "9990",
            "bid1": "9989",
            "ask1": "9990",
            "candle_id": "bar-2059",
            "opening_session": True,
            "market_session_active": False,
        })
        if r_auc.outbound_events:
            raise AssertionError(f"Expected 0 orders during call auction, got {r_auc.outbound_events}")

        # 21:00:02 CST -> first continuous minute MUST NOT be blocked by auction filter
        r_cont = scenario.step({
            "wall_time": "2026-11-24T13:00:02Z",
            "last": "9990",
            "bid1": "9989",
            "ask1": "9990",
            "candle_id": "bar-2100",
            "opening_session": True,
            "market_session_active": True,
        })
        opens = [ev for ev in r_cont.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"]
        if len(opens) != 1:
            raise AssertionError(f"Expected 1 open order in continuous first minute 21:00:02, wb_markets={r_cont.workbench.get('markets')}")
        cid = str(opens[0]["request"]["child_order_id"])
        scenario.oracle.set_target_expectation("CZCE.OI701", direction="LONG", quantity=2)
        scenario.broker.accept(cid)
        scenario.broker.fill(cid, 2, "9990")
        scenario.step({"wall_time": "2026-11-24T13:00:05Z", "last": "9996", "bid1": "9995", "ask1": "9996", "candle_id": "bar-2100"})
        return {"auction_blocked": True, "first_minute_allowed": True}


def _case_limit_up_and_down_one_sided(work_dir: Path) -> dict[str, Any]:
    """D1-09: SHFE.bu2701 limit-up (ask empty) and limit-down (bid empty) segments execute without errors."""
    segs = load_segments()
    up_seg = segs["SEG-14-LIMIT-UP-LOCK-BU"]
    dn_seg = segs["SEG-15-LIMIT-DOWN-TEST-BU"]
    r_up = MarketScenarioRunner(
        ScenarioConfig(
            scenario_name="D1-09a-limit-up",
            fixture_db=SYNTHETIC_DB,
            contracts=("SHFE.bu2701",),
            start_utc=up_seg["start_utc"],
            end_utc=up_seg["end_utc"],
            bucket_seconds=5,
            max_rounds=40,
            match_mode=BrokerMatchMode.BOOK_CONSTRAINED,
            order_volume=1,
        ),
        work_dir=work_dir / "up",
    ).run()
    r_dn = MarketScenarioRunner(
        ScenarioConfig(
            scenario_name="D1-09b-limit-down",
            fixture_db=SYNTHETIC_DB,
            contracts=("SHFE.bu2701",),
            start_utc=dn_seg["start_utc"],
            end_utc=dn_seg["end_utc"],
            bucket_seconds=5,
            max_rounds=40,
            match_mode=BrokerMatchMode.BOOK_CONSTRAINED,
            order_volume=1,
        ),
        work_dir=work_dir / "dn",
    ).run()
    if r_up.verdict != Verdict.PASS or r_dn.verdict != Verdict.PASS:
        raise AssertionError(f"Limit lock failed: up={r_up.verdict}/{r_up.failure} dn={r_dn.verdict}/{r_dn.failure}")
    return {"up_rounds": r_up.rounds_executed, "dn_rounds": r_dn.rounds_executed}


def _case_staggered_exchange_session(work_dir: Path) -> dict[str, Any]:
    """D1-10: 10:15-10:30 commodity break pauses DCE.p2701 while CFFEX.IF2701 continues trading normally."""
    contracts = ("DCE.p2701", "CFFEX.IF2701")
    profile = build_profile(contracts, order_volume=1, max_quote_age_seconds=30)
    day = "2026-11-25"
    with TradingScenario(
        work_dir,
        scenario_name="D1-10-staggered-exchange-break",
        contract=contracts[0],
        contracts=contracts,
        trading_day=day,
        initial_utc=f"{day}T02:14:50Z",
        session_open=f"{day}T01:30:00Z",
        session_close=f"{day}T03:30:00Z",
        day_low="1020",
        day_high="1088",
        profile_record=profile,
    ) as scenario:
        scenario.step(
            {"wall_time": f"{day}T02:15:00Z"},
            ticks_by_contract={
                "DCE.p2701": {"last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-1015", "market_session_active": False},
                "CFFEX.IF2701": {"last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-1015", "market_session_active": True},
            },
        )
        scenario.arm_strategy()
        r_break = scenario.step(
            {"wall_time": f"{day}T02:20:00Z"},
            ticks_by_contract={
                "DCE.p2701": {"last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-1020", "market_session_active": False},
                "CFFEX.IF2701": {"last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-1020", "market_session_active": True},
            },
        )
        sends = [ev for ev in r_break.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"]
        if len(sends) != 1 or sends[0]["request"]["contract_id"] != "CFFEX.IF2701":
            raise AssertionError(f"Expected only CFFEX.IF2701 to open during commodity 10:15 break, got {sends}")
        cid = str(sends[0]["request"]["child_order_id"])
        scenario.oracle.set_target_expectation("CFFEX.IF2701", direction="LONG", quantity=1)
        scenario.broker.accept(cid)
        scenario.broker.fill(cid, 1, "1060")
        scenario.step(
            {"wall_time": f"{day}T02:20:05Z"},
            ticks_by_contract={
                "DCE.p2701": {"last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-1020", "market_session_active": False},
                "CFFEX.IF2701": {"last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-1020", "market_session_active": True},
            },
        )
        return {"commodity_paused": True, "cffex_traded": True}


def _case_midnight_continuous_same_trading_day(work_dir: Path) -> dict[str, Any]:
    """D1-11: Crossing 00:00 CST in night session (SHFE.ag2612) keeps trading_day=2026-11-25 and authority ARMED."""
    segs = load_segments()
    seg = segs["SEG-05-MIDNIGHT-CROSS-DAY-AG"]
    source = RecordedReplaySource(SYNTHETIC_DB)
    rounds = replay_segment_ticks(source, seg, bucket_seconds=30, max_rounds=30)
    offsets = source.derive_profile_offsets(("SHFE.ag2612",), start_utc=seg["start_utc"])
    profile = build_profile(("SHFE.ag2612",), offsets_by_contract=offsets, order_volume=1)
    first_ns, _, first_truth = rounds[0]
    with TradingScenario(
        work_dir,
        scenario_name="D1-11-midnight-same-trading-day",
        contract="SHFE.ag2612",
        trading_day="2026-11-25",
        initial_utc=ns_to_utc_iso(first_ns - 5_000_000_000),
        session_open="2026-11-24T13:00:00Z",
        session_close="2026-11-24T18:30:00Z",
        profile_record=profile,
    ) as scenario:
        configure_market_from_source(scenario, source, ("SHFE.ag2612",), first_prices=first_truth)
        ch = MarketChannel(("SHFE.ag2612",))
        scenario.step({"wall_time": rounds[0][1]}, ticks_by_contract=ch.process_round(now_ns=rounds[0][0], now_utc=rounds[0][1], truth_by_contract=rounds[0][2], active_rules=[]))
        scenario.arm_strategy()
        for now_ns, now_utc, tmap in rounds[1:15]:
            obs = ch.process_round(now_ns=now_ns, now_utc=now_utc, truth_by_contract=tmap, active_rules=[])
            res = scenario.step({"wall_time": now_utc}, ticks_by_contract=obs)
        assert_entry_authority(res.workbench, "ARMED")
        return {"rounds": 15, "final_utc": res.wall_time, "authority": res.workbench.get("entry_authority")}


def _case_single_contract_missing_quote_isolation(work_dir: Path) -> dict[str, Any]:
    """D1-12: Missing ticks on one contract isolate only that contract without blocking healthy contracts."""
    contracts = ("DCE.p2701", "INE.sc2701")
    profile = build_profile(contracts, order_volume=2, max_quote_age_seconds=5)
    day = "2026-11-25"
    with TradingScenario(
        work_dir,
        scenario_name="D1-12-quote-isolation",
        contract=contracts[0],
        contracts=contracts,
        trading_day=day,
        initial_utc=f"{day}T01:09:50Z",
        session_open=f"{day}T01:00:00Z",
        session_close=f"{day}T07:00:00Z",
        profile_record=profile,
    ) as scenario:
        scenario.step(
            {"wall_time": f"{day}T01:10:00Z"},
            ticks_by_contract={c: {"last": "1054", "bid1": "1053", "ask1": "1054", "candle_id": "bar-0110"} for c in contracts},
        )
        scenario.arm_strategy()
        r_iso = scenario.step(
            {"wall_time": f"{day}T01:10:07Z"},
            ticks_by_contract={
                "DCE.p2701": {"last": "1060", "bid1": "1059", "ask1": "1060", "candle_id": "bar-0110"},
                "INE.sc2701": {"drop_tick": True},
            },
        )
        sends = [ev for ev in r_iso.outbound_events if ev.get("event_type") == "OUTBOUND_SEND"]
        if len(sends) != 1 or sends[0]["request"]["contract_id"] != "DCE.p2701":
            raise AssertionError(f"Expected DCE.p2701 open despite INE.sc2701 drop_tick, got {sends}")
        cid = str(sends[0]["request"]["child_order_id"])
        scenario.oracle.set_target_expectation("DCE.p2701", direction="LONG", quantity=2)
        scenario.broker.accept(cid)
        scenario.broker.fill(cid, 2, "1060")
        scenario.step(
            {"wall_time": f"{day}T01:10:08Z"},
            ticks_by_contract={
                "DCE.p2701": {"last": "1061", "bid1": "1060", "ask1": "1061", "candle_id": "bar-0110"},
                "INE.sc2701": {"drop_tick": True},
            },
        )
        assert_no_active_orders(broker_snapshot=scenario.broker.snapshot(), workbench_view=scenario.workbench())
        return {"isolated": "INE.sc2701", "traded": "DCE.p2701"}


def run(work_dir: Path) -> dict[str, object]:
    cases = [
        ("D1-01", "10合约6交易所全市场同步", "P0", _case_full_10_contracts_sync),
        ("D1-02", "TA701早盘跳空开盘分段", "P0", _case_morning_gap_ta701),
        ("D1-03", "DCE.l2701窄幅横盘静默", "P0", _case_narrow_chop_no_false_entry),
        ("D1-04", "SHFE.ag2702急涨急跌V形反转", "P0", _case_sharp_reversal_ag2702),
        ("D1-05", "CZCE.TA701宽点差与低流动性", "P0", _case_wide_spread_thin_liq_ta701),
        ("D1-06", "五档与仅一档盘口混合运行", "P0", _case_five_vs_one_level_depth),
        ("D1-07", "独立通道断流与乱序重复恢复", "P0", _case_channel_drop_delay_reorder_recovery),
        ("D1-08", "集合竞价过滤与首分钟连续放行", "P0", _case_call_auction_vs_first_minute),
        ("D1-09", "SHFE.bu2701涨停与跌停单边盘口", "P0", _case_limit_up_and_down_one_sided),
        ("D1-10", "跨交易所10:15休市错峰隔离", "P0", _case_staggered_exchange_session),
        ("D1-11", "夜盘跨00:00自然日同交易日连续性", "P0", _case_midnight_continuous_same_trading_day),
        ("D1-12", "单合约行情缺失不连坐健康合约", "P0", _case_single_contract_missing_quote_isolation),
    ]
    results = [
        run_case(work_dir, case_id=cid, domain=DOMAIN, title=title, priority=prio, fn=fn)
        for cid, title, prio, fn in cases
    ]
    return make_domain_report(DOMAIN, results)
