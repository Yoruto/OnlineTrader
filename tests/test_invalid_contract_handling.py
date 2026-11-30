from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication, QMessageBox

from online_trader.accounts import AccountStore
from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.configuration.files import export_profile
from online_trader.configuration.rollover import (
    contract_delivery_ym,
    filter_active_contracts,
    is_contract_expired,
)
from online_trader.configuration.symbol_csv import match_contract_catalog, suggest_contracts
from online_trader.contracts.codec import canonical_bytes
from online_trader.desktop.runtime_bootstrap import _failure_error
from online_trader.desktop.symbol_editor import SymbolEditorDialog
from online_trader.desktop.workbench import WorkbenchWindow
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.errors import TraderError
from online_trader.runtime.desktop_bootstrap import build_start_request, run_confirmed_start
from online_trader.runtime.portable_config import PortableAccountStore
from online_trader.runtime.startup_metadata import build_metadata, read_contract_catalog, read_metadata
from tests.test_accounts import MemoryVault


def _future_contract_codes(years_ahead=1, month=1):
    target_year = date.today().year + years_ahead
    yy = target_year % 100
    y1 = target_year % 10
    mm = f'{month:02d}'
    return {
        'pp': f'DCE.pp{yy:02d}{mm}',
        'cu': f'SHFE.cu{yy:02d}{mm}',
        'p': f'DCE.p{yy:02d}{mm}',
        'zz': f'DCE.zz{yy:02d}{mm}',
        'oi': f'CZCE.OI{y1}{mm}',
        'bad_month': f'DCE.pp{yy:02d}13',
    }


def _quote(code, **changes):
    return {
        'instrument_id': code,
        'ins_class': 'FUTURE',
        'expired': False,
        'volume_multiple': 10,
        'trading_time': {
            'day': [['09:00:00', '10:15:00'], ['10:30:00', '11:30:00'], ['13:30:00', '15:00:00']],
            'night': [['21:00:00', '23:00:00']],
        },
    } | changes


def _calendar_rows(start, end):
    return [
        {'date': start + timedelta(days=i), 'trading': (start + timedelta(days=i)).weekday() < 5}
        for i in range((end - start).days + 1)
    ]


def _write_portable_runtime(root: Path, *, baseline_profile: DsvProfile, override_symbols=None):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'private').mkdir(parents=True, exist_ok=True)
    (root / 'runtime.json').write_bytes(canonical_bytes({
        'schema_version': 'ONLINE_TRADER_RUNTIME/1',
        'selected_account': 'sim1',
        'accounts': [{
            'id': 'sim1',
            'alias': '测试模拟',
            'provider': 'TQ_SIMNOW',
            'broker': 'SIMNOW',
            'line': '7x24',
        }],
    }))
    (root / 'private' / 'OnlineTrader-defaults.json').write_bytes(canonical_bytes({
        'accounts': {
            'sim1': {
                'simnow_username': 'offline-simnow',
                'simnow_password': 'offline-trade-secret',
                'kq_username': 'offline-market',
                'kq_password': 'offline-market-secret',
            },
        },
    }))
    export_profile(baseline_profile, root / 'OnlineTrader-parameters.json')
    if override_symbols is not None:
        (root / 'OnlineTrader-overrides.json').write_bytes(canonical_bytes({
            'schema_version': 'ONLINE_TRADER_PARAMETER_OVERRIDES/1',
            'overrides': {'symbols': override_symbols},
        }))


class InvalidContractHandlingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.profile, _ = load_confirmed_baseline()
        self.windows = []

    def tearDown(self):
        for window in reversed(self.windows):
            window.close()
            window.deleteLater()
        self.app.processEvents()

    # ------------------------------------------------------------------
    # 1. 尝试输入非法/过期合约：目录过滤 + 编辑校验 + 保存拦截
    # ------------------------------------------------------------------
    def test_contract_catalog_filters_expired_and_invalid_contracts(self):
        today = date(2026, 11, 30)
        self.assertEqual(contract_delivery_ym('DCE.pp2101', today=today), (2021, 1))
        self.assertEqual(contract_delivery_ym('DCE.pp2701', today=today), (2027, 1))
        self.assertEqual(contract_delivery_ym('CZCE.OI701', today=today), (2027, 1))
        self.assertTrue(is_contract_expired('DCE.pp2101', today=today))
        self.assertTrue(is_contract_expired('CZCE.OI501', today=today))
        self.assertTrue(is_contract_expired('INVALID', today=today))
        self.assertTrue(is_contract_expired('DCE.pp9912', today=today))
        self.assertFalse(is_contract_expired('DCE.pp2701', today=today))
        self.assertFalse(is_contract_expired('CZCE.OI701', today=today))

        raw_catalog = [
            'DCE.pp2101', 'DCE.pp2701', 'CZCE.OI501', 'CZCE.OI701',
            'KQ.m@DCE.pp', 'BAD_CODE', 'DCE.pp2713',
        ]
        self.assertEqual(filter_active_contracts(raw_catalog, today=today), ['CZCE.OI701', 'DCE.pp2701'])
        self.assertEqual(match_contract_catalog('pp', raw_catalog, today=today), ['DCE.pp2701'])
        matches, from_catalog = suggest_contracts('聚丙烯', raw_catalog, today=today)
        self.assertTrue(from_catalog)
        self.assertEqual(matches, ['DCE.pp2701'])

        future = _future_contract_codes()
        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(Path(tmp), vault=MemoryVault())
            state = store.initialize_simulation_accounts({
                'simnow_username': 'u', 'simnow_password': 'p',
                'kq_username': 'ku', 'kq_password': 'kp',
            })
            seen_kwargs = []

            class CatalogApi:
                def query_quotes(self, **kwargs):
                    seen_kwargs.append(kwargs)
                    return ['DCE.pp2101', future['pp'], future['cu'], 'KQ.m@SHFE.cu']

                def close(self):
                    pass

            contracts = read_contract_catalog(
                store, state['selected_id'],
                sdk_factory=lambda *a, **kw: CatalogApi(),
            )
            self.assertEqual(seen_kwargs, [{'ins_class': 'FUTURE', 'expired': False}])
            self.assertNotIn('DCE.pp2101', contracts)
            self.assertIn(future['pp'], contracts)
            self.assertIn(future['cu'], contracts)

    def test_symbol_editor_rejects_expired_and_invalid_contract_inputs(self):
        future = _future_contract_codes()
        # 尝试输入过时/非法合约，均不可通过且提示明确
        for bad_input, expected_hint in (
            ('DCE.pp2101', 'DCE.pp2101'),
            ('pp2101', 'DCE.pp2101'),
            ('CZCE.OI501', 'CZCE.OI501'),
            ('INVALID_CODE', '合约代码'),
            (future['bad_month'], '合约代码'),
        ):
            dialog = SymbolEditorDialog(self.profile)
            self.windows.append(dialog)
            dialog.fields['code'].setText(bad_input)
            if not dialog.fields['name'].text():
                dialog.fields['name'].setText('测试品种')
            self.assertFalse(dialog.validate_symbol(), f'Should reject {bad_input}')
            self.assertIn(expected_hint, dialog.error_label.text())
            self.assertIsNone(dialog.result_profile)

        # 候选换月合约填写过期合约也必须拦截
        dialog = SymbolEditorDialog(self.profile)
        self.windows.append(dialog)
        dialog.fields['code'].setText(future['pp'])
        dialog.fields['code_new'].setText('DCE.pp2101')
        self.assertFalse(dialog.validate_symbol())
        self.assertIn('DCE.pp2101', dialog.error_label.text())
        self.assertIsNone(dialog.result_profile)

        # 合法未到期合约应正常通过
        dialog_ok = SymbolEditorDialog(self.profile)
        self.windows.append(dialog_ok)
        dialog_ok.fields['code'].setText(future['pp'])
        self.assertTrue(dialog_ok.validate_symbol())
        self.assertEqual(dialog_ok.result_symbol['code'], future['pp'])

    def _close_window(self, window):
        if window in self.windows:
            self.windows.remove(window)
        window.close()
        window.deleteLater()
        self.app.processEvents()

    def test_workbench_save_parameters_rejects_expired_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / 'runtime'
            _write_portable_runtime(runtime_root, baseline_profile=self.profile)
            window = WorkbenchWindow(None, runtime_view=True, runtime_root=runtime_root)
            self.windows.append(window)
            try:
                record = self.profile.to_record()
                record['settings']['symbols'][0]['code'] = 'DCE.pp2101'
                record['settings']['symbols'][0]['name'] = '聚丙烯'
                expired_profile = DsvProfile.from_record(record)

                with patch.object(QMessageBox, 'warning') as mock_warn:
                    saved = window.save_runtime_parameters(expired_profile)
                self.assertFalse(saved)
                mock_warn.assert_called_once()
                self.assertIn('DCE.pp2101', mock_warn.call_args.args[2])
            finally:
                self._close_window(window)

    # ------------------------------------------------------------------
    # 2. JSON 配置中已存在非法/过期合约：不卡死、明确报错、可修复恢复
    # ------------------------------------------------------------------
    def test_existing_json_config_with_expired_contract_fails_cleanly_with_explicit_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / 'runtime'
            override_symbols = self.profile.to_record()['settings']['symbols']
            override_symbols = [dict(row) for row in override_symbols]
            override_symbols.append({
                'code': 'DCE.pp2101',
                'name': '聚丙烯',
                'open_offset': '159',
                'stop_offset': '35',
                'profit_offset': '143',
                'order_volume': 1,
                'half_close_ratio': '0.5',
                'hysteresis_points': '0',
            })
            _write_portable_runtime(runtime_root, baseline_profile=self.profile, override_symbols=override_symbols)

            # 1) 读取既有含过期合约的 JSON 配置不会崩溃，以便工作台打开供用户修改
            store = PortableAccountStore(runtime_root)
            loaded = store.profile()
            codes = [row['code'] for row in loaded.to_record()['settings']['symbols']]
            self.assertIn('DCE.pp2101', codes)

            # 2) 启动校验快速失败，startup-failure.json 和前端错误提示都明确指出 DCE.pp2101
            selected_id = store.read()['selected_id']
            now = datetime(2026, 11, 30, 13, 30, tzinfo=timezone.utc)
            request = build_start_request(store, selected_id, loaded, arm=False, now=now)
            run_dir = runtime_root / 'desktop-starts' / request['request_id'] / 'run'
            request_path = run_dir.parent / 'request.json'
            request_path.parent.mkdir(parents=True, exist_ok=True)
            request_path.write_bytes(canonical_bytes(request))

            def fake_read_metadata(reference, contract_codes, *, now=None, **kwargs):
                quotes = {
                    code: _quote(code, expired=(code == 'DCE.pp2101'))
                    for code in contract_codes
                }
                start = date(2026, 11, 10)
                end = date(2026, 12, 20)
                dates_map = {row['date']: row['trading'] for row in _calendar_rows(start, end)}
                return build_metadata(dates_map, quotes, contract_codes, now=now, provider='TQ_SIMNOW')

            with patch('online_trader.runtime.desktop_bootstrap.AccountStore', return_value=store), \
                 patch('online_trader.runtime.startup_metadata.read_metadata', side_effect=fake_read_metadata):
                rc = run_confirmed_start(request_path, run_dir, now=now)
            self.assertEqual(rc, 2)

            failure_path = run_dir / 'startup-failure.json'
            self.assertTrue(failure_path.is_file())
            failure_doc = json.loads(failure_path.read_text(encoding='utf-8'))
            self.assertEqual(failure_doc['error_code'], 'E_INVALID_CONTRACT')
            self.assertIn('DCE.pp2101', failure_doc['message'])
            self.assertIn('已到期', failure_doc['message'])
            self.assertIn('DCE.pp2101', failure_doc.get('detail', ''))

            frontend_error = _failure_error(failure_doc, failure_path, run_dir / 'stderr.log')
            self.assertEqual(frontend_error.code, 'E_INVALID_CONTRACT')
            self.assertIn('DCE.pp2101', str(frontend_error))
            self.assertIn('已到期', str(frontend_error))

    def test_existing_json_config_with_nonexistent_contract_reports_code_without_hanging(self):
        future = _future_contract_codes()
        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(Path(tmp), vault=MemoryVault())
            state = store.initialize_simulation_accounts({
                'simnow_username': 'u', 'simnow_password': 'p',
                'kq_username': 'ku', 'kq_password': 'kp',
            })
            ref = store.credential_reference(state['selected_id'])
            now = datetime(2026, 11, 30, 13, 30, tzinfo=timezone.utc)

            class MissingContractApi:
                def __init__(self):
                    self.closed = False

                def get_quote(self, code):
                    if code == future['zz']:
                        raise RuntimeError('instrument not found')
                    return _quote(code)

                def get_trading_calendar(self, start, end):
                    return _calendar_rows(start, end)

                def close(self):
                    self.closed = True

            api = MissingContractApi()
            with self.assertRaises(TraderError) as ctx:
                read_metadata(ref, [future['p'], future['zz']], now=now, sdk_factory=lambda *a, **kw: api)
            self.assertEqual(ctx.exception.code, 'E_INVALID_CONTRACT')
            self.assertIn(future['zz'], str(ctx.exception))
            self.assertTrue(api.closed)

            # 行情连接失败和超时必须与无效合约区分，不得误报为 E_INVALID_CONTRACT
            class NetworkErrorApi(MissingContractApi):
                def get_quote(self, code):
                    raise ConnectionError('market feed disconnected')

            with self.assertRaises(TraderError) as net_ctx:
                read_metadata(ref, [future['p']], now=now, sdk_factory=lambda *a, **kw: NetworkErrorApi())
            self.assertEqual(net_ctx.exception.code, 'E_STARTUP_METADATA')

            class TimeoutApi(MissingContractApi):
                def get_quote(self, code):
                    raise TimeoutError('quote request timed out')

            with self.assertRaises(TraderError) as to_ctx:
                read_metadata(ref, [future['p']], now=now, sdk_factory=lambda *a, **kw: TimeoutApi())
            self.assertEqual(to_ctx.exception.code, 'E_STARTUP_METADATA_TIMEOUT')

    def test_hot_add_expired_or_nonexistent_contract_fast_fails_without_blocking(self):
        future = _future_contract_codes()
        adapter = DsvSdkAdapter.__new__(DsvSdkAdapter)
        adapter.quotes = {}
        adapter.grant = {'trading_day': '2026-12-01'}
        adapter.connection = None
        wait_calls = []

        class FakeApi:
            def get_quote(self, code):
                if code == future['zz']:
                    raise RuntimeError('unknown symbol')
                return _quote(code, expired=True)

            def wait_update(self, deadline=None):
                wait_calls.append(deadline)
                return True

        adapter.api = FakeApi()

        # 已到期合约：直接快速失败，不得空等 wait_update
        with self.assertRaises(TraderError) as expired_err:
            adapter._read_added_contract_quotes(['DCE.pp2101'], require_schedule=True, timeout_seconds=5.0)
        self.assertEqual(expired_err.exception.code, 'E_INVALID_CONTRACT')
        self.assertIn('DCE.pp2101', str(expired_err.exception))
        self.assertEqual(wait_calls, [])

        # 不存在的合约：立即捕获并给出明确合约代码，不抛未处理异常
        with self.assertRaises(TraderError) as missing_err:
            adapter._read_added_contract_quotes([future['zz']], require_schedule=True, timeout_seconds=5.0)
        self.assertEqual(missing_err.exception.code, 'E_INVALID_CONTRACT')
        self.assertIn(future['zz'], str(missing_err.exception))

    def test_disconnected_workbench_recovers_after_fixing_expired_contract_in_json(self):
        future = _future_contract_codes()
        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / 'runtime'
            override_symbols = [dict(row) for row in self.profile.to_record()['settings']['symbols']]
            override_symbols.append({
                'code': 'DCE.pp2101',
                'name': '聚丙烯',
                'open_offset': '159',
                'stop_offset': '35',
                'profit_offset': '143',
                'order_volume': 1,
                'half_close_ratio': '0.5',
                'hysteresis_points': '0',
            })
            _write_portable_runtime(runtime_root, baseline_profile=self.profile, override_symbols=override_symbols)

            window = WorkbenchWindow(None, runtime_view=True, runtime_root=runtime_root)
            self.windows.append(window)
            try:
                window.home_issue = (
                    '以下合约校验未通过：DCE.pp2101（已到期或状态尚未确认）。请在“策略参数”中修改或移除后再启动。\n\n'
                    '错误码：E_INVALID_CONTRACT'
                )

                # 1) 首页未连接状态应显示“后台服务启动失败”并引导直达“修改策略参数”
                banner = window.dashboard.home_attention_summary(None, (), stale=False, truncated=False)
                self.assertIsNotNone(banner)
                self.assertEqual(banner['title'], '后台服务启动失败')
                self.assertEqual(banner['detail_target'], 'parameters')
                self.assertEqual(banner['detail_text'], '修改策略参数')

                # 2) 用户修正 DCE.pp2101 -> 动态未来合约后保存，不因后台未连接被拦住，而是可直接立即启动后台服务
                fixed_record = window.dashboard.profile.to_record()
                for row in fixed_record['settings']['symbols']:
                    if row['code'] == 'DCE.pp2101':
                        row['code'] = future['pp']
                fixed_profile = DsvProfile.from_record(fixed_record)

                prompt_titles = []

                class FakeMessageBox:
                    Icon = QMessageBox.Icon
                    ButtonRole = QMessageBox.ButtonRole

                    def __init__(self, parent=None):
                        self._buttons = []
                        self._clicked = None

                    def setIcon(self, icon):
                        pass

                    def setWindowTitle(self, title):
                        prompt_titles.append(title)

                    def setText(self, text):
                        pass

                    def addButton(self, text, role):
                        btn = MagicMock(name=text)
                        self._buttons.append((text, btn))
                        if text == '保存并立即启动后台服务':
                            self._clicked = btn
                        return btn

                    def exec(self):
                        return 0

                    def clickedButton(self):
                        return self._clicked

                with patch('online_trader.runtime.instance.runtime_owner_exists', return_value=False), \
                     patch('online_trader.desktop.workbench.QMessageBox', FakeMessageBox), \
                     patch.object(window, '_restart_runtime_with_profile', return_value=True) as mock_restart:
                    ok = window.save_runtime_parameters(fixed_profile)

                self.assertTrue(ok)
                self.assertEqual(prompt_titles, ['保存并启动后台服务'])
                mock_restart.assert_called_once()
            finally:
                self._close_window(window)

    def test_running_runtime_restart_failure_clears_pipe_and_allows_immediate_retry(self):
        future = _future_contract_codes()
        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / 'runtime'
            _write_portable_runtime(runtime_root, baseline_profile=self.profile)
            window = WorkbenchWindow(None, runtime_view=True, runtime_root=runtime_root)
            self.windows.append(window)
            try:
                # 模拟原先已连接的运行态，保留旧的 pipe_name
                window.pipe_name = r'\\.\pipe\online-trader-test-old'
                window.view = {'configuration': {'run_directory': str(runtime_root)}}
                store = PortableAccountStore(runtime_root)

                bad_record = self.profile.to_record()
                bad_record['settings']['symbols'].append({
                    'code': future['zz'],
                    'name': '无效测试合约',
                    'open_offset': '159',
                    'stop_offset': '35',
                    'profit_offset': '143',
                    'order_volume': 1,
                    'half_close_ratio': '0.5',
                    'hysteresis_points': '0',
                })
                bad_profile = DsvProfile.from_record(bad_record)

                class FailingBootstrapController:
                    def __init__(self, *args, **kwargs):
                        self._failed_cb = None
                        self.ready = MagicMock()
                        self.cancelled = MagicMock()
                        self.failed = MagicMock()
                        self.failed.connect.side_effect = self._capture_failed

                    def _capture_failed(self, cb):
                        self._failed_cb = cb

                    def start(self):
                        self._failed_cb(TraderError('E_INVALID_CONTRACT', f'合约 {future["zz"]} 不存在'))

                    def deleteLater(self):
                        pass

                    def shutdown(self):
                        pass

                with patch.object(window, '_inspect_runtime_for_maintenance', return_value=(window.view, 1234, None)), \
                     patch.object(window, '_run_runtime_shutdown', return_value=(True, None)), \
                     patch('online_trader.desktop.runtime_bootstrap.BootstrapController', FailingBootstrapController), \
                     patch.object(QMessageBox, 'critical'):
                    started = window._restart_runtime_with_profile(store, bad_profile)

                self.assertTrue(started)
                # 重启失败后，旧 pipe_name 与 view 必须都已清理
                self.assertIsNone(window.pipe_name)
                self.assertIsNone(window.view)
                self.assertIsNone(window._runtime_coordinator)

                # 用户修正参数后再次保存，应允许立即启动后台服务，而非降级为“仅保存下次启动”
                fixed_record = self.profile.to_record()
                fixed_record['settings']['symbols'][0]['code'] = future['pp']
                fixed_profile = DsvProfile.from_record(fixed_record)

                prompt_titles = []

                class FakeMessageBox:
                    Icon = QMessageBox.Icon
                    ButtonRole = QMessageBox.ButtonRole

                    def __init__(self, parent=None):
                        self._clicked = None

                    def setIcon(self, icon):
                        pass

                    def setWindowTitle(self, title):
                        prompt_titles.append(title)

                    def setText(self, text):
                        pass

                    def addButton(self, text, role):
                        btn = MagicMock(name=text)
                        if text == '保存并立即启动后台服务':
                            self._clicked = btn
                        return btn

                    def exec(self):
                        return 0

                    def clickedButton(self):
                        return self._clicked

                with patch('online_trader.runtime.instance.runtime_owner_exists', return_value=False), \
                     patch('online_trader.desktop.workbench.QMessageBox', FakeMessageBox), \
                     patch.object(window, '_restart_runtime_with_profile', return_value=True) as mock_restart:
                    ok = window.save_runtime_parameters(fixed_profile)

                self.assertTrue(ok)
                self.assertEqual(prompt_titles, ['保存并启动后台服务'])
                mock_restart.assert_called_once()
            finally:
                self._close_window(window)


if __name__ == '__main__':
    unittest.main()
