"""Trading workbench over the original owner IPC. Closing is local only."""
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import sys
import time
import uuid
from PySide6.QtCore import QEvent, QItemSelectionModel, QSettings, QStandardPaths, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QLabel, QLineEdit, QPushButton, QTableWidget,
    QTableWidgetItem, QInputDialog, QFileDialog, QMessageBox,
)

from online_trader.accounts import AccountStore
from online_trader.configuration.dsv import DsvProfile
from online_trader.desktop.app import StatusWindow
from online_trader.desktop.dingtalk import WorkbenchDingTalk
from online_trader.desktop.notifications import WorkbenchSounds
from online_trader.desktop.preferences import workbench_preferences
from online_trader.desktop.settings import SettingsDialog
from online_trader.desktop.tray import WorkbenchTray
from online_trader.desktop.workbench_layout import QUOTE_TIME_MESSAGES, WorkbenchLayout, format_reason_text
from online_trader.desktop.workbench_shell import (
    CONNECTION_ERRORS,  # noqa: F401 - compatibility re-export
    RECONNECT_TIMEOUT_NS,  # noqa: F401 - compatibility re-export
    RuntimeShutdownWorker as _RuntimeShutdownWorker,  # noqa: F401 - compatibility re-export
    WorkbenchCommandsCoordinator,
    WorkbenchMaintenanceCoordinator,
    WorkbenchRequest as _WorkbenchRequest,  # noqa: F401 - compatibility re-export
    WorkbenchRuntimeBridge,
)
from online_trader.desktop.workbench_ui.account_settings import AccountPickerState
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord
from online_trader.desktop.workbench_ui.order_rows import position_cells
from online_trader.desktop.workbench_ui.run_log_source import RunLogContext
from online_trader.errors import TraderError
from online_trader.transport.status_client import StatusClient


TABLES={
 'external_positions':(['合约','方向','柜台手数','自有手数','差额','今仓','昨仓','参考开仓价','可调整','核对异常'],
            ['contract_id','direction','native_quantity','owned_quantity','difference','today','historical','reference_price','eligible','review_error']),
 'markets':(['合约','名称','允许该品种新增','最新','买一','卖一','日高','日低','交易日','来源时间','新鲜','路径完整',
             '原始报价时间','应用 UTC 减源时间（毫秒）','报价时间状态','阻挡原因'],
            ['contract_id','name','enabled','last','bid1','ask1','day_high','day_low','trading_day','source_time_utc','fresh','path_complete',
             'source_time_raw','source_age_raw_ns','quote_time_reason','entry_reasons']),
 'protection':(['合约','周期','模式','质量','第一档','第二档','保本','最高有利变动','剩量','目标','管理权','今昨仓路由核对'],
               ['contract_id','position_cycle_id','mode','quality','phase1_status','phase2_status','break_even_status','max_favorable_move','remaining_quantity','target_remaining_quantity','management_state','close_route_review']),
 'blocks':(['原因','生效','合约'],['reason_code','active','contract_id']),
 'commands':(['命令','状态','错误','说明','回执版本'],['command_id','status','error_code','reason','receipt_revision'])}

DISPLAY={'LONG':'多','SHORT':'空','OPEN':'开仓','REDUCE':'减仓','NORMAL':'普通','PROTECTED':'利润保护',
    'CONTIGUOUS':'连续','DATA_GAP':'断流','UNKNOWN':'未知','NOT_TRIGGERED':'未触发','DONE':'完成','ACTIVE':'生效',
    'OFF':'关闭','WAITING_FILL':'等待成交','WAITING_ENTRY_TERMINAL':'等待开仓终态','SUPPRESSED_PROTECTED':'利润保护优先',
    'MANAGED':'原内核管理','TAKEN_OVER':'已交接','TAKEOVER_PENDING':'交接待确认','NONE':'无',
    'EXIT_REDUCTION_TERMINAL_UNFILLED':'平仓已终态，剩余目标待核对',
    'CLOSETODAY':'平今','CLOSEYESTERDAY':'平昨','CLOSE':'平仓',
    'STRATEGY':'策略','PROTECTION':'保护','CONVERGENCE':'自动收敛','MANUAL':'手动',
    'HOLDING':'持仓中','ENTRY_PENDING':'开仓待成','EXIT_PENDING':'平仓待成','CLOSED':'已平仓',
    'ALIVE':'挂单','ACKED':'已报','WORKING':'挂单中','PARTIALLY_FILLED':'部分成交',
    'FILLED':'全部成交','CANCELLED':'已撤单','REJECTED':'已拒绝','FINISHED':'已结束','NOT_SEEN':'等待回报',
    'NATIVE_SEEN':'柜台已见','CONFIRMED':'已确认','DEFINITELY_NOT_SENT':'确认未发单',
    'SEND_POSSIBLE':'请求发送中','CALL_RETURNED':'已调用接口',
    'SUCCEEDED':'成功','FAILED':'失败','READY':'就绪','RECONCILING':'核对中',
    'ARMED':'已启动','DISARMED':'未启动'}


def display_cell(key,value):
    if key=='source_age_raw_ns' and value is not None:
        return f'{int(value)/1_000_000:+.3f}'
    if key=='quote_time_reason':
        return QUOTE_TIME_MESSAGES.get(value, value or '—')
    if key=='close_route_review' and isinstance(value,dict):
        if value.get('status')=='BLOCKED':return '待核对 · '+value['error_code']
        if value.get('status')=='NO_OWNED_QUANTITY':return '无自有持仓'
        routes=' / '.join(('平今' if r['native_offset']=='CLOSETODAY' else '平仓')+' '+str(r['quantity'])+'手' for r in value.get('routes',[]))
        return f"今{value['owned_today']} / 昨{value['owned_historical']} · {routes or '已预占'}（核对预览）"
    if key=='entry_reasons' and isinstance(value,list):
        return ' / '.join(format_reason_text(reason) for reason in value) if value else '无新增原因'
    if key in {'reason','reason_code'} and isinstance(value,str):
        return DISPLAY[value] if value in DISPLAY else format_reason_text(value)
    if value is None:return '原周期' if key=='management_state' else '未知'
    if type(value) is bool:return '是' if value else '否'
    return DISPLAY.get(str(value),str(value))


