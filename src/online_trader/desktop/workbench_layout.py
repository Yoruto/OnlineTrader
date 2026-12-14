"""Trading workspace. Widgets consume the accepted owner view."""
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSplitter, QSizePolicy, QTabWidget, QTableWidget,
    QVBoxLayout, QWidget,
)

from online_trader import __version__
from online_trader.build_identity import format_about_text, read_build_identity
from online_trader.accounts import AccountStore
from online_trader.configuration.dsv import DsvProfile
from online_trader.configuration.symbol_csv import PRODUCT_NAMES
from online_trader.contracts.codec import strict_loads
from online_trader.desktop.algo_execution_panel import AlgoExecutionPanel
from online_trader.desktop.calculator import OffsetCalculatorDialog
from online_trader.desktop.market_feed_panel import MarketFeedMonitorPanel
from online_trader.desktop.settings import SettingsDialog
from online_trader.desktop.trade_parameters_panel import TradeParametersPanel
from online_trader.desktop.preferences import workbench_preferences
from online_trader.desktop.reports import EquityChart, StandaloneReportsPanel
from online_trader.desktop.runtime_logs import JsonLogTail
from online_trader.desktop.workbench_shell import WorkbenchMarketCoordinator
from online_trader.desktop.workbench_ui.account_history import AccountHistoryPanel
from online_trader.desktop.workbench_ui.account_settings import AccountSettingsPanel
from online_trader.desktop.workbench_ui.connection_monitor import ConnectionMonitorPanel
from online_trader.desktop.workbench_ui.diagnostics import DiagnosticsPanel
from online_trader.desktop.workbench_ui.equity import EquityPanel
from online_trader.desktop.workbench_ui.export_worker import AsyncExportManager
from online_trader.desktop.workbench_ui.home_attention import (
    Attention, HomeAttentionPanel, attention_summary, describe_owner_risk as _describe_owner_risk,
)
from online_trader.desktop.workbench_ui.formatting import BEIJING, beijing, detail_markup, display_value
from online_trader.desktop.workbench_ui.log_worker import EMPTY_LOG_SNAPSHOT, LogSnapshot, RunLogWorker
from online_trader.desktop.workbench_ui.manual import ManualTradeActions, ManualTradingPanel
from online_trader.desktop.workbench_ui.market_reads import MarketReads, OffsetQuery, ReadKind
from online_trader.desktop.workbench_ui.market_overview import MarketOverview
from online_trader.desktop.workbench_ui.market_status import (
    QUIET_ENTRY_REASONS, QUOTE_TIME_MESSAGES, ProjectionRecord, current_trading_day, market_quote_states,
)
from online_trader.desktop.workbench_ui.navigation import WorkspaceNavigation
from online_trader.desktop.workbench_ui.order_rows import native_time
from online_trader.desktop.workbench_ui.orders import OrdersPanel
from online_trader.desktop.workbench_ui.parameters import (
    ParameterActions, ParameterMarket, ParameterWorkspace, suggested_lots,
)
from online_trader.desktop.workbench_ui.reasons import (
    ACTIVATION_MESSAGES, ENTRY_MESSAGES, format_reason_text,
)
from online_trader.desktop.workbench_ui.run_log_source import (
    ReasonDeduplicator,
    RunLogBinding,
    RunLogContext,
    RunLogSource,
    WorkbenchLogLine,
)
from online_trader.desktop.workbench_ui.session_hours import SessionHoursPanel
from online_trader.desktop.workbench_ui.strategy_positions import PositionRow, position_rows
from online_trader.desktop.workbench_ui.styles import style_for_font_size
from online_trader.desktop.workbench_ui.tables import configure_table, fill_selectable, populate, table
from online_trader.desktop.workbench_ui.view_state import derive_connection_display, derive_market_health_display
from online_trader.desktop.workbench_ui.widgets import MinuteCandles, StatusBadge, button, group, row
from online_trader.errors import TraderError


def display_quote_delay(value):
    if value is None:
        return '--（需启动策略）'
    lag = Decimal(value)
    if lag > 120:
        return '--（休市/无行情）'
    status = '正常' if lag <= 3 else '偏慢' if lag <= 10 else '很慢/疑似断流'
    return f'{lag:.1f} 秒（{status}）'

