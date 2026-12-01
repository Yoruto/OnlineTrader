"""Reusable Workbench layout helpers and display widgets."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from PySide6.QtCore import QModelIndex, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPaintEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QBoxLayout,
    QGroupBox,
    QHBoxLayout,
    QPushButton,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from online_trader.desktop.workbench_ui.formatting import BEIJING


def row(*widgets: QWidget) -> QHBoxLayout:
    layout = QHBoxLayout()
    layout.setSpacing(7)
    for widget in widgets:
        layout.addWidget(widget)
    layout.addStretch()
    return layout


def button(text: str, callback: Callable[..., object]) -> QPushButton:
    control = QPushButton(text)
    control.clicked.connect(callback)
    return control


def group(
    title: str, parent_layout: QBoxLayout | QSplitter, *, stretch: int = 0, horizontal: bool = False
) -> QBoxLayout:
    box = QGroupBox(title)
    layout = QHBoxLayout(box) if horizontal else QVBoxLayout(box)
    layout.setContentsMargins(8, 8, 8, 8)
    layout.setSpacing(6)
    if isinstance(parent_layout, QSplitter):
        parent_layout.addWidget(box)
        parent_layout.setStretchFactor(parent_layout.indexOf(box), stretch)
    else:
        parent_layout.addWidget(box, stretch)
    return layout


class MinuteCandles(QWidget):
    """Display the most recent 60 native one-minute candles in source order."""

    def __init__(self) -> None:
        super().__init__()
        self.native_series = {}
        self.trigger_lines = {}
        self.code = ''
        self.setMinimumHeight(105)

    def select(self, code: str) -> None:
        if self.code != code:
            self.code = code
            self.update()

    def has_native_bars(self, code: str) -> bool:
        return code in self.native_series

    def show_native_bars(self, payload: Mapping[str, Iterable[Sequence[int | str]]]) -> None:
        value = {code: [(row[0], *map(Decimal, row[1:])) for row in bars] for code, bars in payload.items()}
        if value != self.native_series:
            self.native_series = value
            self.update()

    def set_trigger_lines(self, lines: Mapping[str, str | Decimal]) -> None:
        value = dict(lines)
        if value != self.trigger_lines:
            self.trigger_lines = value
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor('#ffffff'))
        painter.setPen(QColor('#52647d'))
        candles = self.native_series.get(self.code)
        if not candles:
            painter.drawText(12, 27, '等待原生分钟 K 线')
            return
        trigger_prices = [Decimal(value) for value in self.trigger_lines.values()]
        low = min([item[3] for item in candles] + trigger_prices)
        high = max([item[2] for item in candles] + trigger_prices)
        span = high - low
        plot = self.rect().adjusted(10, 15, -80, -24)
        painter.setPen(QColor('#d7e0eb'))
        painter.drawRect(plot)
        step = plot.width() / max(len(candles), 8)

        def y(price):
            return (
                plot.bottom() - 8 - (plot.height() - 16) * float((price - low) / span)
                if span
                else float(plot.center().y())
            )

        for index in range(5):
            level = high - (high - low) * index / 4
            position = y(level)
            painter.setPen(QColor('#eff3f8'))
            painter.drawLine(QPointF(plot.left(), position), QPointF(plot.right(), position))
            painter.setPen(QColor('#52647d'))
            painter.drawText(
                QPointF(plot.right() + 9, position + 4), format(level.quantize(Decimal('0.01')).normalize(), 'f')
            )
            if not span:
                break
        for index in range(0, len(candles), max(1, (len(candles) + 4) // 5)):
            x = plot.left() + (index + 0.5) * step
            stamp = datetime.fromtimestamp(candles[index][0] * 60, BEIJING).strftime('%H:%M')
            painter.drawText(QPointF(max(plot.left(), min(x - 18, plot.right() - 36)), self.height() - 5), stamp)
        for side, value in self.trigger_lines.items():
            position = y(Decimal(value))
            color = QColor('#0963f7' if side == 'LONG' else '#8a52b8')
            painter.setPen(QPen(color, 1, Qt.DashLine))
            painter.drawLine(QPointF(plot.left(), position), QPointF(plot.right(), position))
            tag = QRectF(plot.right() + 4, position - 8, 70, 16)
            painter.setPen(Qt.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(tag, 3, 3)
            painter.setPen(QColor('#ffffff'))
            painter.drawText(tag, Qt.AlignCenter, str(value))
            painter.setPen(color)
            label_y = position + 15 if position < plot.top() + 18 else position - 4
            painter.drawText(QPointF(plot.left() + 8, label_y), '多头触发' if side == 'LONG' else '空头触发')
        for index, (_, opening, maximum, minimum, closing) in enumerate(candles):
            x = plot.left() + (index + 0.5) * step
            color = QColor('#c8323c' if closing >= opening else '#23845b')
            painter.setPen(QPen(color, 1))
            painter.drawLine(QPointF(x, y(maximum)), QPointF(x, y(minimum)))
            painter.setPen(QPen(color, min(12, max(2, step * 0.52))))
            painter.drawLine(QPointF(x, y(opening)), QPointF(x, y(closing) + 1))


class StatusBadge(QStyledItemDelegate):
    """Draw text and color together without changing the table's data or selection."""

    colors = {
        '保护中': ('#dff4e6', '#107041'),
        '价格保护中': ('#dff4e6', '#107041'),
        '持仓中': ('#dff4e6', '#107041'),
        '等待触发': ('#e1edff', '#0758c9'),
        '行情滞后': ('#fff1d3', '#945215'),
        '平仓待确认': ('#fff1d3', '#945215'),
        '保护待核对': ('#fff1d3', '#945215'),
        '当日停开': ('#fff1d3', '#945215'),
    }

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        size = super().sizeHint(option, index)
        if index.data(Qt.DisplayRole) in self.colors:
            size.setWidth(size.width() + 12)
        return size

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        text = index.data(Qt.DisplayRole)
        colors = self.colors.get(text)
        if not colors or option.fontMetrics.horizontalAdvance(text) + 16 > option.rect.width():
            super().paint(painter, option, index)
            return
        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        background.text = ''
        option.widget.style().drawControl(QStyle.CE_ItemViewItem, background, painter, option.widget)
        width = option.fontMetrics.horizontalAdvance(text) + 16
        badge = QRectF(option.rect.center().x() - width / 2, option.rect.center().y() - 9, width, 19)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(colors[0]))
        painter.drawRoundedRect(badge, 9, 9)
        painter.setPen(QColor(colors[1]))
        painter.drawText(badge, Qt.AlignCenter, text)
        painter.restore()
