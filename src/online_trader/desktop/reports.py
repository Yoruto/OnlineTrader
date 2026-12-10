"""Read-only money reports from a consistent, account-scoped local ledger view."""

from __future__ import annotations

import copy
from decimal import Decimal, InvalidOperation
from PySide6.QtCore import QPointF
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QToolTip, QWidget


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
