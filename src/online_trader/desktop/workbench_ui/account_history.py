"""Read-only cached account history, range filters and report export."""

from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future
from datetime import date, datetime, timedelta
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
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from online_trader.desktop.workbench_ui.formatting import BEIJING, display_value
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord, current_trading_day
from online_trader.desktop.workbench_ui.order_rows import TRADE_HEADERS, native_time, time_ns_for_sort
from online_trader.desktop.workbench_ui.tables import populate, table
from online_trader.desktop.workbench_ui.widgets import button, row
from online_trader.errors import TraderError


ACCOUNT_TRADE_HEADERS = ('交易日',) + TRADE_HEADERS + ('来源状态',)
HistoryBinding = tuple[str, str, str | None]
LiveTradeKey = tuple[str, str, str, str, str]
_VALID_OFFSETS = frozenset({'OPEN', 'CLOSE', 'CLOSETODAY', 'CLOSEYESTERDAY'})
_TRADE_STATUS_LABELS = {
    'SYNCED': '官方结算单',
    'LIVE_SYNC': '今日成交同步',
    'OBSERVED': '柜台快照',
    'CURRENT_SESSION': '当前会话',
}


def _valid_iso_day(value: object) -> str | None:
    if type(value) is not str or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _normalize_confirmed_trade(
    item: Mapping[str, object],
    *,
    expected_day: str | None = None,
) -> tuple[LiveTradeKey, dict[str, object]] | None:
    """Normalize a broker/session trade that already carries a confirmed trading_day."""
    if not isinstance(item, Mapping):
        return None
    day = _valid_iso_day(item.get('trading_day'))
    if day is None or (expected_day is not None and day != expected_day):
        return None
    contract_id = str(item.get('contract_id') or '').strip()
    if '.' not in contract_id.strip('.'):
        return None
    raw_dir = str(item.get('direction') or '').strip().upper()
    effect = str(item.get('effect') or '').strip().upper()
    if raw_dir in {'BUY', 'SELL'}:
        direction = raw_dir
    elif raw_dir in {'LONG', 'SHORT'}:
        is_open = effect == 'OPEN'
        direction = 'BUY' if (raw_dir == 'LONG') == is_open else 'SELL'
    else:
        return None
    raw_offset = str(item.get('offset') or item.get('offset_kind') or effect).strip().upper()
    if raw_offset == 'REDUCE':
        raw_offset = 'CLOSE'
    if raw_offset not in _VALID_OFFSETS:
        return None
    trade_id = str(item.get('trade_id') or item.get('native_trade_id') or '').strip()
    trade_key = item.get('trade_key')
    if not trade_id and isinstance(trade_key, (list, tuple)) and len(trade_key) >= 3:
        trade_id = str(trade_key[2] or '').strip()
    if not trade_id:
        return None
    order_id = str(item.get('order_id') or item.get('native_order_id') or '').strip()
    if not order_id and isinstance(trade_key, (list, tuple)) and len(trade_key) >= 2:
        order_id = str(trade_key[1] or '').strip()
    if not order_id:
        order_id = str(item.get('child_order_id') or '').strip()
    raw_qty = item.get('quantity')
    if type(raw_qty) is bool or raw_qty is None:
        return None
    try:
        qty = int(raw_qty)
    except (TypeError, ValueError):
        return None
    if qty <= 0:
        return None
    raw_price = item.get('price')
    price = str(raw_price).strip() if raw_price is not None else ''
    if not price:
        return None
    source_ns = item.get('source_time_ns')
    source_time_ns = str(source_ns).strip() if source_ns not in (None, '', 0, '0') else None
    key: LiveTradeKey = (day, contract_id, direction, raw_offset, trade_id)
    record: dict[str, object] = {
        'trading_day': day,
        'trade_id': trade_id,
        'order_id': order_id or None,
        'contract_id': contract_id,
        'direction': direction,
        'offset': raw_offset,
        'quantity': qty,
        'price': price,
        'commission': item.get('commission'),
        'source_time_ns': source_time_ns,
    }
    return key, record


