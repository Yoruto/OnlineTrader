"""Uncommon special-case, dev50->dev51 delta, fake 30-min market, and real Qt UI tests."""

from __future__ import annotations

import csv
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QCheckBox

from online_trader.accounts import AccountStore
from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.instrument_identity import (
    parse_contract,
    resolve_contract,
    validate_configured_contract,
)
from online_trader.configuration.symbol_csv import HEADERS, SymbolCsvError, import_symbols
from online_trader.configuration.symbol_xlsx import export_symbol_workbook, load_symbol_workbook
from online_trader.desktop.symbol_editor import SymbolEditorDialog
from online_trader.desktop.workbench import WorkbenchWindow
from online_trader.desktop.workbench_ui.home_attention import attention_summary
from online_trader.dsv_runtime.controller import ExplicitOrderController
from online_trader.dsv_runtime.execution_planner import plan_excess_cancellations
from online_trader.dsv_runtime.order_risk import order_risk, terminal
from online_trader.dsv_storage.journal import Journal
from online_trader.errors import TraderError
from online_trader.runtime.startup_metadata import read_metadata
from online_trader.transport.runtime_view import RuntimeViewClient
from qa.e2e.assembler import FrameAssembler
from qa.e2e.clock import VirtualClock
from qa.e2e.desktop_driver import DesktopWorkbenchDriver
from qa.e2e.desktop_host import QADesktopHost
from qa.e2e.market import FakeMarket
from qa.e2e.oracle import ReferenceOracle
from qa.e2e.scenario import build_multi_contract_profile_record
from qa.market_data.generate_fake_30min import FULL_MARKET_CONTRACTS, generate_30min_full_market_fixture
from qa.scenario_engine.replay_source import RecordedReplaySource
from qa.target_owner.fake_broker import FakeBroker
from qa.target_owner.offline_runtime import CONTRACT, DAY, profile as single_contract_profile
from tests.test_accounts import MemoryVault

BEIJING = timezone(timedelta(hours=8))


def _csv_bytes(rows: list[list[str]], headers: tuple[str, ...] = HEADERS) -> bytes:
    buf = StringIO(newline='')
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    return buf.getvalue().encode('utf-8-sig')


