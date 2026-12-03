"""Deterministic offline performance baseline harness for OnlineTrader (S04).

Measures core Standalone Runtime hot-path latencies, memory deltas, and queue
backlogs across symbol scales (1, 11, 32, 64) and market scenarios without
connecting to any broker or modifying production runtime state.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import random
import sys
import tempfile
import time
import tracemalloc
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / 'src'
for _entry in (str(ROOT), str(SRC_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from online_trader.build_identity import read_build_identity
from online_trader.configuration.dsv import DsvProfile, MAX_SYMBOLS
from online_trader.dsv_runtime.order_risk import order_risk
from online_trader.dsv_runtime.target_execution import close_budget, contract_pending_summary
from online_trader.dsv_storage.journal import Journal

SCHEMA_VERSION = 'ONLINE_TRADER_PERF_BASELINE/1'
DEFAULT_SCALES: tuple[int, ...] = (1, 11, 32, 64)
DEFAULT_SCENARIOS: tuple[str, ...] = (
    'steady',
    'volatile',
    'dense_fills',
    'market_gap',
    'reconnect_sync',
    'long_run',
)
_EXCHANGE_PRODUCTS: tuple[tuple[str, str, str, Decimal], ...] = (
    ('SHFE', 'ag', '2702', Decimal('1')),
    ('SHFE', 'cu', '2701', Decimal('10')),
    ('SHFE', 'rb', '2701', Decimal('1')),
    ('SHFE', 'au', '2702', Decimal('0.02')),
    ('SHFE', 'bu', '2701', Decimal('1')),
    ('DCE', 'p', '2701', Decimal('2')),
    ('DCE', 'm', '2701', Decimal('1')),
    ('DCE', 'l', '2701', Decimal('1')),
    ('DCE', 'i', '2701', Decimal('0.5')),
    ('CZCE', 'OI', '701', Decimal('1')),
    ('CZCE', 'MA', '701', Decimal('1')),
    ('CZCE', 'SR', '701', Decimal('1')),
    ('CFFEX', 'IF', '2703', Decimal('0.2')),
    ('INE', 'sc', '2701', Decimal('0.1')),
    ('GFEX', 'lc', '2701', Decimal('50')),
)


@dataclass(frozen=True)
class LatencySummary:
    count: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            'count': self.count,
            'p50_ms': self.p50_ms,
            'p95_ms': self.p95_ms,
            'p99_ms': self.p99_ms,
            'max_ms': self.max_ms,
        }


def summarize_samples(samples_ms: list[float]) -> LatencySummary:
    if not samples_ms:
        return LatencySummary(0, 0.0, 0.0, 0.0, 0.0)
    ordered = sorted(samples_ms)
    n = len(ordered)

    def pct(p: float) -> float:
        idx = min(n - 1, max(0, int(math.ceil(p * n)) - 1))
        return round(ordered[idx], 4)

    return LatencySummary(
        count=n,
        p50_ms=pct(0.50),
        p95_ms=pct(0.95),
        p99_ms=pct(0.99),
        max_ms=round(ordered[-1], 4),
    )


def build_synthetic_contracts(count: int) -> list[str]:
    if not 1 <= count <= MAX_SYMBOLS:
        raise ValueError(f'Contract count must be between 1 and {MAX_SYMBOLS}')
    contracts: list[str] = []
    seen: set[str] = set()
    month_offset = 0
    while len(contracts) < count:
        for exchange, product, base_ym, _ in _EXCHANGE_PRODUCTS:
            if len(contracts) >= count:
                break
            if month_offset == 0:
                ym = base_ym
            else:
                year_prefix = base_ym[:-2]
                month = ((int(base_ym[-2:]) - 1 + month_offset) % 12) + 1
                ym = f'{year_prefix}{month:02d}'
            code = f'{exchange}.{product}{ym}'
            if code not in seen:
                seen.add(code)
                contracts.append(code)
        month_offset += 1
    return contracts


def build_synthetic_profile(contracts: list[str]) -> DsvProfile:
    symbols = [
        {
            'name': f'合约{index + 1}',
            'code': code,
            'open_offset': 20,
            'stop_offset': 10,
            'profit_offset': 30,
            'order_volume': 1,
            'half_close_ratio': 0.5,
            'hysteresis_points': 0,
        }
        for index, code in enumerate(contracts)
    ]
    return DsvProfile.from_settings({
        'trade': {
            'max_volume': 30,
            'max_risk_ratio': 0.85,
            'max_daily_orders': 200,
            'max_net_loss_stops': 2,
            'close_before_seconds': 20,
            'trailing_activate_ratio': 0.8,
            'trailing_pullback_ratio': 0.1,
            'stop_day_on_trailing': True,
            'protect_80_enabled': True,
            'protect_80_ratio': 0.8,
            'protect_keep_ratio': 0.5,
            'protect_stop_day': True,
            'entry_slip_abort': True,
            'entry_slip_abort_ratio': 0.4,
            'entry_slip_abort_stop_day': False,
            'half_close_enabled': False,
            'cont_stop_day_stop': True,
            'continuation_entry': True,
            'continuation_ignore_no_open': False,
            'no_chase_after_act': True,
            'manual_close_day_stop': False,
            'tick_diag': False,
            'risk_per_trade_ratio': 0.002,
            'stale_force_close_seconds': 180,
            'stale_close_day_stop': False,
            'aggressive_mode': False,
            'passive_entry_first': False,
            'auto_start_on_launch': False,
            'chase_slip_ratio': 0.05,
            'chase_base_now': False,
            'min_one_lot_fallback': True,
            'stop_cooldown_enabled': False,
            'stop_cooldown_minutes': 5,
            'require_trigger_update': False,
            'max_symbols_enabled': False,
            'max_symbols_on': 4,
            'rollover_stop_enabled': True,
            'live_protect': False,
            'live_max_lots': 2,
            'live_daily_loss_limit': 5000,
            'live_first_one_lot': False,
            'half_close_ratio': 0.5,
            'manual_tp_drop_ratio': 0.1,
            'month_stop_days': 4,
            'night_session_close': '23:00',
            'holidays': [],
            'entry_slip_ratio': 0.03,
            'chase_window_minutes': 1,
            'no_chase_tolerance': 1,
            'no_open_before_close_minutes': 10,
            'no_open_after_open': False,
            'no_open_after_open_minutes': 5,
            'open_jump_block_ratio': 0.8,
            'hysteresis_points': 0,
            'half_stage2': False,
            'half_stage2_trigger_ratio': 0.6,
            'half_breakeven': False,
            'total_margin_cap': 0.7,
            'position_sync_seconds': 2,
            'participate_auction': False,
            'close_price_mode': '对手价',
            'cancel_on_stop': True,
            'margin_rate_alert_threshold': 0.005,
            'max_quote_age_seconds': 0,
            'min_days_to_expiry': 5,
            'limit_fallback_ratio': 0.01,
            'open_gap_max_ratio': 0.2,
            'entry_confirm_timeout': 60,
            'risk_reference_equity': 1000000,
        },
        'auto_offset': {'formula': 'minrange', 'ceiling': 0.5, 'floor': 0.4, 'coef': {}},
        'schedule': {'enabled': True, 'night_start_time': '20:55', 'day_start_time': '08:55', 'catch_up_minutes': 60},
        'symbols': symbols,
    })


def run_cell(
    *,
    symbol_count: int,
    scenario: str,
    rounds: int,
    seed: int,
) -> dict[str, Any]:
    """Run one deterministic offline matrix cell and collect S04 baseline metrics."""
    rng = random.Random(seed ^ (symbol_count * 1009) ^ sum(ord(ch) for ch in scenario))
    contracts = build_synthetic_contracts(symbol_count)
    profile = build_synthetic_profile(contracts)
    trading_day = '2026-12-03'
    base_dt = datetime(2026, 12, 3, 9, 30, 0, tzinfo=timezone(timedelta(hours=8)))

    sdk_wait_samples: list[float] = []
    owner_local_samples: list[float] = []
    journal_commit_samples: list[float] = []
    projection_samples: list[float] = []
    ipc_queue: deque[dict[str, Any]] = deque(maxlen=1024)
    diag_queue: deque[dict[str, Any]] = deque(maxlen=4096)
    ipc_backlog_max = 0
    diag_backlog_max = 0

    orders_per_contract = 3 if scenario == 'dense_fills' else 1
    synthetic_orders: list[dict[str, Any]] = []
    for idx, code in enumerate(contracts):
        for seq in range(orders_per_contract):
            synthetic_orders.append({
                'child_order_id': f'perf-{idx}-{seq}',
                'contract_id': code,
                'effect': 'REDUCE' if seq % 2 else 'OPEN',
                'direction': 'SELL' if seq % 2 else 'BUY',
                'native_offset': 'CLOSETODAY' if code.startswith(('SHFE.', 'INE.')) else 'CLOSE',
                'original_qty': 2,
                'filled_qty': 1 if scenario == 'dense_fills' else 0,
                'reported_fill_qty': 1 if scenario == 'dense_fills' else 0,
                'send_state': 'NATIVE_SEEN',
                'broker_state': 'ALIVE',
                'terminal_confirmed': False,
                'native_id': f'native-{idx}-{seq}',
                'native_trading_day': trading_day,
            })

    tracemalloc.start()
    mem_before, _ = tracemalloc.get_traced_memory()
    with tempfile.TemporaryDirectory(prefix='ot-perf-') as tmp_dir:
        journal = Journal(
            Path(tmp_dir) / 'perf-journal.sqlite3',
            {'provider': 'OFFLINE_PERF', 'trading_day': trading_day, 'profile_hash': profile.content_hash},
            {'round': 0, 'scenario': scenario, 'symbols': symbol_count},
        )
        try:
            for round_idx in range(rounds):
                t_sdk_start = time.perf_counter()
                # Deterministic zero-sleep synthetic SDK frame preparation.
                volatility = 5 if scenario == 'volatile' else 1
                gap_active = scenario == 'market_gap' and (round_idx % 10 in (3, 4))
                reconnect_frame = scenario == 'reconnect_sync' and (round_idx % 15 == 0)
                markets = []
                for idx, code in enumerate(contracts):
                    base_price = 5000 + idx * 10 + rng.randint(-volatility, volatility)
                    markets.append({
                        'contract_id': code,
                        'position_known': not reconnect_frame,
                        'long_qty': 2,
                        'short_qty': 0,
                        'long_today': 2,
                        'long_historical': 0,
                        'short_today': 0,
                        'short_historical': 0,
                        'active_close_order_qty': {},
                        'last': None if gap_active else str(base_price),
                        'ts': (base_dt + timedelta(milliseconds=500 * round_idx)).isoformat(),
                    })
                sdk_wait_samples.append((time.perf_counter() - t_sdk_start) * 1000.0)

                t_owner_start = time.perf_counter()
                for order in synthetic_orders:
                    order_risk(order, sync_missing=reconnect_frame)
                for market in markets:
                    contract_pending_summary(synthetic_orders, market['contract_id'])
                    close_budget(
                        market=market,
                        orders=synthetic_orders,
                        direction='LONG',
                        trading_day=trading_day,
                    )
                owner_local_samples.append((time.perf_counter() - t_owner_start) * 1000.0)

                t_journal_start = time.perf_counter()
                with journal.transaction():
                    journal.save({'round': round_idx, 'scenario': scenario, 'symbols': symbol_count})
                    journal.event(
                        'PERF_ROUND',
                        {'round': round_idx, 'scenario': scenario, 'symbols': symbol_count},
                    )
                journal_commit_samples.append((time.perf_counter() - t_journal_start) * 1000.0)

                t_proj_start = time.perf_counter()
                projection = {
                    'round': round_idx,
                    'profile_hash': profile.content_hash,
                    'markets': markets,
                    'order_count': len(synthetic_orders),
                    'synchronized': not reconnect_frame,
                }
                serialized = json.dumps(projection, ensure_ascii=False, separators=(',', ':'))
                projection_samples.append((time.perf_counter() - t_proj_start) * 1000.0)

                ipc_queue.append({'round': round_idx, 'bytes': len(serialized)})
                ipc_backlog_max = max(ipc_backlog_max, len(ipc_queue))
                if round_idx % 2 == 1:
                    ipc_queue.clear()

                diag_queue.append({'round': round_idx, 'scenario': scenario})
                diag_backlog_max = max(diag_backlog_max, len(diag_queue))
                if round_idx % 4 == 3:
                    diag_queue.clear()
        finally:
            journal.close()
    mem_after, mem_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    return {
        'symbol_count': symbol_count,
        'scenario': scenario,
        'rounds': rounds,
        'metrics': {
            'sdk_wait': summarize_samples(sdk_wait_samples).to_dict(),
            'owner_round_local': summarize_samples(owner_local_samples).to_dict(),
            'journal_commit': summarize_samples(journal_commit_samples).to_dict(),
            'projection_build': summarize_samples(projection_samples).to_dict(),
            'ipc_queue_backlog_max': ipc_backlog_max,
            'diagnostics_queue_backlog_max': diag_backlog_max,
            'ui_event_loop_delay_ms': None,
            'memory_delta_kib': round((mem_after - mem_before) / 1024.0, 2),
            'memory_peak_kib': round(mem_peak / 1024.0, 2),
        },
    }


def run_matrix(
    *,
    scales: tuple[int, ...] = DEFAULT_SCALES,
    scenarios: tuple[str, ...] = DEFAULT_SCENARIOS,
    rounds: int = 30,
    seed: int = 20261203,
) -> dict[str, Any]:
    """Run the configured S04 performance baseline matrix."""
    cells = [
        run_cell(
            symbol_count=scale,
            scenario=scenario,
            rounds=rounds * 3 if scenario == 'long_run' else rounds,
            seed=seed,
        )
        for scenario in scenarios
        for scale in scales
    ]
    return {
        'schema_version': SCHEMA_VERSION,
        'generated_at_utc': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'build_identity': read_build_identity().to_dict(),
        'seed': seed,
        'scales': list(scales),
        'scenarios': list(scenarios),
        'rounds': rounds,
        'cells': cells,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Run offline S04 performance baseline matrix.')
    parser.add_argument('--scales', nargs='+', type=int, default=list(DEFAULT_SCALES))
    parser.add_argument('--scenarios', nargs='+', default=list(DEFAULT_SCENARIOS))
    parser.add_argument('--rounds', type=int, default=30)
    parser.add_argument('--seed', type=int, default=20261203)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    report = run_matrix(
        scales=tuple(args.scales),
        scenarios=tuple(args.scenarios),
        rounds=args.rounds,
        seed=args.seed,
    )
    payload = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding='utf-8')
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
