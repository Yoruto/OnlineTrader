"""Pure standard-library bounded XLSX workbook writer for Standalone exports."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from io import BytesIO
import json
from xml.etree import ElementTree as ET
import zipfile

from online_trader.domain.values import decimal_text
from online_trader.errors import TraderError


MAX_EXPORT_BYTES = 64 * 1024 * 1024
_MAIN = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
_REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
_PKG = 'http://schemas.openxmlformats.org/package/2006/relationships'
ET.register_namespace('', _MAIN)
ET.register_namespace('r', _REL)


def _error(code: str, message: str) -> None:
    raise TraderError('E_COMPARISON_EXPORT_' + code, message)


def _text(value: object) -> str:
    if value is None:
        return ''
    if type(value) is bool:
        return 'true' if value else 'false'
    if type(value) in {list, dict}:
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return str(value)


def _xml(element: ET.Element) -> bytes:
    return ET.tostring(element, encoding='utf-8', xml_declaration=True).replace(b'\r', b'&#13;')


def _tag(name: str) -> str:
    return '{' + _MAIN + '}' + name


def _column(index: int) -> str:
    result = ''
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _xml_text(value: object) -> str:
    text = _text(value)
    if any((ord(char) < 32 and char not in '\t\r\n') or ord(char) in {0xFFFE, 0xFFFF} for char in text):
        _error('SCHEMA', 'A display cell contains an unsupported XML control character')
    return text


def _sheet(rows: Sequence[Sequence[object]], widths: Sequence[int]) -> bytes:
    sheet = ET.Element(_tag('worksheet'))
    cols = max((len(row) for row in rows), default=1)
    ET.SubElement(sheet, _tag('dimension'), {'ref': 'A1:' + _column(cols) + str(max(1, len(rows)))})
    views = ET.SubElement(sheet, _tag('sheetViews'))
    view = ET.SubElement(views, _tag('sheetView'), {'workbookViewId': '0'})
    ET.SubElement(view, _tag('pane'), {'ySplit': '1', 'topLeftCell': 'A2', 'activePane': 'bottomLeft', 'state': 'frozen'})
    ET.SubElement(sheet, _tag('sheetFormatPr'), {'defaultRowHeight': '18'})
    columns = ET.SubElement(sheet, _tag('cols'))
    for index in range(1, cols + 1):
        ET.SubElement(
            columns,
            _tag('col'),
            {
                'min': str(index),
                'max': str(index),
                'width': str(widths[index - 1] if index <= len(widths) else 22),
                'customWidth': '1',
            },
        )
    data = ET.SubElement(sheet, _tag('sheetData'))
    for row_index, values in enumerate(rows, 1):
        row = ET.SubElement(data, _tag('row'), {'r': str(row_index)})
        for col, value in enumerate(values, 1):
            if value is None:
                continue
            reference = _column(col) + str(row_index)
            style = '1' if row_index == 1 else '0'
            if type(value) is Decimal and len(value.as_tuple().digits) <= 15:
                cell = ET.SubElement(row, _tag('c'), {'r': reference, 't': 'n', 's': style})
                ET.SubElement(cell, _tag('v')).text = decimal_text(value)
                continue
            cell = ET.SubElement(row, _tag('c'), {'r': reference, 't': 'inlineStr', 's': style})
            inline = ET.SubElement(cell, _tag('is'))
            text = ET.SubElement(inline, _tag('t'), {'{http://www.w3.org/XML/1998/namespace}space': 'preserve'})
            text.text = _xml_text(decimal_text(value) if type(value) is Decimal else value)
    ET.SubElement(sheet, _tag('autoFilter'), {'ref': 'A1:' + _column(cols) + str(max(1, len(rows)))})
    return _xml(sheet)


def _styles() -> bytes:
    style = ET.Element(_tag('styleSheet'))
    fonts = ET.SubElement(style, _tag('fonts'), {'count': '2'})
    for bold in (False, True):
        font = ET.SubElement(fonts, _tag('font'))
        ET.SubElement(font, _tag('sz'), {'val': '11'})
        ET.SubElement(font, _tag('name'), {'val': 'Calibri'})
        if bold:
            ET.SubElement(font, _tag('b'))
    fills = ET.SubElement(style, _tag('fills'), {'count': '2'})
    for pattern in ('none', 'gray125'):
        ET.SubElement(ET.SubElement(fills, _tag('fill')), _tag('patternFill'), {'patternType': pattern})
    borders = ET.SubElement(style, _tag('borders'), {'count': '1'})
    border = ET.SubElement(borders, _tag('border'))
    for edge in ('left', 'right', 'top', 'bottom', 'diagonal'):
        ET.SubElement(border, _tag(edge))
    base = ET.SubElement(style, _tag('cellStyleXfs'), {'count': '1'})
    ET.SubElement(base, _tag('xf'), {'numFmtId': '0', 'fontId': '0', 'fillId': '0', 'borderId': '0'})
    cells = ET.SubElement(style, _tag('cellXfs'), {'count': '2'})
    for index in range(2):
        xf = ET.SubElement(
            cells,
            _tag('xf'),
            {
                'numFmtId': '0',
                'fontId': str(index),
                'fillId': '0',
                'borderId': '0',
                'xfId': '0',
                'applyAlignment': '1',
            },
        )
        ET.SubElement(xf, _tag('alignment'), {'vertical': 'center', 'wrapText': '1'})
    names = ET.SubElement(style, _tag('cellStyles'), {'count': '1'})
    ET.SubElement(names, _tag('cellStyle'), {'name': 'Normal', 'xfId': '0', 'builtinId': '0'})
    return _xml(style)


def tabular_workbook(tables: Sequence[tuple[str, Sequence[Sequence[object]], Sequence[int]]]) -> bytes:
    """Write explicit Decimal cells within Excel precision, and preserve longer values as text."""
    workbook = ET.Element(_tag('workbook'))
    views = ET.SubElement(workbook, _tag('bookViews'))
    ET.SubElement(views, _tag('workbookView'))
    sheets = ET.SubElement(workbook, _tag('sheets'))
    for index, (name, _, _) in enumerate(tables, 1):
        ET.SubElement(sheets, _tag('sheet'), {'name': name, 'sheetId': str(index), '{' + _REL + '}id': f'rId{index}'})
    rels = ET.Element('{' + _PKG + '}Relationships')
    sheet_parts = [f'worksheets/sheet{index}.xml' for index in range(1, len(tables) + 1)]
    for index, part in enumerate(sheet_parts, 1):
        ET.SubElement(rels, '{' + _PKG + '}Relationship', {'Id': f'rId{index}', 'Type': _REL + '/worksheet', 'Target': part})
    ET.SubElement(
        rels,
        '{' + _PKG + '}Relationship',
        {'Id': f'rId{len(tables) + 1}', 'Type': _REL + '/styles', 'Target': 'styles.xml'},
    )
    package = ET.Element('{' + _PKG + '}Relationships')
    ET.SubElement(
        package,
        '{' + _PKG + '}Relationship',
        {'Id': 'rId1', 'Type': _REL + '/officeDocument', 'Target': 'xl/workbook.xml'},
    )
    content_ns = 'http://schemas.openxmlformats.org/package/2006/content-types'
    types = ET.Element('{' + content_ns + '}Types')
    for extension, kind in (
        ('rels', 'application/vnd.openxmlformats-package.relationships+xml'),
        ('xml', 'application/xml'),
    ):
        ET.SubElement(types, '{' + content_ns + '}Default', {'Extension': extension, 'ContentType': kind})
    for part, kind in [('workbook.xml', 'sheet.main'), ('styles.xml', 'styles')] + [
        (part, 'worksheet') for part in sheet_parts
    ]:
        ET.SubElement(
            types,
            '{' + content_ns + '}Override',
            {
                'PartName': '/xl/' + part,
                'ContentType': 'application/vnd.openxmlformats-officedocument.spreadsheetml.' + kind + '+xml',
            },
        )
    parts = {
        '[Content_Types].xml': _xml(types),
        '_rels/.rels': _xml(package),
        'xl/workbook.xml': _xml(workbook),
        'xl/_rels/workbook.xml.rels': _xml(rels),
        'xl/styles.xml': _styles(),
    }
    for part, (_, rows, widths) in zip(sheet_parts, tables):
        parts['xl/' + part] = _sheet(rows, widths)
    if sum(map(len, parts.values())) > MAX_EXPORT_BYTES:
        _error('LIMIT', 'Uncompressed workbook exceeds export capacity')
    output = BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, data)
    return output.getvalue()
