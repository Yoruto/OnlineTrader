"""Offline unit tests for PR 1-4 sync, projection, rendering, and IPC optimizations."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import os
from pathlib import Path
from queue import Queue
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from online_trader.contracts.codec import content_hash  # noqa: E402
from online_trader.desktop.runtime_client.state import ClientStateStore  # noqa: E402
from online_trader.desktop.workbench_shell.commands import WorkbenchCommandsCoordinator  # noqa: E402
from online_trader.desktop.workbench_ui.manual import ManualTradeActions, ManualTradingPanel  # noqa: E402
from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding  # noqa: E402
from online_trader.dsv_runtime.runner import DsvSession  # noqa: E402
from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner  # noqa: E402
import online_trader.dsv_runtime.standalone_owner as standalone_owner_mod  # noqa: E402
from online_trader.dsv_runtime.standalone_projection import workbench_view  # noqa: E402
from online_trader.errors import TraderError  # noqa: E402
from online_trader.runtime.control_server import ControlServer  # noqa: E402
from online_trader.runtime.account_cache import BrokerHistoryWriter, initialize_cache  # noqa: E402
from online_trader.runtime.account_publication import AccountPublication  # noqa: E402
from online_trader.runtime.owner_tick import execute_owner_tick  # noqa: E402
from online_trader.transport.runtime_view import ViewHistory  # noqa: E402
from online_trader.transport.workbench_snapshot import (  # noqa: E402
    WorkbenchPublication,
    read_workbench_publication,
)
from qa.target_owner.offline_runtime import CONTRACT, DAY, OfflineAdapter, frame, profile  # noqa: E402
from qa.view_perf_baseline import FakeRuntimeSnapshotBuilder, headless_workbench  # noqa: E402


def _make_broker_snapshot(
    account_key: str,
    *,
    snapshot_id: str,
    balance: str = '100000',
    source_epoch: int = 1,
    trading_day: str = DAY,
) -> dict:
    return {
        'account_key': account_key,
        'snapshot_id': snapshot_id,
        'trading_day': trading_day,
        'gateway_identity': 'offline-gateway',
        'source_epoch': source_epoch,
        'complete': True,
        'funds': {'balance': balance, 'available': balance, 'margin': '0', 'commission': '0'},
        'positions': [],
        'orders': [],
        'trades': [],
    }


def _make_standalone_owner(tmpdir: str, *, balance: str = '200000') -> tuple[StandaloneDsvOwner, dict]:
    root = Path(tmpdir)
    prof = profile()
    account_key = 'DEV:opt-owner'
    boot_id = 'boot-opt-1'
    binding = StandaloneOwnerBinding(
        account_key=account_key,
        provider='OFFLINE',
        boot_id=boot_id,
        runtime_lock=SimpleNamespace(matches=lambda: True),  # type: ignore[arg-type]
        account_lock=SimpleNamespace(matches=lambda key: key == account_key),  # type: ignore[arg-type]
    )
    adapter = OfflineAdapter(Queue(), profile=prof)
    session = DsvSession(
        root / 'session.sqlite',
        account_key=account_key,
        provider='OFFLINE',
        trading_day=DAY,
        profile=prof,
        port=adapter,
    )
    session._scope['runtime_boot_id'] = boot_id
    conn_state = {'calls': 0, 'source_epoch': 1, 'balance': balance}

    class FakeConnection:
        broker_connected = True
        read_only = False

        @property
        def source_epoch(self):
            return conn_state['source_epoch']

        def complete(self):
            return True

        def snapshot(self):
            conn_state['calls'] += 1
            return _make_broker_snapshot(
                account_key,
                snapshot_id=f"snap-{conn_state['source_epoch']}-{conn_state['calls']}",
                balance=conn_state['balance'],
                source_epoch=conn_state['source_epoch'],
            )

    owner = StandaloneDsvOwner(
        session,
        adapter,
        FakeConnection(),
        prof,
        binding,
        configuration_revision='1',
    )
    return owner, conn_state


class _FakeCloseHost:
    def __init__(self, *, view: dict, runtime: dict | None, store_connected: bool = True) -> None:
        self.pipe_name = 'test-pipe'
        self.view = view
        self.selected_account = None
        self.paired_launcher = None
        self.receipt_identity = None
        self.dashboard = SimpleNamespace(manual=SimpleNamespace(price_mode=lambda: 'OPPONENT'))
        self.tables = {}
        self.cycles = None

        class _NoticeLabel:
            def __init__(self) -> None:
                self._text = ''

            def setText(self, msg: str) -> None:
                self._text = msg

            def text(self) -> str:
                return self._text

        self.notice_label = _NoticeLabel()
        self._stale = False
        self._boot = view['kernel_boot_id']
        self._control_notice = None
        self._base_cycle_ids: list[str] = []
        self._runtime_client_store = SimpleNamespace(runtime=runtime) if store_connected else None
        self._runtime_command_bus = object()
        self._diagnostic_sink = None
        self._diagnostic_account_pseudonym = None
        self.sent: list[tuple[str, dict, dict]] = []
        self.feedback: list[str] = []
        self.jobs: list[tuple[str, object]] = []

        class _InputDialog:
            @staticmethod
            def getItem(_parent, _title, _label, choices, editable=False):
                return choices[0], True

            @staticmethod
            def getInt(_parent, _title, _label, value, _min, maximum):
                return min(2, maximum), True

        class _MessageBox:
            Yes = 1

            @staticmethod
            def question(_parent, _title, _message):
                return 1

        self._input_cls = _InputDialog
        self._msg_cls = _MessageBox
        self.commands = WorkbenchCommandsCoordinator(self)  # type: ignore[arg-type]

    def message_box_cls(self):
        return self._msg_cls

    def input_dialog_cls(self):
        return self._input_cls

    def file_dialog_cls(self):
        return object

    def format_display_cell(self, _key: str, value: object) -> str:
        return str(value)

    def published_snapshot_expired(self) -> bool:
        return False

    def show_home_feedback(self, message: str) -> None:
        self.feedback.append(message)

    def cancel_timed_start(self) -> None:
        pass

    def open_session(self) -> None:
        pass

    def _start_job(self, action: str, args: object = None, **_kwargs: object) -> None:
        self.jobs.append((action, args))

    def policy(self, kind: str) -> str:
        return 'target-execution-current-boot' if kind == 'EXECUTION' else 'target-authority-current-boot'

    def send(self, operation: str, scope: dict, parameters: dict) -> None:
        self.sent.append((operation, dict(scope), dict(parameters)))

    def _action(self, callback) -> None:
        self.commands.run_action(callback)

    def _command_binding(self) -> tuple:
        return self.commands.command_binding()

    def arm(self) -> None:
        pass

    def _target_execution_core(self) -> bool:
        return self.commands.target_execution_core()

    def _cycle_target_revision(self, row: dict) -> str | None:
        return self.commands.cycle_target_revision(row)

    def _manual_close_params(self, cycle_id: str, quantity: int, row: dict, *, include_price_mode: bool = True) -> dict:
        return self.commands.manual_close_params(cycle_id, quantity, row, include_price_mode=include_price_mode)

    def _request_close_positions(self, *, after: str | None = None, bulk: bool = False) -> None:
        self.commands.request_close_positions(after=after, bulk=bulk)

    def _review_close_positions(self, request: tuple, page: dict) -> None:
        self.commands.review_close_positions(request, page)

    def _confirm_manual_close_all(self, cycles) -> None:
        self.commands.confirm_manual_close_all(cycles)

    def cancel_manual_children(self, _ids) -> None:
        pass


class DegradedClosePositionsTests(unittest.TestCase):
    def _truncated_view(self) -> dict:
        return {
            'account_key': 'DEV:close-test',
            'kernel_boot_id': 'boot-close-1',
            'detail_unavailable': 'CURRENT_STATE_OVERSIZE',
            'truncated': True,
            'cycles': [],
            'configuration': {
                'execution_core': 'DSV_TARGET_EXECUTION',
                'rule_set_id': 'DSV_TARGET_EXECUTION',
                'config_revision': '1',
                'manual_close_price_mode': 'OPPONENT',
            },
        }

    def test_standalone_truncated_close_selected_and_close_all_use_base_records(self) -> None:
        view = self._truncated_view()
        base = {
            'records': [
                {
                    'record_type': 'CYCLE',
                    'position_cycle_id': 'cyc-oversize-1',
                    'contract_id': CONTRACT,
                    'direction': 'LONG',
                    'remaining_quantity': 3,
                    'plan_revision': '7',
                    'takeover_state': None,
                },
            ],
        }
        host = _FakeCloseHost(view=view, runtime={'base': base, 'view': view})

        host.commands.close_selected()
        self.assertEqual(len(host.sent), 1)
        op, scope, params = host.sent[0]
        self.assertEqual(op, 'MANUAL_CLOSE')
        self.assertEqual(scope, {'scope_type': 'CYCLE', 'scope_ids': ['cyc-oversize-1']})
        self.assertEqual(params['quantity'], 2)
        self.assertEqual(params['external_takeover_id'], 'target-rev-7')

        host.sent.clear()
        host.commands.manual_close_all()
        self.assertEqual(len(host.sent), 1)
        op_all, scope_all, params_all = host.sent[0]
        self.assertEqual(op_all, 'MANUAL_CLOSE_ALL')
        self.assertEqual(scope_all, {'scope_type': 'ACCOUNT', 'scope_ids': []})
        self.assertEqual(params_all['positions'], {'cyc-oversize-1:rev:7': 3})

    def test_standalone_truncated_missing_base_fails_closed_via_action_wrapper(self) -> None:
        view = self._truncated_view()
        host = _FakeCloseHost(view=view, runtime=None)
        host.commands.close_selected()
        self.assertEqual(host.sent, [])
        self.assertIn('E_NOT_READY', host.notice_label.text())
        self.assertNotIn('没有可平的自有持仓', host.notice_label.text())

    def test_manual_panel_close_bypasses_stale_selection_when_detail_unavailable(self) -> None:
        from PySide6.QtWidgets import QApplication

        QApplication.instance() or QApplication([])
        called: list[str] = []
        panel = ManualTradingPanel(
            actions=ManualTradeActions(
                open_order=lambda *_a: None,
                close_cycle=lambda *_a: None,
                close_positions=lambda: called.append('close_positions'),
                close_all=lambda: None,
                cancel_orders=lambda *_a: None,
                cancel_account=lambda: None,
            ),
            get_current_view=lambda: {'detail_unavailable': 'CURRENT_STATE_OVERSIZE'},
            get_names=lambda: {CONTRACT: '棕榈油'},
            allows_operation=lambda _op: True,
        )
        self.assertIsNone(panel._selection_binding)
        panel.close_manual_position(None)
        self.assertEqual(called, ['close_positions'])


class OwnerAndProjectionHotPathTests(unittest.TestCase):
    def test_lightweight_readers_avoid_session_snapshot_and_preserve_sequence_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            owner, _ = _make_standalone_owner(tmpdir)
            try:
                owner.session._state['sequence'] = 4
                owner._projection_seq = 19

                with patch.object(
                    owner.session,
                    'snapshot',
                    side_effect=AssertionError('session.snapshot must not be called'),
                ):
                    summary = owner.health_summary()
                    self.assertEqual(owner.durable_sequence(), 4)
                    self.assertEqual(owner.projection_sequence(), 19)
                    self.assertEqual(owner.revisions['state_revision'], '4')
                    self.assertEqual(summary['sequence'], 4)
                    self.assertEqual(summary['projection_seq'], 19)
                    self.assertEqual(summary['kernel_state'], 'READY')

                off_thread_error: list[TraderError] = []

                def worker() -> None:
                    try:
                        owner.health_summary()
                    except TraderError as exc:
                        off_thread_error.append(exc)

                thread = threading.Thread(target=worker)
                thread.start()
                thread.join(timeout=2)
                self.assertEqual(len(off_thread_error), 1)
                self.assertEqual(off_thread_error[0].code, 'E_DSV_OWNER')
            finally:
                owner.session.close()

    def test_owner_tick_boundary_and_checkpoint_use_lightweight_readers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            owner, _ = _make_standalone_owner(tmpdir)
            try:
                owner.session._state['sequence'] = 5
                owner._projection_seq = 12
                loop_state = {'last_history_capture': time.monotonic()}
                binding = SimpleNamespace(boot_id=owner.boot_id, account_key=owner.account_key)
                status_path = Path(tmpdir) / 'status.json'
                diag_path = Path(tmpdir) / 'diag.json'

                with (
                    patch.object(owner, 'step', return_value={'type': 'ROUND'}),
                    patch.object(owner, 'snapshot', side_effect=AssertionError('owner.snapshot called')),
                ):
                    execute_owner_tick(
                        owner,
                        binding=binding,
                        current_trading_day=lambda: DAY,
                        is_complete=lambda: True,
                        history_writer=None,
                        status_path=status_path,
                        diagnostics_path=diag_path,
                        loop_state=loop_state,
                    )
                    self.assertEqual(AccountPublication._checkpoint(owner), '5')
                    fake_server = SimpleNamespace(_target_owner=True, kernel=owner)
                    self.assertEqual(ControlServer._boundary(fake_server), '12')
            finally:
                owner.session.close()

    def test_prepare_workbench_publication_computes_projection_batch_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            owner, _ = _make_standalone_owner(tmpdir)
            try:
                calls = 0
                orig_batch = standalone_owner_mod.projection_batch

                def counting_batch(snap):
                    nonlocal calls
                    calls += 1
                    return orig_batch(snap)

                with patch.object(standalone_owner_mod, 'projection_batch', side_effect=counting_batch):
                    complete = owner.prepare_workbench_publication()
                    base, view = complete()

                self.assertEqual(calls, 1)
                self.assertIn('records', base)
                self.assertNotIn('status_projection', view)

                direct_view = workbench_view(
                    owner.snapshot(),
                    profile=owner.profile,
                    adapter=owner.adapter,
                    configuration_revision=owner.configuration_revision,
                )
                self.assertIn('status_projection', direct_view)
            finally:
                owner.session.close()

    def test_view_history_publish_skips_content_hash_for_duplicate_published_ns(self) -> None:
        history = ViewHistory()
        now = time.monotonic_ns()
        pub = {
            'published_ns': now,
            'base': {'records': [{'record_type': 'ACCOUNT', 'record_id': 'DEV:hv', 'record_revision': '1'}]},
            'view': {
                'account_key': 'DEV:hv',
                'kernel_boot_id': 'boot-1',
                'entry_authority': 'DISARMED',
                'markets': [],
                'cycles': [],
                'orders': [],
                'trades': [],
                'commands': [],
            },
        }
        history.publish(pub)
        with patch('online_trader.transport.runtime_view.content_hash', side_effect=AssertionError('should skip hash')):
            history.publish(pub)
            history.publish(pub | {'published_ns': now - 1})


class ViewSemanticsAndDeferredRenderTests(unittest.TestCase):
    def test_client_state_store_ignores_observed_time_and_splits_config_subdomains(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=4, order_count=4, trade_count=2, cycle_count=1)
        store = ClientStateStore()
        authority_hits: list[int] = []
        store.authority_changed.connect(lambda _v: authority_hits.append(1))

        s0, c0, p0 = builder.make_state(step=0, seq=1)
        s0['view']['contract_catalog'] = {
            'revision': '1',
            'observed_at_utc': '2026-12-04T23:59:00Z',
            'complete': False,
            'contracts': [CONTRACT],
        }
        store.apply(s0, c0, p0)
        self.assertEqual(len(authority_hits), 1)

        # Only observed_at_utc changes in capabilities and contract_catalog -> no business changes.
        s1, c1, p1 = builder.make_state(step=0, seq=1)
        s1['view']['capabilities']['observed_at_utc'] = '2026-12-04T23:59:59Z'
        s1['view']['contract_catalog'] = {
            'revision': '1',
            'observed_at_utc': '2026-12-04T23:59:59Z',
            'complete': False,
            'contracts': [CONTRACT],
        }
        store.apply(s1, c1, p1)
        self.assertEqual(store.last_changed_domains, frozenset())
        self.assertEqual(len(authority_hits), 1)

        # Only market_health changes -> config_market_health (+ configuration), not config_profile.
        s2, c2, p2 = builder.make_state(
            step=0,
            seq=3,
            config_overrides={'market_health': {'status': 'DEGRADED', 'feed_entry_blocked': True}},
        )
        store.apply(s2, c2, p2)
        self.assertIn('config_market_health', store.last_changed_domains)
        self.assertIn('configuration', store.last_changed_domains)
        self.assertNotIn('config_profile', store.last_changed_domains)
        self.assertNotIn('config_schedule', store.last_changed_domains)
        self.assertNotIn('config_strategy_monitor', store.last_changed_domains)

    def test_hidden_tabs_defer_repaint_and_flush_on_switch_while_recording_balance(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=4, order_count=6, trade_count=4, cycle_count=1)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            dashboard = window.dashboard
            # Initial render populates everything while home_tab is active.
            s0, c0, p0 = builder.make_state(step=0, seq=1)
            window._runtime_client_store.apply(s0, c0, p0)
            app.processEvents()

            # Ensure we are on home_tab -> market_tab (hidden tabs: instruments, reports, manual, symbol, algo, monitor).
            dashboard.show_details(dashboard.market_tab)
            self.assertFalse(dashboard._is_page_active(dashboard.instruments_tab))
            self.assertFalse(dashboard._is_page_active(dashboard.reports_tab))
            self.assertFalse(dashboard._is_page_active(dashboard.manual_tab))

            calls = {'equity_chart': 0, 'record_balance': 0, 'manual': 0, 'rollover': 0, 'algo': 0, 'mf': 0}
            orig_chart = dashboard.equity_display.render_equity_chart
            orig_record = dashboard.equity_display.record_balance
            orig_manual = dashboard.manual.render_manual
            orig_rollover = dashboard.parameters.render_rollover_status
            orig_algo = dashboard.parameters.algo_execution_panel.apply_runtime_status
            orig_mf = dashboard.market_feed_panel.apply_view

            def wrap(name, fn):
                def inner(*args, **kwargs):
                    calls[name] += 1
                    return fn(*args, **kwargs)

                return inner

            with (
                patch.object(dashboard.equity_display, 'render_equity_chart', side_effect=wrap('equity_chart', orig_chart)),
                patch.object(dashboard.equity_display, 'record_balance', side_effect=wrap('record_balance', orig_record)),
                patch.object(dashboard.manual, 'render_manual', side_effect=wrap('manual', orig_manual)),
                patch.object(dashboard.parameters, 'render_rollover_status', side_effect=wrap('rollover', orig_rollover)),
                patch.object(
                    dashboard.parameters.algo_execution_panel,
                    'apply_runtime_status',
                    side_effect=wrap('algo', orig_algo),
                ),
                patch.object(dashboard.market_feed_panel, 'apply_view', side_effect=wrap('mf', orig_mf)),
            ):
                s1, c1, p1 = builder.make_state(
                    step=1,
                    mutate_quotes=True,
                    seq=2,
                    config_overrides={'market_health': {'status': 'HEALTHY'}},
                )
                s1['view']['account_metrics']['balance'] = '250000'
                s1['view']['algorithm_execution'] = {'enabled': False, 'active_count': 0}
                # Advance clock slot so record_balance appends when called.
                dashboard.equity_display._last_balance_slot = -1
                window._runtime_client_store.apply(s1, c1, p1)
                app.processEvents()

                # Hidden display panels must be deferred; balance recording stays immediate.
                self.assertEqual(calls['record_balance'], 1)
                self.assertEqual(calls['equity_chart'], 0)
                self.assertEqual(calls['manual'], 0)
                self.assertEqual(calls['rollover'], 0)
                self.assertEqual(calls['algo'], 0)
                self.assertEqual(calls['mf'], 0)
                self.assertTrue({'instruments', 'equity', 'manual', 'rollover', 'algo', 'market_feed'} <= dashboard._dirty_pages)

                # Switching to each hidden tab must flush it immediately.
                dashboard.show_details(dashboard.reports_tab)
                self.assertEqual(calls['equity_chart'], 1)
                self.assertNotIn('equity', dashboard._dirty_pages)

                dashboard.show_details(dashboard.manual_tab)
                self.assertEqual(calls['manual'], 1)
                self.assertNotIn('manual', dashboard._dirty_pages)

                dashboard.show_details(dashboard.instruments_tab)
                self.assertNotIn('instruments', dashboard._dirty_pages)
                expected_price = str(s1['view']['markets'][0]['last'])
                self.assertEqual(dashboard.instrument_grid.item(0, 3).text(), expected_price)

                dashboard.show_details(dashboard.monitor_tab)
                self.assertEqual(calls['mf'], 1)
                self.assertNotIn('market_feed', dashboard._dirty_pages)


class UnifiedAccountAndConditionalIpcTests(unittest.TestCase):
    def test_reusable_account_snapshot_and_priority_scheduled_history_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            owner, conn_state = _make_standalone_owner(tmpdir)
            db_path = Path(tmpdir) / 'account-history.db'
            initialize_cache(db_path, owner.account_key, 'OFFLINE')
            writer = BrokerHistoryWriter(db_path, owner.account_key, 'OFFLINE')
            try:
                first = owner.reusable_account_snapshot(max_age_seconds=5.0)
                self.assertIsNotNone(first)
                self.assertEqual(conn_state['calls'], 1)

                second = owner.reusable_account_snapshot(max_age_seconds=5.0)
                self.assertIs(second, first)
                self.assertEqual(conn_state['calls'], 1)

                # Source epoch change invalidates cache.
                conn_state['source_epoch'] = 2
                third = owner.reusable_account_snapshot(max_age_seconds=5.0)
                self.assertEqual(conn_state['calls'], 2)
                self.assertNotEqual(third['snapshot_id'], first['snapshot_id'])

                # disconnect_for_error clears cached capture.
                owner.disconnect_for_error('TRANSIENT')
                fourth = owner.reusable_account_snapshot(max_age_seconds=5.0)
                self.assertEqual(conn_state['calls'], 3)
                self.assertIsNotNone(fourth)

                # Priority offer is never overwritten by a regular offer and confirms sync_token.
                slot = (DAY, '15:00')
                prio_snap = _make_broker_snapshot(owner.account_key, snapshot_id='prio-1', balance='210000')
                reg_snap = _make_broker_snapshot(owner.account_key, snapshot_id='reg-1', balance='210001')
                writer.offer(prio_snap, priority=True, sync_token=slot)
                writer.offer(reg_snap, priority=False)
                deadline = time.monotonic() + 3.0
                while not writer.has_completed_sync(slot) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(writer.has_completed_sync(slot))

                # execute_owner_tick waits for writer completion before marking daily_history_sync_done.
                loop_state = {'last_history_capture': time.monotonic()}
                binding = SimpleNamespace(boot_id=owner.boot_id, account_key=owner.account_key)
                fake_slot = (DAY, '02:30')
                with (
                    patch.object(owner, 'step', return_value={'type': 'ROUND'}),
                    patch(
                        'online_trader.runtime.owner_tick._scheduled_history_slot',
                        side_effect=lambda ls: None if fake_slot in ls.get('daily_history_sync_done', ()) else fake_slot,
                    ),
                ):
                    execute_owner_tick(
                        owner,
                        binding=binding,
                        current_trading_day=lambda: DAY,
                        is_complete=lambda: True,
                        history_writer=writer,
                        status_path=Path(tmpdir) / 'status.json',
                        diagnostics_path=Path(tmpdir) / 'diag.json',
                        loop_state=loop_state,
                    )
                    # On tick 1 it is enqueued as pending_scheduled_slot, not prematurely marked done.
                    self.assertEqual(loop_state.get('pending_scheduled_slot'), fake_slot)
                    self.assertNotIn(fake_slot, loop_state.get('daily_history_sync_done', set()))
                    deadline = time.monotonic() + 3.0
                    while not writer.has_completed_sync(fake_slot) and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(writer.has_completed_sync(fake_slot))
                    execute_owner_tick(
                        owner,
                        binding=binding,
                        current_trading_day=lambda: DAY,
                        is_complete=lambda: True,
                        history_writer=writer,
                        status_path=Path(tmpdir) / 'status.json',
                        diagnostics_path=Path(tmpdir) / 'diag.json',
                        loop_state=loop_state,
                    )
                    self.assertIn(fake_slot, loop_state['daily_history_sync_done'])
                    self.assertNotIn('pending_scheduled_slot', loop_state)
            finally:
                writer.close()
                owner.session.close()

    def test_priority_sync_failure_never_marks_token_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / 'account-history.db'
            initialize_cache(db_path, 'DEV:acct-fail', 'OFFLINE')
            errors: list[Exception] = []
            writer = BrokerHistoryWriter(db_path, 'DEV:acct-fail', 'OFFLINE', on_error=errors.append)
            try:
                slot = (DAY, '15:00')
                writer.offer({'bad': True}, priority=True, sync_token=slot)
                deadline = time.monotonic() + 3.0
                while not errors and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(errors)
                self.assertFalse(writer.has_completed_sync(slot))
                self.assertEqual(writer.sync_status()['status'], 'FAILED')
            finally:
                writer.close()

    def test_workbench_publication_conditional_read_and_preencoded_send(self) -> None:
        pipe = 'OT-CondSnap-' + uuid4().hex[:12]
        account_key = 'DEV:cond-ipc'
        pub = WorkbenchPublication(pipe, interval_ns=0, deferred=False)
        try:
            def make_payload(seq: str):
                base = {
                    'records': [{
                        'record_type': 'ACCOUNT',
                        'record_id': account_key,
                        'record_revision': seq,
                    }],
                }
                view = {
                    'view_schema': 'workbench/1',
                    'account_key': account_key,
                    'kernel_boot_id': 'boot-ipc-1',
                    'checkpoint_event_seq': seq,
                }
                return base, view

            self.assertIsNone(read_workbench_publication(pipe, account_key))

            self.assertTrue(pub.publish(lambda: make_payload('1')))
            first = read_workbench_publication(pipe, account_key)
            self.assertIsNotNone(first)
            self.assertFalse(first.get('unchanged', False))
            self.assertEqual(first['view']['checkpoint_event_seq'], '1')

            second = read_workbench_publication(
                pipe, account_key, known_published_ns=first['published_ns'],
            )
            self.assertEqual(second, {'unchanged': True, 'published_ns': first['published_ns']})

            time.sleep(0.002)
            self.assertTrue(pub.publish(lambda: make_payload('2')))
            third = read_workbench_publication(
                pipe, account_key, known_published_ns=first['published_ns'],
            )
            self.assertIsNotNone(third)
            self.assertFalse(third.get('unchanged', False))
            self.assertEqual(third['view']['checkpoint_event_seq'], '2')
            self.assertGreaterEqual(pub._current_hits, 1)
            self.assertGreaterEqual(pub._full_sends, 2)
        finally:
            pub.close()


if __name__ == '__main__':
    unittest.main()
