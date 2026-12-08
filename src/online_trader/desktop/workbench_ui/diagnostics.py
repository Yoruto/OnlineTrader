"""Workbench Runtime log view and local activity."""

from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from pathlib import Path
import re
from types import MappingProxyType

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileDialog,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from online_trader.desktop.workbench_ui.formatting import BEIJING
from online_trader.desktop.workbench_ui.log_worker import EMPTY_LOG_SNAPSHOT, LogSnapshot
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord
from online_trader.desktop.workbench_ui.run_log_source import RunLogSource, WorkbenchLogLine
from online_trader.desktop.workbench_ui.tables import fill_selectable, table
from online_trader.desktop.workbench_ui.widgets import button, group, row
from online_trader.errors import TraderError


LOG_EVENT_FILTERS = {
    '开仓': {'open', 'auto'},
    '平仓': {'close', 'auto', 'half', 'close_win', 'close_loss'},
    '错误': {'error'},
    '手动': {'manual'},
}


class DiagnosticsPanel:
    def __init__(
        self,
        parent: QWidget,
        *,
        source: RunLogSource,
        is_active: Callable[[], bool],
        get_view: Callable[[], ProjectionRecord | None],
        get_contracts: Callable[[], Iterable[str]],
        open_daily_report: Callable[[], None],
        request_refresh: Callable[..., None] | None = None,
        request_clear: Callable[[], None] | None = None,
        run_export: Callable[..., bool] | None = None,
        notify: Callable[[str], None] | None = None,
    ) -> None:
        self._parent = parent
        self._source = source
        self._is_active = is_active
        self._get_view = get_view
        self._get_contracts = get_contracts
        self._open_daily_report = open_daily_report
        self._request_refresh = request_refresh
        self._request_clear = request_clear
        self._run_export = run_export
        self._notify = notify
        self._snapshot: LogSnapshot = EMPTY_LOG_SNAPSHOT
        self._activity: deque[WorkbenchLogLine] = deque(maxlen=200)
        self._activity_version = 0
        self._last_log_update_signature = None
        self.last_log_text = None
        self.visible_log_lines: list[str] = []
        self._log_text_dirty = False
        self._log_records_dirty = False
        self._pending_log_recent = []
        self._pending_log_codes = []
        self._pending_log_keys = []
        self._log_poll_timer = QTimer(parent)
        self._log_poll_timer.setInterval(1000)
        self._log_poll_timer.timeout.connect(self.schedule_update)
        self._log_update_pending_timer = QTimer(parent)
        self._log_update_pending_timer.setSingleShot(True)
        self._log_update_pending_timer.setInterval(0)
        self._log_update_pending_timer.timeout.connect(self.render_snapshot)
        self._log_search_timer = QTimer(parent)
        self._log_search_timer.setSingleShot(True)
        self._log_search_timer.setInterval(200)
        self._log_search_timer.timeout.connect(self.render_snapshot)

    def start(self) -> None:
        self._log_poll_timer.start()

    def stop(self) -> None:
        for timer in (self._log_poll_timer, self._log_update_pending_timer, self._log_search_timer):
            timer.stop()

    def reset(self) -> None:
        self._log_update_pending_timer.stop()
        self._log_search_timer.stop()
        self._snapshot = EMPTY_LOG_SNAPSHOT
        self._activity.clear()
        self._activity_version += 1
        self._last_log_update_signature = None
        self.visible_log_lines.clear()
        self.last_log_text = None
        self._log_text_dirty = False
        self._log_records_dirty = False
        self._pending_log_recent = []
        self._pending_log_codes = []
        self._pending_log_keys = []
        self.log_text.clear()
        self.log_record_keys = []
        self.log_records.setRowCount(0)
        self.render_log_detail()
        self.log_count.setText('0 行')

    def apply_snapshot(self, snapshot: LogSnapshot) -> None:
        self._snapshot = snapshot
        if self._is_active():
            self.render_snapshot()

    def add_activity(self, message: str, *, category: str | None = None) -> None:
        moment = datetime.now(BEIJING)
        self._activity.append(WorkbenchLogLine(f'[{moment:%H:%M:%S}] [工作台] {message}', category, moment))
        self._activity_version += 1

    def recent_activity(self) -> tuple[WorkbenchLogLine, ...]:
        return tuple(reversed(self._activity))

    def focus_event(self, text: str) -> None:
        for combo in (self.log_filter, self.log_event_filter, self.log_time_filter, self.log_contract_filter):
            combo.setCurrentIndex(0)
        self.log_search.setText(text)
        self.log_view_tabs.setCurrentIndex(0)

    def build(self, layout: QVBoxLayout) -> None:
        self.log_filter = QComboBox()
        self.log_filter.addItems(['全部', '执行器', '工作台', 'DSV 对照'])
        self.log_filter.currentTextChanged.connect(self.render_snapshot)
        self.log_event_filter = QComboBox()
        self.log_event_filter.addItems(['全部事件', *LOG_EVENT_FILTERS, '警告'])
        self.log_event_filter.currentTextChanged.connect(self.render_snapshot)
        self.log_time_filter = QComboBox()
        self.log_time_filter.addItems(['全部时间', '最近 15 分钟', '最近 1 小时'])
        self.log_time_filter.currentIndexChanged.connect(self.render_snapshot)
        self.log_contract_filter = QComboBox()
        self.log_contract_filter.addItem('全部合约')
        self.log_contract_filter.currentTextChanged.connect(self.render_snapshot)
        self.log_search = QLineEdit()
        self.log_search.setPlaceholderText('搜索已加载日志')
        self.log_search.textChanged.connect(self._log_search_timer.start)
        self.log_count = QLabel('0 行')
        self._copy_status = QLabel()
        self.log_source_status = QLabel('日志来源未绑定')
        layout.addLayout(
            row(
                self.log_time_filter,
                self.log_contract_filter,
                self.log_filter,
                self.log_event_filter,
                self.log_search,
                self.log_count,
            )
        )
        layout.addLayout(
            row(
                button('复制全部', self.copy_log),
                button('导出Excel', self.export_log),
                button('清空', self.clear_log),
                button('导出日报', self._open_daily_report),
                self._copy_status,
            )
        )
        layout.addWidget(self.log_source_status)
        self.log_view_tabs = QTabWidget()
        self.log_view_tabs.setObjectName('workspaceSection')
        records = QSplitter(Qt.Horizontal)
        self.log_records = table(('时间', '级别', '合约', '事件'))
        self.log_records.setObjectName('dashboardGrid')
        self.log_records.setSelectionMode(QAbstractItemView.SingleSelection)
        for column, width in ((0, 76), (1, 56), (2, 118)):
            self.log_records.horizontalHeader().setSectionResizeMode(column, QHeaderView.Interactive)
            self.log_records.setColumnWidth(column, width)
        records.addWidget(self.log_records)
        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        info = group('事件详情', detail_layout)
        info.parentWidget().setObjectName('workspaceCard')
        self.log_event_detail = QLabel(objectName='workspaceDetail')
        self.log_event_detail.setTextFormat(Qt.PlainText)
        self.log_event_detail.setWordWrap(True)
        self.log_event_detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        info.addWidget(self.log_event_detail)
        detail_layout.addStretch(1)
        records.addWidget(detail)
        records.setSizes([950, 440])
        self.log_records.currentCellChanged.connect(self.render_log_detail)
        self.log_view_tabs.addTab(records, '事件列表')
        self.log_text = QPlainTextEdit()
        self.log_text.setObjectName('runtimeLog')
        self.log_text.setReadOnly(True)
        self.log_text.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.log_view_tabs.addTab(self.log_text, '原始文本')
        self.log_view_tabs.currentChanged.connect(self._on_log_view_tab_changed)
        layout.addWidget(self.log_view_tabs, 1)
        self.render_log_detail()

    def render_log_detail(self, *_):
        row = self.log_records.currentRow()
        if row < 0 or row >= self.log_records.rowCount():
            self.log_event_detail.setText('选择事件查看详情')
            return
        time_text, severity, contract, summary = [self.log_records.item(row, column).text() for column in range(4)]
        self.log_event_detail.setText(f'发生时间    {time_text}\n级别    {severity}\n合约    {contract}\n\n{summary}')

    def copy_log(self):
        self.render_snapshot()
        count = len(self.visible_log_lines)
        if count:
            QApplication.clipboard().setText('\n'.join(self.visible_log_lines))
        self._copy_status.setText(f'已复制 {count} 行日志。' if count else '当前没有可复制的日志。')

    def export_log(self):
        self.render_snapshot()
        if not self.visible_log_lines:
            QMessageBox.information(self._parent, '导出日志', '当前筛选下没有日志可导出')
            return
        name, _ = QFileDialog.getSaveFileName(
            self._parent, '导出运行日志', '运行日志.xlsx', 'Excel (*.xlsx);;文本 (*.txt)'
        )
        if not name:
            return
        self.render_snapshot()
        if not self.visible_log_lines:
            return
        lines = list(self.visible_log_lines)
        target = str(name)

        def _write_task() -> Path:
            if Path(target).suffix.lower() == '.txt':
                payload = ('\n'.join(lines) + '\n').encode('utf-8')
            else:
                from online_trader.runtime.xlsx import tabular_workbook

                rows = [('序号', '时间', '类型', '内容')]
                for index, line in enumerate(lines, 1):
                    match = re.match(r'^\[(\d\d:\d\d:\d\d)\] \[([^\]]+)\]\s*(.*)$', line)
                    rows.append((index, *match.groups()) if match else (index, '', '', line))
                payload = tabular_workbook([('运行日志', rows, [6, 11, 10, 110])])
            from online_trader.runtime.export import write_export_bytes

            return write_export_bytes(payload, target, overwrite=True)

        if self._run_export is not None:
            self._run_export(
                _write_task,
                on_success=lambda saved: self._notify(f'已导出日志：{saved.name}') if self._notify else None,
                on_error=lambda _code, message: QMessageBox.warning(self._parent, '导出日志', message),
                on_busy=lambda: self._notify('已有导出任务正在进行，请稍候。') if self._notify else None,
            )
            return
        try:
            _write_task()
        except TraderError as error:
            QMessageBox.warning(self._parent, '导出日志', str(error))

    def clear_log(self) -> None:
        if QMessageBox.question(self._parent, '清空运行日志', '清空当前显示的运行日志？') != QMessageBox.Yes:
            return
        self._activity.clear()
        self._activity_version = getattr(self, '_activity_version', 0) + 1
        self._last_log_update_signature = None
        current = self._snapshot
        self._snapshot = LogSnapshot(
            identity=current.identity,
            binding=current.binding,
            generation=current.generation,
            version=current.version + 1,
            run_directory=current.run_directory,
            comparison_path=current.comparison_path,
            strategy_reasons=MappingProxyType({}),
            executor_lines=(),
            comparison_product=(),
            comparison_dsv=(),
            full_loaded=True,
            source_available=current.source_available,
        )
        self.render_snapshot()
        if self._request_clear is not None:
            self._request_clear()
        else:
            run = self._source.latest_run()
            if run is not None:
                for path in self._source.log_paths(run):
                    self._source.log_tail(path).clear(path)

    def schedule_update(self, *_: object) -> None:
        if not self._is_active():
            return
        if self._request_refresh is not None:
            self._request_refresh(include_full_logs=True)
        timer = getattr(self, '_log_update_pending_timer', None)
        if timer is not None:
            if not timer.isActive():
                timer.start()
        else:
            self.render_snapshot()

    def _render_log_text(self):
        content = '\n'.join(self.visible_log_lines) or '当前没有可显示的运行记录'
        if content != self.last_log_text:
            self.last_log_text = content
            scrollbar = self.log_text.verticalScrollBar()
            position = scrollbar.value()
            follow = position >= scrollbar.maximum() - 4
            self.log_text.setPlainText(content)
            scrollbar.setValue(scrollbar.maximum() if follow else position)
        self._log_text_dirty = False

    def _render_log_records(self):
        keys = getattr(self, '_pending_log_keys', [])
        if keys != getattr(self, 'log_record_keys', None):
            self.log_record_keys = keys
            rows = []
            codes = getattr(self, '_pending_log_codes', ())
            for line in getattr(self, '_pending_log_recent', ()):
                message = line.text.split('] ', 2)[-1]
                code = next((code for code in codes if code in message), '—')
                severity = {'error': '异常', 'warning': '警告'}.get(line.category, '信息')
                rows.append((line.timestamp.strftime('%H:%M:%S') if line.timestamp else '—', severity, code, message))
            fill_selectable(self.log_records, rows, keys)
            self.render_log_detail()
        self._log_records_dirty = False

    def _on_log_view_tab_changed(self, _index):
        if self.log_view_tabs.currentWidget() is self.log_text:
            if getattr(self, '_log_text_dirty', False) or self.last_log_text is None:
                QTimer.singleShot(0, self._render_log_text)
        elif getattr(self, '_log_records_dirty', False):
            QTimer.singleShot(0, self._render_log_records)

    def update_logs(self, *_: object) -> None:
        if not self._is_active():
            return
        if self._request_refresh is not None:
            self._request_refresh(include_full_logs=True, force=True)
        self.render_snapshot()

    def render_snapshot(self, *_: object) -> None:
        if not self._is_active():
            return
        mode = self.log_filter.currentIndex()
        snapshot = self._snapshot
        run = snapshot.run_directory
        archive = snapshot.comparison_path
        event_filter = self.log_event_filter.currentText()
        query = self.log_search.text().strip().casefold()
        view = self._get_view() or {}
        codes = sorted(
            set(self._get_contracts())
            | {item['contract_id'] for item in view.get('markets', ())}
            | {item['contract_id'] for item in view.get('cycles', ())}
        )
        options = ['全部合约', *codes]
        if [self.log_contract_filter.itemText(index) for index in range(self.log_contract_filter.count())] != options:
            selected = self.log_contract_filter.currentText()
            blocked = self.log_contract_filter.blockSignals(True)
            self.log_contract_filter.clear()
            self.log_contract_filter.addItems(options)
            if selected in options:
                self.log_contract_filter.setCurrentText(selected)
            self.log_contract_filter.blockSignals(blocked)
        code_filter = self.log_contract_filter.currentText()
        minutes = (None, 15, 60)[self.log_time_filter.currentIndex()]
        time_bucket = int(datetime.now(BEIJING).timestamp() // 15) if minutes else None
        update_signature = (
            mode,
            None if run is None else str(run),
            None if archive is None else str(archive),
            event_filter,
            query,
            code_filter,
            tuple(codes),
            minutes,
            time_bucket,
            getattr(self, '_activity_version', 0) if mode in (0, 2) else None,
            snapshot.generation,
            snapshot.version,
        )
        if update_signature == getattr(self, '_last_log_update_signature', None):
            return
        lines: list[WorkbenchLogLine] = []
        if run is not None and mode in (0, 1):
            lines.extend(snapshot.executor_lines)
            lines.extend(snapshot.comparison_product)
        if mode in (0, 3):
            dsv = snapshot.comparison_dsv
            if event_filter == '平仓':
                # The original archive reload and export use close/auto.
                dsv = tuple(line for line in dsv if line.category in {'close', 'auto'})
            lines.extend(dsv)
        self.log_source_status.setVisible(run is None and mode != 2)
        if mode in (0, 2):
            lines.extend(self._activity)
        lines.sort(key=lambda line: line.timestamp or datetime.min.replace(tzinfo=BEIJING))
        allowed = {'warning'} if event_filter == '警告' else LOG_EVENT_FILTERS.get(event_filter)
        since = datetime.now(BEIJING) - timedelta(minutes=minutes) if minutes else None
        visible = [
            line
            for line in lines
            if (allowed is None or line.category in allowed)
            and (since is None or line.timestamp is not None and line.timestamp >= since)
            and (code_filter == '全部合约' or code_filter in line.text)
            and query in line.text.casefold()
        ]
        self.visible_log_lines = [line.text for line in visible]
        recent = visible[-200:][::-1]
        keys = [(line.text, line.timestamp) for line in recent]
        self._pending_log_recent = recent
        self._pending_log_codes = codes
        self._pending_log_keys = keys
        self.log_count.setText(f'{len(self.visible_log_lines)} 行')
        if self.log_view_tabs.currentWidget() is self.log_text:
            self._log_records_dirty = keys != getattr(self, 'log_record_keys', None)
            self._render_log_text()
        else:
            self._render_log_records()
            self._log_text_dirty = True
        self._last_log_update_signature = update_signature
