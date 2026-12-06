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
    def test_cross_day_resolve_button_and_payload_contract(self) -> None:
        builder = FakeRuntimeSnapshotBuilder(symbol_count=2)
        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            clean_state, cursor, pub = _standalone_state(builder, step=0, seq=1)
            window._runtime_client_store.apply(clean_state, cursor, pub)
            app.processEvents()
            btn = window.command_buttons['resolve_cross_day']
            self.assertTrue(btn.isHidden())
            self.assertFalse(btn.isEnabled())

            cross_state, cursor2, pub2 = _standalone_state(builder, step=1, seq=2)
            contract_id = cross_state['view']['markets'][0]['contract_id']
            cross_state['view']['blocks'] = [{'reason_code': 'CROSS_DAY_MANUAL_REVIEW_REQUIRED', 'active': True}]
            cross_state['view']['connection']['cross_day_manual_review'] = [
                {
                    'child_order_id': 'child-cross-1',
                    'contract_id': contract_id,
                    'effect': 'OPEN',
                    'direction': 'BUY',
                    'original_qty': 2,
                    'filled_qty': 0,
                    'send_state': 'UNKNOWN',
                    'broker_state': 'UNKNOWN',
                    'native_trading_day': '2026-04-08',
                },
            ]
            # Standalone retires manual cross-day resolution button and confirmation dialogs.
            window._runtime_client_store.apply(cross_state, cursor2, pub2)
            app.processEvents()
            self.assertTrue(btn.isHidden())
            self.assertFalse(btn.isEnabled())
            with (
                patch.object(window, 'message_box_cls') as msg_cls,
                patch.object(window._runtime_command_bus, 'submit') as submit,
            ):
                window.resolve_cross_day_orders()
            msg_cls.assert_not_called()
            submit.assert_not_called()

            # Replacement/Legacy mode keeps Scheme A cross-day manual resolution button & payload contract.
            cross_state_repl, cursor3, pub3 = _standalone_state(builder, step=2, seq=3)
            cross_state_repl['view']['connection']['execution_mode'] = 'REPLACEMENT'
            cross_state_repl['view']['blocks'] = [{'reason_code': 'CROSS_DAY_MANUAL_REVIEW_REQUIRED', 'active': True}]
            cross_state_repl['view']['connection']['cross_day_manual_review'] = list(
                cross_state['view']['connection']['cross_day_manual_review']
            )
            window._runtime_client_store.apply(cross_state_repl, cursor3, pub3)
            app.processEvents()
            self.assertFalse(btn.isHidden())
            self.assertTrue(btn.isEnabled())

            cancel_box = _FakeConfirmBox(QMessageBox.StandardButton.No)
            with (
                patch.object(window, 'message_box_cls', return_value=cancel_box),
                patch.object(window._runtime_command_bus, 'submit') as submit,
            ):
                window.resolve_cross_day_orders()
            submit.assert_not_called()
            self.assertEqual(len(cancel_box.calls), 1)
            self.assertIn('child-cross-1', cancel_box.calls[0][1])

            yes_box = _FakeConfirmBox(QMessageBox.StandardButton.Yes)
            long_note = _FakeNoteDialog('x' * 257, True)
            with (
                patch.object(window, 'message_box_cls', return_value=yes_box),
                patch.object(window, 'input_dialog_cls', return_value=long_note),
                patch.object(window._runtime_command_bus, 'submit') as submit,
            ):
                window.resolve_cross_day_orders()
            submit.assert_not_called()

            ok_note = _FakeNoteDialog('已核对柜台当日委托无未结占量', True)
            with (
                patch.object(window, 'message_box_cls', return_value=yes_box),
                patch.object(window, 'input_dialog_cls', return_value=ok_note),
                patch.object(window._runtime_command_bus, 'submit', return_value='cmd-cross-1') as submit,
            ):
                window.resolve_cross_day_orders()
            submit.assert_called_once_with(
                'REQUEST_RECONCILIATION',
                {'scope_type': 'ACCOUNT', 'scope_ids': []},
                {
                    'cross_day_manual_resolve': {
                        'child_order_ids': ['child-cross-1'],
                        'expected_order_days': {'child-cross-1': '2026-04-08'},
                        'operator_confirmed': True,
                        'resolution_note': '已核对柜台当日委托无未结占量',
                    },
                },
            )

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

    def test_startup_evidence_pending_projection_banner_and_dispose_command_contract(self) -> None:
        from online_trader.dsv_runtime.standalone_projection import workbench_view

        builder = FakeRuntimeSnapshotBuilder(symbol_count=2)
        contracts = list(builder.contracts)
        snap = {
            'scope': {
                'account_key': builder.account_key,
                'runtime_boot_id': builder.boot_id,
                'configuration_id': builder.profile.content_hash,
            },
            'sequence': 5,
            'projection_seq': 5,
            'trading_day': '2026-11-13',
            'synchronized': True,
            'running': False,
            'symbols': {
                contracts[0]: {'position': None, 'target_count': 0, 'net_loss': '0', 'day_stop': False},
                contracts[1]: {'position': None, 'target_count': 0, 'net_loss': '0', 'day_stop': False},
            },
            'orders': {},
            'startup_recovery': {
                contracts[0]: {
                    'status': 'EVIDENCE_PENDING',
                    'reason': 'KLINE_NOT_READY',
                    'pending_reasons': ['KLINE_NOT_READY'],
                    'unconfirmed_trade_count': 1,
                },
                contracts[1]: {
                    'status': 'PROVED',
                    'reason': 'FLAT_BASELINE',
                    'pending_reasons': [],
                    'unconfirmed_trade_count': 0,
                },
            },
            'startup_inference': {},
            'convergence_status': {},
        }
        view = workbench_view(
            snap,
            profile=builder.profile,
            configuration_revision='1',
            projection_inputs={
                'dispatch_market': {
                    contracts[0]: {'contract_id': contracts[0], 'long_qty': 3, 'short_qty': 0, 'position_known': True},
                    contracts[1]: {'contract_id': contracts[1], 'long_qty': 0, 'short_qty': 0, 'position_known': True},
                },
                'unconfigured_dispatch_market': {},
                'broker_connected': True,
                'adapter_synchronized': True,
                'calendar_hash': 'cal-hash-1',
                'minute_bars': {},
            },
        )
        pending_conn = view['connection']['startup_evidence_pending']
        self.assertEqual(len(pending_conn), 1)
        self.assertEqual(pending_conn[0]['contract_id'], contracts[0])
        self.assertEqual(pending_conn[0]['actual_long'], 3)
        self.assertFalse(view['connection']['recovery_required'])

        with headless_workbench(profile=builder.profile) as (window, app, _tmp):
            state, cursor, pub = _standalone_state(builder, step=0, seq=1, connected=True, synchronized=True)
            state['view']['connection']['startup_evidence_pending'] = pending_conn
            state['view']['blocks'] = [{'reason_code': 'STARTUP_EVIDENCE_PENDING', 'active': True}]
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
            self.assertEqual(summary['title'], '部分合约启动证据待核对（已单合约隔离）')
            self.assertTrue(summary['reconcile'])
            self.assertEqual(summary['detail_target'], 'dispose_startup_pending')

            window._runtime_client_store.apply(state, cursor, pub)
            app.processEvents()
            panel = window.dashboard.home_header_panel
            self.assertTrue(panel.home_reconcile_button.isEnabled())

            sent: list[tuple[str, dict, dict]] = []
            fake_input = SimpleNamespace(
                getItem=lambda *_args, **_kw: ('人工平仓（立即按限价平仓）', True)
                if '处置方式' in _args[2]
                else ('对手价', True),
                getInt=lambda *_args, **_kw: (3, True),
            )
            with (
                patch.object(window, 'message_box_cls', return_value=SimpleNamespace(warning=lambda *_a, **_kw: 16384, Yes=16384, No=65536)),
                patch.object(window, 'input_dialog_cls', return_value=fake_input),
                patch.object(window, 'send', side_effect=lambda op, sc, pr: sent.append((op, sc, pr))),
            ):
                window.dispose_startup_pending()
            self.assertEqual(len(sent), 1)
            op, _sc, params = sent[0]
            self.assertEqual(op, 'REQUEST_RECONCILIATION')
            self.assertEqual(params['startup_pending_dispose']['contract_id'], contracts[0])
            self.assertEqual(params['startup_pending_dispose']['mode'], 'MANUAL_CLOSE')
            self.assertEqual(params['startup_pending_dispose']['side'], 'LONG')
            self.assertEqual(params['startup_pending_dispose']['quantity'], 3)
            self.assertTrue(params['startup_pending_dispose']['operator_confirmed'])


if __name__ == '__main__':
    unittest.main()