class WorkbenchWindow(StatusWindow):
    def __init__(self,pipe_name,*,store=None,account_id=None,client_factory=StatusClient,paired_launcher=None,
                 dsv_config=None, use_desktop_dsv=False, autostart=False, notification=None, runtime_view=False,
                 update_root=None, update_restart=None, runtime_root=None, runtime_account=None):
        super().__init__(pipe_name,client_factory=client_factory)
        self._runtime_mode = runtime_view
        self._runtime_root = Path(runtime_root).resolve() if runtime_root is not None else None
        self._runtime_account = runtime_account
        self._diagnostic_sink = None
        self._diagnostic_sink_holder = {'sink': None}
        self._diagnostic_account_pseudonym = None
        self._diagnostic_snapshot_signature = None
        self._diagnostic_snapshot_summary_ns = 0
        self._diagnostic_connection_signature = None
        self._diagnostic_previous_excepthook = None
        self._diagnostic_excepthook = None
        if self._runtime_root is not None:
            from online_trader.diagnostics import open_sink
            process_id = f'workbench-{os.getpid()}-' + uuid.uuid4().hex
            self._diagnostic_sink = open_sink(
                self._runtime_root / 'diagnostics',
                process_role='WORKBENCH',
                process_instance_id=process_id,
                stream_group='workbench',
            )
            self._diagnostic_sink_holder['sink'] = self._diagnostic_sink
            holder = self._diagnostic_sink_holder
            self.destroyed.connect(lambda *_args, _h=holder: (
                _h['sink'].finalize(clean_shutdown=False, snapshot_available=False, timeout=1.0)
                if _h.get('sink') is not None else None
            ))
            self._diagnostic_sink.record(
                'WORKBENCH_STARTED', component='LIFECYCLE', priority='HIGH',
                payload={'runtime_mode': bool(runtime_view)},
            )
            previous_excepthook = sys.excepthook
            self._diagnostic_previous_excepthook = previous_excepthook
            holder = self._diagnostic_sink_holder
            def diagnostic_excepthook(exception_type, exception, traceback):
                sink = holder.get('sink')
                if sink is not None:
                    sink.record(
                        'QT_UNHANDLED_EXCEPTION', component='LIFECYCLE',
                        severity='ERROR', priority='CRITICAL',
                        error_code='E_QT_UNHANDLED',
                        payload={'exception_type': exception_type.__name__},
                    )
                previous_excepthook(exception_type, exception, traceback)
            self._diagnostic_excepthook = diagnostic_excepthook
            sys.excepthook = diagnostic_excepthook
        self._runtime_shutdown_verified = False
        self._runtime_shutdown_in_progress = False
        self._update_restart_in_progress = False
        self._runtime_bootstrap = None
        self._runtime_client_store = None
        self._runtime_coordinator = None
        self._runtime_command_bus = None
        self._runtime_receipt_restored_for = None
        self._pending_parameter_command_ids = set()
        self._pending_hot_add_profile = None
        self._pending_parameter_fallback = {}
        self._pending_focus_contracts = ()
        self.store=store;self.selected_account=store.get(account_id) if store is not None and account_id is not None else None
        self.paired_launcher=paired_launcher
        self.paired_account_key=None
        if paired_launcher is not None:
            self.paired_account_key=paired_launcher.review()['account_key']
        self.view=None;self.receipt_identity=None;self._boot=None
        self._base_cycle_ids: list[str] = []
        self.snapshot_published_ns = None
        self._publication_after_ns = 0
        self.connection_recovery_source = None
        self._recovery_launch = None
        self._connection_interrupted_ns = 0
        self._connection_retry_deadline_ns = 0
        self._connection_retry_pending = False
        self._connection_retry_timed_out = False
        self._owner_lifecycle = None
        self._owner_crash_notified_boot = None
        self._finished_run = None
        self._startup_in_progress = False
        self._guard_launch = autostart
        self._deferred_request=None;self._control_notice=None
        self._close_positions_result = None
        self.home_feedback = ''
        self.home_issue = ''
        self._account_login = self._read_account_login()
        preferences = workbench_preferences()
        dingtalk = WorkbenchDingTalk(QSettings('OnlineTrader', 'Workbench'), log=self._notification_log,
                                   initial_config=notification)
        self._sounds = WorkbenchSounds(preferences, dingtalk=dingtalk)
        self._tray = WorkbenchTray(self, preferences)
        self.setWindowTitle('OnlineTrader · 交易工作台');self.resize(1360,820)
        self.tables={}
        for name,(headers,_) in TABLES.items():
            table=QTableWidget(0,len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.setEditTriggers(QTableWidget.NoEditTriggers)
            table.setSelectionBehavior(QTableWidget.SelectRows)
            self.tables[name]=table
        self.connection_detail=QLabel('尚未连接 · 等待柜台同步')
        self.filter_input=QLineEdit()
        self.filter_input.setPlaceholderText('搜索合约、名称或月份')
        self.filter_input.textChanged.connect(self.filter_markets)
        self.accounts_button=QPushButton('账户管理')
        self.attach_button=QPushButton('查看所选账户')
        self.accounts_button.clicked.connect(self.open_accounts)
        self.attach_button.clicked.connect(self.attach_selected)
        self.data_button=QPushButton('历史与交易日历')
        self.data_button.clicked.connect(self.open_data)
        self.session_button=QPushButton('连接 SimNow 模拟盘' if paired_launcher else '启动模拟策略')
        self.session_button.clicked.connect(self.open_session)
        self._session_dialog=None
        self._strategy_starter=None
        self._scheduled_start=None
        self._schedule_clock = None
        self.command_buttons={}
        for name,text,callback in (
            ('arm','启动策略 (F5)',self.start_strategy),('close','平选定自有仓',self.close_selected),
            ('flatten','平仓后停开',self.flatten),('cancel','撤所选自有单',self.cancel_selected),
            ('cancel_entries','撤自有开仓单',self.cancel_entries),('buy','手动开多',lambda:self.manual_open('LONG')),
            ('sell','手动开空',lambda:self.manual_open('SHORT')),('reconcile','请求完整核对',self.reconcile),
            ('receipt','查询上次回执',self.receipt),('adopt','核对并调整所选持仓',self.adopt_selected),
            ('lot_review','核对等量换仓',lambda:self.adopt_selected(lot_review=True)),
            ('cancel_account','账户全部撤单',self.cancel_account),('historical_orders','回补历史原单',self.import_historical_orders),
            ('order_archive','查询原单留档',self.query_order_archive),
            ('symbol_enable','启用品种新增',lambda:self.set_symbol_entries(True)),
            ('symbol_pause','停用品种新增',lambda:self.set_symbol_entries(False)),
        ):
            button=QPushButton(text)
            button.clicked.connect(callback)
            self.command_buttons[name]=button
        if paired_launcher:
            self.setWindowTitle('OnlineTrader · SimNow 交易工作台')
        self.pause_button.setText('停止策略 (F6)')
        if use_desktop_dsv and paired_launcher is None and dsv_config is None:
            saved = preferences.value('dsv_config_path', '', str)
            desktop = QStandardPaths.writableLocation(QStandardPaths.DesktopLocation)
            if saved:
                dsv_config = Path(saved)
            elif desktop:
                candidate = Path(desktop) / 'trading' / 'config.json'
                if candidate.parent.is_dir():
                    dsv_config = candidate
        self.update_controller = None
        if update_root is not None and update_restart is not None:
            from online_trader.desktop.update_ui import ManagedUpdateController
            self.update_controller = ManagedUpdateController(self, update_root, update_restart)
        self._maintenance = WorkbenchMaintenanceCoordinator(self)
        self._commands = WorkbenchCommandsCoordinator(self)
        self._bridge = WorkbenchRuntimeBridge(self)
        self.dashboard=WorkbenchLayout(self, dsv_config=dsv_config, require_reviewed_profile=use_desktop_dsv)
        # Compatibility for callers that inspect the existing Workbench table registry.
        self.tables.update(orders=self.dashboard.orders.current_table, trades=self.dashboard.orders.fills_table)
        self._tray.restore_geometry()
        self._tray.sync_icon()
        self.timer=QTimer(self);self.timer.setInterval(2500);self.timer.timeout.connect(self.refresh);self.timer.start()
        self.monitor_worker = None
        self.monitor_timer = QTimer(self)
        self.monitor_timer.setInterval(1000)
        self.monitor_timer.timeout.connect(self.refresh_monitor)
        if not runtime_view:
            self.monitor_timer.start()
        self.connection_retry_timer = QTimer(self)
        self.connection_retry_timer.setInterval(1000)
        self.connection_retry_timer.timeout.connect(self._update_connection_recovery)
        self.monitor_diagnostics = None
        self._diagnostic_instance = uuid.uuid4().hex[:12]
        self._diagnostic_write_failed = False
        self.schedule_timer = QTimer(self)
        self.schedule_timer.setInterval(30_000)
        self.schedule_timer.timeout.connect(self.check_timed_start)
        if self._guard_launch and self.store is not None:
            QTimer.singleShot(0, self.check_timed_start)
        self._enable_commands(False)
        if runtime_view and pipe_name:
            self._attach_runtime_pipe(pipe_name)

    def _attach_runtime_pipe(self, pipe_name):
        self._bridge.attach_runtime_pipe(pipe_name)

    def _detach_runtime_client(self):
        self._bridge.detach_runtime_client()

    def _resolve_runtime_root(self):
        if self._runtime_root is not None:
            return self._runtime_root
        run_dir = (self.view or {}).get('configuration', {}).get('run_directory')
        if isinstance(run_dir, str) and run_dir:
            candidate = Path(run_dir).resolve()
            if (candidate.parent.parent.name == 'desktop-starts'
                    and (candidate.parent.parent.parent / 'runtime.json').is_file()):
                return candidate.parent.parent.parent
        return None

    def _portable_store_and_account(self):
        root = self._resolve_runtime_root()
        if root is None:
            return None, None
        from online_trader.runtime.portable_config import PortableAccountStore
        store = PortableAccountStore(root, self._runtime_account)
        state = store.read()
        account_id = state['selected_id']
        if self.view is not None:
            account_key = self.view.get('account_key')
            matched = next((row['account_id'] for row in state['accounts']
                            if row['account_key'] == account_key), None)
            if matched is not None and matched != account_id:
                store = PortableAccountStore(root, matched)
                account_id = matched
        return store, account_id

    def _read_account_login(self):
        account = self.selected_account
        try:
            if account is not None:
                value = self.store.credential_reference(account['account_id']).resolve()
                return value.get('simnow_username') or value['username']
            packet = getattr(self.paired_launcher, 'packet', None)
            if packet is not None:
                from online_trader.gateway.simnow import account_fingerprint, credentials
                username = credentials(packet / 'simnow-credentials.json')['simnow_username']
                if self.paired_account_key == 'SIM:SIMNOW:' + account_fingerprint(username):
                    return username
        except (TraderError, OSError):
            pass
        return account['masked_login'] if account is not None else None

    def display_account(self):
        key = self.view['account_key'] if self.view else self.paired_account_key
        display = self.view.get('account_display') if self.view else None
        if isinstance(display, Mapping):
            provider = {'TQ_SIMNOW': 'SimNow 模拟', 'TQKQ': '快期模拟'}.get(
                display.get('provider'), display.get('provider'))
            masked = display.get('masked_login')
            if provider and masked:
                return provider, masked
        account = self.selected_account
        if account and key in (None, account['account_key']):
            environment = account['environment']
            return {'ONLINE_SIM': '模拟账户', 'LIVE': '正常账户'}.get(environment, '账户类型未知'), self._account_login or account['masked_login']
        if key:
            account_type = '模拟账户' if key.startswith('SIM:') else '正常账户' if key.startswith('LIVE:') else '账户类型未知'
            login = self._account_login if key == self.paired_account_key else None
            return account_type, login or '未提供'
        if self._runtime_mode and self.view is None:
            return '未连接', '未同步'
        return '', '未选择'

    def show_home_feedback(self, message):
        self.home_feedback = message
        self.dashboard.render_home()

    def _enable_commands(self,enabled):
        for button in self.command_buttons.values():button.setEnabled(enabled)
        runtime_store = self._runtime_client_store
        lifecycle_state = (self._owner_lifecycle or {}).get('state')
        lifecycle_dead = lifecycle_state in {'OWNER_CRASHED', 'OWNER_STOPPED'}
        runtime_recheck_ok = (
            not lifecycle_dead
            and (
                runtime_store is None
                or runtime_store.connection_state.value in {'READY', 'STALE', 'SYNCHRONIZING'}
            )
        )
        owner_controls = (
            not self._closing and not lifecycle_dead and self._worker is None and self.view is not None
            and (self._runtime_command_bus is None or enabled or runtime_recheck_ok)
        )
        for name in ('close', 'flatten', 'cancel', 'cancel_entries', 'reconcile'):
            self.command_buttons[name].setEnabled(owner_controls)
        self.command_buttons['arm'].setEnabled(not self._startup_in_progress and ((enabled and self.view['entry_authority']!='ARMED'
            and not self.view['configuration'].get('stop_cancel_pending')
            and not self.view['configuration'].get('strategy_stop_requested')) or
            (self.view is None and not self._closing and self._runtime_command_bus is None)))
        self.pause_button.setEnabled(self._scheduled_start is not None or (owner_controls and (
            self.view['entry_authority']=='ARMED' or ('cancel_on_stop' in self.view['configuration']
            and not self.view['configuration'].get('strategy_stop_requested')))))
        self.dashboard.update_manual_controls(enabled, owner_controls=owner_controls)
        manual_open = bool(enabled and self.view is not None
                           and self.view['entry_authority'] == 'ARMED'
                           and self.view['configuration'].get('manual_workbench'))
        for name in ('buy', 'sell'):
            self.command_buttons[name].setEnabled(manual_open)
        receipt_enabled = (not self._closing and self.receipt_identity is not None
                           and (enabled or self._runtime_command_bus is not None))
        self.command_buttons['receipt'].setEnabled(receipt_enabled)
        if self._runtime_command_bus is not None and self.view is not None:
            operation_by_button = {
                'arm': 'ARM_ENTRIES',
                'close': 'MANUAL_CLOSE',
                'flatten': 'FLATTEN_THEN_STOP',
                'cancel': 'CANCEL_SELECTED',
                'cancel_entries': 'CANCEL_OWNED',
                'buy': 'MANUAL_OPEN',
                'sell': 'MANUAL_OPEN',
                'reconcile': 'REQUEST_RECONCILIATION',
                'adopt': 'ADOPT_EXTERNAL_POSITION',
                'lot_review': 'ADOPT_EXTERNAL_POSITION',
                'cancel_account': 'CANCEL_NATIVE_ACCOUNT',
                'historical_orders': 'REQUEST_RECONCILIATION',
                'symbol_enable': 'SET_ENTRY_POLICY',
                'symbol_pause': 'SET_ENTRY_POLICY',
            }
            for name, operation in operation_by_button.items():
                allowed, _ = self._runtime_client_store.capability(operation)
                self.command_buttons[name].setEnabled(
                    self.command_buttons[name].isEnabled() and allowed)
            pause_operation = ('STOP_DSV_STRATEGY' if 'cancel_on_stop' in self.view['configuration']
                               else 'PAUSE_NEW_ENTRIES')
            pause_allowed, _ = self._runtime_client_store.capability(pause_operation)
            self.pause_button.setEnabled(self.pause_button.isEnabled() and pause_allowed)

    def _apply_status_snapshot_result(self, payload):
        super()._result(payload)

    def _complete_status_worker(self):
        super()._finished()

    def _start_job(self, action, args=None):
        self._bridge.start_job(action, args)

    def refresh(self):
        self._start_job('refresh')

    def _runtime_updated(self, result):
        self._bridge.runtime_updated(result)

    def _runtime_client_state_changed(self, state):
        self._bridge.runtime_client_state_changed(state)

    def _runtime_client_connection_changed(self, state, reason):
        self._bridge.runtime_client_connection_changed(state, reason)

    def _runtime_command_changed(self, pending):
        bridge = self._bridge if hasattr(self, '_bridge') else WorkbenchRuntimeBridge(self)
        bridge.runtime_command_changed(pending)

    def _sync_runtime_pending(self):
        self._bridge.sync_runtime_pending()

    def enqueue_runtime_history(self, request):
        self._bridge.enqueue_runtime_history(request)

    def _runtime_query_result(self, response):
        self._bridge.runtime_query_result(response)

    def _runtime_query_failed(self, response):
        self._bridge.runtime_query_failed(response)

    def refresh_history_reports(self) -> None:
        self._bridge.refresh_history_reports()

    def _runtime_observed(self, stamp):
        self._bridge.runtime_observed(stamp)

    def _runtime_unavailable(self, code):
        self._bridge.runtime_unavailable(code)

    def _runtime_lifecycle_changed(self, lifecycle):
        self._bridge.runtime_lifecycle_changed(lifecycle)

    def _start_runtime_submit(self, operation, scope, parameters):
        self._bridge.start_runtime_submit(operation, scope, parameters)

    def _start_runtime_receipt(self, identity):
        self._bridge.start_runtime_receipt(identity)

    def _prompt_unresolved_command_recovery(self, bus, operation, *, blocked_command_id=None):
        self._bridge.prompt_unresolved_command_recovery(bus, operation, blocked_command_id=blocked_command_id)

    def force_recover_workbench(self):
        self._bridge.force_recover_workbench()

    def _recovery_feedback(self, message):
        self._bridge.recovery_feedback(message)

    def _recovery_sync_timeout(self, launch):
        self._bridge.recovery_sync_timeout(launch)

    def _observe_connection_recovery(self, source):
        self._bridge.observe_connection_recovery(source)

    def reconnect(self):
        self._bridge.reconnect()

    def _restart_connection_query(self, now, *, timed_out):
        self._bridge.restart_connection_query(now, timed_out=timed_out)

    def _update_connection_recovery(self):
        self._bridge.update_connection_recovery()

    def published_snapshot_expired(self):
        return self._bridge.published_snapshot_expired()

    def published_snapshot_age(self):
        return self._bridge.published_snapshot_age()

    def snapshot_age_tier(self):
        return self._bridge.snapshot_age_tier()

    def refresh_monitor(self):
        self._bridge.refresh_monitor()

    def _monitor_result(self, result):
        self._bridge.monitor_result(self.sender(), result)

    def _monitor_failed(self, error):
        self._bridge.monitor_failed(self.sender(), error)

    def _monitor_finished(self):
        self._bridge.monitor_finished(self.sender())

    def create_sound_settings(self):return self._sounds.settings_panel()

    def market_read_finished(self) -> None:
        if self._closing:
            QTimer.singleShot(0,self.close)

    def _notification_log(self, message):
        try:
            self.dashboard.add_activity(message)
            self.dashboard.schedule_log_update()
        except RuntimeError:
            return  # A pending network result may arrive after the workbench closes.

    def pause_entries(self):
        self._commands.pause_entries()

    def _show_receipt(self, receipt):
        self._bridge.show_receipt(receipt)

    def _job_result(self, result):
        self._bridge.job_result(result)

    def _selectable_rows(self):
        if self.view is None:return {}
        return {
            'cycles':(self.cycles,self._base_cycle_ids),
            'markets':(self.tables['markets'],[row['contract_id'] for row in self.view['markets']]),
            'external_positions':(self.tables['external_positions'],[(row['contract_id'],row['direction'])
                for row in self.view.get('external_positions',[])]),
        }

    def _selected_identities(self):
        selected = {name:{identities[index.row()] for index in table.selectionModel().selectedRows()
                if index.row()<len(identities) and not table.isRowHidden(index.row())}
                for name,(table,identities) in self._selectable_rows().items()}
        if self.view is not None:
            binding = (self.view['account_key'], self.view['kernel_boot_id'])
            selected['orders'] = set(self.dashboard.orders.selected_order_ids(binding=binding))
        return selected

    def _restore_selection(self,selected):
        for name,(table,identities) in self._selectable_rows().items():
            table.clearSelection()
            selection=table.selectionModel()
            for row,identity in enumerate(identities):
                if identity in selected.get(name,()) and not table.isRowHidden(row):
                    selection.setCurrentIndex(table.model().index(row,0),QItemSelectionModel.Select | QItemSelectionModel.Rows)
                    # Current row and selection must reference the same new snapshot.
                    if name in {'cycles','external_positions'}:break

    def _job_failed(self, error):
        self._bridge.job_failed(error)

    def _finished(self):
        self._bridge.finished()

    def render_view(self):
        v=self.view;c=v['connection']
        self._tray.set_status('error' if self._stale or c['fault'] or c['recovery_required'] or c['clock_fault'] else
                              'running' if v['entry_authority']=='ARMED' else 'idle')
        authority_label='人工开仓权限' if v['configuration'].get('manual_workbench') else '自动开仓权限'
        diagnostics = v['configuration'].get('strategy_diagnostics', {})
        diagnostic_notice = ''
        if diagnostics.get('comparison'):
            diagnostic_notice += ' · DSV 对照不可用或参数不一致'
        if diagnostics.get('ntp') in {'NTP_UNAVAILABLE', 'NTP_SKEW'}:
            diagnostic_notice += ' · 请核对本机时钟'
        operation_log = diagnostics.get('operation_log')
        if isinstance(operation_log, dict):
            from online_trader.desktop.runtime_logs import operation_log_message
            diagnostic_notice += ' · ' + operation_log_message(operation_log)
        if any(diagnostics.get(key) for key in ('status', 'run_identity')) or isinstance(operation_log, str):
            diagnostic_notice += ' · 诊断日志写入失败'
        market_health = v['configuration'].get('market_health') or {}
        feed_status = market_health.get('status')
        if feed_status == 'FEED_SUSPECTED_STALLED':
            diagnostic_notice += ' · 多合约行情疑似断流（暂停新开仓）'
        elif feed_status == 'OWNER_STALLED':
            diagnostic_notice += ' · 后台主循环调度偏慢'
        elif feed_status == 'RECONNECTING':
            diagnostic_notice += ' · 行情/柜台连接恢复中'
        if v['configuration'].get('age_filter_disabled'):
            diagnostic_notice += ' · 开仓报价年龄检查已关闭(0秒)'
        elif v['configuration'].get('age_filter_enabled'):
            age_sec = market_health.get('max_quote_age_seconds')
            diagnostic_notice += f' · 开仓报价年龄限制({age_sec}秒)' if age_sec else ' · 开仓报价年龄检查已启用'
        self.connection_detail.setText(f"账户连接：{'已连接' if c['broker_connected'] else '未连接'} · 事实同步：{'完整' if c['synchronized'] else '不完整'} · 通道：{'故障' if c['fault'] else '无已知故障'} · 持仓核对：{'待处理' if c['recovery_required'] else '无未决屏障'} · 时钟：{'故障' if c['clock_fault'] else '无已知故障'} · {authority_label}：{v['entry_authority']}" + diagnostic_notice)
        for name, (_, fields) in TABLES.items():
            table = self.tables[name]
            rows = v['cycles'] if name == 'protection' else v.get(name, [])
            resized = table.rowCount() != len(rows)
            table.setRowCount(len(rows))
            for i,row in enumerate(rows):
                for j, key in enumerate(fields):
                    value = row.get(key)
                    label = display_cell(key, value)
                    item = table.item(i, j) if self._runtime_mode else None
                    if item is None:
                        item = QTableWidgetItem(label)
                        item.setToolTip(str(value))
                        table.setItem(i, j, item)
                        resized = True
                    else:
                        if item.text() != label:
                            item.setText(label)
                        if item.toolTip() != str(value):
                            item.setToolTip(str(value))
            if resized:
                table.resizeColumnsToContents()
                for column in range(table.columnCount()):
                    table.setColumnWidth(column, min(260, table.columnWidth(column)))
        self.filter_markets()
        self.command_buttons['arm'].setText('启动策略 (F5)')
        self.pause_button.setText('停止策略 (F6)')
        self.command_buttons['arm'].setToolTip(v['configuration'].get('strategy_stop_wait') or
            ('等待原停止指令的撤单结果' if v['configuration'].get('stop_cancel_pending') else ''))
        self._render_position_details(v)
        self.dashboard.render(v)
        if not self._stale:
            self._sounds.observe(v)
        history_notice = ('历史列表已限量显示，省略 ' +
                          str(sum(v.get('history_omitted', {}).values())) + ' 条。' if v.get('history_truncated') else '')
        capacity_notice = ('当前明细超过容量，省略 ' + str(sum(v.get('detail_omitted', {}).values())) +
                           ' 条。可停止策略、撤自有开仓单或平仓。平仓时向执行器查询可操作持仓。')
        source_notice = ('状态来自目标执行 Owner' if
                         v['configuration'].get('execution_core') == 'DSV_TARGET_EXECUTION'
                         else '状态来自原内核')
        age_tier, age_sec = self.snapshot_age_tier()
        stale_notice = (
            f'无法确认后台最新状态（已超过 {age_sec} 秒未收到刷新），请核查运行进程/日志；仍可向 Owner 提交停策略、撤单或平仓请求。'
            if self._stale and age_tier == 'UNKNOWN_BACKEND' and age_sec is not None else
            f'工作台快照已滞后 {age_sec} 秒（显示上次确认数据；后台策略由 Owner 独立维持，可提交降风险请求）。'
            if self._stale and age_sec is not None else
            f'界面更新偏慢（快照已滞后 {age_sec} 秒）。'
            if age_tier == 'SLOW' and age_sec is not None else ''
        )
        self.notice_label.setText(capacity_notice if v.get('detail_unavailable') else
            '当前摘要不完整，请通过执行器核对控制请求。' if v['truncated'] else
            stale_notice or
            history_notice or
            self._control_notice or source_notice + '；行情来源时间与新鲜度单独显示。关闭工作台保留原持仓保护。')

    def filter_markets(self):
        table=self.tables['markets'];term=self.filter_input.text().casefold()
        for row in range(table.rowCount()):table.setRowHidden(row,not any(term in table.item(row,col).text().casefold() for col in (0,1)))

    def policy(self, kind):
        return self._commands.policy(kind)

    def send(self, operation, scope, parameters):
        self._commands.send(operation, scope, parameters)

    def _action(self, callback):
        self._commands.run_action(callback)

    def start_strategy(self):
        self._commands.start_strategy()

    def _command_binding(self):
        return self._commands.command_binding()

    def arm(self):
        self._commands.arm()

    def _target_execution_core(self):
        return self._commands.target_execution_core()

    def _cycle_target_revision(self, row):
        return self._commands.cycle_target_revision(row)

    def _manual_close_params(self, cycle_id, quantity, row, *, include_price_mode=True):
        return self._commands.manual_close_params(cycle_id, quantity, row, include_price_mode=include_price_mode)

    def close_selected(self):
        self._commands.close_selected()

    def close_manual_cycle(self, cycle_id, quantity=None):
        self._commands.close_manual_cycle(cycle_id, quantity)

    def manual_close_all(self):
        self._commands.manual_close_all()

    def _request_close_positions(self, *, after=None, bulk=False):
        self._commands.request_close_positions(after=after, bulk=bulk)

    def _review_close_positions(self, request, page):
        self._commands.review_close_positions(request, page)

    def _confirm_manual_close_all(self, cycles):
        self._commands.confirm_manual_close_all(cycles)

    def set_symbol_entries(self, enabled):
        self._commands.set_symbol_entries(enabled)

    def flatten(self):
        self._commands.flatten()

    def cancel_selected(self) -> None:
        self._commands.cancel_selected()

    def cancel_manual_children(self, ids):
        self._commands.cancel_manual_children(ids)

    def cancel_entries(self):
        self._commands.cancel_entries()

    def cancel_account(self):
        self._commands.cancel_account()

    def reconcile(self):
        self._commands.reconcile()

    def query_order_archive(self):
        self._commands.query_order_archive()

    def import_historical_orders(self):
        self._commands.import_historical_orders()

    def receipt(self):
        self._commands.receipt()

    def manual_open(self, direction):
        self._commands.manual_open(direction)

    def submit_manual(self, code, direction, qty, price):
        self._commands.submit_manual(code, direction, qty, price)

    def adopt_selected(self, *, lot_review=False):
        self._commands.adopt_selected(lot_review=lot_review)

    def open_accounts(self):
        if self.store is None:self.notice_label.setText('请通过 --account-store 指定本产品账户目录。');return
        if self.paired_launcher is not None:return
        from online_trader.desktop.accounts import AccountDialog
        dialog = AccountDialog(self.store, self, use_account=self.use_account)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
        self.dashboard.reload_accounts()

    def select_account(self):
        if self._runtime_mode:
            account_id = self.dashboard.accounts.selected_account_id()
            if account_id is not None:
                self.switch_runtime_account(account_id)
            return
        if self.store is None or self.paired_launcher is not None:
            return
        account_id = self.dashboard.accounts.selected_account_id()
        if account_id is None:
            return
        try:
            self.use_account(account_id)
        except TraderError as error:
            self.notice_label.setText(f'账号未切换 · {error} · {error.code}')
            self.dashboard.reload_accounts()

    @staticmethod
    def _account_picker_options(rows: list[dict]) -> tuple[tuple[str, str], ...]:
        options = []
        for account in sorted(rows, key=lambda item: item['provider'] != 'TQ_SIMNOW'):
            provider = 'SimNow' if account['provider'] == 'TQ_SIMNOW' else '快期模拟'
            options.append((f"{provider} · {account['alias']} · {account['masked_login']}", account['account_id']))
        return tuple(options)

    def account_picker_state(self) -> AccountPickerState:
        if self._runtime_mode:
            return self._runtime_account_picker_state()
        state = self.store.read() if self.store is not None else None
        rows = state.get('accounts', []) if isinstance(state, dict) else []
        choices = self._account_picker_options(rows)
        if not choices:
            choices = (('SimNow（已绑定）' if self.paired_launcher else '请先添加模拟账号', None),)
        ready = self.paired_launcher is None and not self._startup_in_progress
        return AccountPickerState(
            choices=choices,
            selected_id=self.selected_account['account_id'] if self.selected_account is not None else None,
            can_switch=bool(rows) and ready,
            can_manage=self.store is not None and ready,
            can_attach=self.store is not None and ready,
        )

    def _runtime_account_picker_state(self) -> AccountPickerState:
        root = self._resolve_runtime_root()
        if root is not None:
            from online_trader.runtime.portable_config import PortableAccountStore

            try:
                state = PortableAccountStore(root, self._runtime_account).read()
                rows = state.get('accounts', [])
            except (TraderError, OSError, ValueError, TypeError) as error:
                rows = []
                if self._diagnostic_sink is not None:
                    self._diagnostic_sink.record(
                        'WORKBENCH_ACCOUNT_PICKER_FALLBACK',
                        component='LIFECYCLE',
                        severity='WARNING',
                        runtime_boot_id=self._boot,
                        payload={'reason': getattr(error, 'code', type(error).__name__)},
                    )
            if rows:
                active_key = self.view.get('account_key') if self.view is not None else None
                selected = next((item['account_id'] for item in rows if item['account_key'] == active_key), None)
                busy = self._closing or self._runtime_shutdown_in_progress or self._runtime_bootstrap is not None
                return AccountPickerState(
                    choices=self._account_picker_options(rows),
                    selected_id=selected or state.get('selected_id'),
                    can_switch=not busy,
                )
        display = self.view.get('account_display') if self.view is not None else None
        if not isinstance(display, Mapping):
            return AccountPickerState(choices=(('等待 Runtime 账号投影', None),))
        provider = {'TQ_SIMNOW': 'SimNow', 'TQKQ': '快期模拟'}.get(
            display.get('provider'), display.get('provider') or '运行时账号'
        )
        alias = display.get('alias') or '已绑定'
        masked = display.get('masked_login') or '未提供'
        return AccountPickerState(choices=((f'{provider} · {alias} · {masked}', self.view['account_key']),))

    @property
    def runtime_mode(self) -> bool:
        return self._runtime_mode

    @property
    def projection_stale(self) -> bool:
        return self._stale

    @property
    def closing(self) -> bool:
        return self._closing

    @property
    def projected_account_key(self) -> str | None:
        return self._account_key

    @property
    def owner_lifecycle(self) -> ProjectionRecord:
        return self._owner_lifecycle or {}

    @property
    def last_account_record(self) -> ProjectionRecord:
        return getattr(self, '_last_account_record', {})

    @property
    def pending_focus_contracts(self) -> tuple[str, ...]:
        return self._pending_focus_contracts

    def clear_pending_focus(self) -> None:
        self._pending_focus_contracts = ()

    def resolve_runtime_root(self) -> Path | None:
        return self._resolve_runtime_root()

    def runtime_operation_allowed(self, operation: str) -> bool:
        if self._runtime_command_bus is None:
            return True
        store = self._runtime_client_store
        return store is not None and store.capability(operation)[0]

    def market_account_source(self) -> tuple[AccountStore | None, str | None]:
        if self.selected_account is not None:
            return self.store, self.selected_account['account_id']
        if self._runtime_mode:
            return self._portable_store_and_account()
        return self.store, None

    def market_account_id(self) -> str | None:
        return self.market_account_source()[1]

    def record_market_read_failure(
        self,
        kind: str,
        code: str,
        *,
        cause_type: str | None = None,
        cause_detail: str | None = None,
    ) -> None:
        if self._diagnostic_sink is None:
            return
        from online_trader.diagnostics.redaction import redact_text

        error_code = code if isinstance(code, str) and code.startswith('E_') else 'E_MARKET_READ'
        payload: dict[str, object] = {'read_kind': str(kind)}
        if isinstance(cause_type, str) and cause_type:
            payload['cause_type'] = redact_text(cause_type, max_len=64)
        if isinstance(cause_detail, str) and cause_detail:
            payload['cause_detail'] = redact_text(cause_detail, max_len=240)
        self._diagnostic_sink.record(
            'WORKBENCH_MARKET_READ_FAILED',
            component='MARKET',
            severity='WARNING',
            priority='HIGH',
            error_code=error_code,
            runtime_boot_id=self._boot,
            account_pseudonym=self._diagnostic_account_pseudonym,
            payload=payload,
        )

    def tray_preference(self) -> QCheckBox:
        return self._tray.preference_checkbox()

    def save_window_geometry(self) -> None:
        self._tray.save_geometry()

    def run_ui_action(self, callback: Callable[[], None]) -> None:
        self._action(callback)

    def workbench_diagnostic_directory(self) -> Path | None:
        runtime_root = self._runtime_root
        if isinstance(runtime_root, Path):
            diag_dir = runtime_root / 'diagnostics'
            if diag_dir.is_dir():
                return diag_dir
            if runtime_root.is_dir():
                return runtime_root
        store_dir = getattr(self.store, 'directory', None)
        if isinstance(store_dir, Path) and store_dir.is_dir():
            return store_dir
        return None

    def workbench_log_context(self) -> RunLogContext | None:
        selected = self.selected_account
        view = self.view
        if view is not None and selected is not None and view['account_key'] != selected['account_key']:
            return None
        candidates = []
        for launcher in (self._strategy_starter, self._session_dialog):
            if launcher is not None and launcher.run_directory is not None and (
                    (selected is not None and launcher.account_id == selected['account_id'])
                    or (self.paired_launcher is not None and launcher is self._session_dialog)):
                candidates.append(Path(launcher.run_directory).resolve())
        finished = self._finished_run
        account = selected['account_key'] if selected else self.paired_account_key
        if (view is not None or finished is None or finished[0] != account
                or (candidates and candidates[0] != finished[2])):
            finished = None
        directory = getattr(self.store, 'directory', None)
        account_root = directory / 'desktop-starts' if selected and isinstance(directory, Path) else None
        paired_root = self.paired_launcher.packet / 'runs' if self.paired_launcher is not None else None
        return RunLogContext(
            view=view,
            account_id=selected['account_id'] if selected else None,
            candidates=tuple(candidates),
            account_root=account_root,
            paired_root=paired_root,
            finished=finished,
        )

    def open_legacy_daily_report(self) -> None:
        self.open_reports()
        reports = self._reports_window
        if reports is None or reports.is_busy():
            return
        binding = None
        if self.paired_launcher is not None:
            binding = self.paired_launcher.packet/'ledger.db', self.paired_account_key
        elif self.store is not None and self.selected_account is not None:
            account = self.selected_account
            binding = self.store.ledger_path(account), account['account_key']
        if binding is not None:
            reports.bind_source(*binding)
        reports.request_daily_export(allow_offline=binding is not None)

    def _render_position_details(self, view: ProjectionRecord) -> None:
        positions = {item['position_cycle_id']:item for item in view['cycles']}
        grid = self.cycles
        for row,cycle_id in enumerate(self._base_cycle_ids):
            item = positions.get(cycle_id)
            visible = bool(item and item['remaining_quantity'])
            grid.setRowHidden(row,not visible)
            if visible:
                for column,value in enumerate(position_cells(item)):
                    cell = grid.item(row,column)
                    if cell is None:
                        cell = QTableWidgetItem(value)
                        cell.setTextAlignment(Qt.AlignCenter)
                        grid.setItem(row,column,cell)
                    elif cell.text() != value:
                        cell.setText(value)

    def message_box_cls(self):
        return QMessageBox

    def input_dialog_cls(self):
        return QInputDialog

    def file_dialog_cls(self):
        return QFileDialog

    def format_display_cell(self, key: str, value) -> str:
        return display_cell(key, value)

    def reset_account_tables_for_switch(self) -> None:
        for grid in (*(self.tables[name] for name in TABLES), self.cycles):
            grid.setRowCount(0)

    def _inspect_runtime_for_maintenance(self):
        return self._maintenance.inspect_runtime_for_maintenance()

    def switch_runtime_account(self, target_account_id):
        return self._maintenance.switch_runtime_account(target_account_id)

    def attach_selected(self):
        if self.store is None or self.paired_launcher is not None:return
        try:
            self.use_account()
        except TraderError as error:
            self.notice_label.setText(f'账号未切换 · {error} · {error.code}')

    def use_account(self, account_id=None, expected_revision=None):
        if (self._closing or self._worker is not None or self._startup_in_progress
                or (self._strategy_starter is not None and self._strategy_starter.is_preparing())):
            raise TraderError('E_ACCOUNT_BUSY', '请等待当前账户操作结束')
        state = self.store.read()
        if expected_revision is not None and state['revision'] != expected_revision:
            raise TraderError('E_REVISION_CONFLICT', '账户目录已变化，请刷新')
        if account_id is None:
            account_id = state['selected_id']
        if account_id is None:
            self.notice_label.setText('请先在账户管理中选择账户。')
            return
        attached_id = self.selected_account['account_id'] if self.selected_account else None
        if state['selected_id'] != account_id or attached_id not in (None, account_id):
            state = self.store.change('select', expected_revision=state['revision'], account_id=account_id,
                                      attached_account_id=attached_id)
        account = next(row for row in state['accounts'] if row['account_id'] == account_id)
        if attached_id == account_id and self.pipe_name == self.store.pipe_name(account):
            self.selected_account = account
            self._account_login = self._read_account_login()
            self.dashboard.reload_accounts()
            self.refresh()
            return
        self._attach_account(account)

    def _attach_account(self, account):
        self.cancel_timed_start()
        self.selected_account=account;self.pipe_name=self.store.pipe_name(account)
        if self._strategy_starter is not None:
            self._strategy_starter.status_timer.stop()
            self._strategy_starter.deleteLater()
            self._strategy_starter = None
        if self._session_dialog is not None:
            self._session_dialog.status_timer.stop()
            self._session_dialog.close()
            self._session_dialog.deleteLater()
            self._session_dialog = None
        self._account_login = self._read_account_login()
        self._boot=None;self.view=None;self.receipt_identity=None;self._stale=True;self._account_key=None
        self.snapshot_published_ns = None
        self._publication_after_ns = 0
        self._observe_connection_recovery(None)
        self._finished_run = None
        self._control_notice=None
        self.home_feedback = self.home_issue = ''
        self._last_account_record = {}
        self._base_cycle_ids = []
        self.monitor_diagnostics = None
        self._diagnostic_write_failed = False
        for grid in (*(self.tables[name] for name in TABLES), self.cycles):
            grid.setRowCount(0)
        self.account_label.setText('账户 · ' + self.display_account()[1])
        self.funds_label.setText('资金未知 · 等待所选账号同步')
        self.connection_label.setText('等待所选账户同步')
        self.connection_detail.setText('尚未连接 · 等待柜台同步')
        self.kernel_label.setText('内核：未知 · 新仓权限：未知')
        self.dashboard.reload_accounts()
        self.dashboard.reset_account_view()
        self._enable_commands(False)
        self._tray.set_status('idle')
        # Child report windows are account-bound and must not silently follow.
        if self._reports_window is not None:
            self._reports_window.close()
            self._reports_window = None
        self.refresh()

    def open_reports(self):
        if not self._runtime_mode:
            super().open_reports()
            return
        from online_trader.desktop.reports import StandaloneReportsWindow
        self.dashboard.account_history.ensure_account_history()
        if self._reports_window is None or not isinstance(self._reports_window, StandaloneReportsWindow):
            if self._reports_window is not None:
                self._reports_window.close()
            self._reports_window = StandaloneReportsWindow(
                self.dashboard.account_history.standalone_report_data,
                refresh_history=lambda: self.dashboard.account_history.request_account_history(force=True),
            )
        else:
            self._reports_window.refresh()
        self._reports_window.show()
        self._reports_window.raise_()
        self._reports_window.activateWindow()

    def open_data(self):
        if self.store is None:
            self.notice_label.setText('请通过 --account-store 指定本产品账户目录，或使用 data desktop。');return
        from online_trader.marketdata import ReferenceStore
        from online_trader.desktop.data import DataDialog
        self._data_dialog=DataDialog(ReferenceStore(self.store.directory/'reference'),self);self._data_dialog.show()

    def arrange_timed_start(self):
        if self._scheduled_start is not None:
            self.cancel_timed_start()
            return
        if self.store is None or self.selected_account is None or self.paired_launcher is not None:
            self.show_home_feedback('请先选择要定时启动的模拟账户。')
            return
        def arrange():
            from online_trader.scheduling.reference import CalibratedClock
            profile = self.current_start_profile()
            settings = profile.to_record()['settings']
            schedule = settings['schedule']
            on_launch = settings['trade']['auto_start_on_launch']
            if not (schedule['enabled'] or on_launch):
                self.show_home_feedback('当前参数未启用定时启动或软件启动时自动启动。')
                return
            message = (f"模拟账户 {self.selected_account['masked_login']}，{len(settings['symbols'])} 个品种。\n"
                       f"北京时间日盘 {schedule['day_start_time']}、夜盘 {schedule['night_start_time']}，"
                       f"补启动 {schedule['catch_up_minutes']} 分钟。\n"
                       "确认后仅启动一次，有效至授时当日北京时间 24:00。")
            if QMessageBox.question(self, '安排定时启动', message) != QMessageBox.Yes:
                return
            self._scheduled_start = {'account_id':self.selected_account['account_id'],
                                     'profile_hash':profile.content_hash, 'ends':None, 'on_launch':on_launch}
            self._schedule_clock = CalibratedClock(lazy=True)
            self.dashboard.parameters.set_timed_start_scheduled(True)
            self.pause_button.setEnabled(True)
            self.show_home_feedback('已安排本次定时启动。')
            self.schedule_timer.start()
            self.check_timed_start(on_launch=on_launch)
        self._action(arrange)

    def cancel_timed_start(self, *, message='已取消本次定时启动。'):
        if self._scheduled_start is not None:
            self._scheduled_start = None
            self._schedule_clock = None
            self.schedule_timer.stop()
            self.dashboard.parameters.set_timed_start_scheduled(False)
            self.show_home_feedback(message)
            if self.view is None:
                self.pause_button.setEnabled(False)

    def check_timed_start(self, now=None, *, on_launch=False):
        scheduled = self._scheduled_start
        if scheduled is None:
            if self._guard_launch:
                self.show_home_feedback('守护已打开工作台，请安排本次策略启动。')
                self._guard_launch = False
            return
        if self._closing or self.selected_account is None or (
                self.selected_account['account_id'] != scheduled['account_id']):
            self.cancel_timed_start()
            return
        if self.view is not None:
            self.cancel_timed_start()
            self.show_home_feedback('原执行器已连接，请在主控核对策略状态。')
            return
        if self._startup_in_progress or self._worker is not None:
            return
        if now is None:
            clock = self._schedule_clock
            if clock is None:
                return
            clock.poll()
            if not clock.entry_ready():
                self.show_home_feedback('等待应用授时后开始核对定时启动。')
                return
            now = clock.now()
        if scheduled['ends'] is None:
            from online_trader.strategy.entry import CHINA_TIME
            local = now.astimezone(CHINA_TIME)
            scheduled['ends'] = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        if now >= scheduled['ends']:
            self.cancel_timed_start()
            return
        on_launch = scheduled.pop('on_launch', on_launch)
        from online_trader.runtime.desktop_bootstrap import timed_start_trigger
        try:
            profile = self.current_start_profile()
            if profile.content_hash != scheduled['profile_hash']:
                raise TraderError('E_REVISION_CONFLICT', '已安排的账号或策略参数发生变化。')
            trigger = timed_start_trigger(profile, now, on_launch=on_launch)
        except TraderError as error:
            self.cancel_timed_start()
            self.show_home_feedback(str(error))
            return
        if trigger:
            self.cancel_timed_start(message=f'定时启动已触发 · {trigger}')
            self.open_session(timed_trigger=trigger, now=now)

    def open_session(self, *, timed_trigger=None, now=None):
        if self.paired_launcher is not None:
            if self._session_dialog is not None and self._session_dialog.scheduled_request is not None:
                self._session_dialog.show()
                self._session_dialog.raise_()
                return
            from online_trader.desktop.session import SessionDialog
            self._session_dialog=SessionDialog(None,None,self,paired_launcher=self.paired_launcher);self._session_dialog.show()
            return
        if self.store is None or self.selected_account is None:
            self.notice_label.setText('请先通过本产品账户管理选择模拟账户。');return
        if self.view is not None:
            self.start_strategy()
            return
        def start_current():
            from online_trader.desktop.startup import StrategyStarter
            if self._strategy_starter is None:
                self._strategy_starter = StrategyStarter(self.store, self.selected_account['account_id'],
                                                        self.dashboard.parameters.profile, self)
            self._strategy_starter.start(timed_trigger=timed_trigger, now=now)
        self._action(start_current)

    def open_settings(self) -> None:
        self.dashboard.parameters.open_parameters()

    def register_parameter_dialog(self, dialog: SettingsDialog) -> None:
        # Keep the StatusWindow inspection reference to the Workbench's dialog.
        self._settings_dialog = dialog

    def restore_startup_parameters(self, profile: DsvProfile) -> None:
        store, _ = self._portable_store_and_account()
        if store is None:
            raise TraderError('E_RUNTIME_CONFIG', '当前未挂载可写配置存储。')
        store.save_profile(profile)

    def current_start_profile(self):
        return self.dashboard.parameters.checked_start_profile()

    def _result(self,result):super()._result(result)

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() == QEvent.Type.WindowStateChange and hasattr(self, '_tray')
                and self.isMinimized() and not event.oldState() & Qt.WindowState.WindowMinimized):
            self._tray.on_minimized()

    def _confirm_and_stop_runtime(self):
        return self._maintenance.confirm_and_stop_runtime()

    def _run_runtime_shutdown(self, shutdown_fn, *, pid=None, view=None, title, label):
        return self._maintenance.run_runtime_shutdown(
            shutdown_fn, pid=pid, view=view, title=title, label=label,
        )

    def save_runtime_parameters(self, candidate_profile):
        return self._maintenance.save_runtime_parameters(candidate_profile)

    def _persist_next_boot_profile(self, store, candidate_profile):
        return self._maintenance.persist_next_boot_profile(store, candidate_profile)

    def _restart_runtime_with_profile(self, store, candidate_profile, *, focus_contracts=()):
        return self._maintenance.restart_runtime_with_profile(
            store, candidate_profile, focus_contracts=focus_contracts,
        )

    def _stop_window_timers(self) -> None:
        if self._session_dialog is not None:
            self._session_dialog.clear_scheduled_start()
        if self._strategy_starter is not None:
            self._strategy_starter.status_timer.stop()
        if self.update_controller is not None:
            self.update_controller.timer.stop()
        self.cancel_timed_start()
        self.monitor_timer.stop()
        self.connection_retry_timer.stop()
        self.timer.stop()

    def closeEvent(self,event):
        if self._runtime_shutdown_in_progress:
            event.ignore()
            return
        if self._strategy_starter is not None and self._strategy_starter.is_preparing():
            self._closing = True
            self.hide()
            event.ignore()
            return
        if self._session_dialog is not None and getattr(self._session_dialog, 'is_preparing', lambda: False)():
            self._closing = True
            self.hide()
            self._session_dialog.hide()
            event.ignore()
            return
        self._tray.save_geometry()
        if not self._closing and self._tray.minimize_on_close():
            event.ignore()
            return
        if not self._confirm_and_stop_runtime():
            self._tray.cancel_exit()
            event.ignore()
            return
        if self._runtime_bootstrap is not None:
            self._runtime_bootstrap.shutdown()
            self._runtime_bootstrap = None
        if self._runtime_coordinator is not None:
            self._runtime_coordinator.close()
        self._stop_window_timers()
        self.dashboard.stop_ui_services()
        monitor_running = self.monitor_worker is not None and self.monitor_worker.isRunning()
        if monitor_running:
            self.monitor_worker.requestInterruption()
        market_read_running = self.dashboard.cancel_background_work()
        if monitor_running or market_read_running:
            self._closing = True
            self.hide()
            event.ignore()
            return
        if self._reports_window is not None:
            self._reports_window.close()
        self._finalize_diagnostic_sink(clean_shutdown=True)
        super().closeEvent(event)

    def _finalize_diagnostic_sink(self, *, clean_shutdown=False):
        """Flush and release the optional Workbench evidence sink idempotently."""
        holder = getattr(self, '_diagnostic_sink_holder', None)
        if holder is not None:
            holder['sink'] = None
        hook = getattr(self, '_diagnostic_excepthook', None)
        previous = getattr(self, '_diagnostic_previous_excepthook', None)
        if hook is not None and sys.excepthook is hook and previous is not None:
            sys.excepthook = previous
        self._diagnostic_excepthook = None
        sink = getattr(self, '_diagnostic_sink', None)
        if sink is None:
            return
        self._diagnostic_sink = None
        if clean_shutdown:
            sink.record(
                'WORKBENCH_STOPPED', component='LIFECYCLE', priority='CRITICAL',
                runtime_boot_id=self._boot,
                account_pseudonym=self._diagnostic_account_pseudonym,
                payload={'runtime_shutdown_verified': bool(self._runtime_shutdown_verified)},
            )
        sink.finalize(
            clean_shutdown=clean_shutdown, snapshot_available=self.view is not None, timeout=1.0)

    def prepare_update_restart(self):
        return self._maintenance.prepare_update_restart()


def run(pipe_name,*,store=None,account_id=None,paired_launcher=None,dsv_config=None,autostart=False,
        update_root=None, notification=None, runtime_view=False, activation_server=None):
    app=QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    restart_for_update = False
    window = None

    def request_restart():
        nonlocal restart_for_update
        window.prepare_update_restart()
        restart_for_update = True
        window._tray.close_window()

    window=WorkbenchWindow(pipe_name,store=store,account_id=account_id,paired_launcher=paired_launcher,
                           dsv_config=dsv_config,use_desktop_dsv=not runtime_view,autostart=autostart,
                           notification=notification,runtime_view=runtime_view,update_root=update_root,
                           update_restart=request_restart if update_root is not None else None)
    window.setAttribute(Qt.WA_DeleteOnClose)
    window.destroyed.connect(app.quit)
    if activation_server is not None:
        activation_server.activation_requested.connect(window._tray.show_window)
    window.show();QTimer.singleShot(0,window.refresh)
    result = app.exec()
    if restart_for_update:
        from online_trader.update_install import RESTART_FOR_UPDATE
        return RESTART_FOR_UPDATE
    return result
