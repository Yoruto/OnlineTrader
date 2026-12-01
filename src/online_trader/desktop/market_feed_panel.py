"""Read-only dual market-feed status and P2 comparison panel for Trading Workbench.

Follows proposal section 9 UI principles:
- Minimal read-only display: active authoritative source, TQ/CTP connection
  status, CTP binding probe, bounded recording status, and per-contract P2
  comparison stats (match rate, lead rate, P50/P95/P99 latency delta, max price
  difference).
- Updates strictly at the existing Workbench projection cadence using in-place
  incremental cell updates (never per-tick Qt repaints, skips off-tab updates
  until shown, and never performs synchronous reads of raw recording files).
"""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Mapping

from PySide6.QtWidgets import (
    QGroupBox,
    QHeaderView,
    QLabel,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from online_trader.desktop.workbench_ui.formatting import BEIJING
from online_trader.desktop.workbench_ui.tables import configure_table, populate


_MODE_TEXT = {
    'TQ_ONLY': 'TQ_ONLY（仅天勤权威，CTP 旁路关闭）',
    'DUAL_OBSERVE': 'DUAL_OBSERVE（天勤权威 · CTP 只读旁路对照）',
    'DUAL_SELECTED': 'DUAL_SELECTED（P1/P2 暂未开放主源切换，维持天勤权威）',
}
_RAW_CLOCK_RE = re.compile(r'^(?P<hms>\d{2}:\d{2}:\d{2})(?:\.(?P<frac>\d+))?$')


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


def format_feed_beijing_time(utc_text: str | None, raw_text: str | None = None) -> str:
    """Format market quote timestamp into Beijing time with millisecond precision (HH:MM:SS.mmm)."""
    if isinstance(utc_text, str) and utc_text.strip():
        text = utc_text.strip()
        try:
            dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=BEIJING)
            dt_bj = dt.astimezone(BEIJING)
            return f'{dt_bj:%H:%M:%S}.{dt_bj.microsecond // 1000:03d}'
        except ValueError:
            pass
    if isinstance(raw_text, str) and raw_text.strip():
        tail = raw_text.strip().rsplit('|', 1)[-1].strip()
        match = _RAW_CLOCK_RE.match(tail)
        if match:
            hms = match.group('hms')
            frac = (match.group('frac') or '').ljust(3, '0')[:3]
            return f'{hms}.{frac}'
    return '-'


class MarketFeedMonitorPanel(QWidget):
    """Read-only dual market-feed telemetry widget mounted in Workbench monitor tab."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._last_render_sig: tuple[Any, ...] | None = None
        self._pending_render: tuple[Mapping[str, Any], bool] | None = None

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
            '行情时间统一按北京时间 HH:MM:SS.mmm 展示；'
            '接收时差(ms) = CTP 本机首次观察 − TQ 本机首次观察（负值表示 CTP 先到）。'
        )
        self.note_label.setWordWrap(True)
        summary_layout.addWidget(self.overview_label)
        summary_layout.addWidget(self.aux_detail_label)
        summary_layout.addWidget(self.note_label)
        layout.addWidget(summary_group)

        self.table = QTableWidget(0, 10)
        self.table.setHorizontalHeaderLabels([
            '合约', '权威源', 'TQ 最新价/北京时间', 'CTP 最新价/北京时间',
            '匹配/匹配率', '未匹配/歧义/不可比', 'CTP 领先率',
            '时差 P50/P95/P99 (ms)', '最大价差(Tick)', '最近状态',
        ])
        configure_table(self.table)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setMinimumHeight(180)
        layout.addWidget(self.table, 1)

    def reset(self) -> None:
        self._pending_render = None
        self._last_render_sig = None
        self.overview_label.setText('尚未连接 Runtime 投影。')
        self.aux_detail_label.setText('CTP 只读接收器：等待账户投影同步（默认 TQ_ONLY）。')
        populate(self.table, ())

    def showEvent(self, event) -> None:
        super().showEvent(event)
        pending = self._pending_render
        if pending is not None:
            self._pending_render = None
            view, stale = pending
            self._render_view(view, stale=stale)

    def apply_view(self, view: Mapping[str, Any] | None, *, stale: bool = False) -> None:
        if not isinstance(view, Mapping):
            self.reset()
            return
        if self.parentWidget() is not None and not self.isVisible():
            self._pending_render = (view, bool(stale))
            return
        self._pending_render = None
        self._render_view(view, stale=bool(stale))

    def _render_view(self, view: Mapping[str, Any], *, stale: bool) -> None:
        conn = view.get('connection') or {}
        broker_ok = bool(conn.get('broker_connected'))
        sync_ok = bool(conn.get('synchronized'))
        stale_prefix = '【快照已过期 · 待核对】' if stale else ''
        feed = view.get('market_feed')
        if not isinstance(feed, Mapping):
            overview_text = (
                f"{stale_prefix}当前权威行情源：TQ · 模式：TQ_ONLY · "
                f"交易连接：{'已连接' if broker_ok else '未连接'} · 同步：{'完整' if sync_ok else '同步中'}"
            )
            aux_text = 'CTP 旁路观察：未启用（未配置 market-data.json 或模式为 TQ_ONLY）。'
            table_rows: tuple[tuple[str, ...], ...] = ()
        else:
            effective_mode = str(feed.get('effective_mode') or 'TQ_ONLY')
            mode_text = _MODE_TEXT.get(effective_mode, effective_mode)
            selected = str(feed.get('selected_source') or 'TQ')
            overview_text = (
                f"{stale_prefix}当前权威行情源：{selected} · 模式：{mode_text} · "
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
            aux_text = ' · '.join(parts)

            contracts = feed.get('contracts') or {}
            built_rows: list[tuple[str, ...]] = []
            if isinstance(contracts, Mapping) and contracts:
                for code, entry in sorted(contracts.items()):
                    if not isinstance(entry, Mapping):
                        continue
                    comp = entry.get('comparison') or {}
                    tq_time = format_feed_beijing_time(entry.get('tq_source_time_utc'))
                    aux_time = format_feed_beijing_time(
                        entry.get('aux_source_time_utc'),
                        entry.get('aux_source_time_raw'),
                    )
                    p50 = _fmt_ms(comp.get('recv_delta_p50_ms'))
                    p95 = _fmt_ms(comp.get('recv_delta_p95_ms'))
                    p99 = _fmt_ms(comp.get('recv_delta_p99_ms'))
                    max_diff = comp.get('max_abs_price_diff_ticks')
                    alerts = int(comp.get('price_divergence_alerts') or 0)
                    diff_text = '-' if max_diff is None else (f'{max_diff} (告警{alerts})' if alerts else str(max_diff))
                    built_rows.append((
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
                    ))
            table_rows = tuple(built_rows)

        render_sig = (overview_text, aux_text, table_rows)
        if render_sig == self._last_render_sig:
            return
        if self.overview_label.text() != overview_text:
            self.overview_label.setText(overview_text)
        if self.aux_detail_label.text() != aux_text:
            self.aux_detail_label.setText(aux_text)
        populate(self.table, table_rows)
        self._last_render_sig = render_sig
