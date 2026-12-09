"""Read-only cached account history, range filters and report export."""

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import threading

from PySide6.QtCore import QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from online_trader.desktop.workbench_ui.formatting import BEIJING, display_value
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord, current_trading_day
from online_trader.desktop.workbench_ui.order_rows import ORDER_HEADERS, TRADE_HEADERS, native_time, time_ns_for_sort
from online_trader.desktop.workbench_ui.tables import populate, table
from online_trader.desktop.workbench_ui.widgets import button, row
from online_trader.errors import TraderError


ACCOUNT_ORDER_HEADERS = ('交易日',) + ORDER_HEADERS + ('来源状态',)
ACCOUNT_TRADE_HEADERS = ('交易日',) + TRADE_HEADERS + ('来源状态',)
HistoryBinding = tuple[str, str, str | None]


class _HistorySyncSignals(QObject):
    """Thread-safe signal bridge from background history sync worker to GUI thread."""

    completed = Signal(object)


def sorted_account_history(records: Iterable[ProjectionRecord]) -> list[ProjectionRecord]:
    """Sort cached account history records newest-first by trading day and timestamp."""
    return sorted(
        records,
        key=lambda item: (
            str(item.get('trading_day') or ''),
            time_ns_for_sort(
                (item.get('fact') or {}).get('source_time_ns') if isinstance(item.get('fact'), dict) else None
            ),
            str(item.get('observed_at_utc') or ''),
            str(item.get('record_id') or ''),
        ),
        reverse=True,
    )


def account_order_cells(record):
    fact = record.get('fact')
    if not isinstance(fact, dict):
        status = {'CONFLICT': '核对冲突'}.get(record.get('status', 'CONFLICT'), record.get('status', '核对冲突'))
        return [record.get('trading_day', '—'), record.get('record_id', '—'), *(['—'] * 9), status]
    offset = {'OPEN': '开仓', 'CLOSE': '平仓', 'CLOSETODAY': '平今', 'CLOSEYESTERDAY': '平昨'}
    state = {
        'FINISHED': '已结束',
        'ALIVE': '挂单',
        'FILLED': '全部成交',
        'CANCELLED': '已撤单',
        'REJECTED': '已拒绝',
        'WORKING': '挂单中',
        'PARTIALLY_FILLED': '部分成交',
    }
    quantity, remaining = fact.get('quantity'), fact.get('remaining')
    return [
        display_value(value)
        for value in (
            record.get('trading_day'),
            fact.get('order_id') or record.get('record_id'),
            fact.get('contract_id'),
            {'BUY': '买', 'SELL': '卖'}.get(fact.get('direction'), fact.get('direction')),
            offset.get(fact.get('offset'), fact.get('offset')),
            quantity,
            remaining,
            fact.get('limit_price'),
            state.get(fact.get('status'), fact.get('status')),
            None,
            f'账本观察 {record.get("observed_at_utc") or "—"}',
            {'ARCHIVED_OBSERVATION': '旧版柜台快照'}.get(record.get('status'), record.get('status')),
        )
    ]


def _commission_text(value: object) -> str | None:
    if value is None:
        return None
    try:
        fee = Decimal(str(value))
    except InvalidOperation:
        return None
    return format(fee, '.2f') if fee.is_finite() else None


def account_trade_cells(record):
    fact = record.get('fact')
    if not isinstance(fact, dict):
        return [
            record.get('trading_day', '—'),
            record.get('record_id', '—'),
            *(['—'] * 7),
            record.get('status', 'CONFLICT'),
        ]
    return [
        display_value(value)
        for value in (
            record.get('trading_day'),
            fact.get('trade_id') or record.get('record_id'),
            fact.get('contract_id'),
            {'BUY': '买', 'SELL': '卖'}.get(fact.get('direction'), fact.get('direction')),
            {'OPEN': '开仓', 'CLOSE': '平仓', 'CLOSETODAY': '平今', 'CLOSEYESTERDAY': '平昨'}.get(
                fact.get('offset'), fact.get('offset')
            ),
            fact.get('quantity'),
            fact.get('price'),
            _commission_text(fact.get('commission')),
            native_time(fact.get('source_time_ns')),
            record.get('status'),
        )
    ]


