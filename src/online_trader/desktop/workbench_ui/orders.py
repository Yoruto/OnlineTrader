"""Current orders, own fills and own order history in the Trading Workbench."""

from collections.abc import Callable, Iterable, Sequence
from typing import Protocol

from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from online_trader.desktop.workbench_ui.formatting import display_value
from online_trader.desktop.workbench_ui.order_rows import (
    ORDER_HEADERS,
    TRADE_HEADERS,
    OrderRow,
    native_side,
    native_time,
    order_cells,
    sorted_orders,
    sorted_trades,
    trade_cells,
)
from online_trader.desktop.workbench_ui.tables import configure_table, fill_selectable, populate, table
from online_trader.desktop.workbench_ui.widgets import button, group, row

OrderBinding = tuple[str, str]


class GridExporter(Protocol):
    def __call__(
        self,
        grid: QTableWidget,
        headers: Sequence[str],
        *,
        title: str,
        default_name: str,
        sheet_name: str,
        numeric_columns: tuple[str, ...],
        visible_only: bool,
    ) -> None: ...


def _source_title(order: OrderRow) -> str:
    source = order.get('order_source')
    if source in {'MANUAL', 'MANUAL_OPEN', 'MANUAL_PENDING_CLOSE'}:
        return '本机人工'
    return '非人工'


