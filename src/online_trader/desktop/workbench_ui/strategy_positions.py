"""Strategy position groups, protections and related-order navigation."""

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QLabel, QSplitter, QVBoxLayout, QWidget

from online_trader.desktop.workbench_ui.account_settings import yuan
from online_trader.desktop.workbench_ui.formatting import detail_markup, display_value
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord
from online_trader.desktop.workbench_ui.order_rows import native_time
from online_trader.desktop.workbench_ui.reasons import CLOCK_PROTECTION_REASONS
from online_trader.desktop.workbench_ui.tables import fill_selectable, populate, table
from online_trader.desktop.workbench_ui.widgets import StatusBadge, button, group

PositionKey = tuple[str, str]
PositionRow = tuple[str, str, str, str, str, str, str]


def position_rows(
    view: ProjectionRecord | None,
    cycles: Sequence[ProjectionRecord],
    *,
    available: bool,
    stale: bool,
    fallback_names: Mapping[str, str],
) -> tuple[list[str], list[PositionRow], list[PositionKey]]:
    keys: list[PositionKey] = []
    if view is None:
        return [], [], []
    connection = view['connection']
    pending = []
    by_cycle = {}
    failed_exits = {
        block.get('position_cycle_id')
        for block in view['blocks']
        if block.get('active') and block['reason_code'] == 'EXIT_REDUCTION_TERMINAL_UNFILLED'
    }
    protection = view['configuration'].get('strategy_diagnostics', {}).get('clock_protection', {})
    protection_blocked = protection.get('blocked_cycles', {}) if connection.get('clock_fault') else {}
    protection_active = protection.get('active_cycles', ()) if connection.get('clock_fault') else ()
    if available:
        if view['configuration'].get('stop_cancel_pending'):
            pending.append('停止时撤单待确认')
        if view['configuration'].get('strategy_stop_wait'):
            pending.append(view['configuration']['strategy_stop_wait'])
        for order in view['orders']:
            code = order['contract_id']
            quantity = order.get('potential_remaining', 0)
            if order.get('send_state') == 'UNKNOWN' or order.get('cancel_status') == 'UNKNOWN':
                message = '委托结果待核对'
            elif (
                order.get('send_state') != 'DEFINITELY_NOT_SENT'
                and order.get('cancel_status') in {'SEND_POSSIBLE', 'CALL_RETURNED'}
                and not order.get('terminal_confirmed')
            ):
                message = '撤单待确认'
            elif quantity and order.get('broker_state') in {'ACKED', 'ALIVE'}:
                effect = '开仓' if order['effect'] == 'OPEN' else '平仓'
                message = f'{effect}委托 {quantity} 手待成交'
            elif quantity:
                message = '委托待确认'
            else:
                continue
            item = f'{code} {message}'
            if item not in pending:
                pending.append(item)
            if order['effect'] == 'REDUCE' and order.get('position_cycle_id'):
                by_cycle.setdefault(order['position_cycle_id'], []).append(message)
    grouped = {}
    for cycle in cycles:
        cid, code = cycle['position_cycle_id'], cycle['contract_id']
        floating = cycle.get('floating_profit') if available else None
        current = not stale and not view['truncated']
        responsibility_label = {
            'EXIT_RECONCILING': '退出数量已保留，正在核对原委托',
            'EXIT_MANUAL_INTERVENTION_REQUIRED': '退出目标未完成，需要人工接管核对',
        }.get(cycle.get('exit_wait_reason'))
        if current and cid in protection_blocked:
            status = '本地自动保护待恢复'
            reason = protection_blocked[cid]
            pending.append(f'{code} {status} · {CLOCK_PROTECTION_REASONS.get(reason, reason)}')
        elif responsibility_label:
            status = '平仓待核对'
            pending.append(f'{code} {responsibility_label}')
        elif current and cid in protection_active:
            if cid in failed_exits:
                status = '平仓待核对'
                pending.append(f'{code} 平仓剩余目标待核对')
            else:
                status = '平仓待确认' if cycle.get('exit_pending') else '价格保护中'
        elif not available:
            status = '待核对'
        elif cycle.get('management_state') in {'TAKEN_OVER', 'TAKEOVER_PENDING'}:
            status = '已交接' if cycle['management_state'] == 'TAKEN_OVER' else '交接待确认'
            if status == '交接待确认':
                pending.append(f'{code} {status}')
        elif cid in failed_exits:
            status = '平仓待核对'
            pending.append(f'{code} 平仓剩余目标待核对')
        elif cycle.get('exit_pending'):
            messages = by_cycle.get(cid, [])
            status = '平仓待成交' if messages and all('待成交' in item for item in messages) else '平仓待确认'
            if not messages:
                wait_label = {
                    'EXIT_WAITING_FOR_SESSION': '退出已登记，等待交易时段',
                    'EXIT_WAITING_FOR_PRICE': '退出已登记，等待有效报价',
                    'EXIT_RETRY_SCHEDULED': '退出目标保留，等待安全重报',
                }.get(cycle.get('exit_wait_reason'))
                pending.append(f'{code} {wait_label or status}')
        elif (
            cycle.get('quality') != 'CONTIGUOUS'
            or connection.get('recovery_required')
            or (cycle.get('close_route_review') or {}).get('status') == 'BLOCKED'
        ):
            status = '保护待核对'
            pending.append(f'{code} {status}')
        else:
            status = '保护中'
        grouped.setdefault((code, cycle['direction']), []).append((cycle, floating, status))

    names = dict(fallback_names) | {
        item['code']: item['name'] for item in view['configuration'].get('strategy_symbols', [])
    }
    status_order = (
        '本地自动保护待恢复',
        '待核对',
        '平仓待核对',
        '平仓待确认',
        '交接待确认',
        '保护待核对',
        '平仓待成交',
        '已交接',
        '价格保护中',
        '保护中',
    )
    rows = []
    for (code, direction), items in grouped.items():
        name = names.get(code)
        quantity = sum(item[0]['remaining_quantity'] for item in items)
        floating = sum(Decimal(item[1]) for item in items) if all(item[1] is not None for item in items) else None
        status = min((item[2] for item in items), key=status_order.index)
        members = [item[0] for item in items]
        keys.append((code, direction))
        entries = [item.get('entry_price') for item in members]
        average = (
            sum(Decimal(price) * item['remaining_quantity'] for price, item in zip(entries, members)) / quantity
            if all(price is not None for price in entries)
            else None
        )
        last = members[0].get('last_price') if available else None
        rows.append(
            (
                f'{code}  {name}' if name else code,
                '多' if direction == 'LONG' else '空',
                f'{quantity} 手',
                yuan(f'{floating:+,.2f}' if floating is not None else None),
                status,
                format(average, ',.2f') if average is not None else '—',
                display_value(last),
            )
        )
    return list(dict.fromkeys(pending)), rows, keys