class Dev51ContractIdentityAndImportEdgeCases(unittest.TestCase):
    """Covers unified contract parser, exchange ownership, horizon, and CSV/XLSX/startup gates."""

    def setUp(self) -> None:
        self.profile = load_confirmed_baseline()[0]
        self.today = date(2026, 12, 2)

    def test_extended_varieties_aliases_and_czce_normalization(self) -> None:
        self.assertEqual(resolve_contract('SHFE.br2701', today=self.today), 'SHFE.br2701')
        self.assertEqual(resolve_contract('GFEX.pt2701', today=self.today), 'GFEX.pt2701')
        self.assertEqual(resolve_contract('CZCE.PR701', today=self.today), 'CZCE.PR701')
        self.assertEqual(resolve_contract('20号胶2701', today=self.today), 'INE.nr2701')
        self.assertEqual(resolve_contract('沪深3002703', today=self.today), 'CFFEX.IF2703')
        self.assertEqual(resolve_contract('氧化铝2701', today=self.today), 'SHFE.ao2701')
        self.assertEqual(resolve_contract('CZCE.TA2701', today=self.today), 'CZCE.TA701')
        # Ambiguous decade-shift 4-digit CZCE year must be rejected.
        self.assertIsNone(parse_contract('CZCE.TA3701', today=self.today))

    def test_wrong_exchange_and_out_of_horizon_contracts_rejected(self) -> None:
        for bad in ('DCE.cu2701', 'SHFE.OI701', 'CFFEX.ag2702'):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_contract(bad, today=self.today))
                with self.assertRaises(TraderError) as raised:
                    validate_configured_contract(bad, today=self.today)
                self.assertEqual(raised.exception.code, 'E_SYMBOL_CODE')

        for expired_or_far in ('SHFE.ag2501', 'CZCE.OI501', 'SHFE.ag3001', 'CZCE.OI901'):
            with self.subTest(contract=expired_or_far):
                with self.assertRaises(TraderError) as raised:
                    validate_configured_contract(expired_or_far, today=self.today)
                self.assertEqual(raised.exception.code, 'E_SYMBOL_EXPIRED')

    def test_csv_and_xlsx_import_enforce_expiry_and_exchange_ownership(self) -> None:
        valid_rows = [
            ['白银', 'SHFE.ag2702', '0', '0', '0', '自动', '0.5', '0', ''],
            ['丁二烯橡胶', 'SHFE.br2701', '10', '5', '15', '1', '0.5', '0', ''],
            ['铂', 'GFEX.pt2701', '10', '5', '15', '1', '0.5', '0', ''],
        ]
        preview = import_symbols(_csv_bytes(valid_rows), self.profile, today=self.today)
        self.assertEqual(
            [row['code'] for row in preview.to_record()['settings']['symbols']],
            ['SHFE.ag2702', 'SHFE.br2701', 'GFEX.pt2701'],
        )

        # Wrong exchange at CSV physical line 3
        with self.assertRaises(SymbolCsvError) as wrong_ex:
            import_symbols(
                _csv_bytes([
                    valid_rows[0],
                    ['铜', 'DCE.cu2701', '10', '5', '15', '1', '0.5', '0', ''],
                ]),
                self.profile,
                today=self.today,
            )
        self.assertEqual((wrong_ex.exception.line, wrong_ex.exception.reason), (3, 'unresolved_explicit_contract'))

        # Expired contract in code_new at CSV line 2
        with self.assertRaises(SymbolCsvError) as expired_new:
            import_symbols(
                _csv_bytes([['白银', 'SHFE.ag2702', '0', '0', '0', '自动', '0.5', '0', 'SHFE.ag2501']]),
                self.profile,
                today=self.today,
            )
        self.assertEqual((expired_new.exception.line, expired_new.exception.reason), (2, 'expired_contract'))

        # XLSX import respects injected ``today`` expiry check
        with TemporaryDirectory() as root:
            xlsx = Path(root) / 'symbols.xlsx'
            export_symbol_workbook(preview, xlsx)
            loaded = load_symbol_workbook(xlsx, self.profile, today=self.today)
            self.assertEqual(loaded.content_hash, preview.content_hash)
            with self.assertRaises(SymbolCsvError) as expired_xlsx:
                load_symbol_workbook(xlsx, self.profile, today=date(2027, 4, 1))
            self.assertEqual(expired_xlsx.exception.reason, 'expired_contract')

    def test_startup_metadata_rejects_expired_contract_for_injected_now(self) -> None:
        with TemporaryDirectory() as root:
            store = AccountStore(Path(root), vault=MemoryVault())
            acc_state = store.initialize_simulation_accounts({
                'simnow_username': 'offline-simnow',
                'simnow_password': 'offline-trade-secret',
                'kq_username': 'offline-market',
                'kq_password': 'offline-market-secret',
            })
            ref = store.credential_reference(acc_state['selected_id'])
            now = datetime(2026, 12, 2, 9, 30, tzinfo=BEIJING).astimezone(timezone.utc)
            with self.assertRaises(TraderError) as raised:
                read_metadata(ref, ['SHFE.ag2611'], now=now, sdk_factory=lambda *_: None)
            self.assertEqual(raised.exception.code, 'E_STARTUP_METADATA')