class AccountHistoryPanel:
    def __init__(
        self,
        parent: QWidget,
        *,
        settings: QSettings,
        get_view: Callable[[], ProjectionRecord | None],
        get_account_key: Callable[[], str | None],
        is_runtime: Callable[[], bool],
        is_closing: Callable[[], bool],
        enqueue: Callable[[dict[str, object]], None],
        reconcile: Callable[[], None],
        notify: Callable[[str], None],
        on_updated: Callable[[], None],
        run_export: Callable[..., bool] | None = None,
        get_sync_context: Callable[[], dict[str, object] | None] | None = None,
    ) -> None:
        self._parent = parent
        self.settings = settings
        self._get_view = get_view
        self._get_account_key = get_account_key
        self._is_runtime = is_runtime
        self._is_closing = is_closing
        self._enqueue = enqueue
        self._reconcile = reconcile
        self._notify = notify
        self._on_updated = on_updated
        self._run_export = run_export
        self._get_sync_context = get_sync_context
        self._sync_signals = _HistorySyncSignals(parent)
        self._sync_signals.completed.connect(self._on_official_sync_complete, Qt.QueuedConnection)
        self._sync_writer = None
        self._sync_buttons = ()
        self._sync_worker = None
        self._sync_worker_key: tuple[str, HistoryBinding | None, str] | None = None
        self._startup_sync_triggered: set[HistoryBinding] = set()
        self.equity_history_status = QLabel('账号历史尚未读取。')
        self.equity_history_status.setWordWrap(True)
        self.account_history_binding: HistoryBinding | None = None
        self.account_history_generation = 0
        self.account_history_request_number = 0
        self.account_history_records = {'funds': {}, 'orders': {}, 'trades': {}}
        self._live_account_snapshot: ProjectionRecord | None = None
        self._staged_history_records: dict[str, dict[tuple, ProjectionRecord]] = {}
        self.account_history_coverage = []
        self.account_history_sync_status: dict[str, dict[str, object]] = {}
        self.account_history_pending = set()
        self.account_history_error = None
        self._refresh_needed = False
        self._startup_history_refreshed = set()
        self._triggered_sync_slots = set()
        self.sync_schedule_timer = QTimer(parent)
        self.sync_schedule_timer.setInterval(15000)
        self.sync_schedule_timer.timeout.connect(self._check_scheduled_account_sync)
        self.account_history_range: tuple[str | None, str | None] = (None, None)
        self._deferred_sync_binding: HistoryBinding | None = None
        self._deferred_startup_binding: HistoryBinding | None = None
        self._sync_refresh_timer = QTimer(parent)
        self._sync_refresh_timer.setSingleShot(True)
        self._sync_refresh_timer.setInterval(800)
        self._sync_refresh_timer.timeout.connect(lambda: self._refresh_deferred(self._deferred_sync_binding))
        self._startup_refresh_timer = QTimer(parent)
        self._startup_refresh_timer.setSingleShot(True)
        self._startup_refresh_timer.setInterval(2500)
        self._startup_refresh_timer.timeout.connect(lambda: self._refresh_deferred(self._deferred_startup_binding))

    def start(self) -> None:
        self.sync_schedule_timer.start()

    def stop(self) -> None:
        self.sync_schedule_timer.stop()
        self._cancel_deferred()
        self._close_sync_worker(background=False)

    def _close_sync_worker(self, *, background: bool = False) -> None:
        worker, self._sync_worker = self._sync_worker, None
        writer, self._sync_writer = self._sync_writer, None
        self._sync_worker_key = None
        self._update_sync_buttons()
        if worker is None and writer is None:
            return

        def _drain() -> None:
            if worker is not None:
                worker.close(timeout=1.5)
            if writer is not None:
                writer.close(timeout=2.0)

        if background:
            threading.Thread(target=_drain, name='account-history-close', daemon=True).start()
        else:
            _drain()

    def _ensure_sync_worker(self, current_day: str | None):
        if self._get_sync_context is None:
            return None, None, '当前运行模式未提供本地历史缓存上下文。'
        ctx = self._get_sync_context()
        if not isinstance(ctx, dict):
            return None, None, '尚未解析到当前账号的历史缓存路径。'
        history_path = ctx.get('history_path')
        account_key = str(ctx.get('account_key') or '')
        provider = str(ctx.get('provider') or '')
        trading_days = tuple(ctx.get('trading_days') or ())
        if not history_path or not account_key:
            return None, None, '历史缓存配置不完整。'
        worker_key = (str(history_path), self._view_binding(), provider)
        if self._sync_worker is not None and self._sync_worker_key == worker_key:
            self._sync_worker.update_calendar(
                current_trading_day=current_day,
                trading_days_calendar=trading_days if trading_days else None,
            )
            return self._sync_worker, ctx, None
        self._close_sync_worker(background=True)
        from online_trader.runtime.account_cache import BrokerHistoryWriter
        from online_trader.runtime.history_sync import (
            AccountChannelUnavailableSource,
            AccountHistorySyncWorker,
            SimNowCtpHistorySource,
        )

        writer = BrokerHistoryWriter(history_path, account_key, provider)
        credentials = ctx.get('credentials')
        if provider == 'TQ_SIMNOW' and credentials is not None:
            source = SimNowCtpHistorySource(
                credential_source=credentials,
                trading_days_calendar=trading_days,
                known_contracts=tuple(ctx.get('known_contracts') or ()),
            )
        else:
            source = AccountChannelUnavailableSource(provider=provider or 'UNKNOWN')
        worker = AccountHistorySyncWorker(
            writer,
            account_key=account_key,
            provider=provider,
            source=source,
            trading_days_calendar=trading_days,
            current_trading_day=current_day,
            calendar_reader=ctx.get('calendar_reader'),
            on_complete=lambda results: self._emit_sync_completed(results | {'worker_key': worker_key}),
        )
        self._sync_writer = writer
        self._sync_worker = worker
        self._sync_worker_key = worker_key
        return worker, ctx, None

    def _emit_sync_completed(self, results: dict) -> None:
        if not self._is_closing():
            self._sync_signals.completed.emit(results)

    def _on_official_sync_complete(self, results: object) -> None:
        if (self._is_closing() or not isinstance(results, dict) or self._sync_worker_key is None
                or results.get('worker_key') != self._sync_worker_key
                or self._sync_worker_key[1] != self._view_binding()):
            return
        self._update_sync_buttons()
        if results.get('error') and not results.get('days'):
            self.account_history_error = str(results['error'])
            self._render_account_history()
            return
        if results.get('write_failed'):
            days = results.get('days') if isinstance(results.get('days'), dict) else {}
            failed_days_by_cat: dict[str, list[str]] = {}
            reason_by_cat: dict[str, str] = {}
            for day, per_cat in sorted(days.items()):
                if not isinstance(per_cat, dict):
                    continue
                for cat, item in per_cat.items():
                    if isinstance(item, dict) and item.get('status') == 'FAILED':
                        failed_days_by_cat.setdefault(cat, []).append(str(day))
                        if item.get('reason'):
                            reason_by_cat[cat] = str(item['reason'])
            fallback_reason = str(results.get('error') or '历史缓存写入失败。')
            for cat in ('TRADES', 'POSITIONS', 'FUNDS'):
                if cat in failed_days_by_cat:
                    self.account_history_sync_status[cat] = {
                        'status': 'FAILED',
                        'failed_days': failed_days_by_cat[cat],
                        'reason': reason_by_cat.get(cat) or fallback_reason,
                    }
            self.account_history_error = fallback_reason
            self._render_account_history()
            return
        self.account_history_error = None
        self.request_account_history(force=True)

    def reset(self) -> None:
        self._cancel_deferred()
        self._close_sync_worker(background=True)
        self._startup_sync_triggered.clear()
        self.account_history_range = (None, None)
        self.account_history_binding = None
        self.account_history_generation += 1
        self.account_history_records = {'funds': {}, 'orders': {}, 'trades': {}}
        self._live_account_snapshot = None
        self._staged_history_records = {}
        self.account_history_coverage = []
        self.account_history_pending.clear()
        self.account_history_error = None
        self._refresh_needed = False
        self._set_account_history_status('账号历史尚未读取。')
        self._sync_day_combos(
            (self.account_order_from, self.account_order_to, self.account_trade_from, self.account_trade_to),
            (),
        )
        populate(self.account_history_orders, [])
        populate(self.account_history_trades, [])

    def _cancel_deferred(self) -> None:
        self._sync_refresh_timer.stop()
        self._startup_refresh_timer.stop()
        self._deferred_sync_binding = None
        self._deferred_startup_binding = None

    def _view_binding(self) -> HistoryBinding | None:
        view = self._get_view()
        if view is None:
            return None
        return view['account_key'], view['kernel_boot_id'], current_trading_day(view)

    def _refresh_deferred(self, binding: HistoryBinding | None) -> None:
        if binding is not None and binding == self._view_binding() and not self._is_closing():
            self.request_account_history(force=True)

    def _accepts_response(self, response: ProjectionRecord) -> bool:
        binding = self.account_history_binding
        request_id = response.get('request_id')
        matches_request = (
            binding is not None
            and response.get('history_generation') == self.account_history_generation
            and tuple(response.get('history_binding') or ()) == binding
            and request_id in self.account_history_pending
        )
        if not matches_request:
            return False
        if binding != self._view_binding():
            self.account_history_pending.discard(request_id)
            self._refresh_needed = True
            return False
        return True

    def build_orders(self, layout: QVBoxLayout) -> None:
        self.account_history_status = QLabel('账号历史尚未读取。')
        self.account_history_status.setTextFormat(Qt.PlainText)
        self.account_history_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.account_order_from = QComboBox()
        self.account_order_to = QComboBox()
        for box in (self.account_order_from, self.account_order_to):
            box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(10)
            box.addItem('全部')
            box.currentTextChanged.connect(self._render_account_history_tables)
        layout.addLayout(
            row(
                QLabel('起'),
                self.account_order_from,
                QLabel('止'),
                self.account_order_to,
                button('刷新', lambda: self.request_account_history(force=True)),
                button(
                    '导出委托历史',
                    lambda: self.export_account_history_table(
                        'orders',
                        title='导出账号委托历史',
                        default_name='账号委托历史.xlsx',
                        sheet_name='账号委托历史',
                        from_combo=self.account_order_from,
                        to_combo=self.account_order_to,
                    ),
                ),
            )
        )
        layout.addWidget(self.account_history_status)
        self.account_history_orders = table(ACCOUNT_ORDER_HEADERS)
        self.account_history_orders.setObjectName('dashboardGrid')
        self.account_history_orders.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        layout.addWidget(self.account_history_orders)

    def build_trades(self, layout: QVBoxLayout) -> None:
        self.account_trade_history_status = QLabel('账号历史尚未读取。')
        self.account_trade_history_status.setTextFormat(Qt.PlainText)
        self.account_trade_history_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.account_trade_from = QComboBox()
        self.account_trade_to = QComboBox()
        for box in (self.account_trade_from, self.account_trade_to):
            box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(10)
            box.addItem('全部')
            box.currentTextChanged.connect(self._render_account_history_tables)
        self.sync_schedule_enabled = QCheckBox('定时同步')
        self.sync_schedule_enabled.setChecked(
            bool(self.settings.value('account_history/scheduled_sync_enabled', True, type=bool))
        )
        self.auto_startup_sync_enabled = QCheckBox('启动时自动回溯')
        self.auto_startup_sync_enabled.setChecked(
            bool(self.settings.value('account_history/auto_startup_sync_enabled', False, type=bool))
        )
        self.auto_startup_sync_enabled.toggled.connect(self._save_sync_schedule)
        self.sync_schedule_time = QLineEdit(
            str(self.settings.value('account_history/scheduled_sync_time', '15:00') or '15:00')
        )
        self.sync_schedule_time.setPlaceholderText('HH:MM（如 15:00,02:30）')
        self.sync_schedule_time.setFixedWidth(120)
        self.sync_schedule_enabled.toggled.connect(self._save_sync_schedule)
        self.sync_schedule_time.editingFinished.connect(self._save_sync_schedule)
        layout.addLayout(
            row(
                QLabel('起'),
                self.account_trade_from,
                QLabel('止'),
                self.account_trade_to,
                button('刷新', lambda: self.request_account_history(force=True)),
                button(
                    '导出成交历史',
                    lambda: self.export_account_history_table(
                        'trades',
                        title='导出账号成交历史',
                        default_name='账号成交历史.xlsx',
                        sheet_name='账号成交历史',
                        from_combo=self.account_trade_from,
                        to_combo=self.account_trade_to,
                    ),
                ),
            )
        )
        self._sync_buttons = (
            button('同步历史结算单', lambda: self.sync_official_history(full=False)),
            button('全量同步', lambda: self.sync_official_history(full=True)),
        )
        layout.addLayout(row(
            *self._sync_buttons, self.sync_schedule_enabled, self.sync_schedule_time, self.auto_startup_sync_enabled,
        ))
        layout.addWidget(self.account_trade_history_status)
        self.account_history_trades = table(ACCOUNT_TRADE_HEADERS)
        self.account_history_trades.setObjectName('dashboardGrid')
        self.account_history_trades.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        layout.addWidget(self.account_history_trades)

    def _update_sync_buttons(self) -> None:
        busy = self._sync_worker is not None and self._sync_worker.running
        for button in self._sync_buttons:
            button.setDisabled(busy)
            button.setToolTip('历史结算单同步中…' if busy else '')

    def _save_sync_schedule(self):
        self.settings.setValue('account_history/scheduled_sync_enabled', self.sync_schedule_enabled.isChecked())
        self.settings.setValue('account_history/scheduled_sync_time', self.sync_schedule_time.text().strip() or '15:00')
        if getattr(self, 'auto_startup_sync_enabled', None) is not None:
            self.settings.setValue(
                'account_history/auto_startup_sync_enabled',
                self.auto_startup_sync_enabled.isChecked(),
            )

    def _check_scheduled_account_sync(self):
        if self._is_closing() or not getattr(self, 'sync_schedule_enabled', None):
            return
        if not self.sync_schedule_enabled.isChecked():
            return
        if not self._is_runtime() or self._get_view() is None:
            return
        now_bj = datetime.now(BEIJING)
        hhmm = now_bj.strftime('%H:%M')
        targets = {
            part.strip() for part in self.sync_schedule_time.text().replace('，', ',').split(',') if part.strip()
        }
        if hhmm not in targets:
            return
        slot = (now_bj.strftime('%Y-%m-%d'), hhmm)
        if slot in self._triggered_sync_slots:
            return
        self._triggered_sync_slots.add(slot)
        self.sync_official_history(full=False)

    def sync_account_trades_now(self):
        self.sync_official_history(full=False)

    def sync_official_history(self, *, full: bool = False) -> bool:
        if not self._is_runtime() or self._get_view() is None:
            self._set_account_history_status('尚未连接到 Runtime，无法同步官方历史结算单。')
            return False
        binding = self._view_binding()
        current_day = binding[2] if binding is not None else None
        if current_day is None:
            self._set_account_history_status('等待 Runtime 确认柜台交易日后再同步历史结算单。')
            return False
        worker, ctx, err = self._ensure_sync_worker(current_day)
        if worker is None or ctx is None:
            self._set_account_history_status(err or '无法初始化历史结算单同步任务。')
            return False
        trading_days = tuple(ctx.get('trading_days') or ())
        if full:
            started, reason = worker.request_full_sync(
                current_trading_day=current_day,
                trading_days_calendar=trading_days,
            )
            label = '最近一年历史结算单'
        else:
            start = self.account_trade_from.currentText() if getattr(self, 'account_trade_from', None) else '全部'
            end = self.account_trade_to.currentText() if getattr(self, 'account_trade_to', None) else '全部'
            if start != '全部' or end != '全部':
                from_day = start if start != '全部' else (self.account_history_range[0] or end)
                to_day = end if end != '全部' else current_day
                try:
                    started, reason = worker.request_range_sync(
                        from_day,
                        to_day,
                        current_trading_day=current_day,
                        trading_days_calendar=trading_days,
                    )
                except TraderError as error:
                    self._set_account_history_status(f'历史同步区间无效：{error}')
                    return False
                label = f'{from_day} 至 {to_day} 历史结算单'
            else:
                started, reason = worker.request_startup_sync(
                    current_day,
                    trading_days,
                    count=5,
                )
                label = '最近 5 个已结束交易日官方结算单'
        self._update_sync_buttons()
        if not started:
            self._set_account_history_status(reason or '未能启动历史结算单同步。')
            return False
        self._set_account_history_status(f'正在后台同步{label}（当日由实时柜台视图展示）…')
        return True

    def ensure_account_history(self) -> None:
        self.request_account_history(force=False)

    def request_live_account_snapshot(self) -> None:
        self.ensure_account_history()
        binding = self._view_binding()
        if (
            not self._is_runtime()
            or self._is_closing()
            or binding is None
            or self.account_history_binding != binding
            or self.account_history_pending
        ):
            return
        self._enqueue_live_account_snapshot()

    def request_account_history(self, *, force: bool = False) -> None:
        binding = self._view_binding()
        if not self._is_runtime() or self._is_closing() or binding is None:
            return
        day = binding[2]
        if day is None:
            self._set_account_history_status('等待 Runtime 确认柜台交易日。')
            return
        try:
            last = datetime.strptime(day, '%Y-%m-%d').date()
        except (TypeError, ValueError):
            self._set_account_history_status('Runtime 返回的柜台交易日无效。')
            return
        same_binding = self.account_history_binding == binding
        if self.account_history_pending and same_binding:
            self._refresh_needed |= force
            return
        if (
            not (force or self._refresh_needed)
            and same_binding
            and (self.account_history_coverage or self.account_history_error)
        ):
            return
        old_account = self.account_history_binding[0] if self.account_history_binding else None
        self.account_history_binding = binding
        self.account_history_generation += 1
        self.account_history_pending.clear()
        self._staged_history_records = {'funds': {}, 'orders': {}, 'trades': {}}
        self.account_history_error = None
        self._refresh_needed = False
        if old_account not in (None, binding[0]):
            self.account_history_records = {'funds': {}, 'orders': {}, 'trades': {}}
            self._live_account_snapshot = None
            self.account_history_coverage = []
            self.account_history_sync_status = {}
        first = last - timedelta(days=365)
        self.account_history_range = (first.isoformat(), last.isoformat())
        self._set_account_history_status('正在读取官方历史结算缓存…')
        auto_startup = (
            self.auto_startup_sync_enabled.isChecked()
            if getattr(self, 'auto_startup_sync_enabled', None) is not None
            else bool(self.settings.value('account_history/auto_startup_sync_enabled', False, type=bool))
        )
        if auto_startup and binding not in self._startup_sync_triggered and self._get_sync_context is not None:
            self._startup_sync_triggered.add(binding)
            worker, ctx, _err = self._ensure_sync_worker(day)
            if worker is not None and ctx is not None:
                worker.request_startup_sync(day, tuple(ctx.get('trading_days') or ()), count=5)
        for section in ('coverage', 'funds', 'orders', 'trades'):
            self._enqueue_account_history(section, None)
        self._enqueue_live_account_snapshot()

    def _enqueue_live_account_snapshot(self) -> None:
        self._live_account_snapshot = None
        self.account_history_request_number += 1
        request_id = f'{self.account_history_generation}:{self.account_history_request_number}'
        request = {
            'kind': 'account',
            'request_id': request_id,
            'history_generation': self.account_history_generation,
            'history_binding': self.account_history_binding,
        }
        try:
            self._enqueue(request)
        except TraderError:
            pass

    def apply_live_account_snapshot(self, response: ProjectionRecord) -> None:
        binding = self.account_history_binding
        if (
            binding is None
            or response.get('history_generation') != self.account_history_generation
            or tuple(response.get('history_binding') or ()) != binding
            or binding != self._view_binding()
        ):
            return
        value = response.get('value')
        if (
            not isinstance(value, dict)
            or value.get('account_key') != binding[0]
            or value.get('status') != 'READY'
        ):
            if self._live_account_snapshot is not None:
                self._live_account_snapshot = None
                self._on_reports_changed()
            return
        self._live_account_snapshot = value
        self._on_reports_changed()

    def fail_live_account_snapshot(self, response: ProjectionRecord) -> None:
        binding = self.account_history_binding
        if (
            binding is None
            or response.get('history_generation') != self.account_history_generation
            or tuple(response.get('history_binding') or ()) != binding
            or binding != self._view_binding()
        ):
            return
        if self._live_account_snapshot is not None:
            self._live_account_snapshot = None
            self._on_reports_changed()

    def _enqueue_account_history(self, section, cursor):
        self.account_history_request_number += 1
        request_id = f'{self.account_history_generation}:{self.account_history_request_number}'
        request = {
            'kind': 'history',
            'request_id': request_id,
            'section': section,
            'history_generation': self.account_history_generation,
            'history_binding': self.account_history_binding,
            'parameters': {
                'from_day': self.account_history_range[0],
                'to_day': self.account_history_range[1],
                'section': section,
                'cursor': cursor,
                'limit': 200,
            },
        }
        self.account_history_pending.add(request_id)
        try:
            self._enqueue(request)
        except TraderError as error:
            self.account_history_pending.discard(request_id)
            self._staged_history_records.pop(section, None)
            self.account_history_error = error.code
            self._render_account_history()

    def apply_account_history(self, response: ProjectionRecord) -> None:
        if not self._accepts_response(response):
            return
        request_id = response.get('request_id')
        self.account_history_pending.discard(request_id)
        value = response.get('value')
        section = response.get('section')
        if (
            not isinstance(value, dict)
            or value.get('account_key') != self.account_history_binding[0]
            or value.get('schema_version') != 'ONLINE_TRADER_ACCOUNT_DAY_HISTORY/1'
        ):
            self._staged_history_records.pop(section, None)
            self.account_history_error = 'E_SCHEMA'
            self._render_account_history()
            return
        self.account_history_coverage = value.get('coverage', [])
        if isinstance(value.get('sync_status'), dict):
            self.account_history_sync_status = dict(value['sync_status'])
        cursor = value.get('next_cursor')
        if section in self.account_history_records:
            staged = self._staged_history_records.setdefault(section, {})
            for record in value.get('records', []):
                key = (record.get('trading_day'), record.get('gateway_identity'), record.get('record_id'))
                staged[key] = record
            if not cursor:
                self.account_history_records[section] = self._staged_history_records.pop(section, {})
        if cursor:
            self._enqueue_account_history(section, cursor)
        elif (
            section == 'trades'
            and not self.account_history_records['trades']
            and self.account_history_binding not in self._startup_history_refreshed
        ):
            self._startup_history_refreshed.add(self.account_history_binding)
            self._deferred_startup_binding = self.account_history_binding
            self._startup_refresh_timer.start()
        self._render_account_history()

    def fail_account_history(self, response: ProjectionRecord) -> None:
        if not self._accepts_response(response):
            return
        self.account_history_pending.discard(response.get('request_id'))
        self._staged_history_records.pop(response.get('section'), None)
        self.account_history_error = response.get('code') or 'E_RUNTIME_QUERY'
        self._render_account_history()

    def _set_account_history_status(self, text, *, details=None, order_status=None):
        for name in ('account_history_status', 'account_trade_history_status', 'equity_history_status'):
            label = getattr(self, name, None)
            if label is not None:
                label.setText(order_status if name == 'account_history_status' and order_status is not None else text)
                label.setToolTip(details if details is not None else text)

    def _render_account_history(self):
        if self._refresh_needed and not self.account_history_pending:
            self._deferred_startup_binding = self.account_history_binding
            self._startup_refresh_timer.start()
        coverage = self.account_history_coverage
        complete = sum(item.get('status') in {'COMPLETE', 'OBSERVED_PARTIAL'} for item in coverage)
        partial = sum(item.get('status') in {'PARTIAL', 'OBSERVED_INCOMPLETE'} for item in coverage)
        failed = sum(item.get('status') == 'FAILED' for item in coverage)
        missing = sum(item.get('status') == 'NOT_OBSERVED' for item in coverage)
        details = (
            f'官方历史结算覆盖：完整 {complete} 日，部分/失败 {partial + failed} 日，未同步 {missing} 日。'
        )
        sync_summary = self._format_sync_status_summary()
        if sync_summary:
            details += '\n' + sync_summary
        status = f"已读取成交 {len(self.account_history_records['trades'])} 笔"
        if partial or failed:
            status += f' · {partial + failed} 日同步不完整'
        order_status = f"旧版柜台快照 · 委托 {len(self.account_history_records['orders'])} 笔"
        if self.account_history_pending:
            status = '正在读取历史…'
            order_status = status
        if self.account_history_error:
            status = '历史更新失败 · 已保留上次结果'
            order_status = status
            details = f'{self.account_history_error}\n{details}'
        self._set_account_history_status(status, details=details, order_status=order_status)
        order_days = sorted(
            {
                item.get('trading_day')
                for item in self.account_history_records['orders'].values()
                if item.get('trading_day')
            }
        )
        trade_days = sorted(
            {
                item.get('trading_day')
                for item in self.account_history_records['trades'].values()
                if item.get('trading_day')
            }
        )
        self._sync_day_combos((self.account_order_from, self.account_order_to), order_days)
        self._sync_day_combos((self.account_trade_from, self.account_trade_to), trade_days)
        self._render_account_history_tables()
        self._on_updated()

    def _format_sync_status_summary(self) -> str:
        sync_map = getattr(self, 'account_history_sync_status', None)
        if not isinstance(sync_map, dict) or not sync_map:
            return ''
        labels = {'TRADES': '成交', 'POSITIONS': '持仓', 'FUNDS': '资金'}
        states = {
            'RUNNING': '同步中',
            'COMPLETE': '已完成',
            'COMPLETE_EMPTY': '无记录',
            'PARTIAL': '部分完成',
            'FAILED': '失败',
            'UNAVAILABLE': '暂不可用',
        }
        parts = []
        for key in ('TRADES', 'POSITIONS', 'FUNDS'):
            item = sync_map.get(key)
            if not isinstance(item, dict):
                continue
            state = str(item.get('status') or '')
            state_label = states.get(state, state or '未知')
            count = item.get('record_count')
            failed_days = item.get('failed_days') or []
            if state == 'COMPLETE' and isinstance(count, int):
                parts.append(f'{labels[key]}={state_label}({count}条)')
            elif state in {'PARTIAL', 'FAILED'} and failed_days:
                parts.append(f'{labels[key]}={state_label}(失败:{",".join(str(d) for d in failed_days)})')
            else:
                parts.append(f'{labels[key]}={state_label}')
        return ('历史回溯：' + '、'.join(parts) + '。') if parts else ''

    @staticmethod
    def _sync_day_combos(combos, days):
        entries = ['全部', *days]
        for combo in combos:
            if [combo.itemText(i) for i in range(combo.count())] != entries:
                selected = combo.currentText()
                combo.blockSignals(True)
                combo.clear()
                combo.addItems(entries)
                combo.setCurrentText(selected if selected in entries else '全部')
                combo.blockSignals(False)

    def _filtered_account_history_records(self, section, from_combo=None, to_combo=None):
        first, last = self.account_history_range
        start = from_combo.currentText() if from_combo is not None else '全部'
        end = to_combo.currentText() if to_combo is not None else '全部'
        if start != '全部' and end != '全部' and start > end:
            return []

        def inside(item):
            day = item.get('trading_day') or ''
            if first and day < first:
                return False
            if last and day > last:
                return False
            if start != '全部' and day < start:
                return False
            if end != '全部' and day > end:
                return False
            return True

        return sorted_account_history(filter(inside, self.account_history_records[section].values()))

    def _render_account_history_tables(self, *_args):
        orders = self._filtered_account_history_records(
            'orders', getattr(self, 'account_order_from', None), getattr(self, 'account_order_to', None)
        )
        trades = self._filtered_account_history_records(
            'trades', getattr(self, 'account_trade_from', None), getattr(self, 'account_trade_to', None)
        )
        populate(self.account_history_orders, (account_order_cells(item) for item in orders))
        populate(self.account_history_trades, (account_trade_cells(item) for item in trades))

    def standalone_report_data(self, from_day: str | None = None, to_day: str | None = None) -> ProjectionRecord:
        from online_trader.runtime.export import build_standalone_report

        account_key = (
            (self._get_view() or {}).get('account_key')
            or (self.account_history_binding[0] if self.account_history_binding else None)
            or self._get_account_key()
            or 'UNKNOWN'
        )
        return build_standalone_report(
            account_key,
            funds_records=list(self.account_history_records['funds'].values()),
            order_records=list(self.account_history_records['orders'].values()),
            trade_records=list(self.account_history_records['trades'].values()),
            coverage=self.account_history_coverage,
            view=self._get_view(),
            live_snapshot=self._live_account_snapshot,
            from_day=from_day,
            to_day=to_day,
        )

    def export_account_history_table(self, section, *, title, default_name, sheet_name, from_combo=None, to_combo=None):
        from online_trader.runtime.export import STANDALONE_REPORT_TABLES, export_table

        start = from_combo.currentText() if from_combo is not None else '全部'
        end = to_combo.currentText() if to_combo is not None else '全部'
        if start != '全部' and end != '全部' and start > end:
            QMessageBox.warning(self._parent, title, '起始交易日不能晚于结束交易日，请调整筛选区间。')
            return
        self.request_live_account_snapshot()
        from_day = None if start == '全部' else start
        to_day = None if end == '全部' else end
        report = self.standalone_report_data(from_day, to_day)
        records = report.get(section, [])
        if not records:
            QMessageBox.information(self._parent, title, '当前筛选区间下没有可导出的记录。')
            return
        path, _ = QFileDialog.getSaveFileName(self._parent, title, default_name, 'Excel (*.xlsx);;CSV (*.csv)')
        if not path:
            return
        report = self.standalone_report_data(from_day, to_day)
        records = report.get(section, [])
        spec = STANDALONE_REPORT_TABLES[section]
        headers = [label for _, label, _ in spec]
        numeric_cols = [label for _, label, is_num in spec if is_num]
        rows = [[item.get(field) for field, _, _ in spec] for item in records]
        row_count = len(rows)

        def _export_task():
            return export_table(
                headers,
                rows,
                path,
                sheet_name=sheet_name,
                numeric_columns=numeric_cols,
                overwrite=True,
            )

        def _on_success(saved) -> None:
            self._notify(f'已导出：{saved.name}')
            QMessageBox.information(self._parent, title, f'已成功导出 {row_count} 条记录：\n{saved}')

        def _on_error(code: str, message: str) -> None:
            QMessageBox.warning(self._parent, title, f'{message}（{code}）')

        if self._run_export is not None:
            self._run_export(
                _export_task,
                on_success=_on_success,
                on_error=_on_error,
                on_busy=lambda: self._notify('已有导出任务正在进行，请稍候。'),
            )
            return
        try:
            saved = _export_task()
            _on_success(saved)
        except TraderError as error:
            _on_error(error.code, str(error))

    def export_standalone_daily_report_dialog(self) -> None:
        from online_trader.runtime.export import _validate_day, export_standalone_daily_report

        self.request_live_account_snapshot()
        report = self.standalone_report_data(None, None)
        days = sorted(report.get('days', []), reverse=True)
        view = self._get_view()
        current_day = current_trading_day(view) if view is not None else None
        if current_day and current_day not in days:
            days = [current_day, *days]
        if days:
            day, ok = QInputDialog.getItem(
                self._parent, '导出日报', '选择或输入柜台交易日（YYYY-MM-DD）', days, 0, True
            )
        else:
            day, ok = QInputDialog.getText(self._parent, '导出空白日报', '柜台交易日（YYYY-MM-DD）')
        if not ok:
            return
        try:
            day = _validate_day(day.strip())
        except TraderError as error:
            QMessageBox.warning(self._parent, '导出日报', str(error))
            return
        target, _ = QFileDialog.getSaveFileName(self._parent, '保存日报', f'日报_{day}.xlsx', 'Excel (*.xlsx)')
        if not target:
            return
        report = self.standalone_report_data(None, None)

        def _daily_task():
            return export_standalone_daily_report(report, target, day, allow_empty=True, overwrite=True)

        def _on_daily_success(saved) -> None:
            self._notify(f'已导出日报：{saved.name}')
            QMessageBox.information(self._parent, '导出日报', f'已成功导出 {day} 交易日报：\n{saved}')

        def _on_daily_error(code: str, message: str) -> None:
            QMessageBox.warning(self._parent, '导出日报', f'{message}（{code}）')

        if self._run_export is not None:
            self._run_export(
                _daily_task,
                on_success=_on_daily_success,
                on_error=_on_daily_error,
                on_busy=lambda: self._notify('已有导出任务正在进行，请稍候。'),
            )
            return
        try:
            saved = _daily_task()
            _on_daily_success(saved)
        except TraderError as error:
            _on_daily_error(error.code, str(error))

    def equity_daily(self) -> list[ProjectionRecord]:
        """Merge broker-observed funds history with the current owner projection by trading day."""
        merged = {}
        first, last = getattr(self, 'account_history_range', (None, None))
        for record in self.account_history_records['funds'].values():
            day, fact = record.get('trading_day'), record.get('fact')
            if (
                record.get('status') not in {'SYNCED', 'OBSERVED'}
                or not isinstance(fact, dict)
                or not day
                or (first and day < first)
                or (last and day > last)
            ):
                continue
            merged[day] = fact | {
                'trading_day': day,
                'observed_at_utc': record.get('observed_at_utc'),
                'complete': True,
                'source': 'OFFICIAL_SETTLEMENT',
            }
        for record in (self._get_view() or {}).get('equity_history', []):
            merged[record['trading_day']] = record
        return [merged[day] for day in sorted(merged)]
