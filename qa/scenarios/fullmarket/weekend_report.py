"""Weekend broker facts through gateway attribution and the Qt report export."""

from collections import Counter
import csv
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from online_trader.gateway.tqkq_dsv import TqKqDsvPort
from online_trader.scheduling.calendar import TradingCalendar
from online_trader.runtime.export import build_standalone_report


CONTRACT = 'SHFE.ag2702'
ACCOUNT = 'DEV:qa-weekend-export'


def _stamp(local):
    return int(datetime.fromisoformat(local + '+08:00').timestamp()) * 1_000_000_000


def _native_facts():
    # Raw events from the fixture contract. Only O005 has an explicit native day.
    rows = [
        ('O001', '2026-12-04T10:00:00', 'BUY', 'OPEN', 1, 0, 7490, 'FINISHED'),
        ('O002', '2026-12-04T14:55:00', 'BUY', 'OPEN', 2, 2, 7489, 'FINISHED'),
        ('O003', '2026-12-07T21:01:00', 'BUY', 'OPEN', 2, 0, 7501, 'FINISHED'),
        ('O004', '2026-12-07T23:30:00', 'SELL', 'CLOSETODAY', 1, 0, 7505, 'FINISHED'),
        ('O005', '2026-12-08T09:05:00', 'BUY', 'OPEN', 3, 3, 7499, 'ALIVE'),
        ('O006', '2026-12-04T14:50:00', 'BUY', 'OPEN', 1, 1, 7488, 'ALIVE'),
    ]
    orders = [
        {'order_id': key, 'contract_id': CONTRACT, 'direction': side, 'offset': offset,
         'quantity': qty, 'remaining': remaining, 'limit_price': price,
         'status': status, 'insert_date_time': _stamp(local),
         'item_trading_day': '2026-12-08' if key == 'O005' else None}
        for key, local, side, offset, qty, remaining, price, status in rows
    ]
    trades = [
        {'trade_id': 'T' + order['order_id'][1:], 'order_id': order['order_id'],
         'contract_id': CONTRACT, 'direction': order['direction'], 'offset': order['offset'],
         'quantity': order['quantity'], 'price': order['limit_price'], 'commission': order['quantity'] * 2,
         'source_time_ns': order['insert_date_time']}
        for order in orders if order['order_id'] in {'O001', 'O003', 'O004'}
    ]
    return orders, trades


def _calendar(current_day_only):
    windows = [
        ('2026-12-08', '2026-12-07T13:00:00Z', '2026-12-07T18:30:00Z'),
        ('2026-12-08', '2026-12-08T01:00:00Z', '2026-12-08T02:15:00Z'),
        ('2026-12-08', '2026-12-08T02:30:00Z', '2026-12-08T03:30:00Z'),
        ('2026-12-08', '2026-12-08T05:30:00Z', '2026-12-08T07:00:00Z'),
    ]
    if not current_day_only:
        windows[:0] = [
            ('2026-12-04', '2026-12-04T01:00:00Z', '2026-12-04T02:15:00Z'),
            ('2026-12-04', '2026-12-04T05:30:00Z', '2026-12-04T07:00:00Z'),
        ]
    return TradingCalendar.from_record({
        'schema_version': 'TRADING_CALENDAR/1', 'calendar_id': 'qa-weekend', 'calendar_version': '1',
        'complete': True, 'coverage_from_utc': windows[0][1], 'coverage_to_utc': '2026-12-08T07:00:01Z',
        'contracts': [{'contract_id': CONTRACT, 'sessions': [
            {'session_id': f'session-{index}', 'trading_day': day, 'open_utc': start, 'close_utc': end,
             'is_opening_session': True, 'force_close_at_end': False}
            for index, (day, start, end) in enumerate(windows)
        ]}],
    })


