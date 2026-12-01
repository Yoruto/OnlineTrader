"""Present bound trading sessions or the paired-launch calendar preview."""

from collections.abc import Mapping, Sequence
from typing import NotRequired, TypedDict

from PySide6.QtWidgets import QGroupBox, QHeaderView, QLabel, QTableWidget, QVBoxLayout, QWidget

from online_trader.desktop.workbench_ui.formatting import beijing
from online_trader.desktop.workbench_ui.tables import populate, table
from online_trader.desktop.workbench_ui.widgets import row


class ScheduleDisplay(TypedDict):
    trading_day: str
    intervals: Mapping[str, Sequence[Sequence[str]]]
    truncated: NotRequired[bool]


class SessionHoursPanel(QGroupBox):
    def __init__(
        self,
        *,
        preview: ScheduleDisplay | None,
        names: Mapping[str, str],
        calendar_action: QWidget | None = None,
    ) -> None:
        super().__init__('品种交易时间（北京时间）')
        self._preview = preview
        self._rows: list[tuple[str, str, str, str]] = []
        self.grid: QTableWidget = table(['品种', '合约', '日盘', '夜盘'])
        self.status = QLabel()
        self.render(active=None, names=names)

        header = self.grid.horizontalHeader()
        for column in (0, 1, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        header.setStretchLastSection(False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        layout.addWidget(self.status)
        layout.addWidget(self.grid)
        if calendar_action is not None:
            layout.addLayout(row(calendar_action))

    def render(self, *, active: ScheduleDisplay | None, names: Mapping[str, str]) -> None:
        schedule = active or self._preview
        rows = []
        if schedule:
            label = '执行器已绑定' if active else '待启动日历预览'
            truncated = ' · 时段已截断' if schedule.get('truncated') else ''
            self.status.setText(f'{label} · 柜台交易日 {schedule["trading_day"]}{truncated}')
            for code, intervals in schedule['intervals'].items():
                day, night = [], []
                for opened, closed in intervals:
                    start, end = (beijing(value).strftime('%H:%M') for value in (opened, closed))
                    (night if start >= '20:00' or start < '06:00' else day).append(f'{start}–{end}')
                rows.append((names.get(code, code), code, ' / '.join(day) or '—', ' / '.join(night) or '—'))
        else:
            self.status.setText('等待执行器确认交易日及绑定日历')
        if rows != self._rows:
            populate(self.grid, rows)
            self._rows = rows
