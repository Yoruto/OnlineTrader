"""Formatting shared by Workbench presentation components."""

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from html import escape

BEIJING = timezone(timedelta(hours=8))


def detail_markup(lines: Iterable[str]) -> str:
    cells = []
    for index, line in enumerate(lines):
        label, separator, value = line.partition('    ')
        background = '#f5f8fd' if index % 2 == 0 else '#ffffff'
        row = (
            f'<td>{escape(label)}</td><td><b>{escape(value)}</b></td>'
            if separator
            else f'<td colspan="2"><b>{escape(label)}</b></td>'
        )
        cells.append(f'<tr bgcolor="{background}">{row}</tr>')
    return '<table width="100%" cellpadding="4" cellspacing="0">' + ''.join(cells) + '</table>'


def beijing(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).astimezone(BEIJING)


def display_value(value: object) -> str:
    return '—' if value is None or value == '' else str(value)
