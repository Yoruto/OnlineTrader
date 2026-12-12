"""Account equity and daily return display with local, read-only export."""

from collections import deque
from collections.abc import Callable
import csv
from datetime import datetime
from decimal import Decimal
from io import StringIO

from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from online_trader.desktop.reports import EquityChart
from online_trader.desktop.workbench_ui.formatting import BEIJING, beijing
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord, current_trading_day
from online_trader.desktop.workbench_ui.widgets import button, group, row
from online_trader.errors import TraderError


class EquityPanel:
    def __init__(
        self,
        parent: QWidget,
        *,
        get_view: Callable[[], ProjectionRecord | None],
        daily_rows: Callable[[], list[ProjectionRecord]],
    ) -> None:
        self._parent = parent
        self._get_view = get_view
        self._daily_rows = daily_rows
        self._account_key: str | None = None
        self._balance_history: deque[ProjectionRecord] = deque(maxlen=8640)
        self._last_balance_slot: int | None = None
        self._displayed_balances: list[ProjectionRecord] = []

    def build(
        self,
        layout: QVBoxLayout,
        *,
        history_status: QLabel,
        refresh_history: Callable[[], None],
        reports_button: QPushButton | None,
        open_daily_report: Callable[[], None],
        sync_today_trades: Callable[[], None] | None = None,
    ) -> None:
        top_buttons: list[QWidget] = [button('导出日报', open_daily_report)]
        if reports_button is not None:
            top_buttons.insert(0, reports_button)
        self.sync_today_trades_button: QPushButton | None = None
        self.today_sync_status: QLabel | None = None
        if sync_today_trades is not None:
            self.sync_today_trades_button = button('同步今日成交', sync_today_trades)
            self.today_sync_status = QLabel('')
            self.today_sync_status.setObjectName('workspaceNote')
            self.today_sync_status.setTextFormat(Qt.PlainText)
            top_buttons.extend((self.sync_today_trades_button, self.today_sync_status))
        layout.addLayout(row(*top_buttons))
        equity = group('权益曲线', layout, stretch=1)
        self.equity_panel = equity.parentWidget()
        history_status.setWordWrap(False)
        equity.addLayout(
            row(
                history_status,
                button('刷新账号历史', refresh_history),
            )
        )
        self.equity_mode = QComboBox()
        self.equity_mode.addItems(['权益曲线', '收益曲线'])
        self.equity_from = QComboBox()
        self.equity_to = QComboBox()
        self.equity_mode.currentIndexChanged.connect(self.render_equity_chart)
        toolbar = QHBoxLayout()
        toolbar.addLayout(row(
            QLabel('曲线'), self.equity_mode,
            QLabel('起'), self.equity_from,
            QLabel('止'), self.equity_to,
            button('应用', self.render_equity_chart),
        ), 1)
        toolbar.addWidget(button('导出 PNG', self.export_equity_png))
        toolbar.addWidget(button('导出 CSV', self.export_equity_csv))
        equity.addLayout(toolbar)
        self.equity = EquityChart(show_dates=True)
        equity.addWidget(self.equity, 1)
        self.equity_disabled = QLabel('权益曲线已关闭，可在「账户与设置 → 系统设置」开启。', objectName='workspaceNote')
        self.equity_disabled.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        layout.addWidget(self.equity_disabled, 1)
        self.equity_disabled.hide()

    def reset(self) -> None:
        self._account_key = None
        self._last_balance_slot = None
        self._balance_history.clear()
        self._displayed_balances.clear()
        self.equity.set_rows([])

    def set_visible(self, visible: bool) -> None:
        self.equity_panel.setVisible(visible)
        self.equity_disabled.setVisible(not visible)

    def record_balance(self, account: ProjectionRecord, view: ProjectionRecord) -> None:
        account_key = view['account_key']
        if account_key != self._account_key:
            self.reset()
            self._account_key = account_key
        now = datetime.now(BEIJING)
        slot = int(now.timestamp()) // 5
        day = current_trading_day(view)
        if day is None or slot == self._last_balance_slot:
            return
        self._last_balance_slot = slot
        native = view.get('account_metrics') or {}
        value = native.get('balance')
        if value is None and account.get('funds_quality') in {'KNOWN', 'ESTIMATED'}:
            value = account.get('equity')
        if value is not None:
            balance = Decimal(value)
            if not balance.is_finite() or balance <= 0:
                value = None
        self._balance_history.append({'trading_day': day, 'balance': value, 'observed_at_utc': now.isoformat()})

    def equity_rows(self) -> tuple[list[ProjectionRecord], set[str]]:
        daily = self._daily_rows()
        days = set(item['trading_day'] for item in daily) | {item['trading_day'] for item in self._balance_history}
        entries = ['全部', *sorted(days)]
        for combo in (self.equity_from, self.equity_to):
            if [combo.itemText(index) for index in range(combo.count())] != entries:
                selected = combo.currentText()
                combo.clear()
                combo.addItems(entries)
                combo.setCurrentText(selected if selected in entries else '全部')
        start, end = (combo.currentText() for combo in (self.equity_from, self.equity_to))
        selected_days = {day for day in days if (start == '全部' or day >= start) and (end == '全部' or day <= end)}
        rows = [item for item in daily if item['trading_day'] in selected_days]
        return rows, selected_days

    def equity_anchor(self) -> Decimal | None:
        view = self._get_view() or {}
        source = view.get('configuration', {}).get('equity_base')
        daily = [source] if source is not None else self._daily_rows()
        for row in daily:
            balance = row.get('balance')
            if balance is None or Decimal(balance) <= 0:
                continue
            previous = row.get('pre_balance')
            return Decimal(previous) if previous is not None and Decimal(previous) > 0 else Decimal(balance)
        return next((Decimal(row['balance']) for row in self._balance_history if row['balance'] is not None), None)

    def render_equity_chart(self, *_: object) -> None:
        daily, days = self.equity_rows()
        view = self._get_view()
        current = current_trading_day(view) if view is not None else None
        rows = daily
        if current in days:
            latest = next(
                (row for row in reversed(self._balance_history)
                 if row['trading_day'] == current and row['balance'] is not None),
                None,
            )
            if latest is not None:
                settlement = next((row for row in daily if row['trading_day'] == current), {})
                rows = [row for row in daily if row['trading_day'] != current]
                rows.append(settlement | latest | {'source': 'LIVE_BALANCE'})
                rows.sort(key=lambda row: row['trading_day'])
        self._displayed_balances = rows
        if self.equity_mode.currentText() == '收益曲线':
            anchor = self.equity_anchor()
            if anchor is not None:
                rows = [
                    item
                    | {'balance': str(Decimal(item['balance']) - anchor) if item.get('balance') is not None else None}
                    for item in rows
                ]
            self.equity.heading = '权益变化（相对起始权益）'
        else:
            self.equity.heading = '账户权益（柜台已记录）'
        self.equity.set_rows(rows)

    def export_equity_png(self) -> None:
        if not self.equity.rows:
            QMessageBox.information(self._parent, '导出权益曲线', '当前没有可导出的权益曲线数据。')
            return
        path, _ = QFileDialog.getSaveFileName(self._parent, '导出曲线 PNG', '权益曲线.png', 'PNG (*.png)')
        if not path:
            return
        buffer = QBuffer()
        buffer.open(QIODevice.WriteOnly)
        if self.equity.grab().save(buffer, 'PNG'):
            self._write_export(bytes(buffer.data()), path)

    def export_equity_csv(self) -> None:
        daily = self._displayed_balances
        if not daily:
            QMessageBox.information(self._parent, '导出每日权益', '当前筛选区间没有可导出的每日权益记录。')
            return
        path, _ = QFileDialog.getSaveFileName(self._parent, '导出每日权益 CSV', '每日权益.csv', 'CSV (*.csv)')
        if not path:
            return
        from online_trader.runtime.export import _safe_decimal

        stream = StringIO(newline='')
        writer = csv.writer(stream, lineterminator='\r\n')
        writer.writerow(('日期', '最近记录权益', '当日盈亏', '累计盈亏', '区间收益率', '记录时间（北京时间）', '来源'))
        anchor = self.equity_anchor()
        selected_start = next(
            (val for val in (_safe_decimal(r.get('balance')) for r in daily) if val is not None and val > 0), None
        )
        for row in daily:
            equity = _safe_decimal(row.get('balance'))
            previous = _safe_decimal(row.get('pre_balance'))
            today = equity - previous if equity is not None and previous is not None and previous > 0 else ''
            cumulative = equity - anchor if equity is not None and anchor is not None else ''
            period_ret = f'{equity / selected_start - 1:.2%}' if equity is not None and selected_start else ''
            stamp = row.get('observed_at_utc')
            try:
                observed_bj = beijing(stamp).isoformat() if stamp else ''
            except (TypeError, ValueError, OverflowError):
                observed_bj = ''
            writer.writerow(
                (
                    row.get('trading_day') or '',
                    '' if equity is None else equity,
                    today,
                    cumulative,
                    period_ret,
                    observed_bj,
                    '盘中权益' if row.get('source') == 'LIVE_BALANCE' else '柜台记录',
                )
            )
        self._write_export(stream.getvalue().encode('utf-8-sig'), path)

    def _write_export(self, raw: bytes, path: str) -> None:
        from online_trader.runtime.export import write_export_bytes

        try:
            write_export_bytes(raw, path, overwrite=True)
        except (TraderError, OSError) as error:
            QMessageBox.warning(self._parent, '导出权益', f'文件未保存：{error}')