def _xlsx_rows(path, sheet_number):
    namespace = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with ZipFile(path) as workbook:
        root = ElementTree.fromstring(workbook.read(f'xl/worksheets/sheet{sheet_number}.xml'))
    rows = []
    for row in root.findall('.//m:sheetData/m:row', namespace):
        cells = {}
        for cell in row.findall('m:c', namespace):
            index = 0
            for char in cell.attrib['r'].rstrip('0123456789'):
                index = index * 26 + ord(char) - ord('A') + 1
            inline = cell.findall('.//m:t', namespace)
            cells[index] = ''.join(text.text or '' for text in inline) if inline else (
                cell.findtext('m:v', default='', namespaces=namespace)
            )
        rows.append([cells.get(index, '') for index in range(1, max(cells, default=0) + 1)])
    return [dict(zip(rows[0], row, strict=False)) for row in rows[1:] if row]


def _assert_rows(actual, expected):
    keys = tuple(expected[0])
    numeric = {'委托量', '已成交', '未成交', '委托价', '手数', '成交价', '手续费（元）'}

    def projected(rows):
        return Counter(tuple(Decimal(row[key]) if key in numeric else row[key] for key in keys) for row in rows)

    if projected(actual) != projected(expected):
        raise AssertionError(f'Export row mismatch. Expected {expected!r}; actual {actual!r}')


def run_weekend_report(work_dir: Path) -> dict:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog
    from online_trader.desktop.reports import StandaloneReportsPanel
    from online_trader.desktop.workbench_ui.export_worker import AsyncExportManager

    app = QApplication.instance() or QApplication([])
    expected = json.loads((Path(__file__).with_name('expected') / 'weekend-report.json').read_text(encoding='utf-8'))
    target = expected['target']
    results = {}
    for current_day_only in (False, True):
        calendar = _calendar(current_day_only)
        orders, trades = _native_facts()
        orders, _ = TqKqDsvPort._filter_snapshot_for_trading_day(orders, calendar, target, 'order_id')
        trades, _ = TqKqDsvPort._filter_snapshot_for_trading_day(trades, calendar, target, 'trade_id')
        active = sorted(row['order_id'] for row in orders if row['status'] == 'ALIVE')
        if active != expected['active_orders']:
            raise AssertionError(f'Unexpected active broker orders {active}')
        snapshot = {'account_key': ACCOUNT, 'trading_day': target, 'orders': orders, 'trades': trades}
        exports = AsyncExportManager()
        window = StandaloneReportsPanel(
            lambda start, end: build_standalone_report(ACCOUNT, live_snapshot=snapshot, from_day=start, to_day=end),
            run_export=exports.submit,
        )
        mode = 'current-day-only' if current_day_only else 'full-calendar'
        window.show()
        try:
            xlsx = work_dir / f'{mode}-daily.xlsx'
            with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(xlsx), 'Excel')), patch.object(
                QInputDialog, 'getItem', return_value=(target, True),
            ):
                QTest.mouseClick(window.daily_button, Qt.MouseButton.LeftButton)
            _wait_for_export(window, xlsx)
            _assert_rows(_xlsx_rows(xlsx, 3), expected['trades'])
            _assert_rows(_xlsx_rows(xlsx, 4), expected['orders'])

            for box in (window.from_day, window.to_day):
                index = box.findData(target)
                if index < 0:
                    raise AssertionError('The date was unavailable in the report date selector')
                box.setCurrentIndex(index)
            tab = next(index for index in range(window.tabs.count()) if window.tabs.tabText(index) == '委托明细')
            window.tabs.setCurrentIndex(tab)
            csv_path = work_dir / f'{mode}-orders.csv'
            with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(csv_path), 'CSV')):
                QTest.mouseClick(window.csv_button, Qt.MouseButton.LeftButton)
            _wait_for_export(window, csv_path)
            with csv_path.open(encoding='utf-8-sig', newline='') as file:
                _assert_rows(list(csv.DictReader(file)), expected['orders'])
            results[mode] = {'active_orders': active, 'xlsx': xlsx.name, 'csv': csv_path.name}
        finally:
            exports.stop()
            window.close()
            app.processEvents()
    return results


def _wait_for_export(window, path):
    from time import monotonic
    from PySide6.QtTest import QTest

    deadline = monotonic() + 8
    while not (window.daily_button.isEnabled() and path.is_file()) and monotonic() < deadline:
        QTest.qWait(20)
    if not (window.daily_button.isEnabled() and path.is_file()):
        raise AssertionError(f'Export did not finish: {window.status_label.text()}')