def _collect_confirmed_today_trades(
    trading_day: str,
    *,
    live_snapshot: Mapping[str, object] | None = None,
    view: Mapping[str, object] | None = None,
) -> tuple[list[LiveTradeKey], list[dict[str, object]]]:
    """Collect deduplicated trades whose trading_day is already confirmed as ``trading_day``."""
    merged: dict[LiveTradeKey, dict[str, object]] = {}
    if isinstance(live_snapshot, Mapping):
        for item in live_snapshot.get('trades') or ():
            normalized = _normalize_confirmed_trade(item, expected_day=trading_day)
            if normalized is not None:
                merged[normalized[0]] = normalized[1]
    if isinstance(view, Mapping):
        for item in view.get('trades') or ():
            normalized = _normalize_confirmed_trade(item, expected_day=trading_day)
            if normalized is not None:
                merged.setdefault(normalized[0], normalized[1])
    keys = sorted(merged)
    return keys, [merged[key] for key in keys]


class _HistorySyncSignals(QObject):
    """Thread-safe signal bridge from background history sync worker to GUI thread."""

    completed = Signal(object)
    today_trades_written = Signal(object)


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
            _TRADE_STATUS_LABELS.get(record.get('status'), record.get('status')),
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
        self._sync_signals.today_trades_written.connect(self._on_today_trades_written, Qt.QueuedConnection)
        self._sync_writer = None
        self._sync_buttons = ()
        self._today_sync_buttons: list[QPushButton] = []
        self._today_sync_status_labels: list[QLabel] = []
        self._today_sync_pending: dict[str, object] | None = None
        self._persisted_live_trade_keys: set[LiveTradeKey] = set()
        self._persisted_live_trade_account: str | None = None
        self._sync_worker = None
        self._sync_worker_key: tuple[str, HistoryBinding | None, str] | None = None
        self._startup_sync_triggered: set[HistoryBinding] = set()
        self.equity_history_status = QLabel('账号历史尚未读取。')
        self.equity_history_status.setWordWrap(True)
        self.account_history_binding: HistoryBinding | None = None
        self.account_history_generation = 0
        self.account_history_request_number = 0
        self.account_history_records = {'funds': {}, 'trades': {}}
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
        self._today_sync_pending = None
        self._update_sync_buttons()
        self._update_today_sync_buttons()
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
        self._persisted_live_trade_keys.clear()
        self._persisted_live_trade_account = None
        self.account_history_range = (None, None)
        self.account_history_binding = None
        self.account_history_generation += 1
        self.account_history_records = {'funds': {}, 'trades': {}}
        self._live_account_snapshot = None
        self._staged_history_records = {}
        self.account_history_coverage = []
        self.account_history_pending.clear()
        self.account_history_error = None
        self._refresh_needed = False
        self._set_account_history_status('账号历史尚未读取。')
        self._set_today_sync_status('')
        self._sync_day_combos(
            (self.account_trade_from, self.account_trade_to),
            (),
        )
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

    def register_today_sync_button(
        self,
        sync_button: QPushButton,
        *,
        status_label: QLabel | None = None,
    ) -> None:
        if sync_button not in self._today_sync_buttons:
            self._today_sync_buttons.append(sync_button)
        if status_label is not None and status_label not in self._today_sync_status_labels:
            self._today_sync_status_labels.append(status_label)
        self._update_today_sync_buttons()

    def _set_today_sync_status(self, text: str) -> None:
        for label in self._today_sync_status_labels:
            label.setText(text)
            label.setToolTip(text)

    def _update_sync_buttons(self) -> None:
        busy = self._sync_worker is not None and self._sync_worker.running
        for button in self._sync_buttons:
            button.setDisabled(busy)
            button.setToolTip('历史结算单同步中…' if busy else '')

    def _update_today_sync_buttons(self) -> None:
        busy = self._today_sync_pending is not None
        for sync_button in self._today_sync_buttons:
            sync_button.setDisabled(busy)
            sync_button.setToolTip('正在查询并保存今日成交…' if busy else '查询当前账户今日成交并写入本地记录')

    def sync_today_trades(self, *, trigger: str = 'manual') -> bool:
        """Unified entry for manual and scheduled day-close today-trade sync."""
        manual = trigger == 'manual'
        now_text = datetime.now(BEIJING).strftime('%H:%M:%S')
        if not self._is_runtime() or self._is_closing() or self._get_view() is None:
            message = f'尚未连接到 Runtime，无法同步今日成交（{now_text}）'
            self._set_today_sync_status(message)
            if manual:
                self._notify(message)
            return False
        binding = self._view_binding()
        current_day = binding[2] if binding is not None else None
        if binding is None or current_day is None:
            message = f'等待 Runtime 确认柜台交易日后再同步（{now_text}）'
            self._set_today_sync_status(message)
            if manual:
                self._notify(message)
            return False
        if self._today_sync_pending is not None:
            if manual:
                self._set_today_sync_status('正在同步今日成交，请稍候…')
                self._notify('正在同步今日成交，请稍候。')
            return False
        worker, ctx, err = self._ensure_sync_worker(current_day)
        if worker is None or ctx is None or self._sync_writer is None:
            message = f'{err or "当前运行模式未提供本地成交存储路径，无法同步今日成交"}（{now_text}）'
            self._set_today_sync_status(message)
            if manual:
                self._notify(message)
            return False
        if self.account_history_binding != binding:
            self.account_history_binding = binding
            self.account_history_generation += 1
        request_id = self._enqueue_live_account_snapshot()
        if request_id is None:
            message = f'同步今日成交失败：无法连接 Runtime 查询账户成交，已保留本地记录（{now_text}）'
            self._set_today_sync_status(message)
            if manual:
                self._notify(message)
            return False
        self._today_sync_pending = {
            'request_id': request_id,
            'trading_day': current_day,
            'trigger': trigger,
            'binding': binding,
            'worker_key': self._sync_worker_key,
        }
        self._update_today_sync_buttons()
        self._set_today_sync_status(f'正在同步 {current_day} 今日成交…')
        return True

    def record_session_trades(self, view: ProjectionRecord | None) -> None:
        """Persist confirmed local open/close fills into account-history.db asynchronously."""
        if not self._is_runtime() or self._is_closing() or not isinstance(view, Mapping):
            return
        account_key = view.get('account_key')
        if account_key != self._persisted_live_trade_account:
            self._persisted_live_trade_keys.clear()
            self._persisted_live_trade_account = account_key if isinstance(account_key, str) else None
        by_day: dict[str, tuple[list[LiveTradeKey], list[dict[str, object]]]] = {}
        for item in view.get('trades') or ():
            normalized = _normalize_confirmed_trade(item)
            if normalized is None:
                continue
            key, record = normalized
            if key in self._persisted_live_trade_keys:
                continue
            slot = by_day.setdefault(key[0], ([], []))
            slot[0].append(key)
            slot[1].append(record)
        if not by_day:
            return
        binding = self._view_binding()
        for day, (keys, rows) in by_day.items():
            worker, _ctx, _err = self._ensure_sync_worker(day)
            if worker is None or self._sync_writer is None:
                return
            self._persisted_live_trade_keys.update(keys)
            self._persist_live_trades(
                day,
                rows,
                keys=keys,
                trigger='execution',
                binding=binding,
                worker_key=self._sync_worker_key,
            )

    def _persist_live_trades(
        self,
        trading_day: str,
        trades: list[dict[str, object]],
        *,
        keys: list[LiveTradeKey],
        trigger: str,
        binding: HistoryBinding | None,
        worker_key: tuple[str, HistoryBinding | None, str] | None,
        unconfirmed_count: int = 0,
    ) -> None:
        writer = self._sync_writer
        if writer is None:
            self._emit_today_trades_written({
                'trading_day': trading_day,
                'trigger': trigger,
                'binding': binding,
                'worker_key': worker_key,
                'keys': keys,
                'total': len(trades),
                'written': 0,
                'unconfirmed_count': unconfirmed_count,
                'error': '历史缓存写线程不可用。',
            })
            return
        if not trades:
            self._emit_today_trades_written({
                'trading_day': trading_day,
                'trigger': trigger,
                'binding': binding,
                'worker_key': worker_key,
                'keys': keys,
                'total': 0,
                'written': 0,
                'unconfirmed_count': unconfirmed_count,
                'error': None,
            })
            return
        commit_future: Future[int] = Future()

        def _done(done_future: Future[int]) -> None:
            err_text: str | None = None
            written = 0
            try:
                written = int(done_future.result() or 0)
            except Exception as error:
                err_text = f'{getattr(error, "code", type(error).__name__)}: {error}'
            self._emit_today_trades_written({
                'trading_day': trading_day,
                'trigger': trigger,
                'binding': binding,
                'worker_key': worker_key,
                'keys': keys,
                'total': len(trades),
                'written': written,
                'unconfirmed_count': unconfirmed_count,
                'error': err_text,
            })

        commit_future.add_done_callback(_done)
        submitted = writer.submit_live_trades(trading_day, trades, result_future=commit_future)
        if not submitted and not commit_future.done():
            commit_future.set_exception(TraderError('E_STORAGE', '历史缓存写线程已关闭，写入请求未提交。'))

    def _emit_today_trades_written(self, result: dict[str, object]) -> None:
        if not self._is_closing():
            self._sync_signals.today_trades_written.emit(result)

    def _on_today_trades_written(self, result: object) -> None:
        if self._is_closing() or not isinstance(result, dict):
            return
        trigger = str(result.get('trigger') or '')
        keys = result.get('keys') or ()
        error = result.get('error')
        written = int(result.get('written') or 0)
        total = int(result.get('total') or 0)
        unconfirmed = int(result.get('unconfirmed_count') or 0)
        trading_day = str(result.get('trading_day') or '')
        if trigger == 'execution':
            if error:
                for key in keys:
                    self._persisted_live_trade_keys.discard(key)
                return
            if written > 0 and self._view_binding() == result.get('binding') and not self.account_history_pending:
                self.request_account_history(force=True)
            return
        self._today_sync_pending = None
        self._update_today_sync_buttons()
        if result.get('binding') != self._view_binding():
            return
        manual = trigger == 'manual'
        now_text = datetime.now(BEIJING).strftime('%H:%M:%S')
        if error:
            message = f'同步今日成交失败：{error}，已保留本地记录（{now_text}）'
            self._set_today_sync_status(message)
            if manual:
                self._notify(message)
            return
        self._persisted_live_trade_keys.update(keys)
        if total == 0:
            if unconfirmed > 0:
                message = f'{trading_day} 暂无已确认日期成交（另有 {unconfirmed} 笔缺交易日未写入，{now_text}）'
            else:
                message = f'{trading_day} 柜台当前无成交记录（{now_text}）'
        elif written == 0:
            message = f'{trading_day} 已存在官方结算单，保留官方记录（{now_text}）'
        else:
            extra = f'，另有 {unconfirmed} 笔缺交易日未写入' if unconfirmed > 0 else ''
            message = f'已同步 {trading_day} 今日成交 {written} 笔{extra}（{now_text}）'
        self._set_today_sync_status(message)
        if manual:
            self._notify(message)
        if written > 0:
            self.request_account_history(force=True)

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
        self.sync_today_trades(trigger='scheduled')
        self.sync_official_history(use_selected_range=False)

    def sync_account_trades_now(self):
        self.sync_official_history(full=False)

    def sync_official_history(self, *, full: bool = False, use_selected_range: bool = True) -> bool:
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
            start = end = '全部'
            if use_selected_range:
                if getattr(self, 'account_trade_from', None) is not None:
                    start = self.account_trade_from.currentText()
                if getattr(self, 'account_trade_to', None) is not None:
                    end = self.account_trade_to.currentText()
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
        self._staged_history_records = {'funds': {}, 'trades': {}}
        self.account_history_error = None
        self._refresh_needed = False
        if old_account not in (None, binding[0]):
            self.account_history_records = {'funds': {}, 'trades': {}}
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
        for section in ('coverage', 'funds', 'trades'):
            self._enqueue_account_history(section, None)
        live_request_id = self._enqueue_live_account_snapshot()
        if self._today_sync_pending is not None and not self._today_sync_pending.get('writing'):
            if self._today_sync_pending.get('binding') == binding and live_request_id is not None:
                self._today_sync_pending['request_id'] = live_request_id
            else:
                self._today_sync_pending = None
                self._update_today_sync_buttons()

    def _enqueue_live_account_snapshot(self) -> str | None:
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
            return None
        return request_id

    def apply_live_account_snapshot(self, response: ProjectionRecord) -> None:
        binding = self.account_history_binding
        if (
            binding is None
            or response.get('history_generation') != self.account_history_generation
            or tuple(response.get('history_binding') or ()) != binding
            or binding != self._view_binding()
        ):
            return
        pending = self._today_sync_pending
        matches_today_sync = (
            pending is not None
            and not pending.get('writing')
            and pending.get('binding') == binding
            and pending.get('request_id') in (None, response.get('request_id'))
        )
        value = response.get('value')
        if (
            not isinstance(value, dict)
            or value.get('account_key') != binding[0]
            or value.get('status') != 'READY'
        ):
            if matches_today_sync:
                self._today_sync_pending = None
                self._update_today_sync_buttons()
                now_text = datetime.now(BEIJING).strftime('%H:%M:%S')
                reason = value.get('reason_code') if isinstance(value, dict) else None
                detail = f'（{reason}）' if reason else ''
                message = f'同步今日成交未完成：柜台账户快照尚未就绪{detail}，请稍后重试（{now_text}）'
                self._set_today_sync_status(message)
                if pending.get('trigger') == 'manual':
                    self._notify(message)
            if self._live_account_snapshot is not None:
                self._live_account_snapshot = None
                self._on_updated()
            return
        self._live_account_snapshot = value
        if matches_today_sync:
            pending['writing'] = True
            sync_day = str(pending['trading_day'])
            keys, trades = _collect_confirmed_today_trades(
                sync_day,
                live_snapshot=value,
                view=self._get_view(),
            )
            unconfirmed_count = sum(
                1 for item in (value.get('trades') or ())
                if isinstance(item, Mapping) and _valid_iso_day(item.get('trading_day')) is None
            )
            self._persist_live_trades(
                sync_day,
                trades,
                keys=keys,
                trigger=str(pending['trigger']),
                binding=binding,
                worker_key=pending.get('worker_key'),
                unconfirmed_count=unconfirmed_count,
            )
        self._on_updated()

    def fail_live_account_snapshot(self, response: ProjectionRecord) -> None:
        binding = self.account_history_binding
        if (
            binding is None
            or response.get('history_generation') != self.account_history_generation
            or tuple(response.get('history_binding') or ()) != binding
            or binding != self._view_binding()
        ):
            return
        pending = self._today_sync_pending
        if (
            pending is not None
            and not pending.get('writing')
            and pending.get('binding') == binding
            and pending.get('request_id') in (None, response.get('request_id'))
        ):
            self._today_sync_pending = None
            self._update_today_sync_buttons()
            code = response.get('code') or 'E_RUNTIME_QUERY'
            now_text = datetime.now(BEIJING).strftime('%H:%M:%S')
            message = f'同步今日成交失败（{code}），已保留本地记录，请恢复网络后重试（{now_text}）'
            self._set_today_sync_status(message)
            if pending.get('trigger') == 'manual':
                self._notify(message)
        if self._live_account_snapshot is not None:
            self._live_account_snapshot = None
            self._on_updated()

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

    def _set_account_history_status(self, text, *, details=None):
        for name in ('account_trade_history_status', 'equity_history_status'):
            label = getattr(self, name, None)
            if label is not None:
                label.setText(text)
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
        if self.account_history_pending:
            status = '正在读取历史…'
        if self.account_history_error:
            status = '历史更新失败 · 已保留上次结果'
            details = f'{self.account_history_error}\n{details}'
        self._set_account_history_status(status, details=details)
        trade_days = sorted(
            {
                item.get('trading_day')
                for item in self.account_history_records['trades'].values()
                if item.get('trading_day')
            }
        )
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
        trades = self._filtered_account_history_records(
            'trades', getattr(self, 'account_trade_from', None), getattr(self, 'account_trade_to', None)
        )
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