class StrategyPositionsPanel:
    def __init__(self) -> None:
        self._view: ProjectionRecord | None = None
        self._binding: tuple[str, str] | None = None
        self._stale = True
        self._warnings: tuple[tuple[str, str], ...] = ()

    def build(
        self,
        layout: QVBoxLayout,
        *,
        open_controls: Callable[[], None],
        show_related: Callable[[str, str, tuple[str, ...]], None],
    ) -> None:
        self._show_related = show_related
        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(10)
        layout.addWidget(split, 1)
        master, detail = QWidget(), QWidget()
        split.addWidget(master)
        split.addWidget(detail)
        split.setSizes([950, 440])
        left, right = QVBoxLayout(master), QVBoxLayout(detail)
        left.setContentsMargins(0, 0, 0, 0)
        right.setContentsMargins(0, 0, 0, 0)
        positions = group('当前策略持仓', left, stretch=1)
        positions.parentWidget().setObjectName('workspaceCard')
        self.home_position_title = QLabel('策略持仓', objectName='workspaceNote')
        positions.addWidget(self.home_position_title)
        self.home_positions = table(('合约', '方向', '手数', '浮动盈亏', '状态', '开仓均价', '最新价'))
        self.home_positions.setObjectName('dashboardGrid')
        self.home_positions.verticalHeader().setDefaultSectionSize(31)
        for column, width in ((0, 120), (3, 100), (4, 110), (5, 92), (6, 92)):
            self.home_positions.horizontalHeader().setSectionResizeMode(column, QHeaderView.Interactive)
            self.home_positions.setColumnWidth(column, width)
        self.home_positions.setItemDelegateForColumn(4, StatusBadge(self.home_positions))
        self.home_positions.setSelectionMode(QAbstractItemView.SingleSelection)
        positions.addWidget(self.home_positions, 1)
        self.home_empty_positions = QLabel()
        positions.addWidget(self.home_empty_positions)
        events = group('近期持仓事件', left)
        events.parentWidget().setObjectName('workspaceCard')
        self.position_events = table(('时间', '合约', '事件'))
        self.position_events.setObjectName('dashboardGrid')
        events.addWidget(self.position_events)
        protection = group('持仓保护', right)
        protection.parentWidget().setObjectName('workspaceCard')
        self.position_status = QLabel(objectName='decisionStatus')
        self.position_status.setTextFormat(Qt.PlainText)
        self.position_detail = QLabel(objectName='workspaceDetail')
        self.position_detail.setTextFormat(Qt.RichText)
        for label in (self.position_status, self.position_detail):
            label.setWordWrap(True)
            protection.addWidget(label)
        self.related_orders = button('查看关联委托', self._open_related)
        self.related_orders.setObjectName('workspaceAccount')
        protection.addWidget(self.related_orders)
        protection.addWidget(button('持仓明细与平仓', open_controls))
        right.addStretch(1)
        self.home_positions.currentCellChanged.connect(self.render_position_detail)

    def reset(self) -> None:
        self._view = None
        self._binding = None
        self._stale = True
        self._warnings = ()
        self.home_positions.setRowCount(0)
        self.render_position_detail()

    def render(
        self,
        *,
        view: ProjectionRecord | None,
        cycles: Sequence[ProjectionRecord],
        available: bool,
        stale: bool,
        snapshot_age: int | None,
        names: Mapping[str, str],
    ) -> list[str]:
        binding = (view['account_key'], view['kernel_boot_id']) if view is not None else None
        self._view, self._stale = view, stale
        if binding != self._binding:
            self.home_positions.setRowCount(0)
        self._binding = binding
        pending, positions, keys = position_rows(view, cycles, available=available, stale=stale, fallback_names=names)
        quantity = sum(item['remaining_quantity'] for item in cycles)
        self.home_position_title.setText(
            f'策略持仓  {"上次 " if not available else ""}{quantity} 手' if quantity else '策略持仓'
        )
        fill_selectable(self.home_positions, positions, keys)
        self.render_position_detail()
        self.home_positions.setVisible(bool(positions))
        self.home_empty_positions.setVisible(not positions)
        self.home_empty_positions.setText(
            '当前无策略持仓'
            if available
            else '上次确认无策略持仓'
            if stale and snapshot_age is not None
            else '持仓待同步'
        )
        for index, position in enumerate(positions):
            direction = self.home_positions.item(index, 1)
            direction.setForeground(QColor('#bd263e' if position[1] == '多' else '#08764d'))
            color = {'+': '#a22c37', '-': '#07634d'}.get(position[3][:1])
            self.home_positions.item(index, 3).setForeground(QColor(color or '#172438'))
            status = position[4]
            status_color = '#07634d' if status == '保护中' else '#7c4c08'
            self.home_positions.item(index, 4).setForeground(QColor(status_color))
        actionable = {'平仓待确认', '平仓待核对', '保护待核对', '本地自动保护待恢复'}
        self._warnings = tuple((key[0], item[4]) for key, item in zip(keys, positions) if item[4] in actionable)
        return pending

    def warning_keys(self) -> tuple[tuple[str, str], ...]:
        return self._warnings

    def _open_related(self) -> None:
        selected, view = self.selected_position(), self._view
        if selected is None or view is None:
            return
        code, direction = selected
        ids = tuple(
            cycle['position_cycle_id']
            for cycle in view['cycles']
            if cycle['contract_id'] == code and cycle['direction'] == direction and cycle['remaining_quantity'] > 0
        )
        self._show_related(code, direction, ids)

    def selected_position(self) -> PositionKey | None:
        row = self.home_positions.currentRow()
        cell = self.home_positions.item(row, 0)
        return cell.data(Qt.UserRole) if cell is not None else None

    def render_position_detail(self, *_: object) -> None:
        selected = self.selected_position()
        view = self._view
        self.related_orders.setEnabled(bool(selected))
        if view is None or not selected:
            synchronized = view and not self._stale and view['connection'].get('synchronized')
            self.position_status.setText('当前无策略持仓' if synchronized else '等待持仓同步')
            self.position_detail.clear()
            self.position_events.setRowCount(0)
            return
        code, direction = selected
        cycles = [
            cycle
            for cycle in view['cycles']
            if cycle['contract_id'] == code and cycle['direction'] == direction and cycle['remaining_quantity'] > 0
        ]
        status = self.home_positions.item(self.home_positions.currentRow(), 4).text()
        self.position_status.setText(f'{code} · {"多" if direction == "LONG" else "空"} · {status}')
        lines = []
        current = (
            not self._stale
            and not view['truncated']
            and view['connection'].get('synchronized')
            and not view['connection'].get('fault')
            and not view['connection'].get('storage_failed')
        )
        for index, cycle in enumerate(cycles, 1):
            if len(cycles) > 1:
                lines.append(f'持仓周期 {index}')
            lines.append(f'剩余持仓    {cycle["remaining_quantity"]} 手')
            if current:
                confirmation = cycle.get('initial_open_confirmation') or {}
                confirmed = confirmation.get('quantity')
                lines.append(f'首次确认成交    {confirmed} 手' if confirmed is not None else '首次确认成交    —')
                covered = (
                    cycle['remaining_quantity']
                    if status in {'保护中', '价格保护中'} and cycle.get('stop_price') is not None
                    else None
                )
                lines.append(f'本地保护覆盖    {covered} 手' if covered is not None else '本地保护覆盖    待核对')
                lines.append(f'当前保护价    {display_value(cycle.get("stop_price"))}')
                lines.append(f'止盈价    {display_value(cycle.get("take_profit_price"))}')
                floor = (
                    display_value(cycle.get('stop_price'))
                    if cycle.get('mode') == 'PROTECTED'
                    else '未激活'
                    if cycle.get('mode') == 'NORMAL'
                    else '—'
                )
                lines.append(f'留利线    {floor}')
        self.position_detail.setText(detail_markup(lines))
        cycle_ids = {cycle['position_cycle_id'] for cycle in cycles}
        rows = [
            (
                native_time(item.get('source_time_ns')),
                code,
                f'{"开仓" if item["effect"] == "OPEN" else "平仓"}成交 {item["quantity"]} 手',
            )
            for item in view['trades']
            if item.get('position_cycle_id') in cycle_ids
        ]
        recent = rows[-6:]
        populate(self.position_events, recent)
        grid = self.position_events
        height = grid.horizontalHeader().sizeHint().height() + len(recent) * grid.verticalHeader().defaultSectionSize()
        grid.setFixedHeight(height + 2)
