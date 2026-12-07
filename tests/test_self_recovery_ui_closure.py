"""Offline Qt tests for P0/P1 self-service recovery UI closures (#58, #64, #71, #80)."""

from __future__ import annotations

import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QMessageBox

from online_trader.desktop.workbench_ui.home_attention import attention_summary
from qa.view_perf_baseline import FakeRuntimeSnapshotBuilder, headless_workbench


class _FakeConfirmBox:
    Yes = QMessageBox.StandardButton.Yes
    No = QMessageBox.StandardButton.No

    def __init__(self, answer: QMessageBox.StandardButton) -> None:
        self._answer = answer
        self.calls: list[tuple] = []

    def __call__(self):
        return self

    def warning(self, parent, title, text, buttons=None, default=None):
        self.calls.append((title, text))
        return self._answer


class _FakeNoteDialog:
    def __init__(self, note: str, ok: bool) -> None:
        self._result = (note, ok)

    def __call__(self):
        return self

    def getText(self, parent, title, label):
        return self._result


def _standalone_state(
    builder: FakeRuntimeSnapshotBuilder,
    *,
    step: int,
    seq: int,
    connected: bool = True,
    synchronized: bool = True,
) -> tuple[dict, str, int]:
    state, cursor, pub = builder.make_state(step=step, seq=seq)
    view = state['view']
    view['connection']['broker_connected'] = connected
    view['connection']['synchronized'] = synchronized
    view['connection']['recovery_required'] = not synchronized
    view['connection']['execution_mode'] = 'STANDALONE'
    view['connection']['cross_day_manual_review'] = []
    view['capabilities'] = {
        'operations': [
            {'operation': 'REQUEST_RECONCILIATION', 'scope_type': 'ACCOUNT', 'allowed': True, 'reason': None},
        ],
    }
    return state, cursor, pub


class SelfRecoveryUiClosureTests(unittest.TestCase):
    def test_isolated_unknown_order_banner_enables_home_reconcile_button(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=2)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state, cursor, pub = _standalone_state(builder, step=0, seq=1, connected=True, synchronized=False)
            state['view']['orders'][0] = dict(state['view']['orders'][0]) | {'send_state': 'SEND_POSSIBLE'}
            summary = attention_summary(
                state['view'],
                [],
                stale=False,
                truncated=False,
                issue='',
                owner_lifecycle={},
                snapshot_age=0,
            )
            assert summary is not None
            self.assertEqual(summary['title'], '全部合约已安全隔离，等待柜台核对')
            self.assertTrue(summary['reconcile'])
            self.assertFalse(any('仍在重新连接或同步' in item for item in summary['items']))

            window._runtime_client_store.apply(state, cursor, pub)
            app.processEvents()
            panel = window.dashboard.home_header_panel
            self.assertFalse(panel.home_reconcile_button.isHidden())
            self.assertTrue(panel.home_reconcile_button.isEnabled())

    def test_disconnected_view_shows_reconnect_banner_not_none(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=2)
        state, _cursor, _pub = _standalone_state(builder, step=0, seq=1, connected=False, synchronized=False)
        summary = attention_summary(
            state['view'],
            [],
            stale=False,
            truncated=False,
            issue='',
            owner_lifecycle={},
            snapshot_age=0,
        )
        assert summary is not None
        self.assertEqual(summary['title'], '柜台连接中断，正在自动重连')
        self.assertEqual(summary['detail_target'], 'blocks')
        self.assertFalse(summary['reconcile'])

    def test_standalone_clock_fault_banner_uses_standalone_copy_and_enables_reconcile(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=2)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state, cursor, pub = _standalone_state(builder, step=0, seq=1, connected=True, synchronized=False)
            state['view']['connection']['clock_fault'] = 'CLOCK_JUMP_DETECTED'
            state['view']['blocks'] = [{'reason_code': 'CLOCK_FAULT', 'active': True}]
            summary = attention_summary(
                state['view'],
                [],
                stale=False,
                truncated=False,
                issue='',
                owner_lifecycle={},
                snapshot_age=0,
            )
            assert summary is not None
            self.assertTrue(summary['reconcile'])
            self.assertIn('校准 Windows 系统时间', summary['items'][0])
            self.assertIn('未知结果委托', summary['items'][0])
            self.assertFalse(any('仍在重新连接或同步' in item for item in summary['items']))

            window._runtime_client_store.apply(state, cursor, pub)
            app.processEvents()
            panel = window.dashboard.home_header_panel
            self.assertFalse(panel.home_reconcile_button.isHidden())
            self.assertTrue(panel.home_reconcile_button.isEnabled())

    def test_standalone_broker_reconnect_triggers_reconcile_when_connected_and_explains_when_disconnected(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=2)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            sync_state, cursor, pub = _standalone_state(builder, step=0, seq=1, connected=True, synchronized=False)
            window._runtime_client_store.apply(sync_state, cursor, pub)
            app.processEvents()
            window.connection_recovery_source = 'broker'
            window._connection_interrupted_ns = time.monotonic_ns() - 5_000_000_000
            window._connection_retry_deadline_ns = time.monotonic_ns() - 1_000_000_000

            with (
                patch.object(window, 'refresh') as refresh_mock,
                patch.object(window, 'reconcile') as reconcile_mock,
            ):
                window._update_connection_recovery()
                refresh_mock.assert_not_called()
                self.assertIn('提交重新核对', window.dashboard.connection_recovery_label.text())
                window.reconnect()
                reconcile_mock.assert_called_once_with()
                refresh_mock.assert_not_called()

            disc_state, cursor2, pub2 = _standalone_state(builder, step=1, seq=2, connected=False, synchronized=False)
            window._runtime_client_store.apply(disc_state, cursor2, pub2)
            app.processEvents()
            window.connection_recovery_source = 'broker'
            window._connection_interrupted_ns = time.monotonic_ns() - 5_000_000_000
            with (
                patch.object(window, 'refresh') as refresh_mock,
                patch.object(window, 'reconcile') as reconcile_mock,
            ):
                window._update_connection_recovery()
                self.assertIn('正在后台自动重连', window.dashboard.connection_recovery_label.text())
                window.reconnect()
                reconcile_mock.assert_not_called()
                refresh_mock.assert_not_called()
                self.assertIn('后台自动重连', window.home_feedback)


if __name__ == '__main__':
    unittest.main()
