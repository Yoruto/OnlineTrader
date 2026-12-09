"""Manual trading form and scoped selections for the Workbench."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from html import escape

from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QSizePolicy, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from online_trader.configuration.symbol_csv import match_contract_catalog
from online_trader.desktop.workbench_ui.formatting import beijing, display_value
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord, current_trading_day
from online_trader.desktop.workbench_ui.order_rows import (
    ORDER_HEADERS,
    POSITION_HEADERS,
    TRADE_HEADERS,
    order_cells,
    position_cells,
    sorted_orders,
    sorted_trades,
    trade_cells,
)
from online_trader.desktop.workbench_ui.tables import populate, table
from online_trader.desktop.workbench_ui.widgets import button, group, row


@dataclass(frozen=True, slots=True)
class ManualTradeActions:
    open_order: Callable[[str, str, int, str], None]
    close_cycle: Callable[[str, int | None], None]
    close_positions: Callable[[], None]
    close_all: Callable[[], None]
    cancel_orders: Callable[[list[str]], None]
    cancel_account: Callable[[], None]


class ManualTradingPanel:
    def __init__(
        self,
        *,
        actions: ManualTradeActions,
        get_current_view: Callable[[], ProjectionRecord | None],
        get_names: Callable[[], Iterable[str]],
        allows_operation: Callable[[str], bool],
        quote_is_current: Callable[[], bool] = lambda: True,
    ) -> None:
        self._actions = actions
        self._get_current_view = get_current_view
        self._get_names = get_names
        self._allows_operation = allows_operation
        self._quote_is_current = quote_is_current
        self._view: ProjectionRecord | None = None
        self._selection_binding: tuple[str, str, str | None] | None = None
        self._price_scope: tuple[str, str, str | None] | None = None
        self.manual_catalog: Sequence[str] | None = None
        self._account_label = ''

    @staticmethod
    def _binding(view: ProjectionRecord) -> tuple[str, str, str | None]:
        return view['account_key'], view['kernel_boot_id'], current_trading_day(view)

    def _selection_is_current(self) -> bool:
        view = self._get_current_view()
        return view is not None and self._selection_binding == self._binding(view)

    def reset(self) -> None:
        self._selection_binding = None
        self._view = None
        self._price_scope = None
        self.manual_code.clear()
        self.manual_price.clear()
        self._price_feedback.hide()
        self.manual_catalog = None
        self.manual_scoped_codes = ()
        self.set_catalog_status('')
        self.set_connection_status('等待所选账号同步')
        self._account_label = ''
        self.manual_funds.setText('等待账户同步')
        self.manual_quote.setText('等待行情')
        for grid in self.manual_tables.values():
            grid.setRowCount(0)
        self.set_controls(False)

    def price_mode(self) -> str:
        return self.manual_close_price_mode.currentText()

    def set_connection_status(self, message: str) -> None:
        self.manual_status.setText(' · '.join(message.split(' · ')[:2]))
        self._connection_details.setToolTip(message)
        self._connection_message = message

    def apply_context(self, view: ProjectionRecord, *, connection_text: str, account_label: str) -> None:
        self._view = view
        self._account_label = account_label
        self.set_connection_status(connection_text)
        self.render_funds()
        config = view['configuration']
        mode = config.get('manual_close_price_mode')
        scope = (view['account_key'], view['kernel_boot_id'], mode)
        if self._price_scope != scope:
            default_index = self.manual_close_price_mode.findText(mode) if isinstance(mode, str) else -1
            self.manual_close_price_mode.setCurrentIndex(max(default_index, 0))
            self._price_scope = scope
        codes = tuple(config.get('scoped_contracts') or self._get_names())
        if self.manual_scoped_codes != codes:
            self.manual_scoped_codes = codes
            self.filter_manual_catalog()

    def set_catalog_loading(self, busy: bool) -> None:
        self.manual_catalog_button.setEnabled(not busy)

    def set_catalog_status(self, message: str) -> None:
        self.manual_catalog_status.setText(message)
        self.manual_catalog_status.setVisible(bool(message))

    def apply_catalog(self, rows: Sequence[str]) -> str:
        self.manual_catalog = tuple(rows)
        message = f'已加载 {len(rows)} 个期货合约' if rows else '行情服务未返回合约'
        self.set_catalog_status(message)
        self.filter_manual_catalog()
        return message

    def build(
        self,
        layout: QVBoxLayout,
        *,
        open_session: Callable[[], None],
        load_catalog: Callable[[], bool],
    ) -> None:
        account = group('连接', layout)
        self.manual_status = QLabel('等待账户同步')
        self.manual_close_price_mode = QComboBox()
        self.manual_close_price_mode.addItems(['对手价', '排队价', '最新价'])
        self._connection_message = self.manual_status.text()
        self._connection_details = button(
            '状态详情',
            lambda: QMessageBox.information(self.manual_status, '连接状态', self._connection_message),
        )
        self.manual_catalog_button = button('加载合约', load_catalog)
        self.manual_catalog_status = QLabel('')
        self.manual_catalog_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        account.addLayout(row(
            self.manual_status,
            self._connection_details,
            button('连接设置', open_session),
            self.manual_catalog_button,
            QLabel('平仓价格'),
            self.manual_close_price_mode,
        ))
        self.manual_catalog_status.hide()
        account.addWidget(self.manual_catalog_status)
        columns = QHBoxLayout()
        order = group('下单', columns, stretch=5)
        self.manual_code = QComboBox()
        self.manual_code.setEditable(True)
        self.manual_code.setInsertPolicy(QComboBox.NoInsert)
        self.manual_code.setCompleter(None)
        self.manual_scoped_codes = ()
        self.manual_code.lineEdit().setPlaceholderText('合约、品种名或月份')
        self.manual_code.lineEdit().textEdited.connect(self.manual_catalog_edited)
        self.manual_code.addItems(self._get_names())
        self.manual_code.currentTextChanged.connect(self.render_manual)
        self.manual_side = QComboBox()
        self.manual_side.addItems(['买开', '卖开'])
        self.manual_quantity = QSpinBox()
        self.manual_quantity.setRange(1, 2147483647)
        self.manual_price = QLineEdit()
        self.manual_price.setPlaceholderText('0 = 最新价')
        self.submit_button = button('提交开仓', self.submit)
        self.latest_button = button('用最新价', self.fill_latest)
        self._price_feedback = QLabel()
        self._price_feedback.setWordWrap(True)
        self._price_feedback.hide()
        self.manual_code.currentTextChanged.connect(self._price_feedback.hide)
        self.manual_price.textChanged.connect(self._price_feedback.hide)
        self.quick_sizes = []
        order.addWidget(QLabel('快捷开仓（对手价，确认后提交）'))
        for side, label in enumerate(('买开', '卖开')):
            controls = []
            for qty in (1, 2, 5, 10, 20):
                control = button(f'{label}{qty}', lambda checked=False, s=side, q=qty: self.quick_open(s, q))
                control.setToolTip('使用当前对手价生成限价，确认后提交。价格框只用于下方的「提交开仓」。')
                controls.append(control)
                self.quick_sizes.append(control)
            order.addLayout(row(*controls))
        order.addLayout(row(QLabel('合约'), self.manual_code, QLabel('方向'), self.manual_side))
        order.addLayout(row(QLabel('手数'), self.manual_quantity, QLabel('价格'), self.manual_price))
        order.addLayout(row(self.submit_button, self.latest_button))
        order.addWidget(self._price_feedback)
        self.manual_position = QLabel('选中持仓：无')
        self.manual_close_buttons = {}
        for qty, label in ((None, '平所选持仓'), (1, '平1手'), (5, '平5手')):
            self.manual_close_buttons[qty] = button(label, lambda checked=False, q=qty: self.close_manual_position(q))
        self.manual_close_all = button('批量平仓', lambda: self._actions.close_all())
        self.manual_close_all.setToolTip('按当前可平持仓清单批量提交，需确认。')
        self.manual_notice = QLabel('等待账户同步。')
        self.manual_notice.setWordWrap(True)
        order.addWidget(self.manual_notice)
        order.addStretch()
        quote = group('行情盘口', columns, stretch=4)
        self.manual_quote = QLabel('等待行情')
        self.manual_quote.setAlignment(Qt.AlignTop)
        self.manual_quote.setTextFormat(Qt.RichText)
        quote.addWidget(self.manual_quote)
        funds = group('账户资金（元）', columns, stretch=3)
        self.manual_funds = QLabel('等待同步')
        self.manual_funds.setAlignment(Qt.AlignTop)
        self.manual_funds.setTextFormat(Qt.RichText)
        funds.addWidget(self.manual_funds)
        layout.addLayout(columns)
        summary = group('当日委托、成交与持仓', layout, stretch=4)
        self._tabs = QTabWidget()
        self.manual_tables = {}
        self._pages = {}
        self.manual_cancel = button('撤所选委托', self.cancel_manual_order)
        self.manual_cancel_account = button('撤全部挂单', self._actions.cancel_account)
        for key, title, headers in (
            ('orders', '当日委托', ORDER_HEADERS),
            ('trades', '当日成交', TRADE_HEADERS),
            ('cycles', '当前持仓（可选中平仓）', POSITION_HEADERS),
        ):
            grid = table(headers)
            self.manual_tables[key] = grid
            page = QWidget()
            page_layout = QVBoxLayout(page)
            page_layout.setContentsMargins(4, 4, 4, 4)
            grid.setMinimumHeight(84)
            page_layout.addWidget(grid, 1)
            if key == 'orders':
                page_layout.addLayout(row(self.manual_cancel, self.manual_cancel_account))
            elif key == 'cycles':
                page_layout.addWidget(self.manual_position)
                page_layout.addLayout(row(*self.manual_close_buttons.values(), self.manual_close_all))
            self._pages[key] = page
            self._tabs.addTab(page, title)
        self.manual_controls_enabled = False
        self.manual_owner_controls = False
        for key in ('cycles', 'orders'):
            self.manual_tables[key].itemSelectionChanged.connect(self.refresh_manual_selection)
        summary.addWidget(self._tabs)

    def set_controls(self, enabled: bool, *, owner_controls: bool = False) -> None:
        self.manual_controls_enabled = enabled
        self.manual_owner_controls = owner_controls
        self.update_manual_open_controls()
        self.refresh_manual_selection()

    def update_manual_open_controls(self):
        view = self._get_current_view()
        config = view['configuration'] if view is not None else {}
        bound = self.manual_code.currentText() in (config.get('scoped_contracts') or self._get_names())
        ready = bool(
            self.manual_controls_enabled
            and view is not None
            and (config.get('manual_single_order') or
                 (view.get('entry_authority') == 'ARMED' and config.get('manual_workbench')))
            and bound
            and self._allows_operation('MANUAL_OPEN')
        )
        self.submit_button.setEnabled(ready)
        for control in self.quick_sizes:
            control.setEnabled(ready)
        if ready:
            message = '提交前确认合约、方向、手数和限价'
        elif (config.get('manual_workbench') or config.get('manual_single_order')) and not bound:
            message = '请选择当前账户允许人工开仓的合约。'
        elif view is None:
            message = '请连接账户并等待柜台同步。'
        else:
            message = '当前暂不可人工开仓，请检查账户连接和交易状态。'
        self.manual_notice.setText(message)

    def manual_catalog_edited(self, text):
        self.filter_manual_catalog(text)

    def filter_manual_catalog(self, text: str | None = None) -> None:
        from online_trader.configuration.rollover import filter_active_contracts

        codes = (self._view or {}).get('configuration', {}).get('scoped_contracts') or list(self._get_names())
        selected = self.manual_code.currentText() if text is None else text
        active_catalog = filter_active_contracts(self.manual_catalog or ())
        catalog = list(dict.fromkeys([*codes, *active_catalog]))
        matches = (
            catalog[:100]
            if text is None or not selected.strip()
            else match_contract_catalog(selected, catalog, limit=100)
        )
        self.manual_code.blockSignals(True)
        self.manual_code.clear()
        self.manual_code.addItems(matches)
        self.manual_code.setCurrentText(selected or (matches[0] if matches else ''))
        self.manual_code.blockSignals(False)
        self.render_manual()
        if text is not None and self.manual_catalog is not None:
            self.manual_catalog_status.setText(f'显示 {len(matches)} 个匹配合约' if matches else '未找到匹配合约')

    def quick_open(self, side, qty):
        self.manual_side.setCurrentIndex(side)
        self.manual_quantity.setValue(qty)
        self._actions.open_order(self.manual_code.currentText(), ('LONG', 'SHORT')[side], qty, 'OPPONENT')

    def selected_manual_ids(self, key):
        return [
            tuple(value) if isinstance(value, list) else value
            for index in self.manual_tables[key].selectionModel().selectedRows()
            if (value := index.data(Qt.UserRole)) is not None
        ]

    def refresh_manual_selection(self):
        view = self._get_current_view() or self._view or {}
        owned = [
            item
            for item in view.get('cycles', [])
            if item['remaining_quantity'] > 0 and item.get('management_state') not in {'TAKEOVER_PENDING', 'TAKEN_OVER'}
        ]
        inventory = view.get('configuration', {}).get('account_close_rows', ())
        selected = self.selected_manual_ids('cycles')
        position = next(
            (item for item in (*owned, *inventory) if len(selected) == 1 and item['position_cycle_id'] == selected[0]), None
        )
        available = position['remaining_quantity'] if position else 0
        detail_unavailable = bool(view.get('detail_unavailable'))
        owner_close = detail_unavailable and self.manual_owner_controls
        close_controls = self.manual_controls_enabled or self.manual_owner_controls
        close_allowed = self._allows_operation('MANUAL_CLOSE')
        close_all_allowed = self._allows_operation('MANUAL_CLOSE_ALL')
        cancel_allowed = self._allows_operation('CANCEL_SELECTED')
        cancel_account_allowed = self._allows_operation('CANCEL_NATIVE_ACCOUNT')
        self.manual_position.setText(
            '当前持仓明细已省略，可向执行器查询。'
            if detail_unavailable
            else f'选中持仓：{position["contract_id"]} {available} 手'
            if position
            else '选中持仓：无'
        )
        self.manual_close_buttons[None].setText('查询可平持仓' if detail_unavailable else '平所选持仓')
        for qty, control in self.manual_close_buttons.items():
            control.setEnabled(
                close_allowed
                and (
                    (owner_close and qty is None)
                    or (close_controls and available > 0 and (qty is None or qty <= available))
                )
            )
        configuration = view.get('configuration', {})
        mode = configuration.get('manual_close_price_mode')
        self.manual_close_all.setEnabled(
            close_all_allowed and mode is not None and (owner_close or (close_controls and bool(owned or inventory)))
        )
        self.manual_close_price_mode.setEnabled(mode is not None and (owner_close or close_controls))
        selected = self.selected_manual_ids('orders')
        active = {item['child_order_id'] for item in view.get('orders', []) if item.get('potential_remaining')}
        self.manual_cancel.setEnabled(
            cancel_allowed and close_controls and bool(selected) and set(selected) <= active
        )
        cancel_review = configuration.get('native_cancel_review') or {}
        self.manual_cancel_account.setEnabled(
            cancel_account_allowed and self.manual_controls_enabled and bool(cancel_review.get('active_count'))
        )

    def close_manual_position(self, quantity: int | None) -> None:
        current_view = self._get_current_view() or self._view
        if (current_view or {}).get('detail_unavailable'):
            self._actions.close_positions()
            return
        if self._tabs.currentWidget() is not self._pages['cycles'] or not self._selection_is_current():
            return
        selected = self.selected_manual_ids('cycles')
        if len(selected) == 1:
            self._actions.close_cycle(selected[0], quantity)

    def cancel_manual_order(self) -> None:
        if self._tabs.currentWidget() is not self._pages['orders'] or not self._selection_is_current():
            return
        selected = self.selected_manual_ids('orders')
        if selected:
            self._actions.cancel_orders(selected)

    def render_tables(self, view: ProjectionRecord) -> None:
        binding = self._binding(view)
        same_binding = binding == self._selection_binding
        self._selection_binding = None
        day = binding[2]
        orders = [
            item for item in sorted_orders(view['orders']) if day is not None and item.get('native_trading_day') == day
        ]
        trades = [item for item in sorted_trades(view['trades']) if day is not None and item.get('trading_day') == day]
        positions = [item for item in view['cycles'] if item['remaining_quantity'] > 0]
        positions.extend(view.get('configuration', {}).get('account_close_rows', ()))
        for name, items, cells, identity in (
            ('orders', orders, order_cells, 'child_order_id'),
            ('trades', trades, trade_cells, 'trade_key'),
            ('cycles', positions, position_cells, 'position_cycle_id'),
        ):
            grid = self.manual_tables[name]
            selected = set(self.selected_manual_ids(name)) if same_binding else set()
            grid.clearSelection()
            populate(grid, [cells(item) for item in items])
            for index, item in enumerate(items):
                if source := item.get('inventory_source'):
                    label = '本机人工' if source == 'MANUAL' else '非人工'
                    grid.item(index, 0).setText(f"{item['contract_id']} · {label}")
                row_id = tuple(item[identity]) if isinstance(item[identity], list) else item[identity]
                grid.item(index, 0).setData(Qt.UserRole, row_id)
                if row_id in selected:
                    grid.selectionModel().select(
                        grid.model().index(index, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows
                    )
        self._selection_binding = binding
        self.refresh_manual_selection()

    def submit(self):
        self._actions.open_order(
            self.manual_code.currentText(),
            'LONG' if self.manual_side.currentIndex() == 0 else 'SHORT',
            self.manual_quantity.value(),
            self.manual_price.text().strip(),
        )

    def fill_latest(self):
        market = self.current_market()
        if self._quote_is_current() and market.get('fresh') and market.get('last'):
            self.manual_price.setText(market['last'])
            self._price_feedback.hide()
        else:
            self._price_feedback.setText('所选合约暂无可用的最新价，请等待行情更新。')
            self._price_feedback.show()

    def current_market(self):
        return next(
            (
                item
                for item in (self._get_current_view() or self._view or {}).get('markets', [])
                if item['contract_id'] == self.manual_code.currentText()
            ),
            {},
        )

    def render_manual(self, *_):
        if self._view is None:
            return
        self.update_manual_open_controls()
        quote = self.current_market()
        stamp = quote.get('source_time_utc')
        code = escape(self.manual_code.currentText())
        if not quote:
            self.manual_quote.setText(f'<b>{code}</b><br>等待行情' if code else '等待行情')
            return
        fresh = quote.get('fresh')
        time_text = beijing(stamp).strftime('%H:%M:%S') if stamp else '—'
        last = escape(display_value(quote.get('last')))
        book = [
            '<table width="100%" cellspacing="0" cellpadding="1">'
            '<tr bgcolor="#edf2f8"><td>卖档</td><td align="right">价格</td><td align="right">挂单量</td>'
            '<td>买档</td><td align="right">价格</td><td align="right">挂单量</td></tr>'
        ]
        for level in range(1, 6):
            cells = []
            for side, label, color, highlight in (
                ('ask', '卖', '#17674f', '#edf7f2'),
                ('bid', '买', '#a4313c', '#fff1f1'),
            ):
                price = quote.get(f'{side}{level}') if fresh else None
                size = quote.get(f'{side}_volume{level}') if price is not None else None
                background = highlight if level == 1 else '#ffffff'
                cells.append(
                    f'<td bgcolor="{background}" style="color:{color}">{label}{level}</td>'
                    f'<td bgcolor="{background}" align="right">{escape(display_value(price))}</td>'
                    f'<td bgcolor="{background}" align="right">{escape(display_value(size))}</td>'
                )
            book.append(f'<tr>{"".join(cells)}</tr>')
        book.append('</table>')
        rows = [
            (('开盘', quote.get('open')), ('最高', quote.get('day_high'))),
            (('最低', quote.get('day_low')), ('昨结', quote.get('pre_settlement'))),
            (('今结', quote.get('settlement')), ('成交量', quote.get('volume'))),
            (('持仓量', quote.get('open_interest')), ('涨停', quote.get('upper_limit'))),
            (('跌停', quote.get('lower_limit')), ('保证金/手', quote.get('margin'))),
            (('手续费/手', quote.get('commission')), ('最小变动', quote.get('price_tick'))),
        ]
        stats = ''.join(
            '<tr>' + ''.join(
                f'<td style="color:#52647d">{label}</td><td align="right">{escape(display_value(value))}</td>'
                for label, value in line
            ) + '</tr>'
            for line in rows
        )
        status = time_text if fresh else f'{time_text} · 行情未更新'
        self.manual_quote.setText(
            f'<b>{code}</b> &nbsp; <span style="color:#52647d">{status}</span><br>'
            f'最新价 &nbsp; <span style="font-size:17pt;font-weight:600">{last}</span>'
            f'{"".join(book)}<table width="100%" cellspacing="0" cellpadding="1">{stats}</table>'
        )

    def render_funds(self) -> None:
        account = (self._view or {}).get('account_metrics') or {}
        fields = (
            ('账户权益', 'balance'), ('可用资金', 'available'), ('占用保证金', 'margin'),
            ('风险度', 'risk_ratio'), ('持仓盈亏', 'position_profit'), ('平仓盈亏', 'close_profit'),
            ('手续费', 'commission'), ('昨结权益', 'pre_balance'),
        )
        rows = []
        for label, key in fields:
            raw = account.get(key)
            value = Decimal(raw) if raw is not None else None
            amount = '—'
            if value is not None:
                amount = f'{value:.2%}' if key == 'risk_ratio' else f'{value:,.2f}'
            accent = key in {'balance', 'available'}
            color = '#102d52'
            if key in {'position_profit', 'close_profit'} and value:
                color = '#a4313c' if value > 0 else '#17674f'
            style = f'color:{color};font-size:{"13pt" if accent else "10pt"}'
            background = '#edf2f8' if accent else '#ffffff'
            rows.append(
                f'<tr bgcolor="{background}"><td style="color:#52647d">{label}</td>'
                f'<td align="right" style="{style}">{amount}</td></tr>'
            )
        heading = escape(self._account_label)
        self.manual_funds.setText(
            f'<b>{heading}</b><table width="100%" cellspacing="0" cellpadding="2">{"".join(rows)}</table>'
        )
