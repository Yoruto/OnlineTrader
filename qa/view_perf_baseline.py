"""Deterministic offline View performance baseline & Fake Runtime harness (PR 01).

Measures Trading Workbench UI latencies, signal/render counts, event-loop lag,
memory usage, and open/close thread/timer cleanup using deterministic fake
Runtime snapshots without modifying production code or connecting to brokers.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import functools
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time
import tracemalloc
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / 'src'
for _entry in (str(ROOT), str(SRC_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QSettings, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from online_trader.build_identity import read_build_identity  # noqa: E402
from online_trader.configuration.dsv import MAX_SYMBOLS, DsvProfile  # noqa: E402
from online_trader.desktop.workbench import WorkbenchWindow  # noqa: E402
from qa.perf_baseline import (  # noqa: E402
    build_synthetic_contracts,
    build_synthetic_profile,
    summarize_samples,
)

SCHEMA_VERSION = 'ONLINE_TRADER_VIEW_PERF_BASELINE/1'
_BASE_UTC = datetime(2026, 11, 24, 1, 30, 0, tzinfo=timezone.utc)
_TRADING_DAY = '2026-11-24'
_DEFAULT_OPERATIONS: tuple[str, ...] = (
    'ARM_ENTRIES',
    'STOP_DSV_STRATEGY',
    'PAUSE_NEW_ENTRIES',
    'MANUAL_OPEN',
    'MANUAL_CLOSE',
    'MANUAL_CLOSE_ALL',
    'CANCEL_SELECTED',
    'CANCEL_OWNED',
    'CANCEL_NATIVE_ACCOUNT',
    'FLATTEN_THEN_STOP',
    'REQUEST_RECONCILIATION',
    'ADOPT_EXTERNAL_POSITION',
    'SET_ENTRY_POLICY',
    'SAVE_DSV_PARAMETERS',
)


def create_synthetic_run_directory(
    directory: Path,
    *,
    account_key: str,
    boot_id: str,
    contracts: list[str],
    strategy_log_lines: int = 400,
    blocking_log_lines: int = 100,
    executor_log_lines: int = 20,
) -> Path:
    """Create a realistic synthetic run directory readable by RunLogSource."""
    resolved = Path(directory).resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    (resolved / 'run-identity.json').write_text(
        json.dumps(
            {
                'schema_version': 'DSV_RUN_IDENTITY/1',
                'account_key': account_key,
                'kernel_boot_id': boot_id,
                'run_directory': str(resolved),
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )
    active_contracts = contracts or ['DCE.p2701']
    strategy_rows: list[str] = []
    for idx in range(strategy_log_lines):
        code = active_contracts[idx % len(active_contracts)]
        stamp = (_BASE_UTC + timedelta(seconds=idx)).isoformat().replace('+00:00', 'Z')
        kind = ('LONG:TRIGGER_NOT_REACHED', 'SHORT:TRIGGER_NOT_REACHED', 'ENTRY_SIGNAL')[idx % 3]
        tag = ('自动', '开仓', '平仓')[idx % 3]
        strategy_rows.append(
            json.dumps(
                {
                    'account_key': account_key,
                    'kernel_boot_id': boot_id,
                    'kind': kind,
                    'contract_id': code,
                    'trading_day': _TRADING_DAY,
                    'native_time_utc': stamp,
                    'observed_at_utc': stamp,
                    'tag': tag,
                    'message': f'{code} 合成策略日志事件 #{idx}',
                },
                ensure_ascii=False,
            )
        )
    (resolved / 'strategy-log.jsonl').write_text(
        '\n'.join(strategy_rows) + ('\n' if strategy_rows else ''),
        encoding='utf-8',
    )
    blocking_rows: list[str] = []
    for idx in range(blocking_log_lines):
        code = active_contracts[idx % len(active_contracts)]
        stamp = (_BASE_UTC + timedelta(seconds=idx * 2)).isoformat().replace('+00:00', 'Z')
        blocking_rows.append(
            json.dumps(
                {
                    'account_key': account_key,
                    'runtime_boot_id': boot_id,
                    'at': stamp,
                    'event': 'ORDER_BLOCKED' if idx % 2 == 0 else 'ORDER_UNBLOCKED',
                    'contract_id': code,
                    'reason': 'QUOTE_AGE' if idx % 2 == 0 else 'RECOVERED',
                },
                ensure_ascii=False,
            )
        )
    (resolved / 'order-blocking-log.jsonl').write_text(
        '\n'.join(blocking_rows) + ('\n' if blocking_rows else ''),
        encoding='utf-8',
    )
    executor_rows: list[str] = []
    phases = ('DSV_PRIMED_DISARMED', 'DSV_OBSERVING', 'DSV_MANAGING_OWNED')
    for idx in range(executor_log_lines):
        stamp = (_BASE_UTC + timedelta(seconds=idx * 5)).isoformat().replace('+00:00', 'Z')
        executor_rows.append(
            json.dumps(
                {
                    'account_key': account_key,
                    'kernel_boot_id': boot_id,
                    'phase': phases[idx % len(phases)],
                    'observed_at_utc': stamp,
                },
                ensure_ascii=False,
            )
        )
    (resolved / 'executor.log').write_text(
        '\n'.join(executor_rows) + ('\n' if executor_rows else ''),
        encoding='utf-8',
    )
    return resolved


class FakeRuntimeSnapshotBuilder:
    """Deterministic builder of production-shaped Runtime projection states."""

    def __init__(
        self,
        symbol_count: int = 11,
        *,
        order_count: int = 50,
        trade_count: int = 50,
        cycle_count: int = 5,
        account_key: str = 'TQKQ:perf-sim',
        boot_id: str = 'boot-perf-1',
        run_directory: Path | None = None,
        entry_authority: str = 'ARMED',
        seed: int = 20261204,
    ) -> None:
        if not 1 <= symbol_count <= MAX_SYMBOLS:
            raise ValueError(f'symbol_count must be between 1 and {MAX_SYMBOLS}')
        self.symbol_count = symbol_count
        self.order_count = max(0, order_count)
        self.trade_count = max(0, trade_count)
        self.cycle_count = max(0, cycle_count)
        self.account_key = account_key
        self.boot_id = boot_id
        self.run_directory = Path(run_directory).resolve() if run_directory is not None else None
        self.entry_authority = entry_authority
        self._rng = random.Random(seed)
        self.contracts: list[str] = build_synthetic_contracts(symbol_count)
        self.profile: DsvProfile = build_synthetic_profile(self.contracts)
        self._base_prices: dict[str, int] = {
            code: 3000 + (idx * 137) + self._rng.randint(0, 40) for idx, code in enumerate(self.contracts)
        }
        self._published_ns = 1_000_000_000_000

    def _build_markets(self, *, step: int, mutate_quotes: bool) -> list[dict[str, Any]]:
        markets: list[dict[str, Any]] = []
        quote_time = (_BASE_UTC + timedelta(seconds=step if mutate_quotes else 0)).isoformat().replace('+00:00', 'Z')
        for idx, code in enumerate(self.contracts):
            base = self._base_prices[code]
            delta = ((step + idx) % 7 - 3) if mutate_quotes else 0
            last = base + delta
            markets.append(
                {
                    'contract_id': code,
                    'name': f'合约{idx + 1}',
                    'trading_day': _TRADING_DAY,
                    'last': str(last),
                    'bid1': str(last - 1),
                    'ask1': str(last + 1),
                    'bid_volume1': 12 + (idx % 5),
                    'ask_volume1': 10 + (idx % 7),
                    'day_high': str(base + 15),
                    'day_low': str(base - 15),
                    'open': str(base),
                    'pre_settlement': str(base - 2),
                    'settlement': str(last),
                    'volume': 1000 + (step * 5 if mutate_quotes else 0) + idx,
                    'open_interest': 5000 + idx * 10,
                    'upper_limit': str(base + 300),
                    'lower_limit': str(base - 300),
                    'margin': '5000',
                    'commission': '5',
                    'price_tick': '1',
                    'source_time_utc': quote_time,
                    'source_time_raw': quote_time,
                    'source_age_raw_ns': 12_000_000,
                    'quote_time_reason': None,
                    'fresh': True,
                    'path_complete': True,
                    'enabled': True,
                    'market_session_active': True,
                    'symbol_health': 'FRESH',
                    'entry_reasons': ['LONG:TRIGGER_NOT_REACHED'],
                    'trigger_prices': {'LONG': str(base + 40), 'SHORT': str(base - 40)},
                    'decision_time_utc': quote_time,
                }
            )
        return markets

    def _build_cycles(self, drop_cycle_ids: set[str] | frozenset[str]) -> list[dict[str, Any]]:
        cycles: list[dict[str, Any]] = []
        for idx in range(self.cycle_count):
            cycle_id = f'cyc-{idx + 1}'
            if cycle_id in drop_cycle_ids:
                continue
            code = self.contracts[idx % len(self.contracts)]
            base = self._base_prices[code]
            direction = 'LONG' if idx % 2 == 0 else 'SHORT'
            cycles.append(
                {
                    'position_cycle_id': cycle_id,
                    'contract_id': code,
                    'direction': direction,
                    'remaining_quantity': 2,
                    'target_remaining_quantity': 2,
                    'target_revision': '1',
                    'entry_price': str(base - 5),
                    'last_price': str(base),
                    'price_difference': '5',
                    'floating_profit': '100',
                    'margin': '10000',
                    'commission': '10',
                    'stop_price': str(base - 15 if direction == 'LONG' else base + 15),
                    'take_profit_price': str(base + 30 if direction == 'LONG' else base - 30),
                    'mode': 'NORMAL',
                    'quality': 'CONTIGUOUS',
                    'phase1_status': 'NOT_TRIGGERED',
                    'phase2_status': 'NOT_TRIGGERED',
                    'break_even_status': 'OFF',
                    'max_favorable_move': '5',
                    'exit_pending': False,
                    'management_state': 'MANAGED',
                    'close_route_review': {'status': 'READY', 'owned_today': 2, 'owned_historical': 0, 'routes': []},
                }
            )
        return cycles

    def _build_orders(self, drop_order_ids: set[str] | frozenset[str]) -> list[dict[str, Any]]:
        orders: list[dict[str, Any]] = []
        base_ns = int(_BASE_UTC.timestamp() * 1_000_000_000)
        for idx in range(self.order_count):
            order_id = f'ord-{idx + 1}'
            if order_id in drop_order_ids:
                continue
            code = self.contracts[idx % len(self.contracts)]
            base = self._base_prices[code]
            is_working = idx < max(3, self.order_count // 4)
            cycle_id = f'cyc-{(idx % max(1, self.cycle_count)) + 1}' if self.cycle_count else None
            orders.append(
                {
                    'child_order_id': order_id,
                    'native_order_id': f'nat-{idx + 1}',
                    'contract_id': code,
                    'direction': 'LONG' if idx % 2 == 0 else 'SHORT',
                    'effect': 'OPEN' if idx % 3 != 0 else 'REDUCE',
                    'native_offset': 'OPEN' if idx % 3 != 0 else 'CLOSETODAY',
                    'order_source': 'STRATEGY' if idx % 4 != 3 else 'MANUAL',
                    'original_qty': 1,
                    'filled_qty': 0 if is_working else 1,
                    'reported_fill_qty': 0 if is_working else 1,
                    'potential_remaining': 1 if is_working else 0,
                    'limit_price': str(base),
                    'broker_state': 'ALIVE' if is_working else 'FILLED',
                    'send_state': 'CONFIRMED',
                    'cancel_status': None,
                    'terminal_confirmed': not is_working,
                    'source_time_ns': str(base_ns + idx * 1_000_000_000),
                    'native_trading_day': _TRADING_DAY,
                    'position_cycle_id': cycle_id,
                    'native_message': '报单已受理' if is_working else '全部成交',
                }
            )
        return orders

    def _build_trades(self) -> list[dict[str, Any]]:
        trades: list[dict[str, Any]] = []
        base_ns = int(_BASE_UTC.timestamp() * 1_000_000_000)
        for idx in range(self.trade_count):
            code = self.contracts[idx % len(self.contracts)]
            base = self._base_prices[code]
            cycle_id = f'cyc-{(idx % max(1, self.cycle_count)) + 1}' if self.cycle_count else None
            trades.append(
                {
                    'trade_key': f'trd-{idx + 1}',
                    'native_trade_id': f'ntrd-{idx + 1}',
                    'child_order_id': f'ord-{idx + 1}',
                    'contract_id': code,
                    'direction': 'LONG' if idx % 2 == 0 else 'SHORT',
                    'effect': 'OPEN' if idx % 2 == 0 else 'REDUCE',
                    'quantity': 1,
                    'price': str(base),
                    'commission': '5',
                    'source_time_ns': str(base_ns + idx * 1_000_000_000),
                    'trading_day': _TRADING_DAY,
                    'position_cycle_id': cycle_id,
                }
            )
        return trades

    def make_state(
        self,
        *,
        step: int = 0,
        mutate_quotes: bool = False,
        drop_order_ids: set[str] | frozenset[str] = frozenset(),
        drop_cycle_ids: set[str] | frozenset[str] = frozenset(),
        entry_authority: str | None = None,
        connection_overrides: dict[str, Any] | None = None,
        capabilities: list[dict[str, Any]] | None = None,
        config_overrides: dict[str, Any] | None = None,
        seq: int | None = None,
        published_ns: int | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], int]:
        """Build one complete (state, cursor, published_ns) snapshot tuple."""
        authority = entry_authority or self.entry_authority
        record = self.profile.to_record()
        settings = record['settings']
        seq_str = str(seq if seq is not None else step + 1)
        connection: dict[str, Any] = {
            'broker_connected': True,
            'synchronized': True,
            'fault': False,
            'recovery_required': False,
            'storage_failed': False,
            'clock_fault': None,
            'pending_transactions': 0,
            'execution_mode': 'STANDALONE',
        }
        if connection_overrides:
            connection.update(connection_overrides)
        configuration: dict[str, Any] = {
            'rule_set_id': 'DSV_TARGET_EXECUTION',
            'execution_core': 'DSV_TARGET_EXECUTION',
            'config_revision': '1',
            'live_parameter_save': True,
            'cancel_on_stop': True,
            'manual_workbench': True,
            'manual_close_price_mode': '对手价',
            'strategy_profile_hash': self.profile.content_hash,
            'strategy_profile': record,
            'scoped_contracts': list(self.contracts),
            'strategy_symbols': list(settings['symbols']),
        }
        if self.run_directory is not None:
            configuration['run_directory'] = str(self.run_directory)
        if config_overrides:
            configuration.update(config_overrides)
        ops = (
            list(capabilities)
            if capabilities is not None
            else [
                {'operation': op, 'scope_type': 'ACCOUNT', 'allowed': True, 'reason': None}
                for op in _DEFAULT_OPERATIONS
            ]
        )
        state = {
            'base': {
                'records': [
                    {
                        'record_type': 'ACCOUNT',
                        'record_id': self.account_key,
                        'record_revision': seq_str,
                        'kernel_state': 'READY',
                        'entry_authority': authority,
                        'funds_quality': 'CURRENT',
                        'equity': '100000',
                        'available': '90000',
                        'margin': '10000',
                        'fees': '25',
                    }
                ],
            },
            'view': {
                'view_schema': 'workbench/1',
                'account_key': self.account_key,
                'kernel_boot_id': self.boot_id,
                'checkpoint_event_seq': seq_str,
                'entry_authority': authority,
                'execution_scope': 'ONLINE_SIMULATION',
                'runtime_mode': 'RUNNING' if authority == 'ARMED' else 'MONITORING',
                'connection': connection,
                'configuration': configuration,
                'account_metrics': {
                    'trading_day': _TRADING_DAY,
                    'balance': '100000',
                    'available': '90000',
                    'margin': '10000',
                    'risk_ratio': '0.1',
                    'close_profit': '0',
                    'position_profit': '500',
                    'commission': '25',
                    'pre_balance': '99500',
                },
                'markets': self._build_markets(step=step, mutate_quotes=mutate_quotes),
                'cycles': self._build_cycles(drop_cycle_ids),
                'orders': self._build_orders(drop_order_ids),
                'trades': self._build_trades(),
                'blocks': [],
                'commands': [],
                'policies': [
                    {'policy_id': 'target-authority-current-boot', 'policy_kind': 'AUTHORITY'},
                    {'policy_id': 'target-execution-current-boot', 'policy_kind': 'EXECUTION'},
                ],
                'capabilities': {'revision': seq_str, 'operations': ops},
                'truncated': False,
            },
        }
        cursor = {'generation': 'g-perf', 'sequence': seq_str, 'digest': f'{step:064x}'}
        if published_ns is None:
            self._published_ns += 50_000_000
            stamp = time.monotonic_ns()
        else:
            stamp = published_ns
        return state, cursor, stamp


def _write_portable_runtime_root(root: Path, profile: DsvProfile) -> Path:
    (root / 'private').mkdir(parents=True, exist_ok=True)
    (root / 'runtime.json').write_text(
        json.dumps(
            {
                'schema_version': 'ONLINE_TRADER_RUNTIME/1',
                'selected_account': 'sim1',
                'accounts': [
                    {
                        'id': 'sim1',
                        'alias': '基线模拟',
                        'provider': 'TQKQ',
                        'broker': '快期模拟',
                        'line': '默认',
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )
    (root / 'private' / 'OnlineTrader-defaults.json').write_text(
        json.dumps(
            {'accounts': {'sim1': {'username': 'perf-sim', 'password': 'offline-only'}}},
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )
    (root / 'OnlineTrader-parameters.json').write_text(
        json.dumps(profile.to_settings(), ensure_ascii=False),
        encoding='utf-8',
    )
    return root


def _ensure_qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _cleanup_window(window: WorkbenchWindow, app: QApplication) -> None:
    window._runtime_shutdown_verified = True
    window._closing = True
    window.close()
    worker = window.dashboard.quote_worker
    if worker is not None:
        worker.wait(5_000)
    window._finalize_diagnostic_sink(clean_shutdown=True)
    window.deleteLater()
    app.processEvents()


@contextmanager
def headless_workbench(
    *,
    profile: DsvProfile | None = None,
    pipe_name: str = 'Runtime.ViewPerf.Baseline',
    catalog: list[str] | None = None,
) -> Iterator[tuple[WorkbenchWindow, QApplication, Path]]:
    """Create and deterministically tear down an offline headless WorkbenchWindow."""
    app = _ensure_qapp()
    active_profile = profile or build_synthetic_profile(build_synthetic_contracts(2))
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        runtime_root = _write_portable_runtime_root(tmp_path / 'runtime-root', active_profile)
        settings = QSettings(str(tmp_path / 'workbench.ini'), QSettings.IniFormat)
        contracts = list(catalog) if catalog is not None else ['DCE.p2701', 'SHFE.ag2702']
        with (
            patch('online_trader.desktop.workbench.workbench_preferences', return_value=settings),
            patch('online_trader.desktop.runtime_client.client.RuntimeClientCoordinator.start'),
            patch('online_trader.desktop.runtime_client.client.RuntimeClientCoordinator.close'),
            patch('online_trader.runtime.startup_metadata.read_contract_catalog', return_value=contracts),
        ):
            window = WorkbenchWindow(pipe_name, runtime_view=True, runtime_root=runtime_root)
            try:
                yield window, app, tmp_path
            finally:
                _cleanup_window(window, app)


@dataclass
class _Instrumentation:
    store_apply_samples: list[float]
    render_view_samples: list[float]
    layout_render_samples: list[float]
    log_hotpath_samples: list[float]
    log_hotpath_calls: int
    first_frame_disk_io_calls: int
    steady_main_thread_disk_io_calls: int
    orders_render_calls: int
    sorted_orders_calls: int
    market_quote_states_calls: int
    domain_signal_counts: dict[str, int]
    event_loop_lag_samples: list[float]


@contextmanager
def _instrument_window(window: WorkbenchWindow, app: QApplication) -> Iterator[_Instrumentation]:
    import online_trader.desktop.workbench_layout as layout_mod
    import online_trader.desktop.workbench_ui.market_overview as market_overview_mod
    import online_trader.desktop.workbench_ui.orders as orders_mod

    store = window._runtime_client_store
    metrics = _Instrumentation(
        store_apply_samples=[],
        render_view_samples=[],
        layout_render_samples=[],
        log_hotpath_samples=[],
        log_hotpath_calls=0,
        first_frame_disk_io_calls=0,
        steady_main_thread_disk_io_calls=0,
        orders_render_calls=0,
        sorted_orders_calls=0,
        market_quote_states_calls=0,
        domain_signal_counts={
            name: 0
            for name in (
                'runtime_changed',
                'markets_changed',
                'orders_changed',
                'trades_changed',
                'positions_changed',
                'authority_changed',
                'configuration_changed',
                'diagnostics_changed',
                'receipts_changed',
            )
        },
        event_loop_lag_samples=[],
    )
    connections: list[tuple[Any, Any]] = []
    for name in list(metrics.domain_signal_counts):
        signal = getattr(store, name)

        def _make_handler(sig_name: str):
            def _handler(*_args: object) -> None:
                metrics.domain_signal_counts[sig_name] += 1

            return _handler

        handler = _make_handler(name)
        signal.connect(handler)
        connections.append((signal, handler))

    orig_apply = store.apply
    orig_render_view = window.render_view
    orig_layout_render = window.dashboard.render
    orig_latest_run = window.dashboard.log_source.latest_run
    orig_logged_reasons = window.dashboard.log_source.logged_strategy_reasons
    orig_orders_render = window.dashboard.orders.render
    orig_sorted_orders = orders_mod.sorted_orders
    orig_layout_mqs = layout_mod.market_quote_states
    orig_overview_mqs = market_overview_mod.market_quote_states
    main_tid = threading.get_ident()
    orig_os_stat = os.stat
    orig_path_open = Path.open
    orig_path_glob = Path.glob

    @functools.wraps(orig_apply)
    def wrapped_apply(*args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return orig_apply(*args, **kwargs)
        finally:
            metrics.store_apply_samples.append((time.perf_counter() - t0) * 1000.0)

    @functools.wraps(orig_render_view)
    def wrapped_render_view(*args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return orig_render_view(*args, **kwargs)
        finally:
            metrics.render_view_samples.append((time.perf_counter() - t0) * 1000.0)

    in_layout_render = [False]
    layout_render_count = [0]

    def _record_disk_io() -> None:
        if in_layout_render[0] and threading.get_ident() == main_tid:
            if layout_render_count[0] <= 1:
                metrics.first_frame_disk_io_calls += 1
            else:
                metrics.steady_main_thread_disk_io_calls += 1

    def _counted_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        _record_disk_io()
        return orig_os_stat(path, *args, **kwargs)

    def _counted_open(path_self: Path, *args: Any, **kwargs: Any) -> Any:
        _record_disk_io()
        return orig_path_open(path_self, *args, **kwargs)

    def _counted_glob(path_self: Path, *args: Any, **kwargs: Any) -> Any:
        _record_disk_io()
        return orig_path_glob(path_self, *args, **kwargs)

    @functools.wraps(orig_layout_render)
    def wrapped_layout_render(*args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        layout_render_count[0] += 1
        in_layout_render[0] = True
        try:
            return orig_layout_render(*args, **kwargs)
        finally:
            in_layout_render[0] = False
            metrics.layout_render_samples.append((time.perf_counter() - t0) * 1000.0)

    @functools.wraps(orig_latest_run)
    def wrapped_latest_run(*args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        metrics.log_hotpath_calls += 1
        try:
            return orig_latest_run(*args, **kwargs)
        finally:
            metrics.log_hotpath_samples.append((time.perf_counter() - t0) * 1000.0)

    @functools.wraps(orig_logged_reasons)
    def wrapped_logged_reasons(*args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        metrics.log_hotpath_calls += 1
        try:
            return orig_logged_reasons(*args, **kwargs)
        finally:
            metrics.log_hotpath_samples.append((time.perf_counter() - t0) * 1000.0)

    @functools.wraps(orig_orders_render)
    def wrapped_orders_render(*args: Any, **kwargs: Any) -> Any:
        metrics.orders_render_calls += 1
        return orig_orders_render(*args, **kwargs)

    @functools.wraps(orig_sorted_orders)
    def wrapped_sorted_orders(*args: Any, **kwargs: Any) -> Any:
        metrics.sorted_orders_calls += 1
        return orig_sorted_orders(*args, **kwargs)

    @functools.wraps(orig_layout_mqs)
    def wrapped_layout_mqs(*args: Any, **kwargs: Any) -> Any:
        metrics.market_quote_states_calls += 1
        return orig_layout_mqs(*args, **kwargs)

    @functools.wraps(orig_overview_mqs)
    def wrapped_overview_mqs(*args: Any, **kwargs: Any) -> Any:
        metrics.market_quote_states_calls += 1
        return orig_overview_mqs(*args, **kwargs)

    lag_interval_ms = 20
    last_tick = [time.perf_counter()]

    def _on_lag_tick() -> None:
        now = time.perf_counter()
        elapsed_ms = (now - last_tick[0]) * 1000.0
        last_tick[0] = now
        metrics.event_loop_lag_samples.append(max(0.0, elapsed_ms - lag_interval_ms))

    lag_timer = QTimer(window)
    lag_timer.setInterval(lag_interval_ms)
    lag_timer.timeout.connect(_on_lag_tick)
    lag_timer.start()

    store.apply = wrapped_apply
    window.render_view = wrapped_render_view
    window.dashboard.render = wrapped_layout_render
    window.dashboard.log_source.latest_run = wrapped_latest_run
    window.dashboard.log_source.logged_strategy_reasons = wrapped_logged_reasons
    window.dashboard.orders.render = wrapped_orders_render
    orders_mod.sorted_orders = wrapped_sorted_orders
    layout_mod.market_quote_states = wrapped_layout_mqs
    market_overview_mod.market_quote_states = wrapped_overview_mqs
    try:
        with (
            patch('os.stat', _counted_stat),
            patch.object(Path, 'open', _counted_open),
            patch.object(Path, 'glob', _counted_glob),
        ):
            yield metrics
            app.processEvents()
    finally:
        lag_timer.stop()
        lag_timer.deleteLater()
        store.apply = orig_apply
        window.render_view = orig_render_view
        window.dashboard.render = orig_layout_render
        window.dashboard.log_source.latest_run = orig_latest_run
        window.dashboard.log_source.logged_strategy_reasons = orig_logged_reasons
        window.dashboard.orders.render = orig_orders_render
        orders_mod.sorted_orders = orig_sorted_orders
        layout_mod.market_quote_states = orig_layout_mqs
        market_overview_mod.market_quote_states = orig_overview_mqs
        for signal, handler in connections:
            try:
                signal.disconnect(handler)
            except RuntimeError:
                pass


def _run_snapshot_scenario(
    *,
    name: str,
    symbol_count: int,
    order_count: int,
    trade_count: int,
    cycle_count: int,
    iterations: int,
    mutate_quotes: bool,
    with_logs: bool,
    strategy_log_lines: int = 500,
    blocking_log_lines: int = 100,
) -> dict[str, Any]:
    builder = FakeRuntimeSnapshotBuilder(
        symbol_count=symbol_count,
        order_count=order_count,
        trade_count=trade_count,
        cycle_count=cycle_count,
    )
    tracemalloc.start()
    mem_before, _ = tracemalloc.get_traced_memory()
    try:
        with headless_workbench(profile=builder.profile) as (window, app, tmp_path):
            if with_logs:
                run_dir = create_synthetic_run_directory(
                    tmp_path / 'synthetic-run',
                    account_key=builder.account_key,
                    boot_id=builder.boot_id,
                    contracts=builder.contracts,
                    strategy_log_lines=strategy_log_lines,
                    blocking_log_lines=blocking_log_lines,
                )
                builder.run_directory = run_dir
            window.show()
            app.processEvents()
            with _instrument_window(window, app) as metrics:
                for step in range(iterations):
                    state, cursor, pub_ns = builder.make_state(
                        step=step if mutate_quotes else 0,
                        mutate_quotes=mutate_quotes,
                        seq=step + 1 if mutate_quotes else 1,
                    )
                    window._runtime_client_store.apply(state, cursor, pub_ns)
                    app.processEvents()
                hang_dump_count = window.dashboard.hang_monitor.dump_count
        _, mem_peak = tracemalloc.get_traced_memory()
        mem_after, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    return {
        'scenario': name,
        'symbol_count': symbol_count,
        'order_count': order_count,
        'trade_count': trade_count,
        'cycle_count': cycle_count,
        'iterations': iterations,
        'mutate_quotes': mutate_quotes,
        'with_logs': with_logs,
        'store_apply_ms': summarize_samples(metrics.store_apply_samples).to_dict(),
        'render_view_ms': summarize_samples(metrics.render_view_samples).to_dict(),
        'layout_render_ms': summarize_samples(metrics.layout_render_samples).to_dict(),
        'log_hotpath_ms': summarize_samples(metrics.log_hotpath_samples).to_dict(),
        'log_hotpath_calls': metrics.log_hotpath_calls,
        'first_frame_disk_io_calls': metrics.first_frame_disk_io_calls,
        'steady_main_thread_disk_io_calls': metrics.steady_main_thread_disk_io_calls,
        'orders_render_calls': metrics.orders_render_calls,
        'sorted_orders_calls': metrics.sorted_orders_calls,
        'market_quote_states_calls': metrics.market_quote_states_calls,
        'domain_signal_counts': dict(metrics.domain_signal_counts),
        'event_loop_lag_ms': summarize_samples(metrics.event_loop_lag_samples).to_dict(),
        'hang_dump_count': hang_dump_count,
        'memory_delta_kib': round((mem_after - mem_before) / 1024.0, 2),
        'memory_peak_kib': round(mem_peak / 1024.0, 2),
    }


def _run_diagnostics_log_refresh_scenario(*, iterations: int, log_lines: int) -> dict[str, Any]:
    builder = FakeRuntimeSnapshotBuilder(symbol_count=11, order_count=10, trade_count=10, cycle_count=2)
    samples_ms: list[float] = []
    tracemalloc.start()
    mem_before, _ = tracemalloc.get_traced_memory()
    try:
        with headless_workbench(profile=builder.profile) as (window, app, tmp_path):
            run_dir = create_synthetic_run_directory(
                tmp_path / 'diag-run',
                account_key=builder.account_key,
                boot_id=builder.boot_id,
                contracts=builder.contracts,
                strategy_log_lines=log_lines,
                blocking_log_lines=max(20, log_lines // 4),
            )
            builder.run_directory = run_dir
            state, cursor, pub_ns = builder.make_state(step=0, mutate_quotes=False, seq=1)
            window._runtime_client_store.apply(state, cursor, pub_ns)
            window.dashboard.show_details(window.dashboard.log_tab)
            window.dashboard.flush_log_worker()
            app.processEvents()
            for idx in range(iterations):
                window.dashboard.diagnostics._last_log_update_signature = None
                if idx % 2 == 1:
                    window.dashboard.diagnostics.add_activity(f'基线测试活动 #{idx}')
                t0 = time.perf_counter()
                window.dashboard.diagnostics.render_snapshot()
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
                app.processEvents()
            visible_count = len(window.dashboard.diagnostics.visible_log_lines)
            hang_dump_count = window.dashboard.hang_monitor.dump_count
        _, mem_peak = tracemalloc.get_traced_memory()
        mem_after, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        'scenario': 'diagnostics_log_refresh',
        'iterations': iterations,
        'log_lines_seeded': log_lines,
        'visible_log_lines': visible_count,
        'update_logs_ms': summarize_samples(samples_ms).to_dict(),
        'hang_dump_count': hang_dump_count,
        'memory_delta_kib': round((mem_after - mem_before) / 1024.0, 2),
        'memory_peak_kib': round(mem_peak / 1024.0, 2),
    }


def _run_open_close_lifecycle_scenario(*, cycles: int) -> dict[str, Any]:
    builder = FakeRuntimeSnapshotBuilder(symbol_count=4, order_count=6, trade_count=6, cycle_count=1)
    open_close_ms: list[float] = []
    leaks: list[str] = []
    for idx in range(cycles):
        t0 = time.perf_counter()
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state, cursor, pub_ns = builder.make_state(step=idx, mutate_quotes=True, seq=idx + 1)
            window._runtime_client_store.apply(state, cursor, pub_ns)
            app.processEvents()
            hang_thread = window.dashboard.hang_monitor._thread
            log_worker = window.dashboard.log_worker
            export_manager = window.dashboard.export_manager
            timers = (
                ('log_poll_timer', window.dashboard.diagnostics._log_poll_timer),
                ('sync_schedule_timer', window.dashboard.account_history.sync_schedule_timer),
                ('workspace_clock_timer', window.dashboard._workspace_clock_timer),
                ('window_timer', window.timer),
                ('monitor_timer', window.monitor_timer),
                ('connection_retry_timer', window.connection_retry_timer),
            )
        open_close_ms.append((time.perf_counter() - t0) * 1000.0)
        if hang_thread is not None and hang_thread.is_alive():
            leaks.append(f'cycle_{idx}:hang_monitor_thread_alive')
        if log_worker.isRunning():
            leaks.append(f'cycle_{idx}:log_worker_running')
        if export_manager.is_busy():
            leaks.append(f'cycle_{idx}:export_manager_busy')
        for timer_name, timer in timers:
            try:
                if timer.isActive():
                    leaks.append(f'cycle_{idx}:{timer_name}_active')
            except RuntimeError:
                pass
    return {
        'scenario': 'open_close_lifecycle',
        'cycles': cycles,
        'cycle_ms': summarize_samples(open_close_ms).to_dict(),
        'leaks': leaks,
        'leak_count': len(leaks),
    }


def run_view_perf_baseline(*, quick: bool = False) -> dict[str, Any]:
    """Run the full PR 01 View performance baseline suite and return a report."""
    scenarios: list[dict[str, Any]] = [
        _run_snapshot_scenario(
            name='steady_11_identical',
            symbol_count=11,
            order_count=50,
            trade_count=50,
            cycle_count=5,
            iterations=6 if quick else 30,
            mutate_quotes=False,
            with_logs=False,
        ),
        _run_snapshot_scenario(
            name='quote_ticks_11',
            symbol_count=11,
            order_count=50,
            trade_count=50,
            cycle_count=5,
            iterations=6 if quick else 40,
            mutate_quotes=True,
            with_logs=False,
        ),
        _run_snapshot_scenario(
            name='quote_ticks_64_with_logs',
            symbol_count=MAX_SYMBOLS,
            order_count=40 if quick else 200,
            trade_count=40 if quick else 200,
            cycle_count=6 if quick else 16,
            iterations=4 if quick else 30,
            mutate_quotes=True,
            with_logs=True,
            strategy_log_lines=100 if quick else 500,
            blocking_log_lines=20 if quick else 100,
        ),
        _run_diagnostics_log_refresh_scenario(
            iterations=4 if quick else 15,
            log_lines=200 if quick else 2000,
        ),
        _run_open_close_lifecycle_scenario(cycles=2 if quick else 3),
    ]
    return {
        'schema_version': SCHEMA_VERSION,
        'generated_at_utc': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'build_identity': read_build_identity().to_dict(),
        'quick': quick,
        'qt_platform': os.environ.get('QT_QPA_PLATFORM', ''),
        'scenarios': scenarios,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Run offline PR 01 View performance baseline.')
    parser.add_argument('--output', type=Path, help='Write JSON report to this path.')
    parser.add_argument('--quick', action='store_true', help='Run fast smoke-sized baseline iterations.')
    args = parser.parse_args(argv)
    report = run_view_perf_baseline(quick=args.quick)
    payload = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding='utf-8')
        summary = {
            'schema_version': report['schema_version'],
            'git_sha': report['build_identity'].get('git_sha'),
            'output': str(args.output),
            'scenarios': [
                {
                    'scenario': item['scenario'],
                    'render_view_p95_ms': item.get('render_view_ms', {}).get('p95_ms'),
                    'layout_render_p95_ms': item.get('layout_render_ms', {}).get('p95_ms'),
                    'log_hotpath_calls': item.get('log_hotpath_calls'),
                    'first_frame_disk_io_calls': item.get('first_frame_disk_io_calls'),
                    'steady_main_thread_disk_io_calls': item.get('steady_main_thread_disk_io_calls'),
                    'orders_render_calls': item.get('orders_render_calls'),
                    'market_quote_states_calls': item.get('market_quote_states_calls'),
                    'domain_signal_counts': item.get('domain_signal_counts'),
                    'update_logs_p95_ms': item.get('update_logs_ms', {}).get('p95_ms'),
                    'leak_count': item.get('leak_count'),
                }
                for item in report['scenarios']
            ],
        }
        sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