class WorkbenchLayout:
    def __init__(self, window, *, dsv_config=None, require_reviewed_profile=False):
        self.window = window
        self.buttons = window.command_buttons
        self.tables = window.tables
        self.paired = window.paired_launcher
        self.settings = workbench_preferences()
        self.parameters = ParameterWorkspace(
            window,
            settings=self.settings,
            paired_profile_path=self.paired.paths[1] if self.paired else None,
            dsv_config=dsv_config,
            require_reviewed_profile=require_reviewed_profile,
            runtime_mode=window.runtime_mode,
            get_view=lambda: window.view,
            market=self._parameter_market,
            allows_operation=window.runtime_operation_allowed,
            resolve_runtime_root=window.resolve_runtime_root,
            actions=ParameterActions(
                save=window.save_runtime_parameters,
                restore_startup=window.restore_startup_parameters,
                notify=window.show_home_feedback,
                dialog_created=window.register_parameter_dialog,
                profile_reloaded=self._parameter_profile_reloaded,
                record_context=self._record_ui_hang_context,
                contract_catalog=lambda: self.manual.manual_catalog,
                load_catalog=self.load_manual_catalog,
                market_read_busy=lambda: self.market_reads.busy,
                can_read_offset=lambda: window.store is not None and window.selected_account is not None,
                read_offset=self._start_parameter_offset,
                on_config_recovered=window.on_disk_config_recovered,
            ),
        )
        self.last_state = None
        self._last_tab_widget = None
        self._projection_account = None
        self.rendered_view = None
        self.dashboard_alerts = {}
        self.dashboard_alert_owner = None
        self.connection_monitor = ConnectionMonitorPanel()
        self._position_warnings: tuple[tuple[str, str], ...] = ()
        self.home_header_panel = HomeAttentionPanel(reconcile=window.reconcile, open_detail=self.show_home_attention_detail)
        self.quote_reference = {}
        self.market_coordinator = WorkbenchMarketCoordinator(self)
        self.market_reads = MarketReads(
            window,
            current_account_id=window.market_account_id,
            is_closing=lambda: window.closing,
            on_busy=self.set_market_read_busy,
            on_result=self.reference_quotes_received,
            on_error=self.reference_quotes_failed,
            on_finished=self._market_read_finished,
        )
        original = window.takeCentralWidget()
        for widget in (window.connection_label, window.account_label, window.kernel_label,
                       window.funds_label, window.notice_label, window.cycles, window.refresh_button,
                       window.pause_button):
            widget.setParent(window)
        if original is not None:
            original.deleteLater()
        panel = QWidget()
        panel.setObjectName('tradingWorkspace')
        panel.setProperty('strategyRunning', False)
        window.setCentralWidget(panel)
        self.panel = panel
        shell = QVBoxLayout(panel)
        shell.setContentsMargins(8, 0, 10, 6)
        shell.setSpacing(7)

        self.tabs = window.tabs = QTabWidget()
        self.tabs.setObjectName('workspaceNavigation')
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setTabBar(WorkspaceNavigation(self.tabs))
        self.tabs.setTabPosition(QTabWidget.West)
        self.tabs.setElideMode(Qt.ElideNone)
        self.buttons['arm'].setObjectName('strategyStart')
        window.pause_button.setObjectName('strategyPause')
        window.pause_button.setText('停止策略 (F6)')
        QShortcut(QKeySequence('F5'), panel, self.buttons['arm'].click)
        QShortcut(QKeySequence('F6'), panel, window.pause_button.click)
        self.toolbar(shell)
        self.sections = {}
        self.home_tab, self.home_sections = self.section('交易工作台', show_heading=False)
        self.market_tab = self.add_page(self.home_sections, '行情监控', self.home_page)
        self.monitor_tab = self.add_page(self.home_sections, '持仓与监控', self.monitor_page, scroll=True)
        self.position_tab = self.monitor_tab

        _, self.order_sections = self.section('订单与成交', show_heading=False)
        self.orders = OrdersPanel(contracts=self.names, export_grid=self.export_grid_table)
        self.order_tab = self.add_page(
            self.order_sections,
            '当前委托',
            lambda layout: self.orders.build_current(
                layout,
                refresh=window.refresh,
                show_manual=lambda: self.show_details(self.manual_tab),
                cancel_buttons=(
                    self.buttons['cancel'],
                    self.buttons['cancel_entries'],
                    self.buttons['cancel_account'],
                ),
            ),
        )
        self.add_page(self.order_sections, '自有成交', self.orders.build_fills)
        self.history_tab = self.add_page(self.order_sections, '自有历史订单', self.orders.build_history)
        self.export_manager = AsyncExportManager(window)
        self.account_history = AccountHistoryPanel(
            window,
            settings=self.settings,
            get_view=lambda: self.rendered_view,
            get_account_key=lambda: window.projected_account_key,
            is_runtime=lambda: window.runtime_mode,
            is_closing=lambda: window.closing,
            enqueue=window.enqueue_runtime_history,
            reconcile=window.reconcile,
            notify=window.show_home_feedback,
            on_updated=self._history_updated,
            run_export=self.export_manager.submit,
            get_sync_context=window.resolve_history_sync_context,
        )
        self.reports_panel = StandaloneReportsPanel(
            self.account_history.standalone_report_data,
            run_export=self.export_manager.submit,
            refresh_history=lambda: self.account_history.request_account_history(force=True),
            refresh_live=self.account_history.request_live_account_snapshot,
        )
        self.add_page(self.order_sections, '账号成交历史', self.account_history.build_trades)
        self.equity_display = EquityPanel(
            window, get_view=lambda: self.rendered_view, daily_rows=self.account_history.equity_daily,
        )
        self.reports_tab = self.add_page(self.order_sections, '对账与报表', self.reports_page, scroll=True)
        self.manual = ManualTradingPanel(
            actions=ManualTradeActions(
                open_order=lambda code, direction, qty, price: window.submit_manual(code, direction, qty, price),
                close_cycle=lambda cycle_id, quantity: window.close_manual_cycle(cycle_id, quantity),
                close_positions=window.close_selected,
                close_all=window.manual_close_all,
                cancel_orders=lambda ids: window.cancel_manual_children(ids),
                cancel_account=window.cancel_account,
            ),
            get_current_view=lambda: window.view,
            get_names=lambda: self.names,
            allows_operation=window.runtime_operation_allowed,
            quote_is_current=lambda: not window.projection_stale and not window.published_snapshot_expired(),
        )
        self.manual_tab = self.add_page(
            self.order_sections,
            '手动下单',
            lambda layout: self.manual.build(
                layout,
                open_session=window.open_session,
                load_catalog=self.load_manual_catalog,
            ),
        )

        self.parameter_tab, self.parameter_sections = self.section('策略参数')
        self.symbol_tab = self.add_page(
            self.parameter_sections, '监控合约',
            lambda layout: self.parameters.symbol_parameters_page(
                layout,
                show_execution=self.show_execution_parameters,
                can_subscribe=window.store is not None or window.runtime_mode,
                subscribe_quotes=self.subscribe_reference_quotes,
            ),
        )
        self.strategy_params_tab = self.add_page(
            self.parameter_sections, '交易参数与模板',
            lambda layout: self.parameters.strategy_page(
                layout,
                show_timed_start=window.store is not None and self.paired is None,
                arrange_timed_start=window.arrange_timed_start,
            ),
        )
        self.add_page(self.parameter_sections, '偏移计算', self.parameters.offset_page, scroll=True)
        self.algo_execution_tab = self.add_page(
            self.parameter_sections, '算法执行', self.parameters.algo_execution_page, scroll=True,
        )

        _, self.diagnostic_sections = self.section('日志与诊断')
        self.log_source = RunLogSource(window.workbench_log_context)
        self._reason_dedupe = ReasonDeduplicator()
        self._log_generation = 0
        self._log_snapshot: LogSnapshot = EMPTY_LOG_SNAPSHOT
        self._log_directory_override: Path | None = None
        self._log_last_poll_key: tuple[object, ...] | None = None
        self._log_last_poll_at: float = 0.0
        self._pending_activity_reasons: dict[str, tuple[str | None, tuple[str, ...]]] = {}
        self.log_worker = RunLogWorker(window)
        self.log_worker.snapshot_ready.connect(self._on_log_snapshot)
        self.log_worker.start()
        self.diagnostics = DiagnosticsPanel(
            window,
            source=self.log_source,
            is_active=self._log_is_active,
            get_view=lambda: window.view,
            get_contracts=lambda: self.names,
            open_daily_report=self.open_daily_report,
            request_refresh=self._request_log_refresh,
            request_clear=self._request_log_clear,
            run_export=self.export_manager.submit,
            notify=window.show_home_feedback,
        )
        self.log_tab = self.add_page(self.diagnostic_sections, '运行事件', self.diagnostics.build)
        self.receipts_tab = self.add_page(self.diagnostic_sections, '命令回执', self.receipts_page)
        self.external_tab = self.add_page(
            self.diagnostic_sections, '持仓归属处置', lambda layout: layout.addWidget(self.external_panel()),
        )
        self.market_feed_panel = MarketFeedMonitorPanel(parent=self.window)
        self.market_feed_tab = self.add_page(
            self.diagnostic_sections, '双行情源对照', lambda layout: layout.addWidget(self.market_feed_panel),
        )

        _, self.account_sections = self.section('账户与设置')
        self.accounts = AccountSettingsPanel(settings=self.settings, get_picker_state=window.account_picker_state)
        self.account_tab = self.add_page(self.account_sections, '账户', self.account_page, scroll=True)
        self.add_page(self.account_sections, '系统设置', self.system_page, scroll=True)
        self.instruments_tab = self.add_page(self.account_sections, '品种信息', self.instruments_page, scroll=True)
        if window.update_controller is not None:
            self.update_tab = self.add_page(self.account_sections, '软件更新', self.update_page, scroll=True)
        self.parameters.render_parameters(self.parameters.profile)
        shell.addWidget(self.tabs, 1)
        window.notice_label.setText('未连接 · 等待启动')
        window.notice_label.setWordWrap(True)
        shell.addWidget(window.notice_label)
        window.notice_label.hide()
        self.accounts.font_size.valueChanged.connect(self.apply_font)
        self.apply_font(self.accounts.font_size.value())
        if self.settings.value('template_directory','',str):
            self.parameters.parameter_dialog()
        self._dirty_pages: set[str] = set()
        self.tabs.currentChanged.connect(self.page_changed)
        self._last_tab_widget = self.tabs.currentWidget()
        self.home_sections.currentChanged.connect(self._flush_dirty_visible_pages)
        self.order_sections.currentChanged.connect(self._flush_dirty_visible_pages)
        self.parameter_sections.currentChanged.connect(self._parameter_section_changed)
        self.parameter_sections.currentChanged.connect(self._flush_dirty_visible_pages)
        self.diagnostic_sections.currentChanged.connect(self.diagnostics.schedule_update)
        self.diagnostic_sections.currentChanged.connect(self._flush_dirty_visible_pages)
        self.account_sections.currentChanged.connect(self._flush_dirty_visible_pages)
        self.render_home()
        self.workspace_clock = QLabel()
        self.connection_recovery_label = QLabel()
        self.connection_recovery_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.connection_recovery_button = button('立即重连', window.reconnect)
        self.connection_recovery_button.setToolTip('重新查询原执行器与柜台同步状态')
        window.statusBar().setStyleSheet(
            'QStatusBar { background:#f5f8fc; border-top:1px solid #dbe5f2; }'
            'QStatusBar QLabel { color:#485b75; padding:2px 7px; }'
            'QStatusBar::item { border:0; }')
        window.statusBar().addWidget(self.workspace_clock)
        window.statusBar().addWidget(self.connection_recovery_label, 1)
        window.statusBar().addWidget(self.connection_recovery_button)
        self.show_connection_recovery('')
        self.update_workspace_clock()
        self._workspace_clock_timer = QTimer(window)
        self._workspace_clock_timer.setInterval(400)
        self._workspace_clock_timer.timeout.connect(self.update_workspace_clock)
        from online_trader.desktop.ui_hang_monitor import UiHangMonitor
        self.hang_monitor = UiHangMonitor(log_dir_getter=self._hang_diagnostic_directory)
        self._workspace_clock_timer.timeout.connect(self.hang_monitor.heartbeat)
        self.tabs.currentChanged.connect(
            lambda index: self._record_ui_hang_context(current_page=self.tabs.tabText(index))
        )
        self._record_ui_hang_context(current_page=self.tabs.tabText(self.tabs.currentIndex()))
        self.hang_monitor.start()
        self._workspace_clock_timer.start()
        self.diagnostics.start()
        self.account_history.start()
        for grid in (*self.tables.values(), window.cycles):
            configure_table(grid)

    def show_connection_recovery(self, text):
        self.connection_recovery_label.setText(text)
        self.connection_recovery_label.setToolTip(text)
        self.connection_recovery_label.setVisible(bool(text))
        self.connection_recovery_button.setVisible(bool(text))

    def section(self, title, *, show_heading=True):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(15, 11, 15, 12)
        layout.setSpacing(8)
        if show_heading:
            heading = QLabel(title)
            heading.setObjectName('workspaceTitle')
            layout.addWidget(heading)
        if not self.sections:
            self.home_header_panel.build(layout)
        tabs = QTabWidget()
        tabs.setObjectName('workspaceSection')
        layout.addWidget(tabs, 1)
        self.tabs.addTab(page, title)
        self.sections[page] = tabs
        return page, tabs

    @staticmethod
    def add_page(tabs, title, build, *, scroll=False):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 9, 0, 0)
        layout.setSpacing(8)
        build(layout)
        if scroll:
            area = QScrollArea()
            area.setObjectName('workbenchScroll')
            area.setWidgetResizable(True)
            page.setObjectName('workbenchPage')
            area.setWidget(page)
            page = area
        tabs.addTab(page, title)
        return page

    def _record_ui_hang_context(self, **fields):
        monitor = getattr(self, 'hang_monitor', None)
        if monitor is None:
            return
        try:
            monitor.update_context(**fields)
        except Exception:
            pass

    def _hang_diagnostic_directory(self) -> Path | None:
        return self.log_directory or self.window.workbench_diagnostic_directory()

    def _parameter_section_changed(self, _index: int) -> None:
        self.parameters.sync_draft(update_calculator=True)

    def _parameter_market(self) -> ParameterMarket:
        panel = getattr(self, 'instrument_rules', None)
        return ParameterMarket(
            view=self.rendered_view, stale=self.window.projection_stale, reference=self.quote_reference,
            rules=panel.rules if panel is not None else {},
        )

    def _parameter_profile_reloaded(self) -> None:
        view = self.rendered_view or {}
        contracts = view.get('configuration', {}).get('scoped_contracts') or list(self.parameters.names)
        if self.market_overview.candles_visible:
            self.market_overview.replace_chart_contracts(contracts)
        self.orders.replace_contracts(contracts)
        if self.window.view is None:
            self.manual.filter_manual_catalog()
        self.instrument_rules.set_markets(
            self.parameters.names, {item['contract_id']: item for item in view.get('markets', ())},
        )

    def _start_parameter_offset(self, query: OffsetQuery) -> None:
        account = self.window.selected_account
        if account is not None and self.window.store is not None:
            self.start_market_read(account['account_id'], offset_query=query)

    # Compatibility access for existing desktop inspection callers.
    @property
    def profile(self) -> DsvProfile:
        return self.parameters.profile

    @property
    def symbols(self) -> list[ProjectionRecord]:
        return self.parameters.symbols

    @property
    def names(self) -> dict[str, str]:
        return self.parameters.names

    @property
    def preview_symbols(self) -> list[ProjectionRecord]:
        return self.parameters.preview_symbols

    @property
    def _saved_next_boot_profile(self) -> DsvProfile | None:
        return self.parameters.saved_next_boot_profile

    @property
    def _saved_next_boot_hash(self) -> str | None:
        return self.parameters.saved_next_boot_hash

    @property
    def calculator(self) -> OffsetCalculatorDialog:
        return self.parameters.calculator

    @property
    def symbol_grid(self) -> QTableWidget:
        return self.parameters.symbol_grid

    @property
    def symbol_preview_state(self) -> QLabel:
        return self.parameters.symbol_preview_state

    @property
    def symbol_feedback_label(self) -> QLabel:
        return self.parameters.symbol_feedback_label

    @property
    def template_picker(self) -> QComboBox:
        return self.parameters.template_picker

    @property
    def parameter_state(self) -> QLabel:
        return self.parameters.parameter_state

    @property
    def parameter_fields(self) -> Mapping[str, QWidget]:
        return self.parameters.parameter_fields

    @property
    def parameter_switches(self) -> Mapping[str, QCheckBox]:
        return self.parameters.parameter_switches

    @property
    def trade_params_panel(self) -> TradeParametersPanel:
        return self.parameters.trade_params_panel

    @property
    def quote_reference_button(self) -> QPushButton:
        return self.parameters.quote_reference_button

    @property
    def timed_start_button(self) -> QPushButton:
        return self.parameters.timed_start_button

    @property
    def algo_execution_panel(self) -> AlgoExecutionPanel:
        return self.parameters.algo_execution_panel

    def revert_trade_parameters(self) -> None:
        return self.parameters.revert_trade_parameters()

    def apply_selected_template(self) -> None:
        return self.parameters.apply_selected_template()

    def export_parameters_preview(self) -> None:
        return self.parameters.export_parameters_preview()

    def add_symbol(self) -> None:
        return self.parameters.add_symbol()

    def edit_selected_symbol(self) -> None:
        return self.parameters.edit_selected_symbol()

    def stage_selected_rollover(self) -> None:
        return self.parameters.stage_selected_rollover()

    def has_unsaved_symbol_changes(self) -> bool:
        return self.parameters.has_unsaved_symbol_changes()

    def parameter_dialog(self) -> SettingsDialog:
        return self.parameters.parameter_dialog()

    def sync_runtime_profile(self, view: ProjectionRecord) -> None:
        self.parameters.sync_runtime_profile(view)

    def mark_next_boot_saved(self, profile: DsvProfile) -> None:
        self.parameters.mark_next_boot_saved(profile)

    def remove_selected_symbols(self, *, all_symbols: bool = False) -> None:
        self.parameters.remove_selected_symbols(all_symbols=all_symbols)

    def _run_symbol_dialog_edit[T](self, action: Callable[[SettingsDialog], T]) -> T:
        return self.parameters.run_symbol_dialog_edit(action)

    def _is_page_active(self, page: QWidget) -> bool:
        current_section = self.tabs.currentWidget()
        sub_tabs = self.sections.get(current_section)
        if sub_tabs is not None:
            return sub_tabs.currentWidget() is page
        return current_section is page

    def _flush_dirty_visible_pages(self, *_args: object) -> None:
        view = self.rendered_view
        if view is None or not self._dirty_pages:
            return
        codes = view['configuration'].get('scoped_contracts') or list(self.names)
        markets = {item['contract_id']: item for item in view['markets']}
        monitor = view['configuration'].get('strategy_monitor')
        if 'market_feed' in self._dirty_pages and self._is_page_active(self.market_feed_tab):
            mf_panel = getattr(self, 'market_feed_panel', None)
            if mf_panel is not None:
                mf_panel.apply_view(view, stale=bool(self.window.projection_stale))
            self._dirty_pages.discard('market_feed')
        if 'strategy_monitor' in self._dirty_pages and self._is_page_active(self.monitor_tab):
            self.render_strategy_monitor(monitor)
            self._dirty_pages.discard('strategy_monitor')
        if 'equity' in self._dirty_pages and self._is_page_active(self.reports_tab):
            self.equity_display.render_equity_chart()
            self._dirty_pages.discard('equity')
        if 'manual' in self._dirty_pages and self._is_page_active(self.manual_tab):
            self.manual.render_manual()
            self._dirty_pages.discard('manual')
        if 'rollover' in self._dirty_pages and self._is_page_active(self.symbol_tab):
            self.parameters.render_rollover_status(markets)
            self._dirty_pages.discard('rollover')
        if 'algo' in self._dirty_pages and self._is_page_active(self.algo_execution_tab):
            algo_panel = self.parameters.algo_execution_panel
            if algo_panel is not None:
                algo_panel.apply_runtime_status(view.get('algorithm_execution'), contracts=codes)
            self._dirty_pages.discard('algo')
        if 'instruments' in self._dirty_pages and self._is_page_active(self.instruments_tab):
            all_quote_codes = dict.fromkeys((*codes, *self.names, *markets))
            quote_states = market_quote_states(markets, all_quote_codes, monitor or {})
            self.session_hours.render(active=view.get('configuration', {}).get('schedule_display'), names=self.names)
            populate(self.instrument_grid, [[
                self.names.get(code, code), code, markets.get(code, {}).get('trading_day', '—'),
                display_value(markets.get(code, {}).get('last')), quote_states[code],
            ] for code in codes])
            rule_markets = self.quote_reference | {
                code: market for code, market in markets.items() if market.get('fresh') or code not in self.quote_reference
            }
            self.instrument_rules.set_markets({code: self.names.get(code, code) for code in codes}, rule_markets)
            self._dirty_pages.discard('instruments')

    def page_changed(self, _):
        previous = getattr(self, '_last_tab_widget', None)
        current = self.tabs.currentWidget()
        self._last_tab_widget = current
        if previous is self.parameter_tab:
            self.parameters.sync_draft(update_calculator=True)
        self.window.notice_label.setVisible(current is not self.home_tab)
        self.diagnostics.schedule_update()
        self._flush_dirty_visible_pages()

    def show_details(self, page):
        for section, tabs in self.sections.items():
            if tabs.indexOf(page) >= 0:
                self.tabs.setCurrentWidget(section)
                tabs.setCurrentWidget(page)
                return
        self.tabs.setCurrentWidget(page)

    def show_account_settings(self) -> None:
        self.reload_accounts()
        self.show_details(self.account_tab)

    def is_parameter_tab_active(self) -> bool:
        return self.tabs.currentWidget() is self.parameter_tab

    def show_parameters(self, *, symbols: bool = False) -> None:
        self.show_details(self.symbol_tab if symbols else self.parameter_tab)

    def set_parameter_feedback(self, message: str, *, error: bool = False) -> None:
        self.parameters.set_parameter_feedback(message, error=error)

    def update_workspace_clock(self):
        view = self.window.view
        trading_day = (
            self.current_trading_day(view) if view and not self.window.projection_stale and not view['truncated'] else None
        )
        self.workspace_clock.setText(f"北京时间 {datetime.now(BEIJING):%H:%M:%S}    交易日 {trading_day or '—'}")

    def toolbar(self, shell):
        header = QFrame(objectName='workspaceTop')
        bar = QHBoxLayout(header)
        bar.setContentsMargins(9, 5, 9, 5)
        bar.setSpacing(8)
        brand = QLabel('OnlineTrader', objectName='brand')
        bar.addWidget(brand)
        identity = read_build_identity(
            getattr(self.window, 'resolve_runtime_root', lambda: None)(),
        )
        version_suffix = f' ({identity.git_short_sha})' if identity.git_short_sha else ''
        version = QLabel(f'v{__version__}', objectName='brandVersion')
        version.setToolTip(f'OnlineTrader {__version__}{version_suffix}')
        bar.addWidget(version)
        self.toolbar_account = QPushButton('账户 · —', objectName='workspaceAccount')
        self.toolbar_account.clicked.connect(self.show_account_settings)
        bar.addWidget(self.toolbar_account)
        self.toolbar_status = []
        for _ in range(4):
            dot = QFrame()
            dot.setFixedSize(8, 8)
            label = QLabel(objectName='topStatus')
            label.setTextFormat(Qt.PlainText)
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            label.setWordWrap(True)
            bar.addWidget(dot)
            bar.addWidget(label, 1)
            self.toolbar_status.append((dot, label))
        bar.addWidget(button('快捷键', self.shortcuts))
        shell.addWidget(header)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 2, 0)
        actions.addStretch(1)
        actions.addWidget(self.buttons['arm'])
        actions.addWidget(self.window.pause_button)
        shell.addLayout(actions)

    def apply_font(self, size):
        font = self.panel.font()
        font.setFamilies(['Microsoft YaHei UI', 'Segoe UI'])
        font.setPointSize(size)
        self.panel.setFont(font)
        self.panel.setStyleSheet(style_for_font_size(size))
        self.settings.setValue('font_size', size)

    def _set_strategy_running_theme(self, running: bool) -> None:
        if self.panel.property('strategyRunning') == running:
            return
        self.panel.setProperty('strategyRunning', running)
        # Refresh only the widgets targeted by the running-state color rules.
        themed_names = {'tradingWorkspace', 'workspaceTop', 'workspaceFunds', 'workspacePage', 'workbenchScroll'}
        for widget in (self.panel, *self.panel.findChildren(QWidget)):
            if not isinstance(widget, QTabWidget) and widget.objectName() not in themed_names:
                continue
            style = widget.style()
            style.unpolish(widget)
            style.polish(widget)
            widget.update()

    def shortcuts(self):
        QMessageBox.information(self.window, '快捷键', 'F5 启动策略或打开模拟连接\nF6 停止策略')

    def show_home_attention_detail(self, target: str) -> None:
        if target == 'reattach':
            self.window.reattach_runtime()
            return
        pages = {
            'orders': self.order_tab,
            'receipts': self.receipts_tab,
            'external': self.external_tab,
            'markets': self.market_tab,
            'logs': self.log_tab,
            'parameters': self.parameter_tab,
        }
        page = pages.get(target)
        if target == 'parameters':
            self.parameters.refresh_disk_config_health()
            if self.parameters.disk_config_error is not None:
                page = self.strategy_params_tab
        if page is not None:
            self.show_details(page)

    def home_attention_summary(
        self, view: ProjectionRecord | None, pending: Sequence[str], *, stale: bool, truncated: bool,
    ) -> Attention | None:
        window = self.window
        return attention_summary(
            view, pending, stale=stale, truncated=truncated, issue=window.home_issue,
            owner_lifecycle=window.owner_lifecycle,
            snapshot_age=window.published_snapshot_age() if view is not None else None,
            disk_config_error=self.parameters.disk_config_error,
        )

    # Compatibility access for existing X11-independent desktop inspection callers.
    @property
    def home_attention(self) -> QFrame:
        return self.home_header_panel.home_attention

    @property
    def home_pending(self) -> QLabel:
        return self.home_header_panel.home_pending

    @property
    def home_reconcile_button(self) -> QPushButton:
        return self.home_header_panel.home_reconcile_button

    @property
    def home_detail_button(self) -> QPushButton:
        return self.home_header_panel.home_detail_button

    def home_page(self, layout):
        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(10)
        layout.addWidget(split, 1)
        market, detail = QWidget(), QSplitter(Qt.Vertical)
        detail.setChildrenCollapsible(False)
        detail.setHandleWidth(8)
        split.addWidget(market)
        split.addWidget(detail)
        split.setSizes([950, 440])
        market_layout = QVBoxLayout(market)
        market_layout.setContentsMargins(0, 0, 0, 0)
        self.market_overview = MarketOverview(market_layout, detail, format_reason=format_reason_text)
        events = group('重要事件', detail, stretch=1)
        detail.handle(1).setEnabled(False)
        events.parentWidget().setObjectName('workspaceCard')
        self.dashboard_events = table(('时间', '事件'))
        self.dashboard_events.setObjectName('dashboardGrid')
        self.dashboard_events.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        events_header = self.dashboard_events.horizontalHeader()
        events_header.setSectionResizeMode(0, QHeaderView.Interactive)
        events_header.resizeSection(0, 76)
        self.dashboard_events.cellDoubleClicked.connect(self.open_dashboard_event)
        events.addWidget(self.dashboard_events)
        self.home_event = QLabel(objectName='workspaceNote')
        self.home_event.setTextFormat(Qt.PlainText)
        self.home_event.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.home_event.setMinimumHeight(self.home_event.fontMetrics().lineSpacing())
        events.addWidget(self.home_event)

    @property
    def dashboard_markets(self) -> QTableWidget:
        return self.market_overview.grid

    @property
    def dashboard_market_rows(self) -> Mapping[str, tuple[object, ...]]:
        return self.market_overview.display_rows

    @property
    def decision_reason(self) -> QLabel:
        return self.market_overview.decision_reason

    @property
    def candle_contract(self) -> QComboBox:
        return self.market_overview.candle_contract

    @property
    def candle_source(self) -> QLabel:
        return self.market_overview.candle_source

    @property
    def candles(self) -> MinuteCandles:
        return self.market_overview.candles

    fill_selectable = staticmethod(fill_selectable)

    def market_view_current(self, view):
        return bool(view and not self.window.projection_stale and not view['truncated'])

    @staticmethod
    def entry_reason_text(reason):
        return format_reason_text(reason)


    def show_execution_parameters(self) -> None:
        self.show_details(self.monitor_tab)
        self.connection_monitor.show_detail('execution')

    def open_selected_position_orders(self) -> None:
        view = self.rendered_view
        if view is None:
            return
        grid = self.window.cycles
        selected_rows = [
            index.row()
            for index in grid.selectionModel().selectedRows()
            if not grid.isRowHidden(index.row())
        ]
        if not selected_rows:
            current = grid.currentRow()
            if current >= 0 and not grid.isRowHidden(current):
                selected_rows = [current]
        if not selected_rows:
            return
        row_index = selected_rows[0]
        cycle_ids = self.window._base_cycle_ids
        if row_index >= len(cycle_ids):
            return
        selected_id = cycle_ids[row_index]
        selected_cycle = next(
            (item for item in view.get('cycles', ()) if item.get('position_cycle_id') == selected_id),
            None,
        )
        if selected_cycle is None:
            return
        code = selected_cycle['contract_id']
        direction = selected_cycle['direction']
        ids = tuple(
            cycle['position_cycle_id']
            for cycle in view.get('cycles', ())
            if cycle['contract_id'] == code and cycle['direction'] == direction and cycle['remaining_quantity'] > 0
        ) or (selected_id,)
        self.open_position_orders(code, direction, ids)

    def open_position_orders(self, code: str, direction: str, cycle_ids: tuple[str, ...]) -> None:
        show_history = self.orders.show_related(contract=code, direction=direction, cycle_ids=cycle_ids)
        self.show_details(self.history_tab if show_history else self.order_tab)

    def record_dashboard_alerts(self, view):
        if not self.market_view_current(view):
            return
        owner = view['account_key'], view['kernel_boot_id']
        if owner != self.dashboard_alert_owner:
            self.dashboard_alert_owner = owner
            self.dashboard_alerts.clear()
        active = self.market_overview.warning_details()
        for key in self._position_warnings:
            active.setdefault(key, '')
        for (code, status), detail in active.items():
            if (code, status) not in self.dashboard_alerts:
                self.add_activity(f'{code} · {status}' + (f' · {detail}' if detail else ''), category='warning')
        self.dashboard_alerts = active

    def render_dashboard_events(self, view):
        events = [(line.timestamp.strftime('%H:%M:%S') if line.timestamp else '—',
                   line.text.split('] ', 2)[-1]) for line in self.diagnostics.recent_activity()]
        populate(self.dashboard_events, events[:20] if view is not None else [])

    def open_dashboard_event(self, row, _):
        event = self.dashboard_events.item(row, 1)
        if event is not None:
            self.diagnostics.focus_event(event.text())
            self.show_details(self.log_tab)

    def account_page(self, layout: QVBoxLayout) -> None:
        window = self.window
        self.accounts.build_account(
            layout,
            select_account=window.select_account,
            manage=window.accounts_button,
            session=window.session_button,
            refresh=window.refresh_button,
            attach=window.attach_button,
            status_labels=(window.connection_label, window.connection_detail, window.kernel_label, window.account_label),
            show_paired_log=(lambda: self.show_details(self.log_tab)) if self.paired is not None else None,
        )

    def reload_accounts(self) -> None:
        self.accounts.reload_accounts()

    # Compatibility access for desktop inspection callers.
    @property
    def account_picker(self) -> QComboBox:
        return self.accounts.account_picker

    @property
    def home_account(self) -> QLabel:
        return self.accounts.home_account

    @property
    def home_account_type(self) -> QLabel:
        return self.accounts.home_account_type

    @property
    def home_money(self) -> dict[str, tuple[QLabel, QLabel]]:
        return self.accounts.home_money

    def reset_account_view(self, *, preserve_logs=False):
        """Discard the previous account's display facts before requesting a new view."""
        self.rendered_view = None
        self.quote_reference.clear()
        self.parameters.invalidate_market_read(offset_interrupted=self.market_reads.cancel_for_account_reset())
        self._projection_account = None
        self.last_state = None
        self._reason_dedupe.reset()
        self._pending_activity_reasons.clear()
        self._log_last_poll_key = None
        self._log_last_poll_at = 0.0
        self._log_generation += 1
        self.dashboard_alerts.clear()
        self.dashboard_alert_owner = None
        if not preserve_logs:
            self._log_snapshot = EMPTY_LOG_SNAPSHOT
            self._log_directory_override = None
            self.log_source.reset()
            self.log_worker.request_reset(self._log_generation)
        self.account_history.reset()
        self.reports_panel.clear()
        self.equity_display.reset()
        self.market_overview.reset()
        self._position_warnings = ()
        self.orders.reset()
        self.manual.reset()
        self.market_coordinator.reset_for_account_change()
        self.parameters.set_contract_catalog(None)
        self.connection_monitor.reset()
        mf_panel = getattr(self, 'market_feed_panel', None)
        if mf_panel is not None:
            mf_panel.reset()
        self.instrument_grid.setRowCount(0)
        self.instrument_rules.set_markets(self.names, {})
        self.session_hours.render(active=None, names=self.names)
        self.parameters.render_rollover_status({})
        if not preserve_logs:
            self.diagnostics.reset()
        self.equity_display.render_equity_chart()
        self.render_home()

    def render_home(
        self,
        *,
        precomputed_quote_states: Mapping[str, str] | None = None,
        changed_domains: frozenset[str] | None = None,
        skip_dashboard_events: bool = False,
        skip_market_feed: bool = False,
    ):
        w = self.window
        view = w.view
        connection = view['connection'] if view else {}
        config = view['configuration'] if view else {}
        connected = connection.get('broker_connected', False)
        synced = connection.get('synchronized', False)
        stale = w.projection_stale and view is not None
        truncated = bool(view and view['truncated'])

        account_type, account_login = w.display_account()
        self.accounts.render_identity(account_type, account_login)
        if view is None:
            w.account_label.setText('账户 · ' + account_login)

        cycles = [cycle for cycle in (view or {}).get('cycles', []) if cycle['remaining_quantity'] > 0]
        quantity = sum(cycle['remaining_quantity'] for cycle in cycles)
        owner_lifecycle = w.owner_lifecycle
        owner_state = owner_lifecycle.get('state')
        conn_display = derive_connection_display(
            view,
            stale=stale,
            truncated=truncated,
            owner_lifecycle=owner_lifecycle,
            connection_recovery_source=w.connection_recovery_source,
            open_position_qty=quantity,
        )
        available = conn_display.available
        armed = conn_display.armed
        state, description = conn_display.state, conn_display.description
        self._set_strategy_running_theme(conn_display.strategy_good)
        account = w.selected_account
        view_key = view['account_key'] if view else w.paired_account_key
        if account and view_key in (None, account['account_key']):
            provider = {'TQ_SIMNOW': 'SimNow 模拟', 'TQKQ': '快期模拟'}.get(account.get('provider'), account_type)
            login = account['masked_login']
        else:
            provider = account_type
            login = f'****{account_login[-4:]}' if account_login not in {'未提供', '未选择'} and '*' not in account_login else account_login
        account_label = ' · '.join(filter(None, (provider, login)))
        self.toolbar_account.setText(account_label)
        self.toolbar_account.setToolTip(account_label)
        clock = conn_display.clock
        health = conn_display.health
        quotes = {item['contract_id']: item for item in (view or {}).get('markets', ())}
        if precomputed_quote_states is not None and all(code in precomputed_quote_states for code in quotes):
            quote_states = [precomputed_quote_states[code] for code in quotes]
        else:
            quote_states = market_quote_states(quotes, quotes, config.get('strategy_monitor') or {}).values()
        snapshot_age = w.published_snapshot_age() if view else None
        market_display = derive_market_health_display(
            quote_states,
            available=available,
            stale=stale,
            owner_state=owner_state,
            snapshot_age=snapshot_age,
        )
        market_health = market_display.label
        sync_label = conn_display.sync_label
        for (dot, label), (title, value, good, alert) in zip(self.toolbar_status, (
            ('行情', market_health, market_display.good, market_display.alert),
            ('交易', health, health == '已连接', health in {'重连中', '待核对', '状态未知'}),
            ('策略', state, conn_display.strategy_good, conn_display.strategy_alert),
            ('校时', clock, clock == '无已知异常', clock == '异常'),
        )):
            label.setText(value if value.startswith(title) else f'{title} {value}')
            if title == '策略':
                label.setToolTip(description)
            elif title == '交易':
                label.setToolTip(f'交易连接：{value} · 柜台同步：{sync_label}')
            else:
                label.setToolTip(label.text())
            critical = (
                owner_state == 'OWNER_CRASHED'
                and title in {'行情', '交易', '策略'}
            )
            color = '#d9483b' if critical else '#14a163' if good else '#eea124' if alert else '#a1afc1'
            style = f'background:{color}; border-radius:4px;'
            if dot.styleSheet() != style:
                dot.setStyleSheet(style)
        identity = config.get('runtime_identity') or {}
        engine = {'DSV_TARGET_EXECUTION': 'DSV 目标执行链'}.get(identity.get('engine_kind'))
        self.connection_monitor.render_connection(
            state=state,
            description=description if snapshot_age is None else f'{description} · 界面快照 {snapshot_age} 秒未更新',
            engine_tooltip=f"{engine} · {identity['entry_point']}" if engine else '',
        )

        funds = self.connection_monitor.fund_values if available else {}
        self.accounts.render_funds(funds)
        pending, position_summary, position_keys = position_rows(
            view, cycles, available=available, stale=stale, fallback_names=self.names,
        )
        actionable = {'平仓待确认', '平仓待核对', '保护待核对', '本地自动保护待恢复'}
        self._position_warnings = tuple(
            (key[0], item[4]) for key, item in zip(position_keys, position_summary) if item[4] in actionable
        )
        if w.home_issue:
            pending.insert(0, w.home_issue)
        attention = attention_summary(
            view, pending, stale=stale, truncated=truncated, issue=w.home_issue,
            owner_lifecycle=owner_lifecycle, snapshot_age=snapshot_age,
            disk_config_error=self.parameters.disk_config_error,
        )
        self.home_header_panel.render(
            funds, attention, view=view, connected=connected, synced=synced,
            can_reconcile=self.buttons['reconcile'].isEnabled(),
        )

        if changed_domains is None or 'configuration' in changed_domains:
            symbols = config.get('strategy_symbols')
            if symbols is None and config.get('scoped_contracts'):
                symbols = [{'code': code, 'name': self.names.get(code, code)} for code in config['scoped_contracts']]
                source = '执行品种 · 参数未同步'
            elif symbols is None:
                symbols = self.symbols
                source = '已绑定参数' if self.paired else '等待执行器 · ' + self.parameters.profile_source
            else:
                source = '上次执行参数' if stale else '执行参数'
            rows = [[s['name'], s['code'], *(display_value(s.get(key)) for key in ('open_offset', 'stop_offset', 'profit_offset')),
                     ('自动' if not s['order_volume'] else s['order_volume']) if 'order_volume' in s else '—',
                     display_value(s.get('half_close_ratio')), display_value(s.get('hysteresis_points'))] for s in symbols]
            self.connection_monitor.render_execution_settings(source, rows)

        trades = (view or {}).get('trades', [])
        latest = max((trade for trade in trades if trade.get('source_time_ns')),
                     key=lambda trade: int(trade['source_time_ns']), default=None)
        event = ''
        if latest:
            effect = '开仓' if latest['effect'] == 'OPEN' else '平仓'
            event = f"{native_time(latest['source_time_ns'])}  {latest['contract_id']} {effect}成交 {latest['quantity']} 手"
        self.home_event.setText(w.home_feedback or event)
        self.home_event.setToolTip(self.home_event.text())
        previous_snapshot = bool(stale and not truncated and w.snapshot_published_ns is not None)
        tier_reader = getattr(w, 'snapshot_age_tier', None)
        age_tier = tier_reader()[0] if previous_snapshot and callable(tier_reader) else None
        if changed_domains is None or bool(
            changed_domains & {'markets', 'cycles', 'connection', 'configuration', 'entry_authority'}
        ):
            focused = self.market_overview.render(
                config=config,
                connection=connection,
                markets=quotes,
                cycles=cycles,
                fallback_symbols=self.symbols,
                authority=view['entry_authority'] if view else None,
                available=available,
                projection_current=self.market_view_current(view),
                previous_snapshot=previous_snapshot,
                age_tier=age_tier,
                focus_contracts=w.pending_focus_contracts,
                precomputed_quote_states=precomputed_quote_states,
            )
            if focused:
                w.clear_pending_focus()
        self.record_dashboard_alerts(view)
        if not skip_dashboard_events:
            self.render_dashboard_events(view)
        if not skip_market_feed:
            mf_panel = getattr(self, 'market_feed_panel', None)
            if mf_panel is not None and (view is None or stale):
                mf_panel.apply_view(view, stale=bool(stale))

    def home_position_rows(
        self, view: ProjectionRecord | None, cycles: Sequence[ProjectionRecord], available: bool,
    ) -> tuple[list[str], list[PositionRow]]:
        pending, rows, _ = position_rows(
            view, cycles, available=available, stale=self.window.projection_stale, fallback_names=self.names,
        )
        return pending, rows

    def subscribe_reference_quotes(self):
        self.market_coordinator.subscribe_reference_quotes()

    @property
    def quote_worker(self):
        return self.market_reads.worker

    @property
    def _catalog_load_pending(self) -> bool:
        return self.market_coordinator.catalog_load_pending

    @_catalog_load_pending.setter
    def _catalog_load_pending(self, value: bool) -> None:
        self.market_coordinator.catalog_load_pending = value

    def start_market_read(
        self,
        account_id: str,
        codes: Sequence[str] = (),
        *,
        catalog: bool = False,
        offset_query: OffsetQuery | None = None,
        store: AccountStore | None = None,
    ) -> None:
        self.market_coordinator.start_market_read(
            account_id, codes, catalog=catalog, offset_query=offset_query, store=store,
        )

    def set_market_read_busy(self, busy: bool) -> None:
        self.market_coordinator.set_market_read_busy(busy)

    def reference_quotes_received(self, kind: ReadKind, rows: object) -> None:
        self.market_coordinator.reference_quotes_received(kind, rows)

    def reference_quotes_failed(self, kind: ReadKind, code: str) -> None:
        self.market_coordinator.reference_quotes_failed(kind, code)

    def monitor_page(self, layout: QVBoxLayout) -> None:
        self.connection_monitor.build(
            layout,
            funds_label=self.window.funds_label,
            positions=self.window.cycles,
            markets=self.market_panel(),
            protection=self.tables['protection'],
            close_position_button=self.buttons['close'],
            flatten_button=self.buttons['flatten'],
            show_related_orders=self.open_selected_position_orders,
        )

    # Compatibility access for desktop inspection callers.
    @property
    def home_state(self) -> QLabel:
        return self.connection_monitor.home_state

    @property
    def home_connection(self) -> QLabel:
        return self.connection_monitor.home_connection

    @property
    def home_symbols(self) -> QTableWidget:
        return self.connection_monitor.home_symbols

    @property
    def fund_metrics(self) -> dict[str, tuple[QLabel, str]]:
        return self.connection_monitor.fund_metrics

    @property
    def status_labels(self) -> list[QLabel]:
        return self.connection_monitor.status_labels

    def reports_page(self, layout: QVBoxLayout) -> None:
        self.equity_display.build(
            layout,
            history_status=self.account_history.equity_history_status,
            refresh_history=lambda: self.account_history.request_account_history(force=True),
            open_daily_report=self.open_daily_report,
            sync_today_trades=lambda: self.account_history.sync_today_trades(trigger='manual'),
        )
        layout.addWidget(self.reports_panel, 2)
        if self.equity_display.sync_today_trades_button is not None:
            self.account_history.register_today_sync_button(
                self.equity_display.sync_today_trades_button,
                status_label=self.equity_display.today_sync_status,
            )

    # Compatibility access for existing report inspection callers.
    @property
    def equity(self) -> EquityChart:
        return self.equity_display.equity

    @property
    def equity_mode(self) -> QComboBox:
        return self.equity_display.equity_mode

    @property
    def equity_from(self) -> QComboBox:
        return self.equity_display.equity_from

    @property
    def equity_to(self) -> QComboBox:
        return self.equity_display.equity_to

    def export_equity_png(self) -> None:
        self.equity_display.export_equity_png()

    def export_equity_csv(self) -> None:
        self.equity_display.export_equity_csv()

    def market_panel(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addLayout(row(self.window.filter_input,self.buttons['symbol_enable'],self.buttons['symbol_pause']))
        layout.addWidget(self.tables['markets'])
        return page

    def external_panel(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(self.tables['external_positions'])
        layout.addLayout(row(self.buttons['adopt'], self.buttons['lot_review']))
        return page

    def _history_updated(self) -> None:
        self.equity_display.render_equity_chart()
        if self.reports_panel.isVisible():
            self.reports_panel.refresh()

    def export_grid_table(self, grid, headers, *, title, default_name, sheet_name, numeric_columns=(), visible_only=True):
        rows = []
        for r in range(grid.rowCount()):
            if visible_only and grid.isRowHidden(r):
                continue
            rows.append([
                grid.item(r, c).text() if grid.item(r, c) is not None else ''
                for c in range(len(headers))
            ])
        if not rows:
            QMessageBox.information(self.window, title, '当前筛选下没有可导出的记录。')
            return
        path, _ = QFileDialog.getSaveFileName(self.window, title, default_name, 'Excel (*.xlsx);;CSV (*.csv)')
        if not path:
            return
        from online_trader.runtime.export import export_table
        row_count = len(rows)

        def _export_task():
            return export_table(
                headers, rows, path, sheet_name=sheet_name,
                numeric_columns=numeric_columns, overwrite=True,
            )

        def _on_success(saved) -> None:
            self.window.show_home_feedback(f'已导出：{saved.name}')
            QMessageBox.information(self.window, title, f'已成功导出 {row_count} 条记录：\n{saved}')

        def _on_error(code: str, message: str) -> None:
            QMessageBox.warning(self.window, title, f'{message}（{code}）')

        self.export_manager.submit(
            _export_task,
            on_success=_on_success,
            on_error=_on_error,
            on_busy=lambda: self.window.show_home_feedback('已有导出任务正在进行，请稍候。'),
        )

    current_trading_day = staticmethod(current_trading_day)

    def update_manual_controls(self, enabled: bool, *, owner_controls: bool = False) -> None:
        self.manual.set_controls(enabled, owner_controls=owner_controls)
        self.parameters.update_runtime_capabilities()

    # Compatibility access for existing desktop inspection callers.
    @property
    def manual_tables(self) -> dict[str, QTableWidget]:
        return self.manual.manual_tables

    @property
    def manual_quote(self) -> QLabel:
        return self.manual.manual_quote

    @property
    def manual_code(self) -> QComboBox:
        return self.manual.manual_code

    @property
    def manual_catalog_status(self) -> QLabel:
        return self.manual.manual_catalog_status

    @property
    def manual_catalog_button(self) -> QPushButton:
        return self.manual.manual_catalog_button

    @property
    def manual_close_buttons(self) -> dict[int | None, QPushButton]:
        return self.manual.manual_close_buttons

    @property
    def manual_cancel(self) -> QPushButton:
        return self.manual.manual_cancel

    @property
    def submit_button(self) -> QPushButton:
        return self.manual.submit_button

    @property
    def quick_sizes(self) -> list[QPushButton]:
        return self.manual.quick_sizes

    def _market_read_finished(self) -> None:
        self.market_coordinator.market_read_finished()

    def _run_pending_catalog_load(self) -> None:
        self.market_coordinator.run_pending_catalog_load()

    def load_manual_catalog(self):
        return self.market_coordinator.load_manual_catalog()

    def receipts_page(self, layout):
        layout.addLayout(row(self.buttons['receipt'], self.buttons['order_archive'],
                             self.buttons['historical_orders']))
        layout.addWidget(self.tables['commands'], 1)

    def open_daily_report(self) -> None:
        if self.window.runtime_mode:
            self.account_history.export_standalone_daily_report_dialog()
        else:
            self.window.open_reports()

    @staticmethod
    def _context_may_have_logs(context: RunLogContext | None) -> bool:
        if context is None:
            return False
        if context.view is not None:
            config = context.view.get('configuration') or {}
            if isinstance(config, Mapping) and config.get('run_directory'):
                return True
        return bool(context.candidates or context.account_root or context.paired_root or context.finished)

    @staticmethod
    def _context_poll_key(generation: int, context: RunLogContext | None) -> tuple[object, ...]:
        if context is None:
            return (generation, None)
        view = context.view
        finished = context.finished
        identity = (view['account_key'], view['kernel_boot_id']) if view is not None else None
        if finished is not None:
            identity = finished[:2]
        run_dir = (view.get('configuration') or {}).get('run_directory') if view is not None else None
        return (
            generation,
            identity,
            run_dir,
            context.account_id,
            tuple(str(p) for p in context.candidates),
            context.account_root,
            context.paired_root,
            finished,
        )

    def _snapshot_matches_context(self, snapshot: LogSnapshot, context: RunLogContext | None) -> bool:
        if snapshot.generation != self._log_generation or snapshot.generation <= 0 or context is None:
            return False
        view = context.view
        finished = context.finished
        if view is not None:
            expected_id = (view['account_key'], view['kernel_boot_id'])
            if snapshot.identity != expected_id:
                return False
            expected_dir = (view.get('configuration') or {}).get('run_directory')
            return snapshot.binding is not None and snapshot.binding[1] == expected_dir
        if finished is not None:
            return snapshot.identity == finished[:2]
        return (
            snapshot.identity is None
            and snapshot.binding is not None
            and snapshot.binding[2] == context.account_id
            and len(snapshot.binding[3]) == len(context.candidates)
        )

    def _schedule_log_poll_for_render(self, context: RunLogContext | None) -> None:
        if context is None:
            return
        poll_key = self._context_poll_key(self._log_generation, context)
        now = time.monotonic()
        if poll_key != self._log_last_poll_key or now - self._log_last_poll_at >= 1.0:
            self._log_last_poll_key = poll_key
            self._log_last_poll_at = now
            self.log_worker.request_refresh(
                self._log_generation,
                context,
                include_full_logs=self._log_is_active(),
            )

    def _request_log_refresh(self, *, include_full_logs: bool = True, force: bool = False) -> None:
        context = self.window.workbench_log_context()
        self._log_last_poll_key = self._context_poll_key(self._log_generation, context)
        self._log_last_poll_at = time.monotonic()
        self.log_worker.request_refresh(
            self._log_generation,
            context,
            include_full_logs=include_full_logs,
            force=force,
        )

    def _request_log_clear(self) -> None:
        context = self.window.workbench_log_context()
        self.log_worker.request_clear(self._log_generation, context)

    def _emit_activity_reasons(
        self,
        code: str,
        trading_day: str | None,
        reasons: Sequence[str],
        strategy_records: Mapping[tuple[str, str], frozenset[str]],
    ) -> None:
        covered = strategy_records.get((code, trading_day), frozenset())
        activity_reasons = [
            reason for reason in reasons if reason not in covered and reason not in QUIET_ENTRY_REASONS
        ]
        if self._reason_dedupe.reasons_changed(code, activity_reasons) and activity_reasons:
            self.add_activity(f'{code} · {" / ".join(self.entry_reason_text(reason) for reason in activity_reasons)}')

    def _on_log_snapshot(self, snapshot: LogSnapshot) -> None:
        if snapshot.generation != self._log_generation:
            return
        view = self.window.view
        if view is not None and snapshot.identity is not None:
            if snapshot.identity != (view['account_key'], view['kernel_boot_id']):
                return
        self._log_snapshot = snapshot
        if self._pending_activity_reasons and self._snapshot_matches_context(
            snapshot, self.window.workbench_log_context()
        ):
            pending = dict(self._pending_activity_reasons)
            self._pending_activity_reasons.clear()
            before = len(self.diagnostics._activity)
            for code, (trading_day, reasons) in pending.items():
                self._emit_activity_reasons(code, trading_day, reasons, snapshot.strategy_reasons)
            if view is not None and len(self.diagnostics._activity) != before:
                self.render_dashboard_events(view)
        self.diagnostics.apply_snapshot(snapshot)

    def flush_log_worker(self, timeout_ms: int = 3000) -> bool:
        ok = self.log_worker.flush(timeout_ms)
        QApplication.processEvents()
        return ok

    def wait_for_exports(self, timeout_ms: int = 5000) -> bool:
        return self.export_manager.wait_for_idle(timeout_ms)

    def latest_run(self) -> Path | None:
        context = self.window.workbench_log_context()
        if self._snapshot_matches_context(self._log_snapshot, context):
            return self._log_snapshot.run_directory
        return self.log_source.latest_run()

    def add_activity(self, message: str, *, category: str | None = None) -> None:
        self.diagnostics.add_activity(message, category=category)

    def schedule_log_update(self) -> None:
        self.diagnostics.schedule_update()

    def _log_is_active(self) -> bool:
        return (
            self.tabs.currentWidget() is self.diagnostic_sections.parentWidget()
            and self.diagnostic_sections.currentWidget() is self.log_tab
        )

    def cancel_background_work(self) -> bool:
        return self.market_reads.cancel()

    def stop_ui_services(self) -> None:
        self.diagnostics.stop()
        self.account_history.stop()
        self._workspace_clock_timer.stop()
        self.hang_monitor.stop()
        self.log_worker.stop()
        self.export_manager.stop()

    # Compatibility access for existing desktop inspection callers.
    @property
    def log_binding(self) -> RunLogBinding | None:
        return self._log_snapshot.binding or self.log_source.log_binding

    @log_binding.setter
    def log_binding(self, binding: RunLogBinding | None) -> None:
        self.log_source.log_binding = binding

    @property
    def log_directory(self) -> Path | None:
        if self._log_directory_override is not None:
            return self._log_directory_override
        return self._log_snapshot.run_directory or self.log_source.log_directory

    @log_directory.setter
    def log_directory(self, directory: Path | None) -> None:
        self._log_directory_override = directory
        self.log_source.log_directory = directory

    @property
    def visible_log_lines(self) -> list[str]:
        return self.diagnostics.visible_log_lines

    @property
    def log_view_tabs(self) -> QTabWidget:
        return self.diagnostics.log_view_tabs

    @property
    def log_text(self) -> QPlainTextEdit:
        return self.diagnostics.log_text

    @property
    def log_filter(self) -> QComboBox:
        return self.diagnostics.log_filter

    @property
    def log_event_filter(self) -> QComboBox:
        return self.diagnostics.log_event_filter

    @property
    def log_search(self) -> QLineEdit:
        return self.diagnostics.log_search

    @property
    def log_source_status(self) -> QLabel:
        return self.diagnostics.log_source_status

    def update_logs(self) -> None:
        self.diagnostics.update_logs()

    def clear_log(self) -> None:
        self.diagnostics.clear_log()

    def export_log(self) -> None:
        self.diagnostics.export_log()

    def log_tail(self, path: Path) -> JsonLogTail:
        return self.log_worker.inspect_tail(path)

    def executor_log(self, run: Path) -> list[WorkbenchLogLine]:
        return self.log_source.executor_log(run)

    def instruments_page(self, layout):
        cols = QHBoxLayout()
        calendar_preview = None
        if self.paired is not None:
            from online_trader.scheduling.calendar import TradingCalendar
            calendar = TradingCalendar.from_record(strict_loads(self.paired.paths[2].read_bytes()))
            scope = strict_loads(self.paired.paths[0].read_bytes())
            day = scope['trading_day']
            calendar_preview = {
                'trading_day': day,
                'intervals': {code: calendar.session_times(code, day) for code in scope['contracts']},
            }
        self.session_hours = SessionHoursPanel(
            preview=calendar_preview,
            names=self.names,
            calendar_action=self.window.data_button if self.paired is None else None,
        )
        cols.addWidget(self.session_hours, 5)
        instruments = group('行情和合约状态',cols,stretch=4)
        self.instrument_grid = table(['品种','合约','交易日','最新价','行情状态'])
        instruments.addWidget(self.instrument_grid)
        from online_trader.desktop.instrument_rules import InstrumentRulesPanel
        self.instrument_rules = InstrumentRulesPanel(self.settings, self.add_activity)
        self.instrument_rules.set_markets(self.names, {})
        cols.addWidget(self.instrument_rules, 6)
        layout.addLayout(cols,1)
        layout.addWidget(QLabel('银期转账时间以期货公司 App 公告为准。'))

    @property
    def calendar_status(self) -> QLabel:
        return self.session_hours.status

    @property
    def session_grid(self) -> QTableWidget:
        return self.session_hours.grid

    def system_page(self, layout: QVBoxLayout) -> None:
        self.accounts.build_system(
            layout,
            sound_settings=self.window.create_sound_settings(),
            tray_preference=self.window.tray_preference(),
            recover=None if self.window.runtime_mode else self.window.force_recover_workbench,
            fit_screen=self.fit_current_screen,
            show_license=self.show_license_status,
            show_about=self.show_about,
            set_candles_visible=self.set_candles_visible,
            set_equity_visible=self.equity_display.set_visible,
        )

    def set_candles_visible(self, visible: bool) -> None:
        self.market_overview.set_candles_visible(visible)
        if not visible:
            return
        view = self.rendered_view
        if view is None:
            return
        configuration = view.get('configuration') or {}
        codes = configuration.get('scoped_contracts') or list(self.names)
        self.market_overview.replace_chart_contracts(codes)
        self.market_overview.show_native_bars(
            view.get('minute_bars', {}) | configuration.get('native_minute_bars', {})
        )

    def update_page(self, layout):
        self.window.update_controller.build_page(layout)

    def fit_current_screen(self):
        window = self.window
        screen = window.screen()
        if screen is None:
            return
        available = screen.availableGeometry()
        if window.isMaximized() or window.isFullScreen():
            window.showNormal()
        window.layout().activate()
        # Fit the native frame inside the current monitor's work area, including its taskbar.
        frame_extra = window.frameGeometry().size() - window.geometry().size()
        usable = available.size() - frame_extra
        minimum = window.minimumSizeHint().expandedTo(window.minimumSize())
        font_size = self.accounts.font_size
        while ((minimum.width() > usable.width() or minimum.height() > usable.height())
               and font_size.value() > font_size.minimum()):
            font_size.setValue(font_size.value() - 1)
            window.layout().activate()
            minimum = window.minimumSizeHint().expandedTo(window.minimumSize())
        size = window.size().expandedTo(minimum).boundedTo(usable)
        window.resize(size)
        frame = window.frameGeometry()
        x = max(available.left(), min(frame.left(), available.right() - frame.width() + 1))
        y = max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1))
        window.move(x, y)
        window.save_window_geometry()

    def show_about(self):
        runtime_root = getattr(self.window, 'resolve_runtime_root', lambda: None)()
        identity = read_build_identity(runtime_root)
        QMessageBox.information(self.window, '关于 OnlineTrader', format_about_text(identity))

    def show_license_status(self):
        from online_trader.desktop.entrypoint import license_status_text
        QMessageBox.information(self.window, '授权状态', license_status_text())

    def render_strategy_monitor(self, monitor: ProjectionRecord | None) -> None:
        view = self.rendered_view or {}
        self.connection_monitor.render_strategy_monitor(
            monitor, view=view, projection_current=self.market_view_current(view),
        )

    def render(self, view, *, changed_domains: frozenset[str] | None = None):
        self.rendered_view = view
        self._record_ui_hang_context(
            last_snapshot_published_ns=self.window.snapshot_published_ns,
            last_snapshot_rendered_at=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        )
        owner = view['account_key']
        if owner != self._projection_account:
            changed_domains = None
            self._dirty_pages.clear()
        dirty = lambda *domains: changed_domains is None or bool(changed_domains.intersection(domains))
        defer_hidden = changed_domains is not None

        if dirty('config_profile'):
            self.parameters.sync_runtime_profile(view)
        if dirty('orders', 'trades', 'config_profile', 'account_metrics') or (
            self.orders._binding != (view['account_key'], view['kernel_boot_id'])
        ):
            contracts = dict.fromkeys((
                *self.names, *(item['contract_id'] for item in view['orders']), *(item['contract_id'] for item in view['markets']),
            ))
            self.orders.render(
                binding=(view['account_key'], view['kernel_boot_id']),
                orders=view['orders'],
                trades=view['trades'],
                contracts=contracts,
                trading_day=self.current_trading_day(view),
            )
        markets = {item['contract_id']: item for item in view['markets']}
        if dirty('markets', 'config_profile'):
            if defer_hidden and not self._is_page_active(self.symbol_tab):
                self._dirty_pages.add('rollover')
            else:
                self.parameters.render_rollover_status(markets)
                self._dirty_pages.discard('rollover')
        codes = view['configuration'].get('scoped_contracts') or list(self.names)
        if self.market_overview.candles_visible and dirty('config_profile'):
            self.market_overview.replace_chart_contracts(codes)
        if owner != self._projection_account:
            self._projection_account = owner
            self.market_overview.clear_native_bars()
            self._reason_dedupe.reset()
            self._pending_activity_reasons.clear()
            self._log_last_poll_key = None
            self._log_last_poll_at = 0.0
            self._log_generation += 1
            self._log_snapshot = EMPTY_LOG_SNAPSHOT
            self.log_worker.request_reset(self._log_generation)
            mf_panel = getattr(self, 'market_feed_panel', None)
            if mf_panel is not None:
                mf_panel.reset()
        account = self.window.last_account_record
        if dirty('trades'):
            self.account_history.record_session_trades(view)
        if dirty('base', 'account_metrics', 'connection'):
            self.connection_monitor.render_funds(account, view)
        algo_panel = self.parameters.algo_execution_panel
        if algo_panel is not None and dirty('algorithm_execution', 'config_profile'):
            if defer_hidden and not self._is_page_active(self.algo_execution_tab):
                self._dirty_pages.add('algo')
            else:
                algo_panel.apply_runtime_status(view.get('algorithm_execution'), contracts=codes)
                self._dirty_pages.discard('algo')
        mf_panel = getattr(self, 'market_feed_panel', None)
        if mf_panel is not None and (
            dirty('market_feed', 'config_market_health', 'config_profile', 'markets', 'connection')
            or self.window.projection_stale
        ):
            if defer_hidden and not self._is_page_active(self.market_feed_tab):
                self._dirty_pages.add('market_feed')
            else:
                mf_panel.apply_view(view, stale=bool(self.window.projection_stale))
                self._dirty_pages.discard('market_feed')

        monitor = view['configuration'].get('strategy_monitor')
        all_quote_codes = dict.fromkeys((*codes, *self.names, *markets))
        quote_states = market_quote_states(markets, all_quote_codes, monitor or {})

        self.render_home(
            precomputed_quote_states=quote_states,
            changed_domains=changed_domains,
            skip_dashboard_events=True,
            skip_market_feed=True,
        )
        if dirty('connection', 'config_profile', 'config_strategy_monitor', 'account_metrics', 'base', 'entry_authority', 'truncated'):
            self.manual.apply_context(
                view,
                connection_text=self.window.connection_detail.text(),
                account_label=self.toolbar_account.text(),
            )
        if dirty('base', 'account_metrics', 'connection'):
            self.equity_display.record_balance(account, view)
            if defer_hidden and not self._is_page_active(self.reports_tab):
                self._dirty_pages.add('equity')
            else:
                self.equity_display.render_equity_chart()
                self._dirty_pages.discard('equity')
        if self.market_overview.candles_visible and dirty('minute_bars', 'config_strategy_monitor', 'config_profile'):
            self.market_overview.show_native_bars(
                view.get('minute_bars', {}) | view['configuration'].get('native_minute_bars', {})
            )
        log_context = self.window.workbench_log_context()
        self._schedule_log_poll_for_render(log_context)
        snapshot_ready = self._snapshot_matches_context(self._log_snapshot, log_context)
        strategy_records = self._log_snapshot.strategy_reasons if snapshot_ready else {}
        defer_activity = not snapshot_ready and self._context_may_have_logs(log_context)
        if dirty('markets', 'cycles', 'blocks', 'configuration', 'entry_authority'):
            waiting, blocked, pending = [], [], []
            # Transport staleness and the Owner's per-contract quote state are
            # separate facts.  Keep the last published business reason visible;
            # the surrounding snapshot/connection indicators already mark an
            # expired projection and must not erase actionable contract status.
            for code in codes:
                market = markets.get(code,{})
                name = f'{self.names.get(code,code)} ({code})'
                reasons = market.get('entry_reasons',[])
                if defer_activity:
                    self._pending_activity_reasons[code] = (market.get('trading_day'), tuple(reasons))
                else:
                    self._emit_activity_reasons(code, market.get('trading_day'), reasons, strategy_records)
                stop_reason = market.get('day_stop_reason')
                if stop_reason:
                    blocked.append(f'● {name}  {self.entry_reason_text(stop_reason)}')
                else:
                    if market.get('enabled') is False:
                        status = '品种已手动停用'
                    elif quote_states[code] != '新鲜':
                        status = quote_states[code]
                    elif view['entry_authority'] != 'ARMED':
                        status = '策略未启动'
                    else:
                        primary = next((ENTRY_MESSAGES[reason] for reason in reasons if reason in ENTRY_MESSAGES),None)
                        details = [ACTIVATION_MESSAGES[reason] for reason in reasons if reason in ACTIVATION_MESSAGES]
                        status = ' · '.join([primary,*details] if primary else details) or ('等待信号' if reasons else '可开仓')
                    waiting.append(f'● {name}  {status}')
            failed_exits = {block['position_cycle_id'] for block in view.get('blocks',())
                            if block.get('active') and block.get('reason_code')=='EXIT_REDUCTION_TERMINAL_UNFILLED'}
            for cycle in view['cycles']:
                target = cycle.get('target_remaining_quantity')
                if cycle.get('exit_pending',target is not None and target<cycle['remaining_quantity']):
                    responsibility = (cycle.get('exit_responsibility') or {}).get('state')
                    labels = {'WAIT_QUOTE':' · 等待有效报价', 'RETRY_SCHEDULED':' · 等待安全重报',
                              'BROKER_WORKING':' · 柜台委托处理中', 'RECONCILING':' · 核对原委托中',
                              'MANUAL_INTERVENTION_REQUIRED':' · 需要人工接管核对'}
                    status = (' · 委托已终态，剩余目标待核对'
                              if cycle['position_cycle_id'] in failed_exits else labels.get(responsibility, ''))
                    pending.append(f"● {cycle['contract_id']}  剩余 {cycle['remaining_quantity']} 手{status}")
                intent = cycle.get('entry_intent') or {}
                if not cycle.get('remaining_quantity') and intent.get('status') in {'ACTIVE','RECONCILING'}:
                    label = ('原开仓意图待柜台核对' if intent['status'] == 'RECONCILING'
                             else '原开仓意图有效，等待最新合法报价')
                    pending.append(f"● {cycle['contract_id']}  {label}")
            self.connection_monitor.render_market_states(
                waiting=waiting, blocked=blocked, pending=pending, quote_states=quote_states, codes=codes,
            )
        if dirty('config_strategy_monitor', 'markets'):
            if defer_hidden and not self._is_page_active(self.monitor_tab):
                self._dirty_pages.add('strategy_monitor')
            else:
                self.render_strategy_monitor(monitor)
                self._dirty_pages.discard('strategy_monitor')
        if dirty('markets', 'config_profile', 'config_schedule'):
            if defer_hidden and not self._is_page_active(self.instruments_tab):
                self._dirty_pages.add('instruments')
            else:
                if dirty('config_schedule', 'config_profile'):
                    self.session_hours.render(
                        active=view.get('configuration', {}).get('schedule_display'), names=self.names,
                    )
                if dirty('markets', 'config_profile'):
                    populate(self.instrument_grid, [[
                        self.names.get(code, code), code, markets.get(code, {}).get('trading_day', '—'),
                        display_value(markets.get(code, {}).get('last')), quote_states[code],
                    ] for code in codes])
                    rule_markets = self.quote_reference | {
                        code: market for code, market in markets.items() if market.get('fresh') or code not in self.quote_reference
                    }
                    self.instrument_rules.set_markets({code: self.names.get(code, code) for code in codes}, rule_markets)
                self._dirty_pages.discard('instruments')
        if dirty('orders', 'trades', 'cycles', 'account_metrics', 'truncated'):
            self.manual.render_tables(view)
        if dirty('markets', 'account_metrics', 'connection', 'entry_authority', 'config_profile', 'config_strategy_monitor'):
            if defer_hidden and not self._is_page_active(self.manual_tab):
                self._dirty_pages.add('manual')
            else:
                self.manual.render_manual()
                self._dirty_pages.discard('manual')
        state = (view['kernel_boot_id'],view['entry_authority'],view['connection']['fault'],view['connection']['synchronized'])
        if state != self.last_state:
            self.last_state = state
            self.add_activity(self.window.connection_detail.text())
        self.render_dashboard_events(view)
        self.diagnostics.schedule_update()