class Dev51WorkbenchUiAndUserHabitsTests(unittest.TestCase):
    """Real Qt Workbench UI tests covering dev50->dev51 changes and user habits."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        settings = QSettings(str(Path(self.temp.name) / 'workbench.ini'), QSettings.IniFormat)
        for patcher in (
            patch('online_trader.desktop.workbench.workbench_preferences', return_value=settings),
            patch('online_trader.desktop.workbench_layout.workbench_preferences', return_value=settings),
            patch('online_trader.desktop.runtime_client.client.RuntimeClientCoordinator.start'),
            patch('online_trader.desktop.runtime_client.client.RuntimeClientCoordinator.close'),
            patch('online_trader.runtime.startup_metadata.read_contract_catalog', return_value=['SHFE.ag2702']),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _runtime_view(
        *,
        cycles: list[dict[str, object]] | None = None,
        orders: list[dict[str, object]] | None = None,
        blocks: list[dict[str, object]] | None = None,
        connection_extra: dict[str, object] | None = None,
        minute_bars: dict[str, list[list[object]]] | None = None,
    ) -> dict[str, object]:
        profile = single_contract_profile()
        settings = profile.to_record()['settings']
        contracts = [row['code'] for row in settings['symbols']]
        connection: dict[str, object] = {
            'broker_connected': True,
            'synchronized': True,
            'fault': False,
            'recovery_required': False,
            'storage_failed': False,
            'clock_fault': None,
            'pending_transactions': 0,
        }
        if connection_extra:
            connection.update(connection_extra)
        return {
            'view_schema': 'workbench/1',
            'account_key': 'TQKQ:dev51-ui',
            'kernel_boot_id': 'boot-dev51-1',
            'checkpoint_event_seq': '5',
            'entry_authority': 'DISARMED',
            'execution_scope': 'ONLINE_SIMULATION',
            'connection': connection,
            'configuration': {
                'rule_set_id': 'DSV_TARGET_EXECUTION',
                'config_revision': '1',
                'live_parameter_save': True,
                'strategy_profile_hash': profile.content_hash,
                'strategy_profile': profile.to_record(),
                'scoped_contracts': contracts,
                'strategy_symbols': settings['symbols'],
            },
            'markets': [{
                'contract_id': contracts[0],
                'name': settings['symbols'][0]['name'],
                'trading_day': '2026-12-02',
                'last': '7805',
                'bid1': '7804',
                'ask1': '7805',
                'fresh': True,
                'enabled': True,
                'entry_reasons': [],
                'trigger_prices': {'LONG': '7830', 'SHORT': '7770'},
                'price_tick': '1',
                'market_session_active': True,
                'quote_time_utc': '2026-12-02T01:35:00Z',
            }],
            'cycles': cycles or [],
            'orders': orders or [],
            'trades': [],
            'blocks': blocks or [],
            'commands': [],
            'policies': [
                {'policy_id': 'target-authority-current-boot', 'policy_kind': 'AUTHORITY'},
                {'policy_id': 'target-execution-current-boot', 'policy_kind': 'EXECUTION'},
            ],
            'capabilities': {'revision': '5', 'operations': []},
            'minute_bars': minute_bars or {},
            'truncated': False,
        }

    def _cleanup_window(self, window: WorkbenchWindow) -> None:
        window._runtime_shutdown_verified = True
        window._closing = True
        window.close()
        worker = window.dashboard.quote_worker
        if worker is not None:
            self.assertTrue(worker.wait(5_000))
        window._finalize_diagnostic_sink(clean_shutdown=True)
        window.deleteLater()
        self.app.processEvents()

    def test_symbol_editor_three_state_catalog_never_fabricates_offline_months(self) -> None:
        profile = load_confirmed_baseline()[0]
        # 1. None (unloaded) -> shows unloaded hint and empty suggestion list
        dlg_unloaded = SymbolEditorDialog(profile, contract_catalog=None)
        self.addCleanup(dlg_unloaded.close)
        dlg_unloaded._refresh_contract_suggestions('ag')
        self.assertEqual(dlg_unloaded.suggestion_list.count(), 0)
        self.assertIn('未加载', dlg_unloaded.contract_hint.text())

        # 2. () (loaded empty) -> shows empty catalog hint, no fabricated months
        dlg_empty = SymbolEditorDialog(profile, contract_catalog=())
        self.addCleanup(dlg_empty.close)
        dlg_empty._refresh_contract_suggestions('')
        self.assertEqual(dlg_empty.suggestion_list.count(), 0)
        self.assertIn('为空', dlg_empty.contract_hint.text())

        # 3. Loaded catalog filters expired contracts & loader error never invents months
        dlg_loaded = SymbolEditorDialog(
            profile,
            contract_catalog=('SHFE.ag2501', 'SHFE.ag2702', 'CZCE.OI701'),
        )
        self.addCleanup(dlg_loaded.close)
        dlg_loaded._refresh_contract_suggestions('ag')
        suggested = [
            dlg_loaded.suggestion_list.item(i).data(Qt.UserRole)
            for i in range(dlg_loaded.suggestion_list.count())
        ]
        self.assertEqual(suggested, ['SHFE.ag2702'])

        dlg_unloaded.set_contract_catalog_error('E_CATALOG')
        self.assertEqual(dlg_unloaded.suggestion_list.count(), 0)
        self.assertIn('E_CATALOG', dlg_unloaded.contract_hint.text())

    def test_workbench_merged_monitor_tab_candle_toggle_and_related_orders(self) -> None:
        root = Path(self.temp.name) / 'runtime'
        (root / 'private').mkdir(parents=True, exist_ok=True)
        profile = single_contract_profile()
        (root / 'OnlineTrader-parameters.json').write_text(
            json.dumps(profile.to_settings(), ensure_ascii=False),
            encoding='utf-8',
        )
        window = WorkbenchWindow('Dev51.UI.Test', runtime_view=True, runtime_root=root)
        self.addCleanup(lambda w=window: self._cleanup_window(w))
        window.show()

        dashboard = window.dashboard
        self.assertIs(dashboard.monitor_tab, dashboard.position_tab)
        self.assertFalse(hasattr(dashboard.parameters, 'parameter_comparison'))
        self.assertFalse(dashboard.market_overview.candles_visible)
        self.assertTrue(dashboard.market_overview.candle_panel.isHidden())

        cycle = {
            'position_cycle_id': 'cyc-live-1',
            'contract_id': CONTRACT,
            'direction': 'LONG',
            'remaining_quantity': 2,
            'owned_quantity': 2,
            'target_remaining_quantity': 2,
            'entry_price': '7800',
            'stop_price': '7760',
            'profit_price': '7880',
            'exit_reason': None,
            'protection_state': 'ARMED',
        }
        active_order = {
            'child_order_id': 'ord-live-1',
            'native_order_id': 'nat-live-1',
            'position_cycle_id': 'cyc-live-1',
            'contract_id': CONTRACT,
            'direction': 'LONG',
            'side': 'BUY',
            'effect': 'OPEN',
            'native_offset': 'OPEN',
            'original_qty': 2,
            'filled_qty': 2,
            'remaining_quantity': 0,
            'limit_price': '7800',
            'broker_state': 'ALIVE',
            'send_state': 'NATIVE_SEEN',
            'cancel_status': None,
            'order_source': 'STRATEGY',
            'terminal_confirmed': False,
        }
        hist_order = dict(active_order, child_order_id='ord-hist-1', native_order_id='nat-hist-1', broker_state='FINISHED', terminal_confirmed=True)
        bars = {CONTRACT: [[1_796_175_000 // 60, '7800', '7810', '7795', '7805']]}

        view_active = self._runtime_view(cycles=[cycle], orders=[active_order], minute_bars=bars)
        payload_active = {
            'base': {'records': [
                {
                    'record_type': 'ACCOUNT', 'record_id': 'TQKQ:dev51-ui', 'record_revision': '5',
                    'kernel_state': 'READY', 'entry_authority': 'DISARMED', 'funds_quality': 'CURRENT',
                    'equity': '100000', 'available': '90000', 'margin': '10000', 'fees': '0',
                },
                {
                    'record_type': 'CYCLE', 'record_id': 'cyc-live-1', 'record_revision': '5',
                    'contract_id': CONTRACT, 'direction': 'LONG', 'cycle_state': 'OPEN',
                    'remaining_quantity': 2, 'target_remaining_quantity': 2,
                    'protection_mode': 'DSV', 'protection_quality': 'CURRENT',
                    'protection_persistence': 'CONFIRMED',
                },
            ]},
            'view': view_active,
        }
        window._runtime_client_store.apply(payload_active, {'generation': 'g1', 'sequence': '5', 'digest': 'a' * 64}, time.monotonic_ns())
        self.app.processEvents()

        # Default show_candles=False skips bar mounting; toggling checkbox mounts immediately
        self.assertFalse(dashboard.market_overview.candles.native_series)
        candle_cb = next(cb for cb in window.findChildren(QCheckBox) if cb.text() == '显示 K 线图')
        self.assertFalse(candle_cb.isChecked())
        candle_cb.setChecked(True)
        self.app.processEvents()
        self.assertTrue(dashboard.market_overview.candles_visible)
        self.assertIn(CONTRACT, dashboard.market_overview.candles.native_series)
        candle_cb.setChecked(False)
        self.app.processEvents()
        self.assertFalse(dashboard.market_overview.candles_visible)
        self.assertFalse(dashboard.market_overview.candles.native_series)

        # Selecting position cycle row enables related_orders_button and routes to order_tab
        rel_btn = dashboard.connection_monitor.related_orders_button
        self.assertIsNotNone(rel_btn)
        assert rel_btn is not None
        self.assertFalse(rel_btn.isEnabled())
        window.cycles.selectRow(0)
        self.app.processEvents()
        self.assertTrue(rel_btn.isEnabled())
        rel_btn.click()
        self.app.processEvents()
        self.assertIs(dashboard.order_sections.currentWidget(), dashboard.order_tab)
        self.assertEqual(dashboard.orders.current_table.rowCount(), 1)
        self.assertFalse(dashboard.orders.current_table.isRowHidden(0))

        # When only terminal orders match, 查看关联委托 routes to history_tab
        view_hist = self._runtime_view(cycles=[cycle], orders=[hist_order], minute_bars=bars)
        view_hist['checkpoint_event_seq'] = '6'
        payload_hist = dict(payload_active, view=view_hist)
        window._runtime_client_store.apply(payload_hist, {'generation': 'g1', 'sequence': '6', 'digest': 'b' * 64}, time.monotonic_ns())
        window.cycles.selectRow(0)
        self.app.processEvents()
        rel_btn.click()
        self.app.processEvents()
        self.assertIs(dashboard.order_sections.currentWidget(), dashboard.history_tab)

        # ManualTradingPanel three-state catalog + reset
        manual = dashboard.manual
        self.assertIsNone(manual.manual_catalog)
        manual.apply_catalog([])
        self.assertEqual(manual.manual_catalog, ())
        self.assertIn('未返回', manual.manual_catalog_status.text())
        manual.apply_catalog(['SHFE.ag2702', 'SHFE.ag2501'])
        manual.filter_manual_catalog('ag')
        self.assertIn('1 个匹配', manual.manual_catalog_status.text())
        manual.reset()
        self.assertIsNone(manual.manual_catalog)

    def test_attention_surfaces_timed_out_probe_and_cross_day_review(self) -> None:
        view_probe = self._runtime_view(
            blocks=[{'reason_code': 'RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT', 'active': True}],
            connection_extra={'reconciliation_probe': {'state': 'TIMED_OUT'}},
        )
        attn_probe = attention_summary(
            view_probe,
            [],
            stale=False,
            truncated=False,
            issue='',
            owner_lifecycle={'state': 'RUNNING'},
            snapshot_age=0,
        )
        self.assertIsNotNone(attn_probe)
        assert attn_probe is not None
        self.assertFalse(attn_probe['reconcile'])
        self.assertEqual(attn_probe['detail_target'], 'blocks')
        self.assertIn('超时', attn_probe['title'])

        view_xday = self._runtime_view(
            blocks=[{'reason_code': 'CROSS_DAY_MANUAL_REVIEW_REQUIRED', 'active': True}],
            connection_extra={'cross_day_manual_review': [{'contract_id': CONTRACT, 'child_order_id': 'c1'}]},
        )
        attn_xday = attention_summary(
            view_xday,
            [],
            stale=False,
            truncated=False,
            issue='',
            owner_lifecycle={'state': 'RUNNING'},
            snapshot_age=0,
        )
        self.assertIsNotNone(attn_xday)
        assert attn_xday is not None
        self.assertFalse(attn_xday['reconcile'])
        self.assertEqual(attn_xday['detail_target'], 'orders')


class Dev51ExecutionAndProbeInvariantsTests(unittest.TestCase):
    """Covers order_risk cancel coverage, external conflict, and trade-first cross-day global disarm."""

    def test_exhausted_and_sync_missing_cancels_do_not_mask_cancellable_excess(self) -> None:
        exhausted = {
            'child_order_id': 'ord-exhausted', 'original_qty': 3, 'filled_qty': 0,
            'send_state': 'NATIVE_SEEN', 'native_id': 'nat-1', 'broker_state': 'ALIVE',
            'cancel_status': 'CALL_RETURNED', 'cancel_attempt': 12,
            'terminal_confirmed': False, 'reported_fill_qty': 0, 'terminal_conflict': False,
        }
        sync_missing = {
            'child_order_id': 'ord-missing', 'original_qty': 3, 'filled_qty': 0,
            'send_state': 'NATIVE_SEEN', 'native_id': 'nat-2', 'broker_state': 'ALIVE',
            'cancel_status': 'CALL_RETURNED', 'cancel_attempt': 2,
            'terminal_confirmed': False, 'reported_fill_qty': 0, 'terminal_conflict': False,
        }
        cancellable = {
            'child_order_id': 'ord-ready', 'original_qty': 3, 'filled_qty': 0,
            'send_state': 'NATIVE_SEEN', 'native_id': 'nat-3', 'broker_state': 'ALIVE',
            'cancel_status': None, 'cancel_attempt': 0,
            'terminal_confirmed': False, 'reported_fill_qty': 0, 'terminal_conflict': False,
        }
        self.assertEqual(order_risk(exhausted).cancel_capability, 'RETRIES_EXHAUSTED')
        self.assertEqual(order_risk(exhausted).cancel_coverage_qty, 0)
        self.assertEqual(order_risk(sync_missing, sync_missing=True).cancel_coverage_qty, 0)

        planned = plan_excess_cancellations(
            [exhausted, sync_missing, cancellable],
            excess_qty=3,
            allow_cancel=True,
            sync_missing_ids={'ord-missing'},
            request=lambda o: {'kind': 'CANCEL', 'child_order_id': o['child_order_id']},
        )
        self.assertEqual(planned, [{'kind': 'CANCEL', 'child_order_id': 'ord-ready'}])

    def test_trade_first_cross_day_fill_supersedes_and_disarms_all_contracts(self) -> None:
        contract_b = 'SHFE.ag2702'
        scope = {'account_key': 'acct', 'provider': 'sim', 'trading_day': '2026-11-16'}
        prior_order = {
            'child_order_id': 'xday-open-1', 'position_id': 'pos-a', 'contract_id': CONTRACT, 'direction': 'BUY',
            'side': 'BUY', 'effect': 'OPEN', 'native_offset': 'OPEN',
            'original_qty': 2, 'filled_qty': 0, 'reported_fill_qty': 0,
            'send_state': 'UNKNOWN', 'native_id': None, 'local_order_id': None,
            'broker_state': 'NOT_SEEN', 'cancel_status': 'NOT_NEEDED', 'cancel_attempt': 1,
            'native_trading_day': '2026-11-13', 'terminal_confirmed': False,
            'terminal_conflict': False, 'broker_presence_observed': False,
            'cross_day_manual_resolution': {
                'operator_confirmed': True,
                'command_id': 'cmd-xday',
                'original_trading_day': '2026-11-13',
                'resolved_on_day': '2026-11-16',
                'prior_cancel_status': None,
            },
        }
        pos_a = {
            'id': 'pos-a', 'contract_id': CONTRACT, 'direction': 'LONG',
            'quantity': 2, 'owned': 0, 'entry_filled': 0, 'exit_target': None,
            'exit_revision': 0, 'entry_stopped': False, 'preserve_open_on_stop': True,
            'entry_notional': '0', 'exit_notional': '0',
            'children': ['xday-open-1'], 'lots': [], 'fills': [],
        }
        pos_b = {
            'id': 'pos-b', 'contract_id': contract_b, 'direction': 'LONG',
            'quantity': 2, 'owned': 0, 'entry_filled': 0, 'exit_target': None,
            'exit_revision': 0, 'entry_stopped': False, 'preserve_open_on_stop': True,
            'entry_notional': '0', 'exit_notional': '0',
            'children': [], 'lots': [], 'fills': [],
        }
        state = {
            'running': True,
            'trading_day': '2026-11-16',
            'orders': {'xday-open-1': prior_order},
            'retired_positions': {},
            'symbols': {
                CONTRACT: {'position': pos_a, 'detached_positions': [], 'native_conflicts': []},
                contract_b: {'position': pos_b, 'detached_positions': [], 'native_conflicts': []},
            },
        }
        with TemporaryDirectory() as root:
            journal = Journal(Path(root) / 'journal.sqlite', scope, state)
            try:
                controller = ExplicitOrderController(scope, journal, None)
                # Late native TRADE arrives WITHOUT any ORDER image for xday-open-1
                controller.accept_native(state, [{
                    'kind': 'TRADE',
                    'native_trade_id': 'trd-late-1',
                    'native_order_id': 'nat-late-1',
                    'child_order_id': 'xday-open-1',
                    'contract_id': CONTRACT,
                    'direction': 'BUY',
                    'native_offset': 'OPEN',
                    'quantity': 2,
                    'price': '9500',
                    'trading_day': '2026-11-13',
                    'fill_day': '2026-11-13',
                }])
                self.assertTrue(prior_order['cross_day_manual_resolution'].get('superseded_by_native'))
                # Global disarm stops entries across BOTH contracts
                self.assertFalse(state['running'])
                self.assertTrue(pos_a['entry_stopped'])
                self.assertTrue(pos_b['entry_stopped'])
                self.assertEqual(pos_a['owned'], 2)
                self.assertEqual(order_risk(prior_order).remaining_exposure_qty, 0)
                self.assertFalse(terminal(prior_order))
            finally:
                journal.close()


class Dev51Fake30MinFullMarketUiE2ETests(unittest.TestCase):
    """End-to-end replay using 30-min 6-exchange fake fixture + real Qt Workbench UI."""

    def test_30min_6exchange_fake_market_drives_real_workbench_ui_end_to_end(self) -> None:
        with TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            fixture_dir = work_dir / 'fake_market_30min'
            summary = generate_30min_full_market_fixture(fixture_dir, trading_day=DAY, duration_minutes=30)
            self.assertTrue(summary['validation']['ok'])

            source = RecordedReplaySource(fixture_dir / 'market_fixture.sqlite3')
            all_contracts = tuple(c.symbol for c in FULL_MARKET_CONTRACTS)
            self.assertEqual(set(source.available_contracts), set(all_contracts))

            # Sample 1-minute buckets across the full 30-minute fake stream, verifying
            # CZCE.OI701 quiet gap at min 10 and SHFE.ag2702 limit-up one-sided book at min 13.
            rounds = list(source.iter_rounds(contracts=all_contracts, bucket_seconds=60))
            self.assertGreaterEqual(len(rounds), 29)
            oi_missing = [r for r in rounds if 'CZCE.OI701' not in r[2]]
            self.assertFalse(oi_missing)  # 35s quiet gap inside 60s bucket leaves rest of ticks
            rounds_1s = list(source.iter_rounds(
                contracts=('CZCE.OI701', 'SHFE.ag2702'),
                start_utc=f'{DAY}T01:39:55Z',
                end_utc=f'{DAY}T01:44:05Z',
                bucket_seconds=1,
            ))
            quiet_1s = [r for r in rounds_1s if 'CZCE.OI701' not in r[2]]
            limit_up_1s = [r for r in rounds_1s if 'SHFE.ag2702' in r[2] and r[2]['SHFE.ag2702'].ask1 is None]
            self.assertGreaterEqual(len(quiet_1s), 30)
            self.assertGreaterEqual(len(limit_up_1s), 40)

            # Drive QADesktopHost + real Qt Workbench subprocess on SHFE.ag2702 from the fake fixture
            host_dir = work_dir / 'desktop-host'
            evidence_dir = work_dir / 'evidence'
            profile_rec = build_multi_contract_profile_record(('SHFE.ag2702',), max_quote_age_seconds=5)

            with QADesktopHost(host_dir, profile_record=profile_rec, trading_day=DAY) as host:
                assert host.account_key and host.boot_id
                broker = FakeBroker(
                    account_key=host.account_key,
                    contract='SHFE.ag2702',
                    trading_day=DAY,
                    trace_path=evidence_dir / 'broker-events.jsonl',
                    run_id='dev51-fake30',
                )
                clock = VirtualClock(f'{DAY}T01:29:50Z')
                market = FakeMarket(
                    contract_id='SHFE.ag2702',
                    trading_day=DAY,
                    session_open=f'{DAY}T01:00:00Z',
                    session_close=f'{DAY}T02:15:00Z',
                    day_low='7765',
                    day_high='7833',
                    lower_limit='7300',
                    upper_limit='8300',
                )
                assembler = FrameAssembler(market=market, broker=broker, clock=clock, trading_day=DAY)
                oracle = ReferenceOracle()
                oracle.set_boot_expectation(host.boot_id)
                view_client = RuntimeViewClient(host.pipe)
                cursor = 0
                expected_seq = 1

                def read_view(min_seq: int = 0) -> dict[str, object]:
                    deadline = time.monotonic() + 5.0
                    while True:
                        msg = view_client.read()
                        if msg.get('kind') == 'BASELINE':
                            view = msg['body']['view']
                            if int(view.get('checkpoint_event_seq', 0)) >= min_seq:
                                return view
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f'Timed out waiting for RuntimeView baseline (min_seq={min_seq})')
                        time.sleep(0.05)

                def step_round(wall_time: str, last: str, *, candle_id: str = 'bar-0930', drop_tick: bool = False) -> list[dict[str, object]]:
                    nonlocal cursor, expected_seq
                    clock.advance_to(wall_time)
                    market.apply_tick(wall_time=clock.now_utc, last=last, candle_id=candle_id, drop_tick=drop_tick)
                    frame = assembler.build()
                    fid = str(frame['id'])
                    host.send_fact_frame(frame)
                    host.wait_for_frame_applied(fid, after=cursor)
                    broker.acknowledge_frame(fid)
                    expected_seq += 1
                    events = host.events[cursor:]
                    cursor = len(host.events)
                    outbound = [ev for ev in events if ev.get('event_type') in {'OUTBOUND_SEND', 'OUTBOUND_CANCEL'}]
                    for ev in outbound:
                        broker.observe_adapter_event(ev)
                    wb = read_view(min_seq=expected_seq)
                    oracle.verify(
                        broker_snapshot=broker.snapshot(),
                        workbench_view=wb,
                        round_seq=int(frame['sequence']),
                        frame_id=fid,
                        outbound_events=outbound,
                    )
                    return outbound

                # Feed initial baseline from our generated 30-min fake fixture first tick (inside neutral zone)
                first_tick = rounds[0][2]['SHFE.ag2702']
                step_round(first_tick.source_time_utc, first_tick.last, candle_id=first_tick.candle_id)

                with DesktopWorkbenchDriver(host.pipe) as gui:
                    gui.click_button('arm')
                    gui.wait_until(lambda s: s.get('view_entry_authority') == 'ARMED', timeout=8.0)
                    expected_seq += 1
                    oracle.set_authority_expectation('ARMED')
                    oracle.set_target_expectation('SHFE.ag2702', direction='LONG', quantity=5)

                    # Trigger entry at day_low (7765) + open_offset (40) = 7805 -> partial fill 3 then 2
                    sends = step_round(f'{DAY}T01:31:05Z', '7805', candle_id='bar-0931')
                    if len(sends) != 1:
                        wb_debug = read_view(min_seq=expected_seq)
                        self.fail(f'Expected 1 send, got {sends}; markets={wb_debug.get("markets")}; blocks={wb_debug.get("blocks")}')
                    cid = str(sends[0]['request']['child_order_id'])
                    broker.accept_order(cid)
                    step_round(f'{DAY}T01:31:06Z', '7805', candle_id='bar-0931')
                    broker.fill(cid, 3, '7805')
                    step_round(f'{DAY}T01:31:07Z', '7805', candle_id='bar-0931')
                    broker.fill(cid, 2, '7805')
                    step_round(f'{DAY}T01:31:08Z', '7806', candle_id='bar-0931')
                    gui.refresh()
                    gui.wait_until(lambda s: len(s.get('cycles_rows', [])) == 1 and len(s.get('trades_rows', [])) == 2, timeout=8.0)

                    # User selects position row & executes real UI manual close modal (5 lots)
                    gui.select_row('cycles', 0)
                    gui.click_button('close', dialog_int=5)
                    oracle.set_target_expectation('SHFE.ag2702', direction='LONG', quantity=5, exit_target=0)
                    expected_seq += 1
                    read_view(min_seq=expected_seq)
                    close_sends = step_round(f'{DAY}T01:31:10Z', '7826', candle_id='bar-0931')
                    self.assertEqual(len(close_sends), 1)
                    close_id = str(close_sends[0]['request']['child_order_id'])
                    broker.accept_order(close_id)
                    step_round(f'{DAY}T01:31:11Z', '7826', candle_id='bar-0931')
                    broker.fill(close_id, 5, '7826')
                    step_round(f'{DAY}T01:31:12Z', '7826', candle_id='bar-0931')
                    gui.refresh()
                    gui.wait_until(lambda s: int(s.get('view_owned_quantity') or 0) == 0 and len(s.get('cycles_rows', [])) == 0, timeout=8.0)

                    # Pause and close cleanly
                    gui.click_button('pause')
                    gui.wait_until(lambda s: s.get('view_entry_authority') == 'DISARMED', timeout=8.0)
                    expected_seq += 1
                    oracle.set_authority_expectation('DISARMED')
                    gui.close(force=True)


if __name__ == '__main__':
    unittest.main()