class OrdersPanel:
    def __init__(self, *, contracts: Iterable[str], export_grid: GridExporter) -> None:
        self._export_grid = export_grid
        self._binding: OrderBinding | None = None
        self._orders: list[OrderRow] = []
        self._trades: list[OrderRow] = []
        self._trading_day: str | None = None
        self._cycles: frozenset[str] = frozenset()
        self._active_count = 0
        self._last_render_sig: tuple[object, ...] | None = None
        self._data_version = 0
        self._last_filter_sig: tuple[object, ...] | None = None

        self.current_table = QTableWidget(0, len(ORDER_HEADERS))
        self.current_table.setHorizontalHeaderLabels(ORDER_HEADERS)
        self.current_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.fills_table = QTableWidget(0, len(TRADE_HEADERS))
        self.fills_table.setHorizontalHeaderLabels(TRADE_HEADERS)
        self._history_table = table(ORDER_HEADERS)
        self._history_table.setSelectionMode(QAbstractItemView.SingleSelection)
        for grid in (self.current_table, self.fills_table):
            configure_table(grid)
        for grid in (self.current_table, self.fills_table, self._history_table):
            grid.setObjectName('dashboardGrid')

        self._current_detail = self._detail_label()
        self._history_detail = self._detail_label()
        self.current_table.currentCellChanged.connect(self._render_details)
        self._history_table.currentCellChanged.connect(self._render_details)
        self._contract = QComboBox()
        self._contract.addItems(['全部品种', *contracts])
        self._effect = QComboBox()
        self._effect.addItems(['全部开平', '开仓', '平仓'])
        self._side = QComboBox()
        self._side.addItems(['全部方向', '买', '卖'])
        self._source = QComboBox()
        self._source.addItems(['全部来源', '本机人工', '非人工'])
        for combo in (self._contract, self._effect, self._side, self._source):
            combo.currentTextChanged.connect(self._filter)
        self._count = QLabel('等待柜台同步')
        self._current_scope = QLabel()
        self._history_scope = QLabel()
        self._clear_current = button('清除关联筛选', self._reset_scope)
        self._clear_history = button('清除关联筛选', self._reset_scope)
        self._set_scope_label('')

    def build_current(
        self,
        layout: QVBoxLayout,
        *,
        refresh: Callable[[], None],
        show_manual: Callable[[], None],
        cancel_buttons: Sequence[QPushButton],
    ) -> None:
        filters = group('筛选', layout)
        controls = row(
            QLabel('品种'), self._contract, QLabel('方向'), self._side, QLabel('开平'), self._effect,
            QLabel('来源'), self._source,
        )
        controls.addWidget(self._count)
        controls.addWidget(button('刷新', refresh))
        controls.addWidget(button('导出当前委托', self._export_current))
        filters.addLayout(controls)
        controls.addWidget(button('手动下单', show_manual))
        layout.addLayout(row(self._current_scope, self._clear_current))
        split = QSplitter(Qt.Horizontal)
        layout.addWidget(split, 1)
        orders = QWidget()
        order_layout = QVBoxLayout(orders)
        order_layout.addWidget(self.current_table)
        order_layout.addLayout(row(*cancel_buttons))
        split.addWidget(orders)
        split.addWidget(self._detail_panel(self._current_detail))
        split.setSizes([950, 440])

    def build_fills(self, layout: QVBoxLayout) -> None:
        layout.addLayout(row(button('导出自有成交', self._export_fills)))
        layout.addWidget(self.fills_table)

    def build_history(self, layout: QVBoxLayout) -> None:
        layout.addLayout(row(self._history_scope, self._clear_history, button('导出历史订单', self._export_history)))
        split = QSplitter(Qt.Horizontal)
        layout.addWidget(split, 1)
        split.addWidget(self._history_table)
        split.addWidget(self._detail_panel(self._history_detail))
        split.setSizes([950, 440])

    def _export_current(self) -> None:
        self._export_grid(
            self.current_table,
            ORDER_HEADERS,
            title='导出当前委托',
            default_name='当前委托.xlsx',
            sheet_name='当前委托',
            numeric_columns=('委托量', '未成交', '委托价'),
            visible_only=True,
        )

    def _export_fills(self) -> None:
        self._export_grid(
            self.fills_table,
            TRADE_HEADERS,
            title='导出自有成交',
            default_name='自有成交.xlsx',
            sheet_name='自有成交',
            numeric_columns=('手数', '成交价', '手续费'),
            visible_only=True,
        )

    def _export_history(self) -> None:
        self._export_grid(
            self._history_table,
            ORDER_HEADERS,
            title='导出自有历史订单',
            default_name='自有历史订单.xlsx',
            sheet_name='自有历史订单',
            numeric_columns=('委托量', '未成交', '委托价'),
            visible_only=False,
        )

    def replace_contracts(self, contracts: Iterable[str]) -> None:
        if self._replace_contracts(contracts):
            self._filter()

    def _replace_contracts(self, contracts: Iterable[str]) -> bool:
        choices = ['全部品种', *contracts]
        combo = self._contract
        if choices == [combo.itemText(index) for index in range(combo.count())]:
            return False
        selected = combo.currentText()
        blocked = combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItems(choices)
            if selected in choices:
                combo.setCurrentText(selected)
        finally:
            combo.blockSignals(blocked)
        return True

    def render(
        self,
        *,
        binding: OrderBinding,
        orders: Iterable[OrderRow],
        trades: Iterable[OrderRow],
        contracts: Iterable[str],
        trading_day: str | None,
    ) -> None:
        if binding != self._binding:
            self.reset()
        orders_seq = orders if isinstance(orders, tuple) else tuple(orders)
        trades_seq = trades if isinstance(trades, tuple) else tuple(trades)
        contracts_tuple = tuple(contracts)
        render_sig = (binding, orders_seq, trades_seq, contracts_tuple, trading_day)
        if render_sig == self._last_render_sig and self._binding == binding:
            return
        selected = set(self.selected_order_ids(binding=binding))
        # Only a fully rendered table can provide a command target.
        self._binding = None
        self._orders = sorted_orders(orders_seq)
        self._trades = sorted_trades(trades_seq)
        self._trading_day = trading_day
        self._data_version += 1
        self._last_filter_sig = None
        self._replace_contracts(contracts_tuple)
        grid = self.current_table
        scrollbar = grid.verticalScrollBar()
        scroll_pos = scrollbar.value()
        fills_scrollbar = self.fills_table.verticalScrollBar()
        fills_scroll_pos = fills_scrollbar.value()
        blocked = grid.blockSignals(True)
        try:
            populate(grid, (order_cells(item) for item in self._orders))
            for index, item in enumerate(self._orders):
                grid.item(index, 0).setData(Qt.UserRole, item.get('child_order_id'))
            populate(self.fills_table, (trade_cells(item) for item in self._trades))
            self._apply_filters()
            grid.clearSelection()
            for index, item in enumerate(self._orders):
                if item.get('child_order_id') in selected and not grid.isRowHidden(index):
                    grid.selectionModel().setCurrentIndex(
                        grid.model().index(index, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows
                    )
        finally:
            grid.blockSignals(blocked)
            scrollbar.setValue(min(scroll_pos, scrollbar.maximum()))
            fills_scrollbar.setValue(min(fills_scroll_pos, fills_scrollbar.maximum()))
        self._binding = binding
        self._last_render_sig = render_sig
        self._render_details()

    def reset(self) -> None:
        self._binding = None
        self._last_render_sig = None
        self._data_version += 1
        self._last_filter_sig = None
        self._orders.clear()
        self._trades.clear()
        self._trading_day = None
        self._cycles = frozenset()
        self._active_count = 0
        self._set_scope_label('')
        for grid in (self.current_table, self.fills_table, self._history_table):
            grid.setRowCount(0)
        self._current_detail.clear()
        self._history_detail.clear()
        self._count.setText('等待柜台同步')

    def selected_order_ids(self, *, binding: OrderBinding) -> list[str]:
        if binding != self._binding:
            return []
        grid = self.current_table
        rows = sorted({index.row() for index in grid.selectedIndexes()})
        return [order_id for row_index in rows if (order_id := self._visible_order_id(grid, row_index))]

    def show_related(self, *, contract: str, direction: str, cycle_ids: Iterable[str]) -> bool:
        self._cycles = frozenset(cycle_ids)
        self._set_scope_label(f'关联持仓 · {contract} · {"多" if direction == "LONG" else "空"}')
        for combo in (self._contract, self._effect, self._side, self._source):
            combo.setCurrentIndex(0)
        self._filter()
        return self._active_count == 0 and self._history_table.rowCount() > 0

    def _set_scope_label(self, text: str) -> None:
        for label in (self._current_scope, self._history_scope):
            label.setText(text)
            label.setVisible(bool(text))
        for control in (self._clear_current, self._clear_history):
            control.setVisible(bool(text))

    def _reset_scope(self) -> None:
        self._cycles = frozenset()
        self._set_scope_label('')
        self._filter()

    def _filter(self, *_: object) -> None:
        if self._binding is not None:
            self._apply_filters()
            self._render_details()

    def _apply_filters(self) -> None:
        chosen = self._contract.currentText()
        effect = {'开仓': 'OPEN', '平仓': 'REDUCE'}.get(self._effect.currentText())
        side = self._side.currentText()
        source = self._source.currentText()
        filter_sig = (chosen, effect, side, source, self._cycles, self._trading_day, self._data_version)
        if filter_sig == self._last_filter_sig:
            return
        self._last_filter_sig = filter_sig

        def visible(item: OrderRow) -> bool:
            return (
                (chosen == '全部品种' or item.get('contract_id') == chosen)
                and (effect is None or item.get('effect') == effect)
                and (side == '全部方向' or side == native_side(item))
            )

        active_count = 0
        historical = []
        for index, item in enumerate(self._orders):
            terminal = item.get('terminal_confirmed', item.get('broker_state') in {'FILLED', 'CANCELLED', 'REJECTED'})
            fills_consistent = item.get('reported_fill_qty', item.get('filled_qty')) == item.get('filled_qty')
            unresolved = (
                item.get('send_state') in {'UNKNOWN', 'SEND_POSSIBLE'}
                or item.get('cancel_status') == 'UNKNOWN'
                or not fills_consistent
            )
            keep = visible(item) and (source == '全部来源' or source == _source_title(item))
            if self._cycles:
                keep = item.get('position_cycle_id') in self._cycles
            if terminal and not unresolved and (not self._cycles or keep):
                historical.append(item)
            active = keep and (not terminal or unresolved)
            self.current_table.setRowHidden(index, not active)
            active_count += active
        self._active_count = active_count
        fill_selectable(
            self._history_table,
            [order_cells(item) for item in historical],
            [item.get('child_order_id') for item in historical],
        )
        fill_count = 0
        for index, item in enumerate(self._trades):
            keep = (self._trading_day is None or item.get('trading_day') == self._trading_day) and visible(item)
            self.fills_table.setRowHidden(index, not keep)
            fill_count += keep
        self._count.setText(f'当前委托 {active_count} 笔   /   成交 {fill_count} 笔')

    @staticmethod
    def _visible_order_id(grid: QTableWidget, index: int) -> str | None:
        cell = grid.item(index, 0)
        order_id = cell.data(Qt.UserRole) if cell is not None and not grid.isRowHidden(index) else None
        return order_id if isinstance(order_id, str) and order_id else None

    @staticmethod
    def _detail_label() -> QLabel:
        label = QLabel('选择委托查看详情', objectName='workspaceDetail')
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        return label

    @staticmethod
    def _detail_panel(label: QLabel) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        group('委托详情', layout).addWidget(label)
        layout.addStretch()
        return panel

    def _render_details(self, *_: object) -> None:
        if self._binding is None:
            return
        for grid, label in ((self.current_table, self._current_detail), (self._history_table, self._history_detail)):
            order_id = self._visible_order_id(grid, grid.currentRow())
            order = (
                next((item for item in self._orders if item.get('child_order_id') == order_id), None)
                if order_id
                else None
            )
            label.setText(self._order_detail(order) if order is not None else '选择委托查看详情')

    def _order_detail(self, order: OrderRow) -> str:
        cells = order_cells(order)
        lines = [
            f'{order["contract_id"]} · {cells[2]} · {cells[3]}',
            f'委托编号    {cells[0]}',
            f'来源    {_source_title(order)}',
            f'委托量    {cells[4]} 手',
            f'已成交    {display_value(order.get("filled_qty"))} 手',
            '',
            '委托与成交记录',
        ]
        if order.get('source_time_ns'):
            lines.append(f'{cells[8]}    柜台报单时间')
        fills = sorted(
            (trade for trade in self._trades if trade.get('child_order_id') == order.get('child_order_id')),
            key=lambda trade: int(trade.get('source_time_ns') or 0),
        )
        lines.extend(
            f'{native_time(trade.get("source_time_ns"))}    成交 {trade["quantity"]} 手 @ {trade["price"]}'
            for trade in fills
        )
        lines.append(f'当前柜台回报    {cells[7]}')
        if order.get('cancel_status'):
            states = {
                'SEND_POSSIBLE': '撤单已请求',
                'CALL_RETURNED': '等待柜台结果',
                'UNKNOWN': '撤单结果待核对',
                'CONFIRMED': '已确认撤单',
                'CANCELLED': '已撤单',
                'DEFINITELY_NOT_SENT': '撤单未发出',
            }
            status = order['cancel_status']
            lines.append('撤单回报    ' + states.get(status, status))
        if order.get('native_message'):
            lines.append(order['native_message'])
        return '\n'.join(lines)
