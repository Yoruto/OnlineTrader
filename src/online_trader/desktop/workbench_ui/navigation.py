"""Workbench top-level tab bar."""

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QPaintEvent, QPainter, QPen
from PySide6.QtWidgets import QTabBar, QWidget


class WorkspaceNavigation(QTabBar):
    """West placement with horizontal labels and native tab keyboard navigation."""

    icons = ('\ue7f4', '\ue8a5', '\ue9e9', '\ue9d5', '\ue713')

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.icon_family = next(
            (family for family in ('Segoe Fluent Icons', 'Segoe MDL2 Assets') if family in QFontDatabase.families()),
            None,
        )

    def tabSizeHint(self, index: int) -> QSize:
        font = QFont(self.font())
        font.setBold(True)
        metrics = QFontMetrics(font)
        return QSize(max(155, metrics.horizontalAdvance(self.tabText(index)) + 55), max(47, metrics.height() + 18))

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        hover = self.tabAt(self.mapFromGlobal(self.cursor().pos())) if self.underMouse() else -1
        for index in range(self.count()):
            rect = self.tabRect(index).adjusted(1, 2, -9, -2)
            selected = index == self.currentIndex()
            if selected or index == hover:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor('#dceaff' if selected else '#eaf2ff'))
                painter.drawRoundedRect(rect, 8, 8)
            painter.setPen(QColor('#075de5' if selected else '#28394e'))
            if self.icon_family and index < len(self.icons):
                icon_font = QFont(self.icon_family)
                icon_font.setPixelSize(17)
                painter.setFont(icon_font)
                painter.drawText(rect.adjusted(12, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, self.icons[index])
            label_font = QFont(self.font())
            label_font.setBold(selected)
            painter.setFont(label_font)
            painter.drawText(
                rect.adjusted(38 if self.icon_family else 14, 0, -6, 0),
                Qt.AlignVCenter | Qt.AlignLeft,
                self.tabText(index),
            )
            if selected and self.hasFocus():
                painter.setPen(QPen(QColor('#75a9f6'), 1, Qt.DotLine))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 6, 6)
