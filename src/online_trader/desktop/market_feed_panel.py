"""Read-only dual market-feed status and P2 comparison panel for Trading Workbench.

Follows proposal section 9 UI principles:
- Minimal read-only display: active authoritative source, TQ/CTP connection
  status, CTP binding probe, bounded recording status, and per-contract P2
  comparison stats (match rate, lead rate, P50/P95/P99 latency delta, max price
  difference).
- Updates strictly at the existing Workbench projection cadence (never per-tick
  Qt repaints and never synchronous reads of raw recording files).
"""

from __future__ import annotations

from typing import Any, Mapping

from PySide6.QtWidgets import (
    QGroupBox,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


_MODE_TEXT = {
    'TQ_ONLY': 'TQ_ONLY（仅天勤权威，CTP 旁路关闭）',
    'DUAL_OBSERVE': 'DUAL_OBSERVE（天勤权威 · CTP 只读旁路对照）',
    'DUAL_SELECTED': 'DUAL_SELECTED（P1/P2 暂未开放主源切换，维持天勤权威）',
}


def _fmt_pct(value: Any) -> str:
    if value is None:
        return '-'
    try:
        return f'{float(value) * 100:.1f}%'
    except (TypeError, ValueError):
        return '-'


def _fmt_ms(value: Any) -> str:
    if value is None:
        return '-'
    try:
        return f'{float(value):+.1f}'
    except (TypeError, ValueError):
        return '-'


class MarketFeedMonitorPanel(QWidget):
    """Read-only dual market-feed telemetry widget mounted in Workbench monitor tab."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        summary_group = QGroupBox('双行情源状态与只读旁路摘要')
        summary_layout = QVBoxLayout(summary_group)
        self.overview_label = QLabel('等待 Runtime 投影…')
        self.overview_label.setWordWrap(True)
        self.aux_detail_label = QLabel('CTP 只读接收器：未启用（TQ_ONLY 默认模式）')
        self.aux_detail_label.setWordWrap(True)
        self.note_label = QLabel(
            '说明：双源对照仅作旁路延时与一致性观测，不改变交易策略输入、持仓权威或既有行情/权限门禁；'
            '接收时差(ms) = CTP 接收 − TQ 接收（负值表示 CTP 先到）。'
        )
        self.note_label.setWordWrap(True)
        summary_layout.addWidget(self.overview_label)
        summary_layout.addWidget(self.aux_detail_label)
        summary_layout.addWidget(self.note_label)
        layout.addWidget(summary_group)

        self.table = QTableWidget(0, 10)
        self.table.setHorizontalHeaderLabels([
            '合约', '权威源', 'TQ 最新价/时间', 'CTP 最新价/时间',
            '匹配/匹配率', '未匹配/歧义/不可比', 'CTP 领先率',
            '时差 P50/P95/P99 (ms)', '最大价差(Tick)', '最近状态',
        ])
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setMinimumHeight(180)
        layout.addWidget(self.table, 1)

    def apply_view(self, view: Mapping[str, Any] | None) -> None:
        if not isinstance(view, Mapping):
            self.overview_label.setText('尚未连接 Runtime 投影。')
            self.table.setRowCount(0)
            return

        conn = view.get('connection') or {}
        broker_ok = bool(conn.get('broker_connected'))
        sync_ok = bool(conn.get('synchronized'))
        feed = view.get('market_feed')
        if not isinstance(feed, Mapping):
            self.overview_label.setText(
                f"当前权威行情源：TQ · 模式：TQ_ONLY · "
                f"交易连接：{'已连接' if broker_ok else '未连接'} · 同步：{'完整' if sync_ok else '同步中'}"
            )
            self.aux_detail_label.setText('CTP 旁路观察：未启用（未配置 market-data.json 或模式为 TQ_ONLY）。')
            self.table.setRowCount(0)
            return

        effective_mode = str(feed.get('effective_mode') or 'TQ_ONLY')
        mode_text = _MODE_TEXT.get(effective_mode, effective_mode)
        selected = str(feed.get('selected_source') or 'TQ')
        self.overview_label.setText(
            f"当前权威行情源：{selected} · 模式：{mode_text} · "
            f"交易连接：{'已连接' if broker_ok else '未连接'} · 同步：{'完整' if sync_ok else '同步中'} · "
            f"匹配容差：{feed.get('compare_tolerance_ms', 500)}ms"
        )

        aux = feed.get('auxiliary') or {}
        rec = feed.get('recording') or {}
        binding = feed.get('ctp_binding')
        mailbox = aux.get('mailbox') or {}
        parts = [
            f"CTP 接收器：{aux.get('state', 'STOPPED')} ({aux.get('isolation_mode', '-')})",
        ]
        if aux.get('reason'):
            parts.append(f"原因：{aux.get('reason')}")
        if isinstance(binding, Mapping):
            parts.append(
                f"Python {binding.get('python_version', '?')} CTP 绑定："
                f"{binding.get('module_name') if binding.get('available') else binding.get('reason_code', 'UNAVAILABLE')}"
            )
        if mailbox:
            parts.append(
                f"邮箱：收 {mailbox.get('received_count', 0)} / 合并 {mailbox.get('coalesced_count', 0)} / "
                f"溢出丢弃 {mailbox.get('dropped_overflow_count', 0)}"
            )
        parts.append(
            f"受限录制：{rec.get('state', 'DISABLED')}"
            + (
                f"（写 {rec.get('written_count', 0)} / 丢 {rec.get('dropped_count', 0)}）"
                if rec.get('enabled') else ''
            )
        )
        self.aux_detail_label.setText(' · '.join(parts))

        contracts = feed.get('contracts') or {}
        if not isinstance(contracts, Mapping) or not contracts:
            self.table.setRowCount(0)
            return
        rows = sorted(contracts.items())
        self.table.setRowCount(len(rows))
        for row_idx, (code, entry) in enumerate(rows):
            if not isinstance(entry, Mapping):
                continue
            comp = entry.get('comparison') or {}
            tq_time = str(entry.get('tq_source_time_utc') or '-')[-9:-1] if entry.get('tq_source_time_utc') else '-'
            aux_time = str(entry.get('aux_source_time_raw') or '-')
            if '|' in aux_time:
                aux_time = aux_time.rsplit('|', 1)[-1]
            p50 = _fmt_ms(comp.get('recv_delta_p50_ms'))
            p95 = _fmt_ms(comp.get('recv_delta_p95_ms'))
            p99 = _fmt_ms(comp.get('recv_delta_p99_ms'))
            max_diff = comp.get('max_abs_price_diff_ticks')
            alerts = int(comp.get('price_divergence_alerts') or 0)
            diff_text = '-' if max_diff is None else (f'{max_diff} (告警{alerts})' if alerts else str(max_diff))
            cells = (
                code,
                str(entry.get('selected_source') or 'TQ'),
                f"{entry.get('tq_last') or '-'} @ {tq_time}",
                f"{entry.get('aux_last') or '-'} @ {aux_time}",
                f"{comp.get('matched_count', 0)} ({_fmt_pct(comp.get('match_rate'))})",
                f"{comp.get('unmatched_count', 0)} / {comp.get('ambiguous_count', 0)} / {comp.get('not_comparable_count', 0)}",
                _fmt_pct(comp.get('ctp_lead_rate')),
                f'{p50} / {p95} / {p99}',
                diff_text,
                str(comp.get('last_match_status') or '-'),
            )
            for col_idx, text in enumerate(cells):
                self.table.setItem(row_idx, col_idx, QTableWidgetItem(text))
