"""Read-only money reports from a consistent, account-scoped local ledger view."""

from __future__ import annotations

import copy
from decimal import Decimal, InvalidOperation
from pathlib import Path

from PySide6.QtCore import QPointF, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from online_trader.errors import TraderError


_DISPLAY_LIMIT = 5000


class EquityChart(QWidget):
    """Small native chart: unknown observations break lines rather than become zero."""

    def __init__(self, parent=None, *, show_dates: bool = False):
        super().__init__(parent)
        self.rows = []
        self._show_dates = show_dates
        self._points = []
        self.setMouseTracking(show_dates)
        self.heading = "账户权益记录（缺失点留空；非本地成交收益曲线）"
        self.setMinimumHeight(125)
        if not show_dates:
            self.setMaximumHeight(170)

    def set_rows(self, rows):
        value = copy.deepcopy(rows)
        if value != self.rows:
            self.rows = value
            self.update()

    def values(self):
        values = []
        for row in self.rows:
            try:
                value = Decimal(row["balance"]) if row.get("balance") is not None else None
                values.append(value if value is None or value.is_finite() else None)
            except (InvalidOperation, TypeError, ValueError):
                values.append(None)
        return values

    def mouseMoveEvent(self, event):
        if self._show_dates:
            cursor = event.position()
            for point, index, value in reversed(self._points):
                if (point - cursor).manhattanLength() <= 9:
                    day = self.rows[index].get('trading_day', '')
                    QToolTip.showText(event.globalPosition().toPoint(), f'{day}\n{value:,.2f} 元', self)
                    return
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    def paintEvent(self, _event):
        self._points.clear()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor("#f6f8fb"))
        painter.setPen(QColor("#4a5568"))
        painter.drawText(12, 20, self.heading)
        values = self.values()
        known = [value for value in values if value is not None]
        if not known:
            painter.drawText(12, 54, "尚无可用权益记录")
            return
        low, high = min(known), max(known)
        spread = high-low or Decimal(1)
        left, top, width, height = 92, 33, max(self.width()-112, 1), max(self.height()-53, 1)
        high_label, low_label = str(high), str(low)
        if self._show_dates:
            high_label, low_label = f'{high:,.2f}', f'{low:,.2f}'
            metrics = painter.fontMetrics()
            left = max(metrics.horizontalAdvance(high_label), metrics.horizontalAdvance(low_label)) + 20
            right = metrics.horizontalAdvance('2000-00-00') // 2 + 12
            width = max(self.width() - left - right, 1)
            height = max(self.height() - top - metrics.height() - 14, 1)
            tick_count = min(len(values), max(2, width // (2 * right + 12)))
            for tick in range(tick_count):
                index = round(tick * (len(values) - 1) / max(tick_count - 1, 1))
                day = self.rows[index].get('trading_day') or ''
                x = left + width * index / max(len(values) - 1, 1)
                painter.drawText(QPointF(x - metrics.horizontalAdvance(day) / 2, top + height + metrics.height()), day)
        if high != low or not self._show_dates:
            painter.drawText(8, top+8, high_label)
        painter.drawText(8, top+height, low_label)
        painter.setPen(QPen(QColor("#d8dee8"), 1))
        painter.drawLine(left, top+height, left+width, top+height)
        previous = None
        painter.setPen(QPen(QColor("#2765ae"), 2))
        for index, value in enumerate(values):
            if value is None:
                previous = None
                continue
            x = left + (width*index/max(len(values)-1, 1))
            y = top + height*(1-float((value-low)/spread))
            point = QPointF(x, y)
            if previous is not None:
                painter.drawLine(previous, point)
            if self._show_dates:
                self._points.append((point, index, value))
                radius = 5 if index == len(values) - 1 else 2
            else:
                radius = 2.5
            painter.drawEllipse(point, radius, radius)
            previous = point


_STANDALONE_TABS = (
    ("daily", "每日权益"),
    ("by_contract", "按品种汇总"),
    ("trades", "成交明细"),
    ("orders", "委托明细"),
)


class _StandaloneExportTask(QThread):
    result = Signal(object)
    failed = Signal(str)

    def __init__(self, *, action, report, destination, format=None, table=None, day=None, overwrite=True):
        super().__init__()
        self.action = action
        self.report = copy.deepcopy(report)
        self.destination = Path(destination)
        self.format = format
        self.table = table
        self.day = day
        self.overwrite = overwrite

    def run(self):
        try:
            from online_trader.runtime.export import export_standalone_daily_report, export_standalone_report
            if self.action == "daily":
                target = export_standalone_daily_report(
                    self.report, self.destination, self.day, allow_empty=True, overwrite=self.overwrite,
                )
            else:
                target = export_standalone_report(
                    self.report, self.destination, format=self.format, table=self.table, overwrite=self.overwrite,
                )
            if not self.isInterruptionRequested():
                self.result.emit({"destination": str(target)})
        except TraderError as error:
            if not self.isInterruptionRequested():
                self.failed.emit(f"{error}（{error.code}）")
        except Exception:
            if not self.isInterruptionRequested():
                self.failed.emit("导出失败（E_INTERNAL）")


class StandaloneReportsWindow(QMainWindow):
    """Read-only account report and export window backed by Standalone account history."""

    def __init__(self, report_provider, *, refresh_history=None, refresh_live=None):
        super().__init__()
        from online_trader.runtime.export import STANDALONE_REPORT_TABLES
        self._table_specs = STANDALONE_REPORT_TABLES
        self._report_provider = report_provider
        self._refresh_history = refresh_history
        self._refresh_live = refresh_live
        self._full_report = None
        self._report = None
        self._worker = None
        self._closing = False
        self.setWindowTitle("OnlineTrader · 账号报表与导出")
        self.resize(1260, 780)
        central = QWidget(self)
        layout = QVBoxLayout(central)
        self.setCentralWidget(central)

        top = QHBoxLayout()
        self.status_label = QLabel("正在读取 Standalone 账号历史缓存…")
        self.status_label.setWordWrap(True)
        self.sync_button = QPushButton("刷新账号历史")
        self.refresh_button = QPushButton("刷新报表")
        top.addWidget(self.status_label, 1)
        if refresh_history is not None:
            top.addWidget(self.sync_button)
        top.addWidget(self.refresh_button)
        layout.addLayout(top)

        self.account_label = QLabel("账户资金：权益 — · 可用 — · 保证金 — · 当日盈亏 — · 柜台手续费 —")
        self.account_label.setWordWrap(True)
        self.summary_label = QLabel("成交统计：成交 0 笔 · 开仓 0 手 · 平仓 0 手 · 委托 0 笔")
        self.summary_label.setWordWrap(True)
        self.scope_label = QLabel("数据来源：Standalone 柜台历史缓存（account-history.db，可从柜台重建，非下单权威）；未知金额留空不补 0。")
        self.scope_label.setWordWrap(True)
        for widget in (self.account_label, self.summary_label, self.scope_label):
            layout.addWidget(widget)

        self.chart = EquityChart()
        self.chart.heading = "账户权益（Standalone 柜台历史缓存；缺失点留空）"
        layout.addWidget(self.chart)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("交易日筛选："))
        self.from_day = QComboBox()
        self.to_day = QComboBox()
        for box in (self.from_day, self.to_day):
            box.addItem("全部交易日", None)
        controls.addWidget(self.from_day)
        controls.addWidget(QLabel("至"))
        controls.addWidget(self.to_day)
        controls.addStretch()
        self.csv_button = QPushButton("导出当前表 CSV")
        self.xlsx_button = QPushButton("导出完整报表 Excel")
        self.daily_button = QPushButton("导出日报 Excel")
        self.json_button = QPushButton("导出完整报告 JSON")
        for btn in (self.csv_button, self.xlsx_button, self.daily_button, self.json_button):
            controls.addWidget(btn)
        layout.addLayout(controls)

        self.tabs = QTabWidget()
        self.tables = {}
        for key, title in _STANDALONE_TABS:
            spec = self._table_specs[key]
            grid = QTableWidget(0, len(spec))
            grid.setHorizontalHeaderLabels([label for _, label, _ in spec])
            grid.setEditTriggers(QTableWidget.NoEditTriggers)
            grid.setAlternatingRowColors(True)
            grid.horizontalHeader().setStretchLastSection(True)
            self.tables[key] = grid
            self.tabs.addTab(grid, title)
        layout.addWidget(self.tabs, 1)

        self.rows_label = QLabel("尚无报表数据。")
        self.rows_label.setWordWrap(True)
        layout.addWidget(self.rows_label)

        self.sync_button.clicked.connect(self._request_history_sync)
        self.refresh_button.clicked.connect(self._refresh_reports)
        self.from_day.currentIndexChanged.connect(self._apply_filter)
        self.to_day.currentIndexChanged.connect(self._apply_filter)
        self.tabs.currentChanged.connect(self._update_rows_label)
        self.csv_button.clicked.connect(lambda: self.export("csv"))
        self.xlsx_button.clicked.connect(lambda: self.export("xlsx"))
        self.json_button.clicked.connect(lambda: self.export("json"))
        self.daily_button.clicked.connect(self.export_daily)
        self.refresh()

    def _set_busy(self, busy: bool):
        has_report = self._report is not None
        for widget in (self.sync_button, self.refresh_button, self.from_day, self.to_day):
            widget.setEnabled(not busy)
        for btn in (self.csv_button, self.xlsx_button, self.daily_button, self.json_button):
            btn.setEnabled(not busy and has_report)

    def _request_history_sync(self):
        if self._refresh_history is not None:
            self._refresh_history()
            self.status_label.setText("已请求刷新账号历史缓存，完成后将自动更新…")

    def _refresh_reports(self):
        if self._refresh_live is not None:
            self._refresh_live()
        self.refresh(reload_full=True)

    def _apply_filter(self, *_args):
        self.refresh(reload_full=False)

    def refresh(self, *_args, reload_full: bool = True):
        if self._closing:
            return
        start = self.from_day.currentData()
        end = self.to_day.currentData()
        if start and end and start > end:
            self.status_label.setText("起始交易日不能晚于结束交易日，请调整筛选区间。")
            return
        try:
            if reload_full or self._full_report is None:
                self._full_report = self._report_provider(None, None)
            full_report = self._full_report
            if start or end:
                from online_trader.runtime.export import slice_standalone_report
                report = slice_standalone_report(full_report, from_day=start, to_day=end)
            else:
                report = full_report
        except TraderError as error:
            self.status_label.setText(f"读取报表失败：{error}（{error.code}）")
            return
        self._report = report
        days = full_report.get("days", [])
        for box in (self.from_day, self.to_day):
            chosen = box.currentData()
            box.blockSignals(True)
            box.clear()
            box.addItem("全部交易日", None)
            for day in days:
                box.addItem(day, day)
            index = box.findData(chosen)
            box.setCurrentIndex(max(index, 0))
            box.blockSignals(False)

        overview = report.get("overview", {})
        account = overview.get("account_key") or "未连接"
        observed = overview.get("observed_days", 0)
        incomplete = overview.get("incomplete_days", 0)
        self.status_label.setText(
            f"账户 {account} · 已观察 {observed} 日（不完整 {incomplete} 日）"
            + (f" · 区间 {start or '不限'} 至 {end or '不限'}" if (start or end) else " · 全部已缓存交易日")
        )
        def _val(v):
            return "未知" if v is None or v == "" else str(v)
        self.account_label.setText(
            f"期末资金（{overview.get('latest_trading_day') or '无'}）："
            f"权益 {_val(overview.get('balance'))} · 可用 {_val(overview.get('available'))} · "
            f"保证金 {_val(overview.get('margin'))} · 当日盈亏 {_val(overview.get('today_pnl'))} · "
            f"平仓盈亏 {_val(overview.get('close_profit'))} · 持仓盈亏 {_val(overview.get('position_profit'))} · "
            f"柜台手续费 {_val(overview.get('commission'))}"
        )
        self.summary_label.setText(
            f"区间成交统计：成交 {overview.get('trade_count', 0)} 笔 · "
            f"开仓 {overview.get('open_qty', 0)} 手 · 平仓 {overview.get('close_qty', 0)} 手 · "
            f"委托 {overview.get('order_count', 0)} 笔"
        )
        self.chart.set_rows(report.get("daily", []))
        self._render_tables()
        self._set_busy(self._worker is not None)

    def _render_tables(self):
        if self._report is None:
            return
        for key, _title in _STANDALONE_TABS:
            spec = self._table_specs[key]
            rows = self._report.get(key, [])
            grid = self.tables[key]
            grid.setRowCount(min(len(rows), _DISPLAY_LIMIT))
            for r_index, row in enumerate(rows[:_DISPLAY_LIMIT]):
                for c_index, (field, _label, is_numeric) in enumerate(spec):
                    value = row.get(field)
                    text = "—" if value is None or value == "" else str(value)
                    item = QTableWidgetItem(text)
                    item.setToolTip(text)
                    item.setTextAlignment(
                        (Qt.AlignRight if is_numeric else Qt.AlignLeft) | Qt.AlignVCenter
                    )
                    grid.setItem(r_index, c_index, item)
        self._update_rows_label()

    def _update_rows_label(self, *_args):
        if self._report is None:
            return
        key = _STANDALONE_TABS[self.tabs.currentIndex()][0]
        rows = self._report.get(key, [])
        self.rows_label.setText(
            f"当前表共 {len(rows)} 行，界面显示 {min(len(rows), _DISPLAY_LIMIT)} 行；导出包含筛选后的全部记录。"
        )

    def _start_export(self, worker: _StandaloneExportTask):
        if self._worker is not None or self._closing:
            return
        self._worker = worker
        self._set_busy(True)
        self.status_label.setText("正在导出文件…")
        worker.result.connect(self._export_done)
        worker.failed.connect(self._export_failed)
        worker.finished.connect(self._export_finished)
        worker.start()

    def export(self, format_name: str):
        if self._report is None or self._worker is not None or self._closing:
            return
        table_key = _STANDALONE_TABS[self.tabs.currentIndex()][0]
        table_title = _STANDALONE_TABS[self.tabs.currentIndex()][1]
        if format_name == "csv":
            title = f"导出{table_title} CSV"
            default_name = f"{table_title}.csv"
            file_filter = "CSV (*.csv)"
        elif format_name == "xlsx":
            title = "导出完整报表 Excel"
            default_name = "账号交易报表.xlsx"
            file_filter = "Excel (*.xlsx)"
        else:
            title = "导出完整报告 JSON"
            default_name = "账号交易报告.json"
            file_filter = "JSON (*.json)"
        target, _ = QFileDialog.getSaveFileName(self, title, default_name, file_filter)
        if not target:
            return
        self._start_export(_StandaloneExportTask(
            action="report", report=self._report, destination=target,
            format=format_name, table=table_key, overwrite=True,
        ))

    def export_daily(self):
        if self._report is None or self._worker is not None or self._closing:
            return
        if self._refresh_live is not None:
            self._refresh_live()
        full_report = self._report_provider(None, None)
        days = sorted(full_report.get("days", []), reverse=True)
        if days:
            day, ok = QInputDialog.getItem(self, "导出日报", "选择或输入柜台交易日（YYYY-MM-DD）", days, 0, True)
        else:
            day, ok = QInputDialog.getText(self, "导出空白日报", "柜台交易日（YYYY-MM-DD）")
        if not ok:
            return
        from online_trader.runtime.export import _validate_day
        try:
            day = _validate_day(day.strip())
        except TraderError as error:
            self.status_label.setText(str(error))
            return
        target, _ = QFileDialog.getSaveFileName(self, "保存日报", f"日报_{day}.xlsx", "Excel (*.xlsx)")
        if not target:
            return
        full_report = self._report_provider(None, None)
        self._start_export(_StandaloneExportTask(
            action="daily", report=full_report, destination=target, day=day, overwrite=True,
        ))

    def _export_done(self, result):
        if not self._closing:
            self.status_label.setText("已导出：" + result["destination"])

    def _export_failed(self, message):
        if not self._closing:
            self.status_label.setText("导出失败：" + message)

    def _export_finished(self):
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.deleteLater()
        if self._closing:
            QTimer.singleShot(0, self.close)
        else:
            self._set_busy(False)

    def closeEvent(self, event):
        self._closing = True
        if self._worker is not None:
            self._worker.requestInterruption()
            self.hide()
            event.ignore()
            return
        event.accept()

    def showEvent(self, event):
        if self._worker is None:
            self._closing = False
        super().showEvent(event)
