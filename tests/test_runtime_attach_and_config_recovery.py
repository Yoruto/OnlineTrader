"""Offline tests for #37/#67 3-state runtime attach decoupling and View config recovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QObject, QSettings, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from online_trader.configuration.dsv import DsvProfile  # noqa: E402
from online_trader.configuration.repository import ParameterConfigRepository  # noqa: E402
from online_trader.desktop.runtime_bootstrap import (  # noqa: E402
    CONFIRMED_NO_RUNTIME,
    EXISTING_RUNTIME,
    RUNTIME_UNCONFIRMED,
    BootstrapWorker,
    classify_runtime_state,
)
from online_trader.desktop.workbench import WorkbenchWindow  # noqa: E402
from online_trader.errors import TraderError  # noqa: E402
from qa.target_owner.offline_runtime import profile as single_contract_profile  # noqa: E402


def _write_runtime_root(root: Path, profile: DsvProfile, *, corrupt_overrides: bool = False,
                        corrupt_defaults: bool = False, corrupt_runtime_json: bool = False) -> None:
    (root / 'private').mkdir(parents=True, exist_ok=True)
    if corrupt_runtime_json:
        (root / 'runtime.json').write_text('{bad-runtime-json', encoding='utf-8')
    else:
        (root / 'runtime.json').write_text(json.dumps({
            'schema_version': 'ONLINE_TRADER_RUNTIME/1',
            'selected_account': 'sim1',
            'accounts': [{
                'id': 'sim1',
                'alias': '开发模拟',
                'provider': 'TQKQ',
                'broker': '快期模拟',
                'line': '默认',
            }],
        }, ensure_ascii=False), encoding='utf-8')
    (root / 'private' / 'OnlineTrader-defaults.json').write_text(json.dumps({
        'accounts': {'sim1': {'username': 'user-one', 'password': 'secret'}},
    }, ensure_ascii=False), encoding='utf-8')
    if corrupt_defaults:
        (root / 'OnlineTrader-parameters.json').write_text('{bad-defaults', encoding='utf-8')
    else:
        (root / 'OnlineTrader-parameters.json').write_text(
            json.dumps(profile.to_settings(), ensure_ascii=False),
            encoding='utf-8',
        )
    if corrupt_overrides:
        (root / 'OnlineTrader-overrides.json').write_text('{corrupt-overrides', encoding='utf-8')


def _runtime_view_from_profile(active_profile: DsvProfile, *, account_key: str = 'SIM:KQ:acct-1') -> dict:
    settings = active_profile.to_record()['settings']
    contracts = [row['code'] for row in settings['symbols']]
    return {
        'view_schema': 'workbench/1',
        'account_key': account_key,
        'kernel_boot_id': 'boot-attach-1',
        'checkpoint_event_seq': '2',
        'entry_authority': 'DISARMED',
        'execution_scope': 'DISARMED',
        'connection': {
            'broker_connected': True,
            'synchronized': True,
            'fault': False,
            'recovery_required': False,
            'storage_failed': False,
            'clock_fault': None,
            'pending_transactions': 0,
        },
        'configuration': {
            'rule_set_id': 'DSV_TARGET_EXECUTION',
            'config_revision': '3',
            'strategy_profile': active_profile.to_record(),
            'strategy_symbols': settings['symbols'],
            'scoped_contracts': contracts,
            'live_parameter_save': True,
        },
        'markets': [],
        'cycles': [],
        'orders': [],
        'trades': [],
        'blocks': [],
        'commands': [],
        'policies': [],
        'truncated': False,
        'account_display': {
            'provider': 'TQKQ',
            'alias': '开发模拟',
            'masked_login': 'user***e',
        },
    }


class RuntimeAttachClassificationTests(unittest.TestCase):
    def test_existing_runtime_attaches_even_when_all_local_startup_configs_corrupted(self) -> None:
        base = single_contract_profile()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'runtime'
            _write_runtime_root(
                root, base,
                corrupt_overrides=True, corrupt_defaults=True, corrupt_runtime_json=True,
            )
            discovered = {
                'pipe': r'\\.\pipe\ot-live-1',
                'account_key': 'SIM:KQ:live-1',
                'account_alias': '主模拟',
                'masked_login': '12***89',
            }
            with (
                patch('online_trader.desktop.runtime_bootstrap._discover_runtime', return_value=discovered),
                patch('online_trader.desktop.runtime_bootstrap._launch_owner', side_effect=AssertionError('must not launch')),
            ):
                result = classify_runtime_state(root, attach_policy='attach-any')
                self.assertEqual(result.state, EXISTING_RUNTIME)
                self.assertEqual(result.pipe, discovered['pipe'])

                worker = BootstrapWorker(root, attach_policy='attach-any')
                ready_pipes: list[str] = []
                failed_errors: list[object] = []
                worker.ready.connect(ready_pipes.append)
                worker.failed.connect(failed_errors.append)
                worker.run()
                self.assertEqual(ready_pipes, [discovered['pipe']])
                self.assertEqual(failed_errors, [])

    def test_attach_exact_rejects_different_running_account(self) -> None:
        base = single_contract_profile()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'runtime'
            _write_runtime_root(root, base)
            discovered = {
                'pipe': r'\\.\pipe\ot-other',
                'account_key': 'SIM:KQ:other',
                'account_alias': '其他账号',
                'masked_login': '99***00',
            }
            with (
                patch('online_trader.desktop.runtime_bootstrap._discover_runtime', return_value=discovered),
                patch('online_trader.desktop.runtime_bootstrap._launch_owner', side_effect=AssertionError('must not launch')),
            ):
                result = classify_runtime_state(
                    root, attach_policy='attach-exact', expected_account_key='SIM:KQ:expected',
                )
                self.assertEqual(result.state, RUNTIME_UNCONFIRMED)
                self.assertIsNotNone(result.error)
                self.assertEqual(result.error.code, 'E_INSTANCE_EXISTS')

    def test_runtime_unconfirmed_lock_held_waits_without_launching_second_owner(self) -> None:
        base = single_contract_profile()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'runtime'
            _write_runtime_root(root, base, corrupt_overrides=True)
            discovered_later = {
                'pipe': r'\\.\pipe\ot-delayed',
                'account_key': 'SIM:KQ:acct-1',
                'account_alias': '开发模拟',
                'masked_login': 'user***e',
            }
            discover_seq = [None, None, discovered_later]
            with (
                patch('online_trader.desktop.runtime_bootstrap._discover_runtime', side_effect=discover_seq),
                patch('online_trader.desktop.runtime_bootstrap._probe', return_value=None),
                patch('online_trader.runtime.instance.runtime_owner_exists', return_value=True),
                patch('online_trader.desktop.runtime_bootstrap._launch_owner', side_effect=AssertionError('must not launch')),
            ):
                result = classify_runtime_state(root, attach_policy='attach-any')
                self.assertEqual(result.state, RUNTIME_UNCONFIRMED)
                self.assertTrue(result.lock_held)

            discover_seq_2 = [None, None, discovered_later]
            with (
                patch('online_trader.desktop.runtime_bootstrap._discover_runtime', side_effect=discover_seq_2),
                patch('online_trader.desktop.runtime_bootstrap._probe', return_value=None),
                patch('online_trader.runtime.instance.runtime_owner_exists', return_value=True),
                patch('online_trader.desktop.runtime_bootstrap._launch_owner', side_effect=AssertionError('must not launch')),
            ):
                worker = BootstrapWorker(root, timeout=2.0, attach_policy='attach-any')
                ready_pipes: list[str] = []
                failed_errors: list[object] = []
                worker.ready.connect(ready_pipes.append)
                worker.failed.connect(failed_errors.append)
                worker.run()
                self.assertEqual(ready_pipes, [discovered_later['pipe']])
                self.assertEqual(failed_errors, [])

    def test_runtime_unconfirmed_lock_probe_failure_fails_closed_without_launch(self) -> None:
        base = single_contract_profile()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'runtime'
            _write_runtime_root(root, base)
            with (
                patch('online_trader.desktop.runtime_bootstrap._discover_runtime', return_value=None),
                patch('online_trader.desktop.runtime_bootstrap._probe', return_value=None),
                patch(
                    'online_trader.runtime.instance.runtime_owner_exists',
                    side_effect=TraderError('E_INSTANCE_LOCK', 'lock query denied'),
                ),
                patch('online_trader.desktop.runtime_bootstrap._launch_owner', side_effect=AssertionError('must not launch')),
            ):
                result = classify_runtime_state(root, attach_policy='attach-any')
                self.assertEqual(result.state, RUNTIME_UNCONFIRMED)
                self.assertIsNotNone(result.error)
                self.assertEqual(result.error.code, 'E_INSTANCE_LOCK')

                worker = BootstrapWorker(root, attach_policy='attach-any')
                failed_errors: list[object] = []
                worker.failed.connect(failed_errors.append)
                worker.run()
                self.assertEqual(len(failed_errors), 1)
                self.assertEqual(failed_errors[0].code, 'E_INSTANCE_LOCK')

    def test_confirmed_no_runtime_requires_valid_config_before_launch(self) -> None:
        base = single_contract_profile()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'runtime'
            _write_runtime_root(root, base, corrupt_overrides=True)
            with (
                patch('online_trader.desktop.runtime_bootstrap._discover_runtime', return_value=None),
                patch('online_trader.desktop.runtime_bootstrap._probe', return_value=None),
                patch('online_trader.runtime.instance.runtime_owner_exists', return_value=False),
                patch('online_trader.desktop.runtime_bootstrap._launch_owner', side_effect=AssertionError('must not launch')),
            ):
                result = classify_runtime_state(root, attach_policy='attach-any')
                self.assertEqual(result.state, CONFIRMED_NO_RUNTIME)

                worker = BootstrapWorker(root, attach_policy='attach-any')
                failed_errors: list[object] = []
                worker.failed.connect(failed_errors.append)
                worker.run()
                self.assertEqual(len(failed_errors), 1)
                self.assertEqual(failed_errors[0].code, 'E_RUNTIME_CONFIG')


class ViewConfigRepairAndReattachQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _make_window(self, root: Path, *, pipe: str | None) -> WorkbenchWindow:
        tmp_ini = root / 'workbench.ini'
        settings = QSettings(str(tmp_ini), QSettings.Format.IniFormat)
        with (
            patch('online_trader.desktop.workbench.workbench_preferences', return_value=settings),
            patch('online_trader.desktop.runtime_client.client.RuntimeClientCoordinator.start'),
            patch('online_trader.desktop.runtime_client.client.RuntimeClientCoordinator.close'),
            patch('online_trader.runtime.startup_metadata.read_contract_catalog', return_value=['DCE.p2701']),
        ):
            window = WorkbenchWindow(pipe, runtime_view=True, runtime_root=root)
        self.addCleanup(self._cleanup_window, window)
        return window

    def _new_tempdir(self) -> Path:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def _cleanup_window(self, window: WorkbenchWindow) -> None:
        window._runtime_shutdown_verified = True
        window._closing = True
        window.close()
        window._finalize_diagnostic_sink(clean_shutdown=True)
        window.deleteLater()
        self.app.processEvents()

    def test_attached_runtime_keeps_active_profile_authoritative_while_repairing_overrides(self) -> None:
        base = single_contract_profile()
        alt_rec = base.to_record()
        alt_rec['settings']['trade']['max_volume'] = 9
        backup_profile = DsvProfile.from_record(alt_rec)

        root = self._new_tempdir() / 'runtime'
        _write_runtime_root(root, base)
        repo = ParameterConfigRepository(root)
        repo.save_overrides(backup_profile)
        repo.save_overrides(base)
        # Corrupt overrides after backup exists.
        repo.overrides_path().write_text('{corrupt-overrides', encoding='utf-8')

        window = self._make_window(root, pipe=r'\\.\pipe\ot-attached')
        view = _runtime_view_from_profile(base)
        window._boot = view['kernel_boot_id']
        window.view = view
        window._stale = False
        window.render_view()

        params = window.dashboard.parameters
        self.assertEqual(params.profile.content_hash, base.content_hash)
        self.assertIsNotNone(params.disk_config_error)
        self.assertIn('不影响当前运行中的 Runtime', params.disk_config_error)
        self.assertFalse(window.dashboard.home_attention.isHidden())
        self.assertIn('本地下次启动配置异常', window.dashboard.home_pending.text())
        self.assertFalse(params._disk_config_recovery_frame.isHidden())
        self.assertTrue(params._restore_backup_button.isEnabled())
        self.assertTrue(params._reset_defaults_button.isEnabled())

        with (
            patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes),
            patch.object(window, 'send', side_effect=AssertionError('must not send runtime command')),
        ):
            params._restore_overrides_backup()

        self.assertEqual(params.profile.content_hash, base.content_hash)
        self.assertEqual(params.saved_next_boot_hash, backup_profile.content_hash)
        self.assertIsNone(params.disk_config_error)
        self.assertTrue(params._disk_config_recovery_frame.isHidden())
        self.assertEqual(repo.load_effective().content_hash, backup_profile.content_hash)

    def test_corrupt_defaults_file_distinguished_and_disables_override_repair_buttons(self) -> None:
        base = single_contract_profile()
        root = self._new_tempdir() / 'runtime'
        _write_runtime_root(root, base, corrupt_defaults=True)
        window = self._make_window(root, pipe=r'\\.\pipe\ot-attached-2')
        view = _runtime_view_from_profile(base)
        window._boot = view['kernel_boot_id']
        window.view = view
        window._stale = False
        window.render_view()

        params = window.dashboard.parameters
        self.assertIsNotNone(params.disk_config_error)
        self.assertIn('OnlineTrader-parameters.json', params.disk_config_error)
        self.assertFalse(params._disk_config_recovery_frame.isHidden())
        self.assertFalse(params._restore_backup_button.isEnabled())
        self.assertFalse(params._reset_defaults_button.isEnabled())

    def test_disconnected_config_repair_offers_reattach_and_attach_button_works(self) -> None:
        base = single_contract_profile()
        root = self._new_tempdir() / 'runtime'
        _write_runtime_root(root, base, corrupt_overrides=True)
        window = self._make_window(root, pipe=None)
        window.home_issue = '配置文件无效\n\n错误码：E_RUNTIME_CONFIG'
        window.dashboard.render_home()
        window.dashboard.reload_accounts()

        self.assertEqual(window.attach_button.text(), '重新连接 Runtime')
        self.assertTrue(window.attach_button.isEnabled())

        launched: list[tuple[str, str | None]] = []

        class _FakeBootstrapController(QObject):
            ready = Signal(str)
            failed = Signal(object)
            cancelled = Signal()

            def __init__(self, rt_root, *, account=None, attach_policy='attach-any', parent=None, **_kw):
                super().__init__(parent)
                launched.append((attach_policy, account))

            def start(self):
                self.ready.emit(r'\\.\pipe\ot-reattached')

            def shutdown(self):
                pass

        with (
            patch('online_trader.desktop.runtime_bootstrap.BootstrapController', _FakeBootstrapController),
            patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes),
            patch.object(window, '_attach_runtime_pipe') as attach_pipe,
        ):
            window.dashboard.parameters._reset_overrides_defaults()

        self.assertEqual(window.home_issue, '')
        self.assertEqual(launched, [('attach-any', None)])
        attach_pipe.assert_called_once_with(r'\\.\pipe\ot-reattached')

        # Also verify clicking attach_button directly when disconnected invokes reattach_runtime.
        launched.clear()
        with (
            patch('online_trader.desktop.runtime_bootstrap.BootstrapController', _FakeBootstrapController),
            patch.object(window, '_attach_runtime_pipe') as attach_pipe_2,
        ):
            window.attach_button.click()
        self.assertEqual(launched, [('attach-any', None)])
        attach_pipe_2.assert_called_once_with(r'\\.\pipe\ot-reattached')

    def test_startup_failure_loads_disk_profile_instead_of_preview_defaults(self) -> None:
        base = single_contract_profile()
        rec = base.to_record()
        rec['settings']['symbols'][0]['code'] = 'SHFE.ag2706'
        rec['settings']['symbols'][0]['name'] = '白银'
        disk_profile = DsvProfile.from_record(rec)

        root = self._new_tempdir() / 'runtime'
        _write_runtime_root(root, disk_profile)
        window = self._make_window(root, pipe=None)

        params = window.dashboard.parameters
        self.assertEqual(params.profile.content_hash, disk_profile.content_hash)
        self.assertEqual([s['code'] for s in params.symbols], ['SHFE.ag2706'])
        self.assertIn('本地启动配置', params.profile_source)

    def test_home_attention_parameters_target_routes_to_corrupt_banner_or_symbols(self) -> None:
        base = single_contract_profile()
        root = self._new_tempdir() / 'runtime'
        _write_runtime_root(root, base)
        window = self._make_window(root, pipe=None)
        window.dashboard.show_home_attention_detail('parameters')
        self.assertIs(window.dashboard.tabs.currentWidget(), window.dashboard.parameter_tab)
        self.assertIs(window.dashboard.parameter_sections.currentWidget(), window.dashboard.symbol_tab)

        ParameterConfigRepository(root).overrides_path().write_text('{bad-json', encoding='utf-8')
        window.dashboard.show_home_attention_detail('parameters')
        self.assertIs(window.dashboard.tabs.currentWidget(), window.dashboard.parameter_tab)
        self.assertIs(window.dashboard.parameter_sections.currentWidget(), window.dashboard.strategy_params_tab)

    def test_startup_failure_binds_runtime_log_context_and_guards_f5(self) -> None:
        base = single_contract_profile()
        root = self._new_tempdir() / 'runtime'
        _write_runtime_root(root, base)
        run_dir = root / 'desktop-starts' / 'desktop-fail-1' / 'run'
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / 'startup-failure.json').write_text(
            json.dumps({
                'phase': 'STARTUP_FAILED',
                'error_code': 'E_INVALID_CONTRACT',
                'detail': 'SHFE.ag2401 已到期',
                'observed_at_utc': '2026-12-05T01:00:00Z',
            }),
            encoding='utf-8',
        )
        window = self._make_window(root, pipe=None)
        resolved = window.dashboard.log_source.latest_run()
        self.assertEqual(resolved, run_dir.resolve())

        with patch.object(window, 'open_session', side_effect=AssertionError('must not enter legacy open_session')):
            window.start_strategy()
        self.assertIn('重新连接 Runtime', window.home_feedback)
        self.assertIs(window.dashboard.account_sections.currentWidget(), window.dashboard.account_tab)

    def test_owner_exited_enables_same_account_reattach_and_banner_restart(self) -> None:
        base = single_contract_profile()
        root = self._new_tempdir() / 'runtime'
        _write_runtime_root(root, base)
        window = self._make_window(root, pipe=r'\\.\pipe\ot-old')
        view = _runtime_view_from_profile(base, account_key='SIM:KQ:acct-1')
        window._boot = view['kernel_boot_id']
        window.view = view
        window._stale = True
        window._owner_lifecycle = {'state': 'OWNER_STOPPED', 'runtime_boot_id': view['kernel_boot_id']}
        window.dashboard.render_home()
        window.dashboard.reload_accounts()

        self.assertTrue(window.attach_button.isEnabled())
        self.assertFalse(window.dashboard.home_detail_button.isHidden())
        self.assertEqual(window.dashboard.home_detail_button.text(), '重新启动 Runtime')

        launched: list[str] = []

        class _FakeBootstrapController(QObject):
            ready = Signal(str)
            failed = Signal(object)
            cancelled = Signal()

            def __init__(self, _rt_root, *, attach_policy='attach-any', parent=None, **_kw):
                super().__init__(parent)
                launched.append(attach_policy)

            def start(self):
                self.ready.emit(r'\\.\pipe\ot-restarted')

            def shutdown(self):
                pass

        with (
            patch('online_trader.desktop.runtime_bootstrap.BootstrapController', _FakeBootstrapController),
            patch.object(window, '_attach_runtime_pipe') as attach_pipe,
        ):
            window.dashboard.home_detail_button.click()

        self.assertEqual(launched, ['attach-any'])
        attach_pipe.assert_called_once_with(r'\\.\pipe\ot-restarted')

        # Also verify switch_runtime_account does not short-circuit on stale view after OWNER_CRASHED.
        window.view = view
        window._owner_lifecycle = {'state': 'OWNER_CRASHED', 'error_code': 'E_BOOM'}
        store_account = window._portable_store_and_account()[1]
        launched.clear()
        with (
            patch('online_trader.desktop.runtime_bootstrap.BootstrapController', _FakeBootstrapController),
            patch.object(window, '_inspect_runtime_for_maintenance', return_value=(None, None, None)),
            patch.object(window, '_attach_runtime_pipe') as attach_pipe_2,
        ):
            ok = window.switch_runtime_account(store_account)
        self.assertTrue(ok)
        self.assertEqual(launched, ['attach-exact'])
        attach_pipe_2.assert_called_once_with(r'\\.\pipe\ot-restarted')


if __name__ == '__main__':
    unittest.main()
