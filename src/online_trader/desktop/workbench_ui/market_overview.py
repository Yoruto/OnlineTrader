"""Market overview table, decision details and native minute chart."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Decimal
from html import escape
from types import MappingProxyType
from typing import NamedTuple

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
)

from online_trader.desktop.workbench_ui.formatting import beijing, display_value
from online_trader.desktop.workbench_ui.market_status import (
    CONVERGENCE_WAIT_MESSAGES,
    QUIET_ENTRY_REASONS,
    QUOTE_TIME_MESSAGES,
    ProjectionRecord,
    convergence_status_label,
    market_quote_states,
)
from online_trader.desktop.workbench_ui.tables import fill_selectable, table
from online_trader.desktop.workbench_ui.widgets import MinuteCandles, StatusBadge, group, row


_QWIDGETSIZE_MAX = 16777215


class _MarketRow(NamedTuple):
    status: str
    quote: ProjectionRecord
    trigger_prices: Mapping[str, str | Decimal]
    decision_time_utc: str | None
    explanation: Sequence[str]
    nearby_direction: str | None


def _market_time(stamp: str | None) -> str:
    return beijing(stamp).strftime('%H:%M:%S') if stamp else '—'


class MarketOverview:
    def __init__(self, market_layout: QVBoxLayout, detail: QSplitter, *, format_reason: Callable[[str], str]) -> None:
        self._format_reason = format_reason
        self._market_layout = market_layout
        self._candles_visible = False
        listing = group('监控合约', market_layout, stretch=1)
        self.listing_panel = listing.parentWidget()
        self.listing_panel.setObjectName('workspaceCard')
        self.grid = table(('合约', '最新价', '当前关注', '持仓', '状态'))
        self.grid.setObjectName('dashboardGrid')
        self.grid.verticalHeader().setDefaultSectionSize(29)
        for column, width in ((0, 128), (2, 160)):
            self.grid.horizontalHeader().setSectionResizeMode(column, QHeaderView.Interactive)
            self.grid.setColumnWidth(column, width)
        self.grid.setItemDelegateForColumn(4, StatusBadge(self.grid))
        self.grid.setSelectionMode(QAbstractItemView.SingleSelection)
        self._market_rows: dict[str, _MarketRow] = {}
        self._demibold_font: QFont | None = None
        listing.addWidget(self.grid, 1)
        prices = group('行情', market_layout, stretch=0)
        prices.parentWidget().setObjectName('workspaceCard')
        self.candle_panel = prices.parentWidget()
        self.candle_panel.hide()
        self.candle_header = QLabel(objectName='chartTitle')
        self.candle_source = QLabel(objectName='chartSource')
        self.candle_contract = QComboBox(prices.parentWidget())
        self.candle_contract.hide()
        self.candle_contract.currentTextChanged.connect(self._select_candles)
        self.candles = MinuteCandles()
        self.candles.setMinimumHeight(180)
        chart_heading = row(self.candle_header)
        chart_heading.addWidget(self.candle_source)
        prices.addLayout(chart_heading)
        prices.addWidget(self.candles, 1)
        explanation = group('策略解释', detail)
        self.explanation_card = explanation.parentWidget()
        self.explanation_card.setObjectName('workspaceCard')
        self.decision_status = QLabel('等待行情', objectName='decisionStatus')
        self.decision_status.setTextFormat(Qt.PlainText)
        self.decision_status.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        self.decision_status.setMinimumHeight(38)
        explanation.addWidget(self.decision_status)
        self.decision_fields = {}
        for field in ('多头触发', '空头触发', '距离最近触发', '最近判断', '最后报价'):
            band = QFrame(objectName='decisionField')
            line = QHBoxLayout(band)
            line.setContentsMargins(8, 2, 8, 2)
            label = QLabel(field)
            value = QLabel('—', objectName='decisionValue')
            value.setTextFormat(Qt.PlainText)
            line.addWidget(label, 1)
            line.addWidget(value, 1)
            explanation.addWidget(band)
            self.decision_fields[field] = band, value
        self.decision_reason = QLabel(objectName='decisionReason')
        self.decision_reason.setTextFormat(Qt.RichText)
        self.decision_reason.setWordWrap(True)
        self.decision_reason.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        explanation.addWidget(self.decision_reason)
        self.grid.currentCellChanged.connect(self._select_market)

    @property
    def display_rows(self) -> Mapping[str, tuple[object, ...]]:
        return MappingProxyType(self._market_rows)

    def render(
        self,
        *,
        config: ProjectionRecord,
        connection: ProjectionRecord,
        markets: Mapping[str, ProjectionRecord],
        cycles: Sequence[ProjectionRecord],
        fallback_symbols: Sequence[ProjectionRecord],
        authority: str | None,
        available: bool,
        projection_current: bool,
        previous_snapshot: bool,
        age_tier: str | None,
        focus_contracts: Iterable[str],
        precomputed_quote_states: Mapping[str, str] | None = None,
    ) -> bool:
        """Render one snapshot and report whether its pending focus was applied."""
        is_standalone = connection.get('execution_mode') == 'STANDALONE'
        account_positions = {
            item['contract_id']: item for item in (connection.get('account_positions') or ()) if item.get('contract_id')
        }
        symbols = config.get('strategy_symbols') or fallback_symbols
        names = {item['code']: item['name'] for item in symbols}
        codes = list(dict.fromkeys(config.get('scoped_contracts') or [*markets, *names]))
        if config.get('strategy_symbols') and not config.get('scoped_contracts'):
            codes = list(dict.fromkeys([*names, *markets]))
        unconf_codes = [
            cid
            for cid, item in sorted(account_positions.items())
            if cid not in codes
            and (not item.get('configured', True))
            and (item.get('actual_long') or item.get('actual_short') or item.get('status') not in {None, 'ALIGNED'})
        ]
        all_codes = codes + unconf_codes
        monitor = config.get('strategy_monitor') or {}
        owner_states = {item['contract_id']: item for item in monitor.get('symbols', ())}
        if precomputed_quote_states is not None and all(code in precomputed_quote_states for code in codes):
            quote_states = precomputed_quote_states
        else:
            quote_states = market_quote_states(markets, codes, monitor)
        self._market_rows = {}
        rows = []
        for code in all_codes:
            if code not in codes:
                acc = account_positions[code]
                al, as_ = int(acc.get('actual_long') or 0), int(acc.get('actual_short') or 0)
                parts = []
                if al:
                    parts.append(f'实际多 {al}')
                if as_:
                    parts.append(f'实际空 {as_}')
                position = (' / '.join(parts) if parts else '0') + ' (目标 0)'
                conv_state = acc.get('status') or 'PREVIEW_NEEDS_CONVERGENCE'
                wait_reason = acc.get('wait_reason')
                if not available:
                    status = '状态待同步'
                elif authority != 'ARMED':
                    status = '待清仓 (未启动)'
                else:
                    status = convergence_status_label(conv_state, wait_reason, configured=False)
                unconf_notes = ['非本配置合约，点击启动策略后将自动清仓收敛至 0']
                if authority == 'ARMED':
                    wait_text = CONVERGENCE_WAIT_MESSAGES.get(wait_reason or conv_state)
                    if wait_text:
                        unconf_notes = [f'{wait_text}（待清仓：多 {al} / 空 {as_} 手）']
                rows.append(
                    (
                        f'{code} [非配置]',
                        display_value(acc.get('last') if projection_current or previous_snapshot else None),
                        '—',
                        position,
                        status,
                    )
                )
                self._market_rows[code] = _MarketRow(
                    status,
                    {'contract_id': code, 'last': acc.get('last'), 'configured': False},
                    {},
                    None,
                    unconf_notes,
                    None,
                )
                continue
            quote = markets.get(code, {})
            report = owner_states.get(code, {})
            acc = account_positions.get(code)
            owned = [cycle for cycle in cycles if cycle['contract_id'] == code]
            if is_standalone and acc is not None:
                al, as_ = int(acc.get('actual_long') or 0), int(acc.get('actual_short') or 0)
                tl, ts = int(acc.get('target_long') or 0), int(acc.get('target_short') or 0)
                if acc.get('startup_verdict') == 'EVIDENCE_PENDING' and not acc.get('authorized_convergence_to_zero'):
                    act_parts = ([f'实多 {al}'] if al else []) + ([f'实空 {as_}'] if as_ else [])
                    act_txt = ' / '.join(act_parts) or ('0' if available or previous_snapshot else '—')
                    position = f'{act_txt} · 待核对'
                elif al == tl and as_ == ts:
                    parts = ([f'多 {tl}'] if tl else []) + ([f'空 {ts}'] if ts else [])
                    position = ' / '.join(parts) or ('0' if available or previous_snapshot else '—')
                else:
                    act_parts = ([f'实多 {al}'] if al else []) + ([f'实空 {as_}'] if as_ else [])
                    tgt_parts = ([f'目标多 {tl}'] if tl else []) + ([f'目标空 {ts}'] if ts else [])
                    act_txt = ' / '.join(act_parts) or '实0'
                    tgt_txt = ' / '.join(tgt_parts) or '目标0'
                    position = f'{act_txt} · {tgt_txt}'
            else:
                quantities = {
                    side: sum(cycle['remaining_quantity'] for cycle in owned if cycle['direction'] == direction)
                    for side, direction in (('多', 'LONG'), ('空', 'SHORT'))
                }
                position = ' / '.join(f'{side} {qty}' for side, qty in quantities.items() if qty) or (
                    '0' if available or previous_snapshot else '—'
                )
            reasons = quote.get('entry_reasons', ())
            explanation = [self._format_reason(reason) for reason in reasons if reason != 'DUPLICATE_MARKET_EVENT']
            if projection_current:
                time_reason = QUOTE_TIME_MESSAGES.get(quote.get('quote_time_reason'))
                if time_reason:
                    explanation.append(time_reason)
                if is_standalone and acc:
                    conv_wait = acc.get('wait_reason') or quote.get('convergence_wait_reason')
                    conv_state = acc.get('status') or quote.get('convergence_status')
                    if acc.get('startup_verdict') == 'EVIDENCE_PENDING' and not acc.get('authorized_convergence_to_zero'):
                        pend_labels = [
                            self._format_reason(item)
                            for item in (acc.get('startup_pending_reasons') or ())
                            if item
                        ]
                        pend_summary = '；'.join(pend_labels) if pend_labels else '启动证据尚未完整'
                        explanation.insert(0, f'启动证据待核对（{pend_summary}）；已单合约隔离，不影响其他正常合约')
                    elif authority == 'ARMED' and (
                        acc.get('excess_long')
                        or acc.get('excess_short')
                        or str(conv_state or '').startswith('DEFERRED_')
                        or conv_state == 'CANCELLING_NON_STRATEGY_ORDERS'
                    ):
                        wait_text = CONVERGENCE_WAIT_MESSAGES.get(conv_wait or conv_state)
                        if wait_text:
                            rem = int(acc.get('excess_long') or 0) + int(acc.get('excess_short') or 0)
                            suffix = f'（待平 {rem} 手）' if rem else ''
                            explanation.insert(0, f'{wait_text}{suffix}')
            quote_state = quote_states[code]
            quote_current = projection_current and quote_state == '新鲜'
            lines = (quote.get('trigger_prices') or {}) if quote_current else {}
            decision = quote.get('decision_time_utc')
            if not projection_current:
                status = (
                    '无法确认后台状态'
                    if previous_snapshot and age_tier == 'UNKNOWN_BACKEND'
                    else '上次快照已过期'
                    if previous_snapshot
                    else '状态待同步'
                )
            elif any(cycle.get('exit_pending') for cycle in owned) or report.get('state') == 'PENDING':
                status = '平仓待确认'
            elif (
                is_standalone
                and acc is not None
                and acc.get('startup_verdict') == 'EVIDENCE_PENDING'
                and not acc.get('authorized_convergence_to_zero')
            ):
                conv_state = acc.get('status') or quote.get('convergence_status')
                conv_wait = acc.get('wait_reason') or quote.get('convergence_wait_reason')
                if acc.get('manual_close_pending') and conv_state in {
                    'CONVERGING',
                    'CONVERGING_FILL_PENDING',
                    'REPRICING',
                    'CANCELLING_EXCESS_CLOSE',
                    'SEND_RESULT_UNKNOWN',
                    'EXTERNAL_ORDER_PRICE_CONFLICT',
                }:
                    status = convergence_status_label(conv_state, conv_wait, configured=True)
                else:
                    status = '证据待核对'
            elif 'CONVERGENCE_FLATTEN_PENDING' in reasons or (
                is_standalone and acc and (acc.get('excess_long') or acc.get('excess_short')) and authority == 'ARMED'
            ):
                conv_state = (acc or {}).get('status') or quote.get('convergence_status')
                conv_wait = (acc or {}).get('wait_reason') or quote.get('convergence_wait_reason')
                status = convergence_status_label(conv_state, conv_wait, configured=True)
            elif is_standalone and acc and (acc.get('excess_long') or acc.get('excess_short')) and authority != 'ARMED':
                status = '待收敛 (未启动)'
            elif 'STARTUP_PROVED_AWAITING_START' in reasons:
                status = '持仓待启动'
            elif quote.get('enabled') is False:
                status = '已停用'
            elif quote.get('day_stop_reason') or report.get('state') == 'STOPPED':
                status = '当日停开'
                day_stop_text = self._format_reason(quote['day_stop_reason']) if quote.get('day_stop_reason') else None
                explanation.insert(0, day_stop_text or report.get('status') or status)
            elif quote_state != '新鲜':
                status = '行情滞后' if quote_state == '行情已滞后' else quote_state
            elif owned:
                status = '持仓中'
            elif not available:
                status = '交易待同步'
            elif authority != 'ARMED':
                status = '已停止开仓'
            elif 'GEOMETRY_BLOCK' in reasons:
                status = '日内振幅超出开仓上限'
            elif any(reason not in QUIET_ENTRY_REASONS and reason != 'TRIGGER_NOT_REACHED' for reason in reasons):
                status = '当前条件未满足'
            else:
                status = '等待触发'
            nearby = None
            last = quote.get('last')
            if last is not None and lines:
                nearby = min(lines, key=lambda side: abs(Decimal(lines[side]) - Decimal(last)))
            focus = f'{("多头" if nearby == "LONG" else "空头")}触发 {lines[nearby]}' if nearby else '—'
            rows.append(
                (
                    f'{code}  {names[code]}' if code in names else code,
                    display_value(last if projection_current or previous_snapshot else None),
                    focus,
                    position,
                    status,
                )
            )
            self._market_rows[code] = _MarketRow(status, quote, lines, decision, explanation, nearby)
        fill_selectable(self.grid, rows, all_codes)
        target = next((code for code in focus_contracts if code in all_codes), None)
        if target is not None:
            self.grid.setCurrentCell(all_codes.index(target), 0)
            if self._candles_visible and self.candle_contract.findText(target) >= 0:
                self.candle_contract.setCurrentText(target)
        self._sync_grid_height(len(all_codes))
        base_font = self.grid.font()
        if self._demibold_font is None or self._demibold_font.pointSize() != base_font.pointSize():
            font = QFont(base_font)
            font.setWeight(QFont.DemiBold)
            self._demibold_font = font
        demibold = self._demibold_font
        for index, (_, _, _, position, status) in enumerate(rows):
            contract = self.grid.item(index, 0)
            if contract.font() != demibold:
                contract.setFont(demibold)
            position_color = QColor(
                '#bd263e'
                if position.startswith('多') and '/' not in position
                else '#08764d'
                if position.startswith('空') and '/' not in position
                else '#172438'
            )
            position_item = self.grid.item(index, 3)
            if position_item.foreground().color() != position_color:
                position_item.setForeground(position_color)
            item = self.grid.item(index, 4)
            color = (
                '#087453'
                if status == '持仓中'
                else '#965619'
                if status
                in {
                    '平仓待确认',
                    '收敛平仓中',
                    '清仓收敛中',
                    '撤销委托中',
                    '待收敛 (未启动)',
                    '待清仓 (未启动)',
                    '休市待平',
                    '集合竞价申报待平',
                    '集合竞价待清仓',
                    '集合竞价撮合待平',
                    '竞价撮合待清仓',
                    '暂停待平',
                    '停牌待清仓',
                    '封板待平',
                    '无权限阻断',
                    '拒单待核对',
                    '退避重报中',
                    '状态待确认',
                    '待条件清仓',
                    '持仓待启动',
                    '行情滞后',
                    '当日停开',
                    '已停用',
                }
                else '#075de5'
            )
            status_color = QColor(color)
            if item.foreground().color() != status_color:
                item.setForeground(status_color)
        self._select_market()
        return target is not None

    @property
    def candles_visible(self) -> bool:
        return self._candles_visible

    def _sync_grid_height(self, row_count: int) -> None:
        if not self._candles_visible:
            if self.grid.minimumHeight() != 0:
                self.grid.setMinimumHeight(0)
            if self.grid.maximumHeight() != _QWIDGETSIZE_MAX:
                self.grid.setMaximumHeight(_QWIDGETSIZE_MAX)
            return
        table_height = (
            self.grid.horizontalHeader().sizeHint().height()
            + max(1, min(6, row_count)) * self.grid.verticalHeader().defaultSectionSize()
            + 4
        )
        if self.grid.minimumHeight() != table_height or self.grid.maximumHeight() != table_height:
            self.grid.setFixedHeight(table_height)

    def reset(self) -> None:
        self._market_rows.clear()
        self.grid.setRowCount(0)
        self.candle_contract.clear()
        self.clear_native_bars()
        self.decision_reason.clear()
        self.decision_reason.setToolTip('')
        self._sync_grid_height(0)
        self._select_market()

    def replace_chart_contracts(self, codes: Sequence[str]) -> None:
        if not self._candles_visible:
            return
        combo = self.candle_contract
        if [combo.itemText(index) for index in range(combo.count())] == list(codes):
            return
        selected = combo.currentText()
        combo.clear()
        combo.addItems(codes)
        if selected in codes:
            combo.setCurrentText(selected)

    def set_candles_visible(self, visible: bool) -> None:
        enabled = bool(visible)
        self._candles_visible = enabled
        self._sync_grid_height(self.grid.rowCount())
        self._market_layout.setStretchFactor(self.listing_panel, 0 if enabled else 1)
        self._market_layout.setStretchFactor(self.candle_panel, 1 if enabled else 0)
        self.candle_panel.setVisible(enabled)
        self.grid.updateGeometry()
        self.listing_panel.updateGeometry()
        self._market_layout.invalidate()
        if enabled:
            self._select_market()
        else:
            self.clear_native_bars()

    def clear_native_bars(self) -> None:
        if self.candles.native_series:
            self.candles.show_native_bars({})

    def show_native_bars(self, bars: Mapping[str, Iterable[Sequence[int | str]]]) -> None:
        if not self._candles_visible:
            return
        self.candles.show_native_bars(bars)
        self._select_market()

    def warning_details(self) -> dict[tuple[str, str], str]:
        active: dict[tuple[str, str], str] = {}
        actionable = {'平仓待确认', '行情滞后', '当日停开', '已停用'}
        for code, (status, quote, _lines, _decision, explanation, _nearby) in self._market_rows.items():
            if status in actionable:
                latest = _market_time(quote.get('source_time_utc'))
                detail = f'最后报价 {latest}' if status == '行情滞后' else (explanation[0] if explanation else '')
                active[(code, status)] = detail if detail != status else ''
        return active

    def _select_market(self, *_: object) -> None:
        cell = self.grid.item(self.grid.currentRow(), 0)
        code = cell.data(Qt.UserRole) if cell is not None else ''
        record = self._market_rows.get(code)
        details = {}
        lines = {}
        explanation = ()
        if record is None:
            self.decision_status.setText('等待行情')
        else:
            status, quote, lines, decision, explanation, nearby = record
            self.decision_status.setText(f'{code} · {status}')
            details = {
                '多头触发': display_value(lines.get('LONG')),
                '空头触发': display_value(lines.get('SHORT')),
                '最近判断': _market_time(decision),
                '最后报价': _market_time(quote.get('source_time_utc')),
            }
            if nearby and quote.get('price_tick') and Decimal(quote['price_tick']) > 0:
                ticks = abs(Decimal(lines[nearby]) - Decimal(quote['last'])) / Decimal(quote['price_tick'])
                details['距离最近触发'] = f'{ticks.normalize():f} 跳'
        if self._candles_visible:
            self.candles.set_trigger_lines(lines)
        for key, (band, value) in self.decision_fields.items():
            value.setText(details.get(key, '—'))
            band.setVisible(key in details)
        self.decision_reason.setVisible(bool(explanation))
        if explanation:
            reasons = escape(' / '.join(dict.fromkeys(explanation)))
            self.decision_reason.setText(f'<b>本轮判断依据</b><br>{reasons}')
            self.decision_reason.setMinimumHeight(
                max(42, self.decision_reason.heightForWidth(max(180, self.explanation_card.width() - 18)))
            )
            self.decision_reason.setToolTip(reasons)
        layout = self.explanation_card.layout()
        layout.invalidate()
        card_height = layout.sizeHint().height() + 26
        if self.explanation_card.height() != card_height:
            self.explanation_card.setFixedHeight(card_height)
        if self._candles_visible:
            self._select_candles(code)

    def _select_candles(self, code: str) -> None:
        if not self._candles_visible:
            return
        self.candles.select(code)
        self.candle_header.setText(f'{code} · 1 分钟' if code else '1 分钟')
        self.candle_source.setText('原生 1 分钟' if self.candles.has_native_bars(code) else '等待原生 K 线')
