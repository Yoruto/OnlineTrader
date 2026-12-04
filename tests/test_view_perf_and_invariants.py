"""PR 01 View layout regression, trading-safety invariants, and perf baseline smoke tests."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import time
from types import MappingProxyType
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QHeaderView, QScrollArea  # noqa: E402

from online_trader.configuration.dsv import MAX_SYMBOLS  # noqa: E402
from online_trader.desktop.runtime_client.state import ClientStateStore  # noqa: E402
from online_trader.desktop.workbench_ui.home_attention import attention_summary  # noqa: E402
from online_trader.desktop.workbench_ui.log_worker import LogSnapshot  # noqa: E402
from online_trader.desktop.workbench_ui.market_status import (  # noqa: E402
    QUOTE_HEALTH_LABELS,
    QuoteHealth,
    market_quote_health,
    market_quote_states,
    normalize_quote_health,
)
from online_trader.desktop.workbench_ui.order_rows import ORDER_HEADERS, TRADE_HEADERS  # noqa: E402
from online_trader.desktop.workbench_ui.reasons import OWNER_RECOVERY_MESSAGES  # noqa: E402
from online_trader.desktop.workbench_ui.run_log_source import WorkbenchLogLine  # noqa: E402
from online_trader.desktop.workbench_ui.tables import fill_selectable, table  # noqa: E402
from online_trader.desktop.workbench_ui.view_state import (  # noqa: E402
    derive_connection_display,
    derive_market_health_display,
    derive_tray_status,
)
from online_trader.transport.runtime_view import MAX_AGE_NS  # noqa: E402
from qa.view_perf_baseline import (  # noqa: E402
    SCHEMA_VERSION,
    FakeRuntimeSnapshotBuilder,
    create_synthetic_run_directory,
    headless_workbench,
    run_view_perf_baseline,
)


def _tab_titles(tabs) -> list[str]:
    return [tabs.tabText(index) for index in range(tabs.count())]


def _header_labels(grid) -> list[str]:
    return [grid.horizontalHeaderItem(col).text() for col in range(grid.columnCount())]


def _find_row_by_role(grid, identity: object) -> int:
    for row in range(grid.rowCount()):
        item = grid.item(row, 0)
        if item is not None and item.data(Qt.UserRole) == identity:
            return row
    return -1


class ViewLayoutRegressionTests(unittest.TestCase):
    def test_navigation_sections_and_tabs_structure_frozen(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=4)
        with headless_workbench(profile=builder.profile) as (window, _app, _tmp):
            dashboard = window.dashboard
            self.assertEqual(
                _tab_titles(dashboard.tabs),
                ['交易工作台', '订单与成交', '策略参数', '日志与诊断', '账户与设置'],
            )
            self.assertEqual(_tab_titles(dashboard.home_sections), ['行情监控', '持仓与监控'])
            self.assertEqual(
                _tab_titles(dashboard.order_sections),
                ['当前委托', '自有成交', '自有历史订单', '账号委托历史', '账号成交历史', '对账与报表', '手动下单'],
            )
            self.assertEqual(
                _tab_titles(dashboard.parameter_sections),
                ['监控合约', '交易参数与模板', '偏移计算', '算法执行'],
            )
            self.assertEqual(_tab_titles(dashboard.diagnostic_sections), ['运行事件', '命令回执'])
            account_tabs = [title for title in _tab_titles(dashboard.account_sections) if title != '软件更新']
            self.assertEqual(account_tabs, ['账户', '系统设置', '品种信息'])

    def test_required_command_buttons_and_table_headers_preserved(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=4)
        with headless_workbench(profile=builder.profile) as (window, _app, _tmp):
            expected_buttons = {
                'arm',
                'close',
                'flatten',
                'cancel',
                'cancel_entries',
                'buy',
                'sell',
                'reconcile',
                'receipt',
                'adopt',
                'lot_review',
                'cancel_account',
                'historical_orders',
                'order_archive',
                'symbol_enable',
                'symbol_pause',
            }
            self.assertTrue(expected_buttons.issubset(window.command_buttons.keys()))
            self.assertIsNotNone(window.pause_button)

            dashboard = window.dashboard
            self.assertEqual(
                _header_labels(dashboard.market_overview.grid),
                ['合约', '最新价', '当前关注', '持仓', '状态'],
            )
            self.assertEqual(_header_labels(dashboard.orders.current_table), list(ORDER_HEADERS))
            self.assertEqual(_header_labels(dashboard.orders.fills_table), list(TRADE_HEADERS))
            self.assertEqual(
                _header_labels(dashboard.diagnostics.log_records),
                ['时间', '级别', '合约', '事件'],
            )

    def test_anti_jitter_layout_invariants(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=4)
        with headless_workbench(profile=builder.profile) as (window, _app, _tmp):
            dashboard = window.dashboard
            self.assertNotIsInstance(dashboard.symbol_tab, QScrollArea)
            self.assertNotIsInstance(dashboard.parameter_sections.widget(1), QScrollArea)

            for grid in (dashboard.market_overview.grid, dashboard.symbol_grid):
                header = grid.horizontalHeader()
                modes = {header.sectionResizeMode(col) for col in range(grid.columnCount())}
                self.assertFalse(
                    QHeaderView.ResizeToContents in modes and QHeaderView.Stretch in modes,
                    f'Mixed ResizeToContents and Stretch modes found: {modes}',
                )


class ViewSafetyAndPermissionInvariantTests(unittest.TestCase):
    def test_disarmed_vs_armed_command_button_states(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, entry_authority='DISARMED')
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state_disarmed, cursor1, pub1 = builder.make_state(step=0, entry_authority='DISARMED', seq=1)
            window._runtime_client_store.apply(state_disarmed, cursor1, pub1)
            app.processEvents()

            self.assertTrue(window.command_buttons['arm'].isEnabled())
            self.assertFalse(window.command_buttons['buy'].isEnabled())
            self.assertFalse(window.command_buttons['sell'].isEnabled())
            self.assertFalse(window.dashboard.manual.submit_button.isEnabled())

            state_armed, cursor2, pub2 = builder.make_state(step=1, entry_authority='ARMED', seq=2)
            window._runtime_client_store.apply(state_armed, cursor2, pub2)
            window.dashboard.manual.manual_code.setCurrentText(builder.contracts[0])
            app.processEvents()

            self.assertFalse(window.command_buttons['arm'].isEnabled())
            self.assertTrue(window.pause_button.isEnabled())
            self.assertTrue(window.command_buttons['buy'].isEnabled())
            self.assertTrue(window.command_buttons['sell'].isEnabled())
            self.assertTrue(window.dashboard.manual.submit_button.isEnabled())

    def test_stale_projection_blocks_new_risk_and_preserves_owner_recheck_without_storage_fault(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, entry_authority='ARMED')
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state, cursor, pub = builder.make_state(step=0, entry_authority='ARMED', seq=1)
            store = window._runtime_client_store
            store.apply(state, cursor, pub)
            window.snapshot_published_ns = time.monotonic_ns() - (MAX_AGE_NS + 1_000_000_000)
            store.mark_stale('E_RUNTIME_VIEW_STALE')
            app.processEvents()

            self.assertTrue(window.projection_stale)
            for op in ('ARM_ENTRIES', 'MANUAL_OPEN', 'SAVE_DSV_PARAMETERS'):
                self.assertFalse(store.capability(op)[0], f'{op} must be blocked when STALE')
            self.assertFalse(window.command_buttons['arm'].isEnabled())
            self.assertFalse(window.command_buttons['buy'].isEnabled())

            for op in (
                'STOP_DSV_STRATEGY',
                'CANCEL_SELECTED',
                'MANUAL_CLOSE',
                'FLATTEN_THEN_STOP',
                'REQUEST_RECONCILIATION',
            ):
                self.assertTrue(store.capability(op)[0], f'{op} must remain allowed when STALE')
            for btn in ('close', 'flatten', 'cancel', 'cancel_entries', 'reconcile'):
                self.assertTrue(window.command_buttons[btn].isEnabled(), f'{btn} must stay enabled when STALE')
            self.assertTrue(window.pause_button.isEnabled())

            # Storage fault must NOT be bypassed by stale OWNER_RECHECK passthrough.
            ops = [
                {
                    'operation': 'MANUAL_CLOSE',
                    'scope_type': 'ACCOUNT',
                    'allowed': False,
                    'reason': 'E_STORAGE',
                },
                {
                    'operation': 'STOP_DSV_STRATEGY',
                    'scope_type': 'ACCOUNT',
                    'allowed': False,
                    'reason': 'E_STORAGE',
                },
            ]
            state_storage, cursor2, pub2 = builder.make_state(
                step=1,
                entry_authority='ARMED',
                capabilities=ops,
                connection_overrides={'storage_failed': True},
                seq=2,
            )
            store.apply(state_storage, cursor2, pub2)
            window.snapshot_published_ns = time.monotonic_ns() - (MAX_AGE_NS + 1_000_000_000)
            store.mark_stale('E_RUNTIME_VIEW_STALE')
            app.processEvents()

            self.assertEqual(store.capability('MANUAL_CLOSE'), (False, 'E_STORAGE'))
            self.assertEqual(store.capability('STOP_DSV_STRATEGY'), (False, 'E_STORAGE'))
            self.assertFalse(window.command_buttons['close'].isEnabled())

    def test_owner_crashed_and_ipc_disconnected_are_distinct(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, entry_authority='ARMED')
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state, cursor, pub = builder.make_state(step=0, entry_authority='ARMED', seq=1)
            window._runtime_client_store.apply(state, cursor, pub)
            app.processEvents()

            window._runtime_lifecycle_changed({'state': 'VIEW_RECONNECTING', 'runtime_boot_id': builder.boot_id})
            app.processEvents()
            self.assertEqual(window.dashboard.home_state.text(), '视图重连中')
            self.assertNotIn('后台已异常退出', window.dashboard.home_state.text())

            window._runtime_lifecycle_changed(
                {
                    'state': 'OWNER_CRASHED',
                    'runtime_boot_id': builder.boot_id,
                    'error_code': 'E_RUNTIME_OWNER_EXITED',
                }
            )
            app.processEvents()
            self.assertEqual(window.dashboard.home_state.text(), '后台已异常退出')
            for btn in ('arm', 'close', 'flatten', 'cancel', 'cancel_entries', 'reconcile'):
                self.assertFalse(window.command_buttons[btn].isEnabled())
            self.assertFalse(window.pause_button.isEnabled())

    def test_stale_projection_does_not_mislabel_owner_quote_staleness(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, entry_authority='ARMED')
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state, cursor, pub = builder.make_state(step=0, entry_authority='ARMED', seq=1)
            window._runtime_client_store.apply(state, cursor, pub)
            window.snapshot_published_ns = time.monotonic_ns() - (MAX_AGE_NS + 2_000_000_000)
            window._runtime_client_store.mark_stale('E_RUNTIME_VIEW_STALE')
            app.processEvents()

            market_toolbar_text = window.dashboard.toolbar_status[0][1].text()
            self.assertIn('界面未更新', market_toolbar_text)
            self.assertNotIn('行情已滞后', market_toolbar_text)
            row_status = window.dashboard.market_overview.grid.item(0, 4).text()
            self.assertIn(row_status, {'上次快照已过期', '无法确认后台状态'})


class ViewSelectionAndIsolationInvariantTests(unittest.TestCase):
    def test_orders_panel_never_auto_selects_other_order_when_selected_disappears(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, order_count=6, trade_count=2, cycle_count=2)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state1, cursor1, pub1 = builder.make_state(step=0, seq=1)
            window._runtime_client_store.apply(state1, cursor1, pub1)
            app.processEvents()

            orders_panel = window.dashboard.orders
            binding = (builder.account_key, builder.boot_id)
            target_row = _find_row_by_role(orders_panel.current_table, 'ord-2')
            self.assertGreaterEqual(target_row, 0)
            orders_panel.current_table.selectRow(target_row)
            self.assertEqual(orders_panel.selected_order_ids(binding=binding), ['ord-2'])

            state2, cursor2, pub2 = builder.make_state(step=1, drop_order_ids={'ord-2'}, seq=2)
            window._runtime_client_store.apply(state2, cursor2, pub2)
            app.processEvents()

            self.assertEqual(orders_panel.selected_order_ids(binding=binding), [])

    def test_manual_panel_never_auto_selects_other_order_or_cycle_when_selected_disappears(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, order_count=6, trade_count=2, cycle_count=3)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state1, cursor1, pub1 = builder.make_state(step=0, seq=1)
            window._runtime_client_store.apply(state1, cursor1, pub1)
            app.processEvents()

            manual = window.dashboard.manual
            order_row = _find_row_by_role(manual.manual_tables['orders'], 'ord-2')
            cycle_row = _find_row_by_role(manual.manual_tables['cycles'], 'cyc-2')
            self.assertGreaterEqual(order_row, 0)
            self.assertGreaterEqual(cycle_row, 0)
            manual.manual_tables['orders'].selectRow(order_row)
            manual.manual_tables['cycles'].selectRow(cycle_row)
            self.assertEqual(manual.selected_manual_ids('orders'), ['ord-2'])
            self.assertEqual(manual.selected_manual_ids('cycles'), ['cyc-2'])

            state2, cursor2, pub2 = builder.make_state(
                step=1,
                drop_order_ids={'ord-2'},
                drop_cycle_ids={'cyc-2'},
                seq=2,
            )
            window._runtime_client_store.apply(state2, cursor2, pub2)
            app.processEvents()

            self.assertEqual(manual.selected_manual_ids('orders'), [])
            self.assertEqual(manual.selected_manual_ids('cycles'), [])

    def test_account_switch_and_boot_restart_isolate_state_and_reject_stale_history(self) -> None:
        builder1 = FakeRuntimeSnapshotBuilder(symbol_count=3, order_count=4, trade_count=2, cycle_count=2, boot_id='boot-1')
        with headless_workbench(profile=builder1.profile) as (window, app, _tmp):
            state1, cursor1, pub1 = builder1.make_state(step=0, seq=1)
            window._runtime_client_store.apply(state1, cursor1, pub1)
            app.processEvents()

            orders_panel = window.dashboard.orders
            target_row = _find_row_by_role(orders_panel.current_table, 'ord-1')
            self.assertGreaterEqual(target_row, 0)
            orders_panel.current_table.selectRow(target_row)
            self.assertEqual(orders_panel.selected_order_ids(binding=(builder1.account_key, 'boot-1')), ['ord-1'])

            history = window.dashboard.account_history
            history.account_history_binding = (builder1.account_key, 'boot-1', '2026-11-24')
            history.account_history_generation = 3
            history.account_history_pending.add('3:1')

            window.dashboard.reset_account_view()
            self.assertEqual(orders_panel.selected_order_ids(binding=(builder1.account_key, 'boot-1')), [])
            self.assertFalse(
                history._accepts_response(
                    {
                        'kind': 'history',
                        'request_id': '3:1',
                        'history_generation': 3,
                        'history_binding': (builder1.account_key, 'boot-1', '2026-11-24'),
                    }
                )
            )

            builder2 = FakeRuntimeSnapshotBuilder(
                symbol_count=3,
                order_count=4,
                trade_count=2,
                cycle_count=2,
                boot_id='boot-2',
            )
            state2, cursor2, pub2 = builder2.make_state(step=0, seq=1)
            window._runtime_client_store.apply(state2, cursor2, pub2)
            app.processEvents()

            self.assertEqual(orders_panel.selected_order_ids(binding=(builder2.account_key, 'boot-2')), [])
            self.assertFalse(
                history._accepts_response(
                    {
                        'kind': 'history',
                        'request_id': '4:1',
                        'history_generation': history.account_history_generation - 1,
                        'history_binding': (builder1.account_key, 'boot-1', '2026-11-24'),
                    }
                )
            )

    def test_log_source_handles_missing_truncated_and_unreadable_files_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = create_synthetic_run_directory(
                Path(tmp) / 'run-edge',
                account_key='TQKQ:perf-sim',
                boot_id='boot-perf-1',
                contracts=['DCE.p2701', 'SHFE.ag2702'],
                strategy_log_lines=10,
                blocking_log_lines=4,
            )
            builder = FakeRuntimeSnapshotBuilder(symbol_count=2, run_directory=run_dir)
            with headless_workbench(profile=builder.profile) as (window, app, _tmp):
                state, cursor, pub = builder.make_state(step=0, seq=1)
                window._runtime_client_store.apply(state, cursor, pub)
                app.processEvents()

                # Truncated / rotated log file: shrinks and changes content.
                strategy_log = run_dir / 'strategy-log.jsonl'
                strategy_log.write_text('{"incomplete_json":\n', encoding='utf-8')
                window._runtime_client_store.apply(*builder.make_state(step=1, mutate_quotes=True, seq=2))
                app.processEvents()

                # Locked log file raising PermissionError only for that path.
                orig_open = Path.open
                locked_target = strategy_log.resolve()

                def guarded_open(path_self: Path, *args, **kwargs):
                    if path_self.resolve() == locked_target:
                        raise PermissionError('simulated Windows file lock')
                    return orig_open(path_self, *args, **kwargs)

                with patch.object(Path, 'open', guarded_open):
                    window._runtime_client_store.apply(*builder.make_state(step=2, mutate_quotes=True, seq=3))
                    app.processEvents()

                # Missing log file.
                strategy_log.unlink()
                window._runtime_client_store.apply(*builder.make_state(step=3, mutate_quotes=True, seq=4))
                app.processEvents()
                window.dashboard.flush_log_worker()
                self.assertIsNotNone(window.view)

    def test_render_hotpath_performs_zero_main_thread_disk_io(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = create_synthetic_run_directory(
                Path(tmp) / 'run-hotpath',
                account_key='TQKQ:perf-sim',
                boot_id='boot-perf-1',
                contracts=['SHFE.ag2702', 'SHFE.cu2701', 'SHFE.rb2701'],
                strategy_log_lines=500,
                blocking_log_lines=100,
            )
            builder = FakeRuntimeSnapshotBuilder(symbol_count=3, run_directory=run_dir)
            with headless_workbench(profile=builder.profile) as (window, app, _tmp):
                window._runtime_client_store.apply(*builder.make_state(step=0, mutate_quotes=True, seq=1))
                app.processEvents()
                window.dashboard.flush_log_worker()

                main_tid = threading.get_ident()
                disk_io_calls = 0
                orig_stat = os.stat
                orig_open = Path.open
                orig_glob = Path.glob

                def counted_stat(path, *args, **kwargs):
                    nonlocal disk_io_calls
                    if threading.get_ident() == main_tid:
                        disk_io_calls += 1
                    return orig_stat(path, *args, **kwargs)

                def counted_open(path_self, *args, **kwargs):
                    nonlocal disk_io_calls
                    if threading.get_ident() == main_tid:
                        disk_io_calls += 1
                    return orig_open(path_self, *args, **kwargs)

                def counted_glob(path_self, *args, **kwargs):
                    nonlocal disk_io_calls
                    if threading.get_ident() == main_tid:
                        disk_io_calls += 1
                    return orig_glob(path_self, *args, **kwargs)

                with (
                    patch('os.stat', counted_stat),
                    patch.object(Path, 'open', counted_open),
                    patch.object(Path, 'glob', counted_glob),
                ):
                    for step in range(1, 16):
                        window._runtime_client_store.apply(
                            *builder.make_state(step=step, mutate_quotes=True, seq=step + 1)
                        )
                        app.processEvents()

                self.assertEqual(disk_io_calls, 0)

    def test_log_worker_rejects_stale_generation_and_cross_account_snapshots(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=2)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            window._runtime_client_store.apply(*builder.make_state(step=0, seq=1))
            app.processEvents()
            window.dashboard.flush_log_worker()
            window.dashboard.show_details(window.dashboard.log_tab)
            window.dashboard.flush_log_worker()

            baseline_snapshot = window.dashboard._log_snapshot
            baseline_lines = list(window.dashboard.visible_log_lines)
            stale_gen_snapshot = LogSnapshot(
                identity=(builder.account_key, builder.boot_id),
                binding=None,
                generation=window.dashboard._log_generation + 99,
                version=999,
                run_directory=Path('Z:/stale/run'),
                comparison_path=None,
                strategy_reasons=MappingProxyType({}),
                executor_lines=(WorkbenchLogLine('[10:00:00] [执行器] stale gen line', None, None),),
                comparison_product=(),
                comparison_dsv=(),
                full_loaded=True,
                source_available=True,
            )
            cross_account_snapshot = LogSnapshot(
                identity=('OTHER:acct', 'other-boot'),
                binding=None,
                generation=window.dashboard._log_generation,
                version=1000,
                run_directory=Path('Z:/other/run'),
                comparison_path=None,
                strategy_reasons=MappingProxyType({}),
                executor_lines=(WorkbenchLogLine('[10:00:00] [执行器] foreign acct line', None, None),),
                comparison_product=(),
                comparison_dsv=(),
                full_loaded=True,
                source_available=True,
            )
            window.dashboard._on_log_snapshot(stale_gen_snapshot)
            window.dashboard._on_log_snapshot(cross_account_snapshot)

            self.assertEqual(window.dashboard._log_snapshot, baseline_snapshot)
            self.assertEqual(window.dashboard.visible_log_lines, baseline_lines)

    def test_async_export_runs_off_main_thread_and_writes_output(self) -> None:
        import online_trader.runtime.export as export_mod

        builder = FakeRuntimeSnapshotBuilder(symbol_count=2)
        with headless_workbench(profile=builder.profile) as (window, app, tmp_path):
            window._runtime_client_store.apply(*builder.make_state(step=0, seq=1))
            app.processEvents()
            dashboard = window.dashboard
            dashboard.add_activity('异步导出测试记录')
            dashboard.show_details(dashboard.log_tab)
            dashboard.flush_log_worker()
            dashboard.diagnostics.render_snapshot()

            export_path = tmp_path / 'async_log_export.xlsx'
            main_tid = threading.get_ident()
            write_threads: list[int] = []
            orig_write = export_mod.write_export_bytes

            def spy_write(payload: bytes, path: str | Path, *, overwrite: bool = False):
                write_threads.append(threading.get_ident())
                return orig_write(payload, path, overwrite=overwrite)

            with (
                patch('online_trader.desktop.workbench_ui.diagnostics.QFileDialog.getSaveFileName', return_value=(str(export_path), '')),
                patch('online_trader.runtime.export.write_export_bytes', side_effect=spy_write),
            ):
                dashboard.export_log()
                self.assertTrue(dashboard.wait_for_exports(5_000))

            self.assertTrue(export_path.is_file())
            self.assertGreater(export_path.stat().st_size, 0)
            self.assertEqual(len(write_threads), 1)
            self.assertNotEqual(write_threads[0], main_tid)

    def test_client_state_store_suppresses_false_positive_domain_signals_on_identical_snapshots(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=5, order_count=8, trade_count=6, cycle_count=2)
        store = ClientStateStore()
        counts = {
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
        }
        for name in counts:
            getattr(store, name).connect(lambda *_a, n=name: counts.__setitem__(n, counts[n] + 1))

        for step in range(5):
            state, cursor, pub = builder.make_state(step=0, mutate_quotes=False, seq=1)
            store.apply(state, cursor, pub)
            if step == 0:
                self.assertTrue(bool(store.last_changed_domains))
            else:
                self.assertEqual(store.last_changed_domains, frozenset())

        self.assertEqual(counts['runtime_changed'], 5)
        for name in (
            'markets_changed',
            'orders_changed',
            'trades_changed',
            'positions_changed',
            'authority_changed',
            'configuration_changed',
            'receipts_changed',
        ):
            self.assertEqual(counts[name], 1, f'{name} triggered unexpectedly: {counts[name]}')

    def test_quote_only_ticks_skip_orders_resort_and_compute_quote_states_once_per_frame(self) -> None:
        import online_trader.desktop.workbench_layout as layout_mod
        import online_trader.desktop.workbench_ui.market_overview as market_overview_mod
        import online_trader.desktop.workbench_ui.orders as orders_mod

        builder = FakeRuntimeSnapshotBuilder(symbol_count=6, order_count=12, trade_count=8, cycle_count=2)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            orders_render_calls = 0
            sorted_orders_calls = 0
            mqs_calls = 0
            orig_orders_render = window.dashboard.orders.render
            orig_sorted_orders = orders_mod.sorted_orders
            orig_layout_mqs = layout_mod.market_quote_states
            orig_overview_mqs = market_overview_mod.market_quote_states

            def count_orders_render(*args, **kwargs):
                nonlocal orders_render_calls
                orders_render_calls += 1
                return orig_orders_render(*args, **kwargs)

            def count_sorted_orders(*args, **kwargs):
                nonlocal sorted_orders_calls
                sorted_orders_calls += 1
                return orig_sorted_orders(*args, **kwargs)

            def count_layout_mqs(*args, **kwargs):
                nonlocal mqs_calls
                mqs_calls += 1
                return orig_layout_mqs(*args, **kwargs)

            def count_overview_mqs(*args, **kwargs):
                nonlocal mqs_calls
                mqs_calls += 1
                return orig_overview_mqs(*args, **kwargs)

            with (
                patch.object(window.dashboard.orders, 'render', side_effect=count_orders_render),
                patch.object(orders_mod, 'sorted_orders', side_effect=count_sorted_orders),
                patch.object(layout_mod, 'market_quote_states', side_effect=count_layout_mqs),
                patch.object(market_overview_mod, 'market_quote_states', side_effect=count_overview_mqs),
            ):
                for step in range(10):
                    state, cursor, pub = builder.make_state(step=step, mutate_quotes=True, seq=step + 1)
                    window._runtime_client_store.apply(state, cursor, pub)
                    app.processEvents()

            self.assertEqual(orders_render_calls, 1)
            self.assertEqual(sorted_orders_calls, 1)
            self.assertLessEqual(mqs_calls, 10)

    def test_fill_selectable_preserves_scroll_and_supports_no_auto_fallback(self) -> None:
        from PySide6.QtWidgets import QApplication

        QApplication.instance() or QApplication([])
        grid = table(('ID', 'Name'))
        grid.resize(300, 120)
        rows = [(f'id-{i}', f'name-{i}') for i in range(40)]
        keys = [f'id-{i}' for i in range(40)]
        fill_selectable(grid, rows, keys, fallback_first=False)
        grid.setCurrentCell(25, 0)
        grid.verticalScrollBar().setValue(15)
        saved_scroll = grid.verticalScrollBar().value()

        # Re-populate keeping key id-25: scroll position and selection remain preserved.
        fill_selectable(grid, rows, keys, fallback_first=False)
        self.assertEqual(grid.currentRow(), 25)
        self.assertEqual(grid.verticalScrollBar().value(), saved_scroll)

        # Drop id-25: with fallback_first=False, selection clears instead of jumping to row 0.
        remaining_rows = [(f'id-{i}', f'name-{i}') for i in range(40) if i != 25]
        remaining_keys = [f'id-{i}' for i in range(40) if i != 25]
        fill_selectable(grid, remaining_rows, remaining_keys, fallback_first=False)
        self.assertEqual(grid.currentRow(), -1)
        self.assertEqual(grid.selectedItems(), [])
        grid.close()

    def test_unknown_order_and_limit_locked_exit_preserve_pending_status_without_claiming_closed(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, order_count=3, trade_count=1, cycle_count=1)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state, cursor, pub = builder.make_state(step=0, seq=1)
            state['view']['orders'][0].update(
                child_order_id='ord-unk',
                send_state='UNKNOWN',
                broker_state='NOT_SEEN',
                potential_remaining=1,
                terminal_confirmed=False,
            )
            state['view']['cycles'][0].update(
                remaining_quantity=2,
                target_remaining_quantity=0,
                exit_pending=True,
                exit_wait_reason='EXIT_WAITING_FOR_PRICE',
                exit_responsibility={'state': 'RETRY_SCHEDULED'},
            )
            code = state['view']['cycles'][0]['contract_id']
            state['view']['connection']['account_positions'] = [
                {
                    'contract_id': code,
                    'configured': True,
                    'actual_long': 2,
                    'actual_short': 0,
                    'target_long': 0,
                    'target_short': 0,
                    'excess_long': 2,
                    'excess_short': 0,
                    'status': 'DEFERRED_LIMIT_LOCKED',
                    'wait_reason': 'DEFERRED_LIMIT_LOCKED',
                }
            ]
            window._runtime_client_store.apply(state, cursor, pub)
            app.processEvents()

            orders_grid = window.dashboard.orders.current_table
            row_idx = _find_row_by_role(orders_grid, 'ord-unk')
            self.assertGreaterEqual(row_idx, 0)
            self.assertEqual(orders_grid.item(row_idx, 7).text(), '待核对（勿重复手动下单）')
            self.assertFalse(orders_grid.isRowHidden(row_idx))

            protection_grid = window.tables['protection']
            self.assertEqual(protection_grid.rowCount(), 1)
            self.assertEqual(protection_grid.item(0, 8).text(), '2')
            self.assertEqual(protection_grid.item(0, 9).text(), '0')

            manual_cycles = window.dashboard.manual.manual_tables['cycles']
            self.assertEqual(manual_cycles.rowCount(), 1)
            self.assertEqual(manual_cycles.item(0, 2).text(), '2')

            market_row = window.dashboard.market_overview.display_rows[code]
            self.assertIn(market_row.status, {'平仓待确认', '封板待平'})

    def test_exchange_halt_and_slow_unacked_order_sequence_preserves_ui_responsiveness(self) -> None:
        import online_trader.desktop.workbench_layout as layout_mod

        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, order_count=2, trade_count=1, cycle_count=1)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            code = builder.contracts[0]

            # Step 1: Active holding with fresh quotes -> top bar green "已更新".
            state0, cursor0, pub0 = builder.make_state(step=0, mutate_quotes=True, seq=1)
            state0['view']['cycles'][0].update(
                contract_id=code,
                remaining_quantity=2,
                target_remaining_quantity=2,
                exit_pending=False,
            )
            window._runtime_client_store.apply(state0, cursor0, pub0)
            app.processEvents()
            self.assertEqual(window.dashboard.toolbar_status[0][1].text(), '行情 已更新')
            self.assertIn('#14a163', window.dashboard.toolbar_status[0][0].styleSheet())

            # Step 2: Close order submitted and still NOT_SEEN -> exchange halt begins ("DEFERRED_HALTED").
            orders_grid = window.dashboard.orders.current_table
            for tick in range(1, 5):
                state, cursor, pub = builder.make_state(step=tick, mutate_quotes=True, seq=tick + 1)
                state['view']['orders'][0].update(
                    child_order_id='ord-slow',
                    contract_id=code,
                    effect='REDUCE',
                    send_state='CONFIRMED',
                    broker_state='NOT_SEEN',
                    potential_remaining=2,
                    terminal_confirmed=False,
                )
                state['view']['cycles'][0].update(
                    contract_id=code,
                    remaining_quantity=2,
                    target_remaining_quantity=0,
                    exit_pending=True,
                    exit_wait_reason='DEFERRED_HALTED',
                    exit_responsibility={'state': 'RETRY_SCHEDULED'},
                )
                state['view']['connection']['account_positions'] = [
                    {
                        'contract_id': code,
                        'configured': True,
                        'actual_long': 2,
                        'actual_short': 0,
                        'target_long': 0,
                        'target_short': 0,
                        'excess_long': 2,
                        'excess_short': 0,
                        'status': 'DEFERRED_HALTED',
                        'wait_reason': 'DEFERRED_HALTED',
                    }
                ]
                state['view']['markets'][0].update(
                    fresh=False,
                    symbol_health='STALE' if tick % 2 else 'WAITING_FIRST_QUOTE',
                )
                window._runtime_client_store.apply(state, cursor, pub)
                # Exercise user tab switching during halted close sequence without UI stalls.
                window.dashboard.tabs.setCurrentIndex(tick % window.dashboard.tabs.count())
                app.processEvents()

                self.assertNotEqual(window.dashboard.toolbar_status[0][1].text(), '行情 已更新')
                self.assertNotIn('#14a163', window.dashboard.toolbar_status[0][0].styleSheet())
                row_idx = _find_row_by_role(orders_grid, 'ord-slow')
                self.assertGreaterEqual(row_idx, 0)
                self.assertEqual(orders_grid.item(row_idx, 7).text(), '等待回报')
                self.assertEqual(window.tables['protection'].item(0, 8).text(), '2')
                self.assertEqual(window.dashboard.market_overview.display_rows[code].status, '平仓待确认')

            # Step 3: Trading resumes, slow order is accepted (ALIVE), then filled -> position closes cleanly.
            state_alive, cursor_alive, pub_alive = builder.make_state(step=5, mutate_quotes=True, seq=6)
            state_alive['view']['orders'][0].update(
                child_order_id='ord-slow',
                contract_id=code,
                effect='REDUCE',
                send_state='CONFIRMED',
                broker_state='ALIVE',
                potential_remaining=2,
                terminal_confirmed=False,
            )
            state_alive['view']['cycles'][0].update(
                contract_id=code,
                remaining_quantity=2,
                target_remaining_quantity=0,
                exit_pending=True,
            )
            window._runtime_client_store.apply(state_alive, cursor_alive, pub_alive)
            app.processEvents()
            self.assertEqual(window.dashboard.toolbar_status[0][1].text(), '行情 已更新')
            row_idx = _find_row_by_role(orders_grid, 'ord-slow')
            self.assertEqual(orders_grid.item(row_idx, 7).text(), '挂单')

            state_filled, cursor_filled, pub_filled = builder.make_state(
                step=6, mutate_quotes=True, drop_cycle_ids={'cyc-1'}, seq=7
            )
            state_filled['view']['orders'][0].update(
                child_order_id='ord-slow',
                contract_id=code,
                effect='REDUCE',
                send_state='CONFIRMED',
                broker_state='FILLED',
                potential_remaining=0,
                terminal_confirmed=True,
            )
            state_filled['view']['connection']['account_positions'] = []
            with patch.object(layout_mod, 'market_quote_states', wraps=layout_mod.market_quote_states) as mqs_spy:
                window._runtime_client_store.apply(state_filled, cursor_filled, pub_filled)
                app.processEvents()
                self.assertLessEqual(mqs_spy.call_count, 1)

            self.assertEqual(window.dashboard.toolbar_status[0][1].text(), '行情 已更新')
            self.assertEqual(window.tables['protection'].rowCount(), 0)
            row_idx = _find_row_by_role(orders_grid, 'ord-slow')
            self.assertGreaterEqual(row_idx, 0)
            self.assertEqual(orders_grid.item(row_idx, 7).text(), '全部成交')
            self.assertEqual(window.dashboard.hang_monitor.dump_count, 0)

    def test_high_rate_64_symbol_quote_burst_enforces_no_io_and_no_redundant_orders_render(self) -> None:
        import online_trader.desktop.workbench_ui.orders as orders_mod

        builder = FakeRuntimeSnapshotBuilder(symbol_count=MAX_SYMBOLS, order_count=60, trade_count=60, cycle_count=8)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            log_hotpath_calls = 0
            disk_io_calls = 0
            orders_render_calls = 0
            sorted_orders_calls = 0
            main_tid = threading.get_ident()
            in_layout_render = [False]

            orig_layout_render = window.dashboard.render
            orig_latest_run = window.dashboard.log_source.latest_run
            orig_logged_reasons = window.dashboard.log_source.logged_strategy_reasons
            orig_orders_render = window.dashboard.orders.render
            orig_sorted_orders = orders_mod.sorted_orders
            orig_os_stat = os.stat
            orig_path_open = Path.open
            orig_path_glob = Path.glob

            def wrapped_layout_render(*args, **kwargs):
                in_layout_render[0] = True
                try:
                    return orig_layout_render(*args, **kwargs)
                finally:
                    in_layout_render[0] = False

            def count_stat(path, *args, **kwargs):
                nonlocal disk_io_calls
                if in_layout_render[0] and threading.get_ident() == main_tid:
                    disk_io_calls += 1
                return orig_os_stat(path, *args, **kwargs)

            def count_open(path_self, *args, **kwargs):
                nonlocal disk_io_calls
                if in_layout_render[0] and threading.get_ident() == main_tid:
                    disk_io_calls += 1
                return orig_path_open(path_self, *args, **kwargs)

            def count_glob(path_self, *args, **kwargs):
                nonlocal disk_io_calls
                if in_layout_render[0] and threading.get_ident() == main_tid:
                    disk_io_calls += 1
                return orig_path_glob(path_self, *args, **kwargs)

            def count_latest_run(*args, **kwargs):
                nonlocal log_hotpath_calls
                log_hotpath_calls += 1
                return orig_latest_run(*args, **kwargs)

            def count_logged_reasons(*args, **kwargs):
                nonlocal log_hotpath_calls
                log_hotpath_calls += 1
                return orig_logged_reasons(*args, **kwargs)

            def count_orders_render(*args, **kwargs):
                nonlocal orders_render_calls
                orders_render_calls += 1
                return orig_orders_render(*args, **kwargs)

            def count_sorted_orders(*args, **kwargs):
                nonlocal sorted_orders_calls
                sorted_orders_calls += 1
                return orig_sorted_orders(*args, **kwargs)

            # Prime once outside measured steady quote-only burst.
            init_state, init_cursor, init_pub = builder.make_state(step=0, mutate_quotes=True, seq=1)
            window._runtime_client_store.apply(init_state, init_cursor, init_pub)
            app.processEvents()

            with (
                patch.object(window.dashboard, 'render', side_effect=wrapped_layout_render),
                patch.object(os, 'stat', count_stat),
                patch.object(Path, 'open', count_open),
                patch.object(Path, 'glob', count_glob),
                patch.object(window.dashboard.log_source, 'latest_run', side_effect=count_latest_run),
                patch.object(window.dashboard.log_source, 'logged_strategy_reasons', side_effect=count_logged_reasons),
                patch.object(window.dashboard.orders, 'render', side_effect=count_orders_render),
                patch.object(orders_mod, 'sorted_orders', side_effect=count_sorted_orders),
            ):
                for step in range(1, 51):
                    state, cursor, pub = builder.make_state(step=step, mutate_quotes=True, seq=step + 1)
                    window._runtime_client_store.apply(state, cursor, pub)
                    app.processEvents()

            self.assertEqual(log_hotpath_calls, 0)
            self.assertEqual(disk_io_calls, 0)
            self.assertEqual(orders_render_calls, 0)
            self.assertEqual(sorted_orders_calls, 0)
            self.assertEqual(window.dashboard.hang_monitor.dump_count, 0)
            self.assertEqual(window.dashboard.market_overview.grid.rowCount(), MAX_SYMBOLS)


class ViewPureStateDerivationTests(unittest.TestCase):
    def test_quote_health_classification_and_mixed_aggregation_fail_closed(self) -> None:
        self.assertEqual(len(QuoteHealth), 11)
        for health in QuoteHealth:
            label = QUOTE_HEALTH_LABELS[health]
            self.assertIs(normalize_quote_health(health), health)
            self.assertIs(normalize_quote_health(health.value), health)
            self.assertIs(normalize_quote_health(label), health)
        self.assertIs(normalize_quote_health('未知枚举'), QuoteHealth.UNKNOWN)

        # Unknown state must fail closed with alert=True, good=False.
        unknown = derive_market_health_display(
            [QuoteHealth.FRESH, '未定义异常状态'],
            available=True,
            stale=False,
            owner_state=None,
            snapshot_age=0,
        )
        self.assertFalse(unknown.good)
        self.assertTrue(unknown.alert)
        self.assertEqual(unknown.label, '1 个合约行情异常')

        # Exhaustively verify every non-FRESH standalone state never produces green "已更新".
        expected_non_fresh = [
            (QuoteHealth.STALE, '1 个合约滞后', True),
            (QuoteHealth.BACKLOGGED, '1 个合约处理积压', True),
            (QuoteHealth.CLOCK_ERROR, '1 个合约时钟异常', True),
            (QuoteHealth.INVALID, '1 个合约报价异常', True),
            (QuoteHealth.SESSION_MISMATCH, '1 个合约跨盘段报价', True),
            (QuoteHealth.UNKNOWN, '1 个合约行情异常', True),
            (QuoteHealth.WAITING_FIRST_QUOTE, '等待首笔报价', False),
            (QuoteHealth.WAITING, '等待行情', False),
            (QuoteHealth.QUIET, '盘口静默', False),
            (QuoteHealth.CLOSED, '休市', False),
        ]
        for health, expected_label, expected_alert in expected_non_fresh:
            display = derive_market_health_display(
                [health],
                available=True,
                stale=False,
                owner_state=None,
                snapshot_age=0,
            )
            self.assertFalse(display.good, f'{health} must never report good=True')
            self.assertEqual(display.label, expected_label)
            self.assertEqual(display.alert, expected_alert)

        # Mixed contracts: hard anomaly or soft non-fresh state overrides FRESH on sibling contract.
        mixed_cases = [
            ([QuoteHealth.FRESH, QuoteHealth.INVALID], '1 个合约报价异常', False, True),
            ([QuoteHealth.FRESH, QuoteHealth.CLOCK_ERROR], '1 个合约时钟异常', False, True),
            ([QuoteHealth.FRESH, QuoteHealth.SESSION_MISMATCH], '1 个合约跨盘段报价', False, True),
            ([QuoteHealth.FRESH, QuoteHealth.WAITING_FIRST_QUOTE], '等待首笔报价', False, False),
            ([QuoteHealth.FRESH, QuoteHealth.QUIET], '盘口静默', False, False),
            ([QuoteHealth.FRESH, QuoteHealth.CLOSED], '已更新', True, False),
            ([QuoteHealth.FRESH, QuoteHealth.FRESH], '已更新', True, False),
        ]
        for inputs, label, good, alert in mixed_cases:
            display = derive_market_health_display(
                inputs,
                available=True,
                stale=False,
                owner_state=None,
                snapshot_age=0,
            )
            self.assertEqual((display.label, display.good, display.alert), (label, good, alert))

        # Verify structured classification agrees with localized labels.
        markets = {
            'A': {'fresh': True, 'symbol_health': 'FRESH'},
            'B': {'fresh': False, 'symbol_health': 'INVALID_QUOTE'},
            'C': {'fresh': False, 'quote_time_reason': 'QUOTE_LEADS_LOCAL_UTC'},
            'D': {'fresh': False, 'local_market_wait_ns': 123},
        }
        health_map = market_quote_health(markets, markets.keys(), {})
        self.assertEqual(
            health_map,
            {
                'A': QuoteHealth.FRESH,
                'B': QuoteHealth.INVALID,
                'C': QuoteHealth.CLOCK_ERROR,
                'D': QuoteHealth.BACKLOGGED,
            },
        )
        self.assertEqual(
            market_quote_states(markets, markets.keys(), {}),
            {k: QUOTE_HEALTH_LABELS[v] for k, v in health_map.items()},
        )

    def test_derive_connection_display_and_tray_status(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, entry_authority='ARMED')
        state, _cursor, _pub = builder.make_state(step=0, entry_authority='ARMED', seq=1)
        view = state['view']

        armed = derive_connection_display(
            view,
            stale=False,
            truncated=False,
            owner_lifecycle=None,
            connection_recovery_source=None,
            open_position_qty=0,
        )
        self.assertEqual(armed.state, '人工开仓已启用')
        self.assertEqual(armed.health, '已连接')
        self.assertEqual(armed.clock, '无已知异常')
        self.assertEqual(armed.sync_label, '已同步')
        self.assertTrue(armed.available)
        self.assertTrue(armed.strategy_good)
        self.assertFalse(armed.strategy_alert)
        self.assertEqual(armed.tray_status, 'running')
        self.assertEqual(derive_tray_status(view, stale=False), 'running')

        crashed = derive_connection_display(
            view,
            stale=True,
            truncated=False,
            owner_lifecycle={'state': 'OWNER_CRASHED', 'error_code': 'E_TEST'},
            connection_recovery_source=None,
            open_position_qty=2,
        )
        self.assertEqual(crashed.state, '后台已异常退出')
        self.assertIn('E_TEST', crashed.description)
        self.assertEqual(crashed.health, '已退出')
        self.assertEqual(crashed.sync_label, '未同步')
        self.assertFalse(crashed.available)
        self.assertFalse(crashed.strategy_good)
        self.assertEqual(crashed.tray_status, 'error')
        self.assertEqual(
            derive_tray_status(view, stale=False, owner_lifecycle={'state': 'OWNER_CRASHED'}),
            'error',
        )

        stopped = derive_connection_display(
            view,
            stale=False,
            truncated=False,
            owner_lifecycle={'state': 'OWNER_STOPPED'},
            connection_recovery_source=None,
            open_position_qty=0,
        )
        self.assertFalse(stopped.available)
        self.assertFalse(stopped.strategy_good)
        self.assertEqual(stopped.sync_label, '未同步')
        self.assertEqual(stopped.tray_status, 'idle')

        reconnecting = derive_connection_display(
            view,
            stale=False,
            truncated=False,
            owner_lifecycle={'state': 'VIEW_RECONNECTING'},
            connection_recovery_source=None,
            open_position_qty=0,
        )
        self.assertEqual(reconnecting.state, '视图重连中')
        self.assertEqual(reconnecting.health, '状态未知')
        self.assertFalse(reconnecting.available)
        self.assertFalse(reconnecting.strategy_good)
        self.assertTrue(reconnecting.strategy_alert)
        self.assertEqual(reconnecting.sync_label, '待核对')
        self.assertEqual(
            derive_tray_status(view, stale=False, owner_lifecycle={'state': 'VIEW_RECONNECTING'}),
            'error',
        )

        for source, expected_state, expected_sync in (
            ('owner', '工作台重连中', '同步中'),
            ('broker', '柜台重连中', '同步中'),
        ):
            rec = derive_connection_display(
                view,
                stale=False,
                truncated=False,
                owner_lifecycle=None,
                connection_recovery_source=source,
                open_position_qty=0,
            )
            self.assertEqual(rec.state, expected_state)
            self.assertEqual(rec.sync_label, expected_sync)
            self.assertFalse(rec.available)
            self.assertFalse(rec.strategy_good)
            self.assertTrue(rec.strategy_alert)
            self.assertEqual(rec.tray_status, 'error')
            self.assertEqual(
                derive_tray_status(view, stale=False, connection_recovery_source=source),
                'error',
            )

        syncing_view = dict(view) | {'connection': dict(view['connection']) | {'synchronized': False}}
        syncing = derive_connection_display(
            syncing_view,
            stale=False,
            truncated=False,
            owner_lifecycle=None,
            connection_recovery_source=None,
            open_position_qty=0,
        )
        self.assertEqual(syncing.state, '正在核对')
        self.assertEqual(syncing.sync_label, '同步中')
        self.assertFalse(syncing.strategy_good)
        self.assertTrue(syncing.strategy_alert)

        recovery_paused_view = dict(view) | {
            'entry_authority': 'ARMED',
            'strategy_intent': 'RUNNING',
            'connection': dict(view['connection']) | {'recovery_required': True},
        }
        recovery_paused = derive_connection_display(
            recovery_paused_view,
            stale=False,
            truncated=False,
            owner_lifecycle=None,
            connection_recovery_source=None,
            open_position_qty=1,
        )
        self.assertEqual(recovery_paused.state, '策略已因异常暂停')
        self.assertEqual(recovery_paused.sync_label, '待核对')
        self.assertFalse(recovery_paused.strategy_good)
        self.assertTrue(recovery_paused.strategy_alert)
        self.assertEqual(recovery_paused.tray_status, 'error')

        truncated_disp = derive_connection_display(
            view,
            stale=False,
            truncated=True,
            owner_lifecycle=None,
            connection_recovery_source=None,
            open_position_qty=0,
        )
        self.assertEqual(truncated_disp.sync_label, '待核对')
        self.assertFalse(truncated_disp.strategy_good)
        self.assertTrue(truncated_disp.strategy_alert)
        self.assertEqual(truncated_disp.tray_status, 'error')
        self.assertEqual(derive_tray_status(dict(view) | {'truncated': True}, stale=False), 'error')

        storage_bad_view = dict(view) | {'connection': dict(view['connection']) | {'storage_failed': True}}
        storage_bad = derive_connection_display(
            storage_bad_view,
            stale=False,
            truncated=False,
            owner_lifecycle=None,
            connection_recovery_source=None,
            open_position_qty=0,
        )
        self.assertEqual(storage_bad.sync_label, '待核对')
        self.assertEqual(storage_bad.tray_status, 'error')
        self.assertEqual(derive_tray_status(storage_bad_view, stale=False), 'error')

        draining_view = dict(view) | {'entry_authority': 'DISARMED', 'runtime_mode': 'DRAINING'}
        draining = derive_connection_display(
            draining_view,
            stale=False,
            truncated=False,
            owner_lifecycle=None,
            connection_recovery_source=None,
            open_position_qty=3,
        )
        self.assertEqual(draining.state, '已停止新开仓')
        self.assertIn('收尾保护中', draining.description)
        self.assertIn('3 手', draining.description)
        self.assertEqual(derive_tray_status(draining_view, stale=False), 'idle')

        clock_bad_view = dict(view) | {'connection': dict(view['connection']) | {'clock_fault': 'NTP_SKEW'}}
        clock_bad = derive_connection_display(
            clock_bad_view,
            stale=False,
            truncated=False,
            owner_lifecycle=None,
            connection_recovery_source=None,
            open_position_qty=0,
        )
        self.assertEqual(clock_bad.clock, '异常')
        self.assertEqual(derive_tray_status(clock_bad_view, stale=False), 'error')

    def test_attention_summary_fault_branches_expose_actionable_recovery_and_buttons(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3)
        base_state, _cursor, _pub = builder.make_state(step=0, seq=1)
        base_view = base_state['view']
        owner_fault_code = next(iter(OWNER_RECOVERY_MESSAGES))

        fault_cases = [
            ('OWNER_CRASHED', base_view, False, False, {'state': 'OWNER_CRASHED', 'error_code': 'E_BOOM'}),
            ('OWNER_STOPPED', base_view, False, False, {'state': 'OWNER_STOPPED'}),
            ('OWNER_UNRESPONSIVE', base_view, False, False, {'state': 'OWNER_UNRESPONSIVE'}),
            ('VIEW_RECONNECTING', base_view, False, False, {'state': 'VIEW_RECONNECTING'}),
            ('stale', base_view, True, False, {}),
            ('truncated', base_view, False, True, {}),
            (
                'storage_failed',
                dict(base_view) | {'connection': dict(base_view['connection']) | {'storage_failed': True}},
                False,
                False,
                {},
            ),
            (
                'clock_fault',
                dict(base_view) | {'connection': dict(base_view['connection']) | {'clock_fault': 'NTP_SKEW'}},
                False,
                False,
                {},
            ),
            (
                'CROSS_DAY_MANUAL_REVIEW_REQUIRED',
                dict(base_view)
                | {'blocks': [{'active': True, 'reason_code': 'CROSS_DAY_MANUAL_REVIEW_REQUIRED'}]},
                False,
                False,
                {},
            ),
            (
                'owner_faults',
                dict(base_view) | {'blocks': [{'active': True, 'reason_code': owner_fault_code}]},
                False,
                False,
                {},
            ),
            (
                'RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT',
                dict(base_view)
                | {'blocks': [{'active': True, 'reason_code': 'RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT'}]},
                False,
                False,
                {},
            ),
            (
                'recovery_required',
                dict(base_view) | {'connection': dict(base_view['connection']) | {'recovery_required': True}},
                False,
                False,
                {},
            ),
            (
                'unknown_orders',
                dict(base_view)
                | {'orders': [dict(base_view['orders'][0]) | {'send_state': 'UNKNOWN'}]},
                False,
                False,
                {},
            ),
        ]
        for label, case_view, is_stale, is_truncated, lifecycle in fault_cases:
            att = attention_summary(
                case_view,
                [],
                stale=is_stale,
                truncated=is_truncated,
                issue='',
                owner_lifecycle=lifecycle,
                snapshot_age=12 if is_stale else 0,
            )
            self.assertIsNotNone(att, f'{label} must produce an attention banner')
            assert att is not None
            self.assertTrue(att['title'], f'{label} must have non-empty title')
            self.assertTrue(att['items'], f'{label} must have explanation items')
            self.assertTrue(
                bool(att['reconcile']) or att['detail_target'] is not None,
                f'{label} must expose a real recovery or detail button target',
            )

        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            for mode in ('truncated', 'storage_failed'):
                state, cursor, pub = builder.make_state(step=1, seq=2)
                if mode == 'truncated':
                    state['view']['truncated'] = True
                else:
                    state['view']['connection']['storage_failed'] = True
                window._runtime_client_store.apply(state, cursor, pub)
                app.processEvents()
                panel = window.dashboard.home_header_panel
                self.assertFalse(panel.home_detail_button.isHidden(), f'{mode} must show detail button')
                self.assertTrue(panel.home_detail_button.isEnabled(), f'{mode} detail button must be enabled')
                window.dashboard.tabs.setCurrentIndex(0)
                panel.home_detail_button.click()
                app.processEvents()
                self.assertEqual(
                    window.dashboard.tabs.tabText(window.dashboard.tabs.currentIndex()),
                    '日志与诊断',
                )
                # Strategy toolbar dot must not show green in fault/truncated state.
                self.assertNotIn('#14a163', window.dashboard.toolbar_status[2][0].styleSheet())

    def test_derive_market_health_display_separates_ui_staleness_from_owner_lag(self) -> None:
        stale_ui = derive_market_health_display(
            ['新鲜', '新鲜'],
            available=False,
            stale=True,
            owner_state=None,
            snapshot_age=9,
        )
        self.assertEqual(stale_ui.label, '界面未更新 9 秒')
        self.assertNotIn('行情已滞后', stale_ui.label)

        owner_lag = derive_market_health_display(
            ['新鲜', '行情已滞后'],
            available=True,
            stale=False,
            owner_state=None,
            snapshot_age=0,
        )
        self.assertEqual(owner_lag.label, '1 个合约滞后')
        self.assertTrue(owner_lag.alert)

        halted = derive_market_health_display(
            ['休市', '休市'],
            available=True,
            stale=False,
            owner_state=None,
            snapshot_age=0,
        )
        self.assertEqual(halted.label, '休市')
        self.assertFalse(halted.alert)


class ViewBaselineHarnessTests(unittest.TestCase):
    def test_repeated_open_close_cleans_up_threads_and_timers(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=3, order_count=4, trade_count=4, cycle_count=1)
        for step in range(3):
            with headless_workbench(profile=builder.profile) as (window, app, _tmp):
                state, cursor, pub = builder.make_state(step=step, mutate_quotes=True, seq=step + 1)
                window._runtime_client_store.apply(state, cursor, pub)
                app.processEvents()
                hang_thread = window.dashboard.hang_monitor._thread
                log_worker = window.dashboard.log_worker
                export_manager = window.dashboard.export_manager
                timers = (
                    window.dashboard.diagnostics._log_poll_timer,
                    window.dashboard.account_history.sync_schedule_timer,
                    window.dashboard._workspace_clock_timer,
                    window.timer,
                    window.monitor_timer,
                    window.connection_retry_timer,
                )
            if hang_thread is not None:
                self.assertFalse(hang_thread.is_alive())
            self.assertFalse(log_worker.isRunning())
            self.assertFalse(export_manager.is_busy())
            for timer in timers:
                try:
                    self.assertFalse(timer.isActive())
                except RuntimeError:
                    pass

    def test_view_perf_baseline_quick_smoke(self) -> None:
        report = run_view_perf_baseline(quick=True)
        self.assertEqual(report['schema_version'], SCHEMA_VERSION)
        by_name = {item['scenario']: item for item in report['scenarios']}
        self.assertEqual(
            set(by_name),
            {
                'steady_11_identical',
                'quote_ticks_11',
                'quote_ticks_64_with_logs',
                'diagnostics_log_refresh',
                'open_close_lifecycle',
            },
        )
        steady = by_name['steady_11_identical']
        self.assertGreater(steady['render_view_ms']['count'], 0)
        self.assertEqual(steady['hang_dump_count'], 0)
        self.assertIn('markets_changed', steady['domain_signal_counts'])
        self.assertEqual(by_name['open_close_lifecycle']['leak_count'], 0)


if __name__ == '__main__':
    unittest.main()
