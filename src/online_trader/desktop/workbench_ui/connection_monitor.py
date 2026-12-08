"""Presentation for account funds, connection and contract status."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Literal

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QGridLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from online_trader.desktop.workbench_ui.formatting import BEIJING
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord, market_quote_states
from online_trader.desktop.workbench_ui.order_rows import POSITION_HEADERS
from online_trader.desktop.workbench_ui.tables import populate, table
from online_trader.desktop.workbench_ui.widgets import button, group, row


SYMBOL_HEADERS = ('品种名', '合约代码', '开仓', '止损', '止盈', '下单手数', '半仓参数', '滞回点')
MonitorDetail = Literal['positions', 'execution', 'external', 'blocks']


def market_age_summary(quotes: Iterable[ProjectionRecord]) -> str:
    quotes = tuple(quotes)
    active = [quote for quote in quotes if quote.get('market_session_active') is True]
    if not active:
        resting = quotes and all(quote.get('quote_time_reason') == 'QUOTE_OUTSIDE_CURRENT_SESSION' for quote in quotes)
        return '休市' if resting else '等待盘段核对'
    ages = [
        int(quote['source_age_raw_ns'])
        for quote in active
        if quote.get('source_age_raw_ns') is not None
        and quote.get('quote_time_reason') in (None, 'QUOTE_STALE', 'QUOTE_LEADS_LOCAL_UTC')
    ]
    valid = [age for age in ages if age >= 0]
    parts = [f'{max(valid) / 1_000_000_000:.3f} 秒'] if valid else []
    if any(age < 0 for age in ages):
        parts.append('源时间领先')
    if len(ages) < len(active):
        parts.append('部分报价待核对' if ages else '等待同盘报价')
    return ' · '.join(parts)


class ConnectionMonitorPanel:
    def __init__(self) -> None:
        self.fund_values: dict[str, str | None] = {}

    def build(
        self,
        layout: QVBoxLayout,
        *,
        funds_label: QLabel,
        positions: QTableWidget,
        markets: QWidget,
        protection: QWidget,
        external: QWidget,
        blocks: QWidget,
        close_position_button: QPushButton,
        flatten_button: QPushButton,
        show_related_orders: Callable[[], None] | None = None,
        market_feed: QWidget | None = None,
    ) -> None:
        account = group('账户与连接详情', layout)
        funds_label.hide()
        self.home_state = QLabel()
        self.home_connection = QLabel()
        self.home_connection.setWordWrap(True)
        self.home_quote_delay = QLabel()
        account.addLayout(row(self.home_state, self.home_quote_delay))
        account.addWidget(self.home_connection)
        metrics = QGridLayout()
        self.fund_metrics = {}
        fields = (
            ('margin', '当前保证金'),
            ('margin_ratio', '资金使用率'),
            ('risk_ratio', '风险度'),
            ('close_profit', '平仓盈亏'),
            ('fees', '手续费'),
            ('today_ratio', '盈亏比例'),
            ('opening_orders', '开仓委托'),
            ('local_time', '本机时间'),
        )
        for index, (key, title) in enumerate(fields):
            metric = QLabel(f'{title}   —')
            metric.setStyleSheet('color: #19498c;')
            metrics.addWidget(metric, index // 4, index % 4)
            self.fund_metrics[key] = (metric, title)
        account.addLayout(metrics)
        self.quote_status = QLabel('合约行情 · 等待首份快照')
        self.quote_status.setWordWrap(True)
        account.addWidget(self.quote_status)
        states = group('品种状态', layout, horizontal=True)
        self.status_labels = []
        for name, title in (('waiting', '未触发当日停开'), ('blocked', '当日已停止开仓'), ('pending', '平仓待确认')):
            box = group(title, states, stretch=1)
            label = QLabel('等待同步')
            label.setObjectName(name)
            label.setWordWrap(True)
            label.setMinimumHeight(48)
            label.setAlignment(Qt.AlignTop)
            if name == 'waiting':
                label.setToolTip('品种尚未触发当日停开。开仓仍需全局授权，并满足当前信号和风控。')
            box.addWidget(label)
            self.status_labels.append(label)
        self._details = QTabWidget()
        self._positions = positions
        positions.setColumnCount(len(POSITION_HEADERS))
        positions.setHorizontalHeaderLabels(POSITION_HEADERS)
        positions.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        positions_page = QWidget()
        positions_layout = QVBoxLayout(positions_page)
        positions_layout.addWidget(positions, 1)
        self._details.addTab(positions_page, '实时持仓')
        execution = QWidget()
        execution_layout = QVBoxLayout(execution)
        self.home_symbol_source = QLabel()
        execution_layout.addWidget(self.home_symbol_source)
        self.home_symbols = table(SYMBOL_HEADERS)
        execution_layout.addWidget(self.home_symbols, 1)
        self._details.addTab(execution, '执行参数')
        self._details.addTab(markets, '实时行情')
        protection_index = self._details.addTab(protection, '保护明细')
        self._details.setTabToolTip(
            protection_index,
            '区分本地策略保护计划（触发前不在柜台挂单）与实际柜台活动委托；实际挂单请在「当前委托」页查看。',
        )
        self._details.addTab(external, '柜台持仓差异')
        self._details.addTab(blocks, '阻挡详情')
        if market_feed is not None:
            self._details.addTab(market_feed, '双行情源对照')
        positions_group = group('持仓与运行明细', layout, stretch=4)
        positions_group.addWidget(self._details)
        action_buttons = [close_position_button]
        self.related_orders_button: QPushButton | None = None
        if show_related_orders is not None:
            self.related_orders_button = button('查看关联委托', show_related_orders)
            self.related_orders_button.setEnabled(False)
            positions.itemSelectionChanged.connect(self._update_related_orders_state)
            positions.currentCellChanged.connect(self._update_related_orders_state)
            action_buttons.append(self.related_orders_button)
        positions_layout.addLayout(row(*action_buttons))
        positions_group.addLayout(row(flatten_button))
        self._destinations = {
            'positions': positions_page, 'execution': execution, 'external': external, 'blocks': blocks,
        }

    def _update_related_orders_state(self, *_: object) -> None:
        if self.related_orders_button is None:
            return
        selected_rows = [
            index.row()
            for index in self._positions.selectionModel().selectedRows()
            if not self._positions.isRowHidden(index.row())
        ]
        if not selected_rows:
            current = self._positions.currentRow()
            if current >= 0 and not self._positions.isRowHidden(current):
                selected_rows = [current]
        self.related_orders_button.setEnabled(bool(selected_rows))

    def show_detail(self, destination: MonitorDetail) -> None:
        self._details.setCurrentWidget(self._destinations[destination])

    def render_connection(self, *, state: str, description: str, engine_tooltip: str) -> None:
        self.home_state.setText(state)
        self.home_connection.setText(description)
        self.home_connection.setToolTip(engine_tooltip)

    def render_execution_settings(self, source: str, rows: Sequence[Sequence[object]]) -> None:
        self.home_symbol_source.setText(source)
        populate(self.home_symbols, rows)

    def set_quote_status(self, message: str) -> None:
        self.quote_status.setText(message)

    def reset(self) -> None:
        self.fund_values.clear()
        for label, title in self.fund_metrics.values():
            label.setText(f'{title}   —')
        self.render_strategy_monitor(None, view={}, projection_current=False)
        for label in self.status_labels:
            label.setText('等待同步')
        self.set_quote_status('合约行情 · 等待所选账号同步')
        if self.related_orders_button is not None:
            self.related_orders_button.setEnabled(False)

    def render_market_states(
        self,
        *,
        waiting: Sequence[str],
        blocked: Sequence[str],
        pending: Sequence[str],
        quote_states: Mapping[str, str],
        codes: Sequence[str],
    ) -> None:
        for label, lines in zip(self.status_labels, (waiting, blocked, pending)):
            label.setText('\n'.join(lines) or '（无）')
        fresh = sum(status == '新鲜' for status in quote_states.values())
        lagging = [code for code, status in quote_states.items() if status == '行情已滞后']
        backlogged = [code for code, status in quote_states.items() if status == '本机处理积压']
        resting = sum(status == '休市' for status in quote_states.values())
        if codes and resting == len(codes):
            self.quote_status.setText('合约行情 · 休市')
        else:
            details = [f'{fresh} / {len(codes) - resting} 个合约有新鲜报价']
            if lagging:
                details.append(f'滞后 ({len(lagging)})：{"、".join(lagging)}')
            if backlogged:
                details.append(f'本机积压 ({len(backlogged)})：{"、".join(backlogged)}')
            waiting_count = sum(status == '等待行情' for status in quote_states.values())
            if waiting_count:
                details.append(f'{waiting_count} 个合约等待行情')
            if resting:
                details.append(f'{resting} 个合约休市')
            self.quote_status.setText('合约行情 · ' + ' · '.join(details))

    def render_funds(self, account: ProjectionRecord, view: ProjectionRecord) -> None:
        known = account.get('funds_quality') not in ('UNKNOWN', None)
        values = {key: account.get(key) if known else None for key in ('equity', 'available', 'margin', 'fees')}
        native = view.get('account_metrics')
        if native:
            values.update(
                {
                    key: native.get(key)
                    for key in (
                        'available',
                        'margin',
                        'risk_ratio',
                        'close_profit',
                        'position_profit',
                        'float_profit',
                        'opening_orders',
                    )
                }
            )
            values['equity'] = native.get('balance')
            values['fees'] = native.get('commission')
            pre_balance = native.get('pre_balance')
            if pre_balance is not None and values['equity'] is not None:
                previous = Decimal(pre_balance)
                today = Decimal(values['equity']) - previous
                values['today_pnl'] = f'{today:+,.2f}'
                if previous > 0:
                    values['today_ratio'] = f'{today / previous:+.2%}'
        if values.get('margin') is not None and values.get('equity') is not None:
            equity = Decimal(values['equity'])
            values['margin_ratio'] = f'{(Decimal(values["margin"]) / equity if equity > 0 else Decimal(0)):.2%}'
        for key in ('equity', 'available', 'margin', 'close_profit', 'position_profit', 'float_profit', 'fees'):
            if values.get(key) is not None:
                sign = '+' if key in {'close_profit', 'position_profit', 'float_profit'} else ''
                values[key] = format(Decimal(values[key]), f'{sign},.2f')
        if values.get('risk_ratio') is not None:
            values['risk_ratio'] = f'{Decimal(values["risk_ratio"]):.2%}'
        now = datetime.now(BEIJING)
        values['local_time'] = now.strftime('%H:%M:%S')
        self.fund_values = values
        for key, (metric, title) in self.fund_metrics.items():
            value = values.get(key)
            metric.setText(f'{title}   {value if value is not None else "—"}')

    def render_strategy_monitor(
        self, monitor: ProjectionRecord | None, *, view: ProjectionRecord, projection_current: bool
    ) -> None:
        markets = {item['contract_id']: item for item in view.get('markets', ())}
        value = market_age_summary(markets.values()) if monitor and projection_current else '—'
        self.home_quote_delay.setText(f'盘中源报价年龄   {value}')
        self.home_quote_delay.setToolTip('取活跃盘段中同盘报价的最大年龄，由应用 UTC 减去源时间。')
        if not monitor:
            return
        armed = view.get('entry_authority') == 'ARMED'
        quote_states = market_quote_states(markets, (item['contract_id'] for item in monitor['symbols']), monitor)
        groups = {'ACTIVE': [], 'STOPPED': [], 'PENDING': []}
        for symbol in monitor['symbols']:
            state = symbol['state']
            code = symbol['contract_id']
            status = symbol.get('status') or '等待行情'
            position = symbol.get('position_quantity', 0)
            if state == 'ACTIVE':
                if quote_states[code] == '休市' and status != '品种已手动停用':
                    status = '休市'
                elif status == '可开仓' and not armed:
                    status = '已停止新开仓'
            if state == 'ACTIVE' and position:
                status = '📌持仓中' if status == '持仓中' else '📌持仓中 · ' + status
            marker = {'ACTIVE': '●', 'STOPPED': '⛔', 'PENDING': '⏳'}[state]
            parts = [f'{marker} {symbol["name"]} ({code})  {status}']
            net = symbol.get('net_loss_points')
            if net is not None:
                points = Decimal(net)
                parts.append(f'{"净亏" if points >= 0 else "净盈"}{abs(points):.0f}点')
            if state == 'ACTIVE':
                parts.append(f'报单{symbol["opening_orders"]}次')
                if symbol.get('main_contract'):
                    parts.append(f'主力:{symbol["main_contract"]}')
                if symbol.get('real_margin_rate') is not None:
                    parts.append(f'实时保证金率 {Decimal(symbol["real_margin_rate"]):.2%}')
            elif state == 'PENDING' and position:
                parts.append(f'剩余 {position} 手')
            groups[state].append('  '.join(parts))
        for label, lines in zip(self.status_labels, groups.values()):
            label.setText('\n'.join(lines) or '（无）')
