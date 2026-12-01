"""Table construction and in-place updates for Workbench components."""

from collections.abc import Iterable, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHeaderView, QTableWidget, QTableWidgetItem


def configure_table(table: QTableWidget) -> None:
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setEditTriggers(QTableWidget.NoEditTriggers)
    table.setSelectionBehavior(QTableWidget.SelectRows)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(24)
    table.horizontalHeader().setMinimumSectionSize(45)
    table.horizontalHeader().setStretchLastSection(True)


def table(headers: Sequence[str], rows: Iterable[Sequence[object]] = ()) -> QTableWidget:
    grid = QTableWidget(0, len(headers))
    grid.setHorizontalHeaderLabels(headers)
    configure_table(grid)
    grid.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
    populate(grid, rows)
    return grid


def populate(grid: QTableWidget, rows: Iterable[Sequence[object]]) -> None:
    """Update a table in place so periodic Runtime snapshots do not repaint it wholesale."""
    rows = list(rows)
    changed = grid.rowCount() != len(rows)
    if not changed:
        for i, values in enumerate(rows):
            if any(grid.item(i, j) is None or grid.item(i, j).text() != str(value) for j, value in enumerate(values)):
                changed = True
                break
    if not changed:
        return
    updates = grid.updatesEnabled()
    blocked = grid.blockSignals(True)
    grid.setUpdatesEnabled(False)
    model = grid.model()
    try:
        if grid.rowCount() != len(rows):
            grid.setRowCount(len(rows))
        model_blocked = model.blockSignals(True) if model is not None else False
        try:
            for i, values in enumerate(rows):
                for j, value in enumerate(values):
                    label = str(value)
                    item = grid.item(i, j)
                    if item is None:
                        item = QTableWidgetItem(label)
                        item.setTextAlignment(Qt.AlignCenter)
                        grid.setItem(i, j, item)
                    elif item.text() != label:
                        item.setText(label)
                    if item.toolTip() != label:
                        item.setToolTip(label)
        finally:
            if model is not None:
                model.blockSignals(model_blocked)
        header = grid.horizontalHeader()
        for column in range(grid.columnCount()):
            if header.sectionResizeMode(column) == QHeaderView.ResizeToContents:
                grid.resizeColumnToContents(column)
    finally:
        grid.setUpdatesEnabled(updates)
        grid.blockSignals(blocked)
    if updates:
        grid.viewport().update()


def fill_selectable(grid: QTableWidget, rows: Iterable[Sequence[object]], keys: Sequence[object]) -> None:
    current = grid.item(grid.currentRow(), 0)
    selected = current.data(Qt.UserRole) if current is not None else None
    blocked = grid.blockSignals(True)
    model = grid.model()
    try:
        populate(grid, rows)
        model_blocked = model.blockSignals(True) if model is not None else False
        try:
            for index, key in enumerate(keys):
                item = grid.item(index, 0)
                if item.data(Qt.UserRole) != key:
                    item.setData(Qt.UserRole, key)
        finally:
            if model is not None:
                model.blockSignals(model_blocked)
        if keys:
            row = keys.index(selected) if selected in keys else 0
            if grid.currentRow() != row or grid.currentColumn() != 0:
                grid.setCurrentCell(row, 0)
    finally:
        grid.blockSignals(blocked)
