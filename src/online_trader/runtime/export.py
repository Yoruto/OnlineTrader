"""Read-only CSV, XLSX, and JSON exports for Standalone Trading Runtime.

Exports consume only read-only account history cache data and accepted UI
projections. Missing financial values remain empty/unknown rather than zero,
CSV cells escape spreadsheet formulas, and no credentials are ever included.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import closing
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from online_trader.configuration.files import publish_new_bytes
from online_trader.contracts.codec import strict_loads
from online_trader.domain.values import decimal_text, decimal_value, identifier
from online_trader.errors import TraderError
from online_trader.reconciliation_export import tabular_workbook
from online_trader.runtime.account_cache import SCHEMA as HISTORY_SCHEMA


MAX_EXPORT_BYTES = 64 * 1024 * 1024
_BEIJING = timezone(timedelta(hours=8))

_SIDE_LABELS = {'BUY': '买', 'SELL': '卖', 'LONG': '买', 'SHORT': '卖'}
_OFFSET_LABELS = {'OPEN': '开仓', 'CLOSE': '平仓', 'CLOSETODAY': '平今', 'CLOSEYESTERDAY': '平昨', 'REDUCE': '平仓'}
_ORDER_STATUS_LABELS = {
    'FINISHED': '已结束', 'ALIVE': '挂单', 'FILLED': '全部成交', 'CANCELLED': '已撤单',
    'REJECTED': '已拒绝', 'WORKING': '挂单中', 'PARTIALLY_FILLED': '部分成交',
    'NOT_SEEN': '等待回报', 'ACKED': '已报',
}
_SOURCE_STATUS_LABELS = {
    'OBSERVED': '柜台快照',
    'CURRENT_SESSION': '当前会话',
    'CONFLICT': '核对冲突',
}

STANDALONE_REPORT_TABLES = {
    'daily': (
        ('trading_day', '交易日', False),
        ('balance', '账户权益', True),
        ('pre_balance', '昨结权益', True),
        ('today_pnl', '当日盈亏', True),
        ('cumulative_pnl', '累计盈亏', True),
        ('period_return_pct', '区间收益率', False),
        ('available', '可用资金', True),
        ('margin', '保证金', True),
        ('close_profit', '平仓盈亏', True),
        ('position_profit', '持仓盈亏', True),
        ('float_profit', '浮动盈亏', True),
        ('commission', '柜台手续费', True),
        ('risk_ratio_pct', '风险度', False),
        ('observed_at_bj', '记录时间（北京时间）', False),
        ('source_label', '数据来源', False),
    ),
    'by_contract': (
        ('contract_id', '合约', False),
        ('trade_count', '成交笔数', True),
        ('buy_open_qty', '买开手数', True),
        ('sell_open_qty', '卖开手数', True),
        ('buy_close_qty', '买平手数', True),
        ('sell_close_qty', '卖平手数', True),
        ('open_qty', '开仓总量', True),
        ('close_qty', '平仓总量', True),
        ('total_qty', '成交总手数', True),
        ('avg_buy_price', '买入均价', True),
        ('avg_sell_price', '卖出均价', True),
        ('commission', '已确认手续费（元）', True),
    ),
    'trades': (
        ('trading_day', '交易日', False),
        ('trade_time_bj', '成交时间（北京时间）', False),
        ('contract_id', '合约', False),
        ('side', '买/卖', False),
        ('offset', '开/平', False),
        ('quantity', '手数', True),
        ('price', '成交价', True),
        ('commission', '手续费（元）', True),
        ('trade_id', '成交号', False),
        ('order_id', '委托号', False),
        ('source_label', '来源状态', False),
    ),
    'orders': (
        ('trading_day', '交易日', False),
        ('contract_id', '合约', False),
        ('side', '买/卖', False),
        ('offset', '开/平', False),
        ('quantity', '委托量', True),
        ('filled_qty', '已成交', True),
        ('remaining', '未成交', True),
        ('limit_price', '委托价', True),
        ('status', '状态', False),
        ('order_time_bj', '报单时间', False),
        ('order_id', '委托号', False),
        ('message', '说明', False),
        ('observed_at_bj', '记录时间（北京时间）', False),
        ('source_label', '来源状态', False),
    ),
}


_FUND_KEYS = (
    'balance', 'pre_balance', 'available', 'margin', 'frozen_margin',
    'close_profit', 'position_profit', 'float_profit', 'commission', 'risk_ratio',
    'deposit', 'withdraw',
)


def _apply_daily_pnl_and_returns(raw_rows: Sequence[Mapping]) -> list[dict]:
    """Compute daily/cumulative PnL and interval return rate with cash-flow awareness.

    - When ``deposit`` and ``withdraw`` are present for every day in the span:
      ``net_cashflow = deposit - withdraw``,
      ``today_pnl = balance - pre_balance - net_cashflow``,
      ``cumulative_pnl = balance - anchor - sum(net_cashflow)``.
      If any non-zero cash flow occurred in the span, ``period_return_pct`` is
      left ``None`` rather than emitting a distorted simple return.
    - When cash-flow fields are absent across the span (legacy caches or
      accounts without cash-flow reporting), ``deposit``/``withdraw`` stay
      ``None`` (never assumed to be ``0``) and ``pnl_basis`` is marked
      ``EQUITY_CHANGE_UNADJUSTED``.
    - When cash-flow coverage is mixed within the same span, cumulative PnL and
      return rate are left ``None`` rather than assuming missing days had zero
      cash flow.
    """
    anchor: Decimal | None = None
    for raw in raw_rows:
        bal = _safe_decimal(raw.get('balance'))
        if bal is not None and bal > 0:
            prev = _safe_decimal(raw.get('pre_balance'))
            anchor = prev if prev is not None and prev > 0 else bal
            break

    cumulative_net_cashflow = Decimal(0)
    all_cashflow_known = True
    any_cashflow_known = False
    any_nonzero_cashflow = False
    daily_rows: list[dict] = []
    for raw in raw_rows:
        balance = _safe_decimal(raw.get('balance'))
        pre_balance = _safe_decimal(raw.get('pre_balance'))
        deposit = _safe_decimal(raw.get('deposit'))
        withdraw = _safe_decimal(raw.get('withdraw'))
        has_cashflow = deposit is not None and withdraw is not None
        net_cashflow = (deposit - withdraw) if has_cashflow else None
        equity_change = (
            balance - pre_balance
            if balance is not None and pre_balance is not None and pre_balance > 0
            else None
        )
        if equity_change is not None and net_cashflow is not None:
            today_pnl = equity_change - net_cashflow
        else:
            today_pnl = equity_change

        if balance is not None and anchor is not None:
            if has_cashflow:
                any_cashflow_known = True
                cumulative_net_cashflow += net_cashflow
                if deposit != 0 or withdraw != 0:
                    any_nonzero_cashflow = True
            else:
                all_cashflow_known = False

        if balance is None or anchor is None:
            cumulative_pnl = None
            pnl_basis = 'CASHFLOW_ADJUSTED' if has_cashflow else 'EQUITY_CHANGE_UNADJUSTED'
        elif all_cashflow_known and any_cashflow_known:
            cumulative_pnl = balance - anchor - cumulative_net_cashflow
            pnl_basis = 'CASHFLOW_ADJUSTED'
        elif any_cashflow_known:
            cumulative_pnl = None
            pnl_basis = 'MIXED_CASHFLOW_COVERAGE'
        else:
            cumulative_pnl = balance - anchor
            pnl_basis = 'EQUITY_CHANGE_UNADJUSTED'

        period_return_pct = (
            f'{cumulative_pnl / anchor:.2%}'
            if (
                balance is not None
                and anchor is not None
                and anchor > 0
                and cumulative_pnl is not None
                and not any_nonzero_cashflow
            )
            else None
        )
        risk_ratio = _safe_decimal(raw.get('risk_ratio'))
        row_out = dict(raw)
        row_out.update({
            'trading_day': raw.get('trading_day'),
            'balance': _decimal_str(balance),
            'pre_balance': _decimal_str(pre_balance),
            'deposit': _decimal_str(deposit),
            'withdraw': _decimal_str(withdraw),
            'net_cashflow': _decimal_str(net_cashflow),
            'today_pnl': _decimal_str(today_pnl),
            'cumulative_pnl': _decimal_str(cumulative_pnl),
            'period_return_pct': period_return_pct,
            'pnl_basis': pnl_basis,
            'available': _decimal_str(_safe_decimal(raw.get('available'))),
            'margin': _decimal_str(_safe_decimal(raw.get('margin'))),
            'frozen_margin': _decimal_str(_safe_decimal(raw.get('frozen_margin'))),
            'close_profit': _decimal_str(_safe_decimal(raw.get('close_profit'))),
            'position_profit': _decimal_str(_safe_decimal(raw.get('position_profit'))),
            'float_profit': _decimal_str(_safe_decimal(raw.get('float_profit'))),
            'commission': _decimal_str(_safe_decimal(raw.get('commission'))),
            'risk_ratio': _decimal_str(risk_ratio),
            'risk_ratio_pct': f'{risk_ratio:.2%}' if risk_ratio is not None else None,
            'observed_at_utc': raw.get('observed_at_utc'),
            'observed_at_bj': raw.get('observed_at_bj') or _format_beijing_iso(raw.get('observed_at_utc')),
            'source': raw.get('source') or 'OBSERVED',
            'source_label': raw.get('source_label') or _source_label(raw.get('source')),
        })
        daily_rows.append(row_out)
    return daily_rows


def _validate_day(value: str) -> str:
    try:
        if type(value) is str and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise TraderError('E_EXPORT_DAY', '请使用 YYYY-MM-DD 格式的有效交易日')


def _safe_decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    text = str(value).strip()
    if not text or text in {'—', '-', '未知', 'None'}:
        return None
    try:
        parsed = Decimal(text)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _decimal_str(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return decimal_text(value)


def _format_beijing_iso(stamp) -> str | None:
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        moment = datetime.fromisoformat(stamp.strip()).astimezone(_BEIJING)
    except (TypeError, ValueError, OverflowError):
        return None
    return moment.strftime('%Y-%m-%d %H:%M:%S')


def _format_beijing_ns(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text.isdecimal():
        return None
    try:
        seconds = int(text) // 1_000_000_000
        if seconds <= 0:
            return None
        return datetime.fromtimestamp(seconds, _BEIJING).strftime('%Y-%m-%d %H:%M:%S')
    except (OSError, OverflowError, ValueError):
        return None


def _time_ns_sort_key(value) -> int:
    if value is None:
        return -1
    text = str(value).strip()
    return int(text) if text.isdecimal() else -1


def _sanitize_xml_text(text: str) -> str:
    return ''.join(
        ch for ch in text
        if (ord(ch) >= 32 or ch in '\t\r\n') and ord(ch) not in {0xFFFE, 0xFFFF}
    )


def _csv_cell(value) -> str:
    if value is None:
        return ''
    if isinstance(value, bool):
        return '是' if value else '否'
    if isinstance(value, Decimal):
        return decimal_text(value)
    text = str(value)
    if text == '—':
        return ''
    if isinstance(value, str):
        try:
            decimal_value(text)
            numeric = True
        except TraderError:
            numeric = False
        if not numeric and (text.startswith(('\t', '\r', '\n'))
                            or text.lstrip(' \t\r\n').startswith(('=', '+', '-', '@'))):
            return "'" + text
    return text


def _excel_cell(value, *, numeric: bool = False):
    if value is None:
        return None
    if isinstance(value, bool):
        return '是' if value else '否'
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    text = str(value).strip()
    if not text or text == '—':
        return None
    if numeric:
        parsed = _safe_decimal(text)
        if parsed is not None:
            return parsed
    return _sanitize_xml_text(str(value))


def _display_width(value) -> int:
    if value is None:
        return 0
    text = decimal_text(value) if isinstance(value, Decimal) else str(value)
    width = 0
    for ch in text:
        width += 2 if ord(ch) > 127 else 1
    return width


def _column_widths(headers: Sequence[str], rows: Sequence[Sequence], *, min_width: int = 10, max_width: int = 44) -> list[int]:
    widths = [_display_width(header) + 4 for header in headers]
    for row in rows[:500]:
        for index, value in enumerate(row):
            if index < len(widths):
                widths[index] = max(widths[index], _display_width(value) + 3)
    return [min(max(width, min_width), max_width) for width in widths]


def write_export_bytes(raw: bytes, destination, *, overwrite: bool = False) -> Path:
    """Write export bytes safely; optional atomic replace after user confirmation."""
    try:
        target = Path(destination).resolve()
    except (TypeError, ValueError, OSError) as error:
        raise TraderError('E_EXPORT_PATH', '导出目标路径无效') from error
    if len(raw) > MAX_EXPORT_BYTES:
        raise TraderError('E_EXPORT_LIMIT', '导出内容超过容量上限')
    if not target.parent.is_dir():
        raise TraderError('E_EXPORT_PATH', '导出目录不存在')
    if not overwrite:
        try:
            return publish_new_bytes(raw, target)
        except TraderError as error:
            if error.code == 'E_DUPLICATE_CONFLICT':
                raise TraderError('E_EXPORT_EXISTS', '目标文件已存在，请选择新文件名或启用覆盖') from error
            raise TraderError('E_EXPORT_PATH', '导出文件写入失败，请检查目录权限或文件占用') from error
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='wb', prefix='.online-trader-export-', suffix='.tmp',
            dir=target.parent, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        temporary = None
        return target
    except OSError as error:
        raise TraderError('E_EXPORT_PATH', '导出文件写入失败，请检查目录权限或关闭已打开的同名文件') from error
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


def export_table(
    headers: Sequence[str],
    rows: Sequence[Sequence],
    destination,
    *,
    format: str | None = None,
    sheet_name: str = '数据',
    numeric_columns: Sequence[int | str] = (),
    overwrite: bool = False,
) -> Path:
    """Export one tabular dataset to CSV (UTF-8 BOM) or XLSX."""
    try:
        path = Path(destination)
    except (TypeError, ValueError) as error:
        raise TraderError('E_EXPORT_PATH', '导出目标路径无效') from error
    kind = path.suffix.lower().lstrip('.') if format is None else format.lower()
    if kind not in {'csv', 'xlsx'}:
        raise TraderError('E_EXPORT_FORMAT', '仅支持导出为 CSV 或 XLSX 格式')
    header_list = [str(item) for item in headers]
    if kind == 'csv':
        stream = io.StringIO(newline='')
        writer = csv.writer(stream, lineterminator='\r\n')
        writer.writerow(header_list)
        for row in rows:
            writer.writerow([_csv_cell(value) for value in row])
        payload = stream.getvalue().encode('utf-8-sig')
    else:
        numeric_indices = set()
        for col in numeric_columns:
            if isinstance(col, int):
                numeric_indices.add(col)
            elif col in header_list:
                numeric_indices.add(header_list.index(col))
        excel_rows = [tuple(header_list)]
        for row in rows:
            excel_rows.append(tuple(
                _excel_cell(value, numeric=index in numeric_indices)
                for index, value in enumerate(row)
            ))
        safe_sheet = _sanitize_xml_text(sheet_name)[:31] or '数据'
        widths = _column_widths(header_list, excel_rows[1:])
        payload = tabular_workbook([(safe_sheet, excel_rows, widths)])
    return write_export_bytes(payload, path, overwrite=overwrite)


def _normalize_side(direction) -> str:
    if direction is None:
        return ''
    return _SIDE_LABELS.get(str(direction).upper(), str(direction))


def _normalize_offset(offset) -> str:
    if offset is None:
        return ''
    return _OFFSET_LABELS.get(str(offset).upper(), str(offset))


def _normalize_order_status(status) -> str:
    if status is None:
        return ''
    return _ORDER_STATUS_LABELS.get(str(status).upper(), str(status))


def _source_label(status) -> str:
    if not status:
        return '柜台快照'
    return _SOURCE_STATUS_LABELS.get(str(status), str(status))


def _inside_range(day: str | None, from_day: str | None, to_day: str | None) -> bool:
    if not day:
        return False
    if from_day and day < from_day:
        return False
    if to_day and day > to_day:
        return False
    return True


def _aggregate_by_contract(trades: Sequence[Mapping]) -> list[dict]:
    buckets: dict[str, dict] = {}
    for trade in trades:
        contract = trade.get('contract_id') or '未知合约'
        bucket = buckets.setdefault(contract, {
            'contract_id': contract,
            'trade_count': 0,
            'buy_open_qty': 0,
            'sell_open_qty': 0,
            'buy_close_qty': 0,
            'sell_close_qty': 0,
            'open_qty': 0,
            'close_qty': 0,
            'total_qty': 0,
            '_buy_notional': Decimal(0),
            '_buy_qty': 0,
            '_sell_notional': Decimal(0),
            '_sell_qty': 0,
            '_fee_sum': Decimal(0),
            '_fee_complete': True,
        })
        qty_dec = _safe_decimal(trade.get('quantity'))
        qty = int(qty_dec) if qty_dec is not None and qty_dec == int(qty_dec) else 0
        price = _safe_decimal(trade.get('price'))
        side = trade.get('side')
        offset = trade.get('offset')
        is_open = offset == '开仓'
        is_buy = side == '买'
        bucket['trade_count'] += 1
        bucket['total_qty'] += qty
        if is_open:
            bucket['open_qty'] += qty
            if is_buy:
                bucket['buy_open_qty'] += qty
            else:
                bucket['sell_open_qty'] += qty
        else:
            bucket['close_qty'] += qty
            if is_buy:
                bucket['buy_close_qty'] += qty
            else:
                bucket['sell_close_qty'] += qty
        if price is not None and qty > 0:
            if is_buy:
                bucket['_buy_notional'] += price * qty
                bucket['_buy_qty'] += qty
            elif side == '卖':
                bucket['_sell_notional'] += price * qty
                bucket['_sell_qty'] += qty
        fee = _safe_decimal(trade.get('commission'))
        if fee is None:
            bucket['_fee_complete'] = False
        else:
            bucket['_fee_sum'] += fee
    result = []
    for contract in sorted(buckets):
        item = buckets[contract]
        avg_buy = (
            _decimal_str((item['_buy_notional'] / item['_buy_qty']).quantize(Decimal('0.0001')))
            if item['_buy_qty'] > 0 else None
        )
        avg_sell = (
            _decimal_str((item['_sell_notional'] / item['_sell_qty']).quantize(Decimal('0.0001')))
            if item['_sell_qty'] > 0 else None
        )
        result.append({
            'contract_id': contract,
            'trade_count': item['trade_count'],
            'buy_open_qty': item['buy_open_qty'],
            'sell_open_qty': item['sell_open_qty'],
            'buy_close_qty': item['buy_close_qty'],
            'sell_close_qty': item['sell_close_qty'],
            'open_qty': item['open_qty'],
            'close_qty': item['close_qty'],
            'total_qty': item['total_qty'],
            'avg_buy_price': avg_buy,
            'avg_sell_price': avg_sell,
            'commission': _decimal_str(item['_fee_sum']) if item['_fee_complete'] and item['trade_count'] > 0 else None,
        })
    return result


def build_standalone_report(
    account_key: str,
    *,
    funds_records: Sequence[Mapping] = (),
    order_records: Sequence[Mapping] = (),
    trade_records: Sequence[Mapping] = (),
    coverage: Sequence[Mapping] = (),
    view: Mapping | None = None,
    from_day: str | None = None,
    to_day: str | None = None,
) -> dict:
    """Build a read-only report model from Standalone broker history cache records."""
    if from_day is not None:
        from_day = _validate_day(from_day)
    if to_day is not None:
        to_day = _validate_day(to_day)
    if from_day and to_day and from_day > to_day:
        raise TraderError('E_EXPORT_RANGE', '起始交易日不能晚于结束交易日')

    funds_by_day: dict[str, dict] = {}
    for record in funds_records:
        if not isinstance(record, Mapping):
            continue
        day = record.get('trading_day')
        if not _inside_range(day, from_day, to_day):
            continue
        fact = record.get('fact') if isinstance(record.get('fact'), Mapping) else record
        if record.get('status') not in (None, 'OBSERVED', 'CURRENT_SESSION'):
            continue
        funds_by_day[day] = {
            'trading_day': day,
            'observed_at_utc': record.get('observed_at_utc'),
            'source': record.get('status') or 'OBSERVED',
            **{key: fact.get(key) for key in _FUND_KEYS},
        }

    if isinstance(view, Mapping):
        for entry in view.get('equity_history') or ():
            if isinstance(entry, Mapping) and _inside_range(entry.get('trading_day'), from_day, to_day):
                day = entry['trading_day']
                funds_by_day.setdefault(day, {
                    'trading_day': day,
                    'observed_at_utc': entry.get('observed_at_utc'),
                    'source': 'CURRENT_SESSION',
                    **{key: entry.get(key) for key in _FUND_KEYS},
                })
        metrics = view.get('account_metrics')
        if isinstance(metrics, Mapping):
            day = metrics.get('trading_day')
            if _inside_range(day, from_day, to_day) and day not in funds_by_day and metrics.get('balance') is not None:
                funds_by_day[day] = {
                    'trading_day': day,
                    'observed_at_utc': metrics.get('observed_at_utc') or datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
                    'source': 'CURRENT_SESSION',
                    **{key: metrics.get(key) for key in _FUND_KEYS},
                }

    sorted_days = sorted(funds_by_day)
    daily_rows = _apply_daily_pnl_and_returns([funds_by_day[day] for day in sorted_days])

    normalized_trades: list[dict] = []
    for record in trade_records:
        if not isinstance(record, Mapping):
            continue
        day = record.get('trading_day')
        if not _inside_range(day, from_day, to_day):
            continue
        fact = record.get('fact') if isinstance(record.get('fact'), Mapping) else record
        source_ns = fact.get('source_time_ns')
        normalized_trades.append({
            'trading_day': day,
            'trade_id': str(fact.get('trade_id') or record.get('record_id') or ''),
            'order_id': str(fact.get('order_id') or ''),
            'contract_id': str(fact.get('contract_id') or ''),
            'side': _normalize_side(fact.get('direction')),
            'offset': _normalize_offset(fact.get('offset')),
            'quantity': _decimal_str(_safe_decimal(fact.get('quantity'))),
            'price': _decimal_str(_safe_decimal(fact.get('price'))),
            'commission': _decimal_str(_safe_decimal(fact.get('commission'))),
            'source_time_ns': str(source_ns) if source_ns is not None else None,
            'trade_time_bj': _format_beijing_ns(source_ns),
            'observed_at_utc': record.get('observed_at_utc'),
            'observed_at_bj': _format_beijing_iso(record.get('observed_at_utc')),
            'status': record.get('status') or 'OBSERVED',
            'source_label': _source_label(record.get('status')),
        })
    normalized_trades.sort(
        key=lambda item: (
            item['trading_day'] or '',
            _time_ns_sort_key(item.get('source_time_ns')),
            item.get('trade_id') or '',
        ),
        reverse=True,
    )

    normalized_orders: list[dict] = []
    for record in order_records:
        if not isinstance(record, Mapping):
            continue
        day = record.get('trading_day')
        if not _inside_range(day, from_day, to_day):
            continue
        fact = record.get('fact') if isinstance(record.get('fact'), Mapping) else record
        qty = _safe_decimal(fact.get('quantity'))
        rem = _safe_decimal(fact.get('remaining'))
        filled = qty - rem if qty is not None and rem is not None and qty >= rem else None
        source_ns = fact.get('source_time_ns')
        normalized_orders.append({
            'trading_day': day,
            'order_id': str(fact.get('order_id') or record.get('record_id') or ''),
            'contract_id': str(fact.get('contract_id') or ''),
            'side': _normalize_side(fact.get('direction')),
            'offset': _normalize_offset(fact.get('offset')),
            'quantity': _decimal_str(qty),
            'filled_qty': _decimal_str(filled),
            'remaining': _decimal_str(rem),
            'limit_price': _decimal_str(_safe_decimal(fact.get('limit_price'))),
            'status': _normalize_order_status(fact.get('status')),
            'source_time_ns': str(source_ns) if source_ns is not None else None,
            'order_time_bj': _format_beijing_ns(source_ns),
            'message': str(fact.get('last_msg') or fact.get('message') or ''),
            'observed_at_utc': record.get('observed_at_utc'),
            'observed_at_bj': _format_beijing_iso(record.get('observed_at_utc')),
            'source_status': record.get('status') or 'OBSERVED',
            'source_label': _source_label(record.get('status')),
        })
    normalized_orders.sort(
        key=lambda item: (
            item['trading_day'] or '',
            _time_ns_sort_key(item.get('source_time_ns')),
            item.get('observed_at_utc') or '',
            item.get('order_id') or '',
        ),
        reverse=True,
    )

    by_contract = _aggregate_by_contract(normalized_trades)
    filtered_coverage = [
        item for item in coverage
        if isinstance(item, Mapping) and _inside_range(item.get('trading_day'), from_day, to_day)
    ]
    observed_days = sum(
        1 for item in filtered_coverage if item.get('status') in {'OBSERVED_PARTIAL', 'OBSERVED_INCOMPLETE'}
    )
    incomplete_days = sum(1 for item in filtered_coverage if item.get('status') == 'OBSERVED_INCOMPLETE')
    missing_days = sum(1 for item in filtered_coverage if item.get('status') == 'NOT_OBSERVED')

    latest_daily = daily_rows[-1] if daily_rows else {}
    all_days = sorted(
        {row['trading_day'] for row in daily_rows if row.get('trading_day')}
        | {row['trading_day'] for row in normalized_trades if row.get('trading_day')}
        | {row['trading_day'] for row in normalized_orders if row.get('trading_day')}
    )

    open_qty_total = sum(row['open_qty'] for row in by_contract)
    close_qty_total = sum(row['close_qty'] for row in by_contract)
    overview = {
        'account_key': account_key,
        'from_day': from_day or (all_days[0] if all_days else None),
        'to_day': to_day or (all_days[-1] if all_days else None),
        'data_source': 'Standalone 柜台历史缓存（account-history.db，可从柜台重建，非下单权威）',
        'observed_days': observed_days if filtered_coverage else len(daily_rows),
        'incomplete_days': incomplete_days,
        'missing_days': missing_days,
        'trade_count': len(normalized_trades),
        'order_count': len(normalized_orders),
        'open_qty': open_qty_total,
        'close_qty': close_qty_total,
        'latest_trading_day': latest_daily.get('trading_day'),
        'balance': latest_daily.get('balance'),
        'pre_balance': latest_daily.get('pre_balance'),
        'available': latest_daily.get('available'),
        'margin': latest_daily.get('margin'),
        'today_pnl': latest_daily.get('today_pnl'),
        'close_profit': latest_daily.get('close_profit'),
        'position_profit': latest_daily.get('position_profit'),
        'float_profit': latest_daily.get('float_profit'),
        'commission': latest_daily.get('commission'),
        'risk_ratio_pct': latest_daily.get('risk_ratio_pct'),
    }

    return {
        'schema_version': 'STANDALONE_ACCOUNT_REPORT/1',
        'account_key': account_key,
        'generated_at_utc': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'from_day': overview['from_day'],
        'to_day': overview['to_day'],
        'days': all_days,
        'coverage': filtered_coverage,
        'overview': overview,
        'daily': daily_rows,
        'by_contract': by_contract,
        'trades': normalized_trades,
        'orders': normalized_orders,
    }


def slice_standalone_report(
    report: Mapping,
    *,
    from_day: str | None = None,
    to_day: str | None = None,
) -> dict:
    """Filter an already-built Standalone report in memory without re-reading raw records."""
    if not isinstance(report, Mapping) or report.get('schema_version') != 'STANDALONE_ACCOUNT_REPORT/1':
        raise TraderError('E_EXPORT_SCHEMA', '不支持的 Standalone 报表结构')
    if from_day is not None:
        from_day = _validate_day(from_day)
    if to_day is not None:
        to_day = _validate_day(to_day)
    if from_day and to_day and from_day > to_day:
        raise TraderError('E_EXPORT_RANGE', '起始交易日不能晚于结束交易日')
    if from_day is None and to_day is None:
        return dict(report)

    raw_daily = [
        dict(row) for row in (report.get('daily') or ())
        if isinstance(row, Mapping) and _inside_range(row.get('trading_day'), from_day, to_day)
    ]
    daily_rows = _apply_daily_pnl_and_returns(raw_daily)

    trades = [
        row for row in (report.get('trades') or ())
        if isinstance(row, Mapping) and _inside_range(row.get('trading_day'), from_day, to_day)
    ]
    orders = [
        row for row in (report.get('orders') or ())
        if isinstance(row, Mapping) and _inside_range(row.get('trading_day'), from_day, to_day)
    ]
    by_contract = _aggregate_by_contract(trades)
    coverage = [
        item for item in (report.get('coverage') or ())
        if isinstance(item, Mapping) and _inside_range(item.get('trading_day'), from_day, to_day)
    ]
    observed_days = sum(
        1 for item in coverage if item.get('status') in {'OBSERVED_PARTIAL', 'OBSERVED_INCOMPLETE'}
    )
    incomplete_days = sum(1 for item in coverage if item.get('status') == 'OBSERVED_INCOMPLETE')
    missing_days = sum(1 for item in coverage if item.get('status') == 'NOT_OBSERVED')
    all_days = sorted(
        {row['trading_day'] for row in daily_rows if row.get('trading_day')}
        | {row['trading_day'] for row in trades if row.get('trading_day')}
        | {row['trading_day'] for row in orders if row.get('trading_day')}
    )
    latest_daily = daily_rows[-1] if daily_rows else {}
    base_overview = report.get('overview') or {}
    overview = {
        'account_key': report.get('account_key'),
        'from_day': from_day or (all_days[0] if all_days else None),
        'to_day': to_day or (all_days[-1] if all_days else None),
        'data_source': base_overview.get('data_source', 'Standalone 柜台历史缓存（account-history.db，可从柜台重建，非下单权威）'),
        'observed_days': observed_days if coverage else len(daily_rows),
        'incomplete_days': incomplete_days,
        'missing_days': missing_days,
        'trade_count': len(trades),
        'order_count': len(orders),
        'open_qty': sum(row['open_qty'] for row in by_contract),
        'close_qty': sum(row['close_qty'] for row in by_contract),
        'latest_trading_day': latest_daily.get('trading_day'),
        'balance': latest_daily.get('balance'),
        'pre_balance': latest_daily.get('pre_balance'),
        'available': latest_daily.get('available'),
        'margin': latest_daily.get('margin'),
        'today_pnl': latest_daily.get('today_pnl'),
        'close_profit': latest_daily.get('close_profit'),
        'position_profit': latest_daily.get('position_profit'),
        'float_profit': latest_daily.get('float_profit'),
        'commission': latest_daily.get('commission'),
        'risk_ratio_pct': latest_daily.get('risk_ratio_pct'),
    }
    return {
        'schema_version': 'STANDALONE_ACCOUNT_REPORT/1',
        'account_key': report.get('account_key'),
        'generated_at_utc': report.get('generated_at_utc'),
        'from_day': overview['from_day'],
        'to_day': overview['to_day'],
        'days': all_days,
        'coverage': coverage,
        'overview': overview,
        'daily': daily_rows,
        'by_contract': by_contract,
        'trades': trades,
        'orders': orders,
    }


def _build_cache_coverage(
    day_stats: Mapping[str, Mapping[str, int]],
    from_day: str | None,
    to_day: str | None,
) -> list[dict]:
    """Generate day-by-day coverage including NOT_OBSERVED gaps within the active date span."""
    sorted_seen = sorted(day_stats)
    cov_start = from_day or (sorted_seen[0] if sorted_seen else to_day)
    cov_end = to_day or (sorted_seen[-1] if sorted_seen else from_day)
    if not cov_start or not cov_end:
        return []
    first = date.fromisoformat(cov_start)
    last = date.fromisoformat(cov_end)
    if last < first:
        return []
    coverage: list[dict] = []
    for day_offset in range((last - first).days + 1):
        day = (first + timedelta(days=day_offset)).isoformat()
        stats = day_stats.get(day)
        if stats is None:
            coverage.append({
                'trading_day': day,
                'status': 'NOT_OBSERVED',
                'observation_count': 0,
                'complete_observation_count': 0,
            })
        else:
            coverage.append({
                'trading_day': day,
                'status': 'OBSERVED_PARTIAL' if stats['complete'] else 'OBSERVED_INCOMPLETE',
                'observation_count': stats['observations'],
                'complete_observation_count': stats['complete'],
            })
    return coverage


def load_standalone_report_from_cache(
    history_path,
    account_key: str,
    *,
    from_day: str | None = None,
    to_day: str | None = None,
) -> dict:
    """Read account-history.db in read-only mode and build a Standalone report model."""
    account_key = identifier(account_key)
    if from_day is not None:
        from_day = _validate_day(from_day)
    if to_day is not None:
        to_day = _validate_day(to_day)
    if from_day and to_day and from_day > to_day:
        raise TraderError('E_EXPORT_RANGE', '起始交易日不能晚于结束交易日')

    target = Path(history_path).resolve()
    if not target.is_file():
        return build_standalone_report(
            account_key,
            coverage=_build_cache_coverage({}, from_day, to_day),
            from_day=from_day,
            to_day=to_day,
        )

    funds_map: dict[str, dict] = {}
    orders_map: dict[tuple, dict] = {}
    trades_map: dict[tuple, dict] = {}
    day_stats: dict[str, dict] = {}
    try:
        with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            scope = db.execute(
                'SELECT schema_version, account_key, environment, provider FROM broker_history_scope'
            ).fetchall()
            if len(scope) != 1 or scope[0]['schema_version'] != HISTORY_SCHEMA or scope[0]['account_key'] != account_key:
                raise TraderError('E_SCOPE', '账户历史缓存不属于当前所选账户')
            checkpoint = db.execute('SELECT coalesce(max(snapshot_seq), 0) FROM broker_snapshots').fetchone()[0]
            params: list = [checkpoint]
            clauses: list[str] = ['snapshot_seq <= ?']
            if from_day is not None:
                clauses.append('trading_day >= ?')
                params.append(from_day)
            if to_day is not None:
                clauses.append('trading_day <= ?')
                params.append(to_day)
            where_sql = ' WHERE ' + ' AND '.join(clauses)
            summary_rows = db.execute(
                f'''SELECT trading_day,
                           COUNT(*) AS observations,
                           SUM(CASE WHEN complete != 0 THEN 1 ELSE 0 END) AS complete_observations,
                           MAX(CASE WHEN complete != 0 THEN snapshot_seq ELSE NULL END) AS complete_seq
                    FROM broker_snapshots{where_sql}
                    GROUP BY trading_day''',
                params,
            ).fetchall() if checkpoint > 0 else []
            complete_seqs: list[int] = []
            for row in summary_rows:
                day = row['trading_day']
                day_stats[day] = {
                    'observations': row['observations'],
                    'complete': row['complete_observations'],
                }
                if row['complete_seq'] is not None:
                    complete_seqs.append(row['complete_seq'])
            if complete_seqs:
                for start in range(0, len(complete_seqs), 500):
                    batch = complete_seqs[start:start + 500]
                    placeholders = ','.join('?' for _ in batch)
                    for row in db.execute(
                        f'''SELECT trading_day, observed_at_utc,
                                   json_extract(payload_json, '$.funds') AS funds_json
                            FROM broker_snapshots
                            WHERE snapshot_seq IN ({placeholders})
                            ORDER BY snapshot_seq''',
                        batch,
                    ):
                        funds_raw = row['funds_json']
                        funds_val = json.loads(funds_raw) if isinstance(funds_raw, str) else {}
                        funds_map[row['trading_day']] = {
                            'trading_day': row['trading_day'],
                            'observed_at_utc': row['observed_at_utc'],
                            'status': 'OBSERVED',
                            'fact': funds_val if isinstance(funds_val, dict) else {},
                        }
                complete_where = (' WHERE ' + ' AND '.join([*clauses, 'complete != 0']))
                last_orders_key = None
                last_orders_row = None
                last_trades_key = None
                last_trades_row = None

                def _flush_orders(item_row) -> None:
                    raw = item_row['orders_json']
                    if not isinstance(raw, str):
                        return
                    parsed = json.loads(raw)
                    if not isinstance(parsed, list):
                        return
                    day = item_row['trading_day']
                    gateway = item_row['gateway_identity']
                    observed = item_row['observed_at_utc']
                    for order in parsed:
                        if not isinstance(order, dict):
                            continue
                        identity = order.get('order_id')
                        if isinstance(identity, str) and identity:
                            orders_map[(day, gateway, identity)] = {
                                'trading_day': day,
                                'gateway_identity': gateway,
                                'record_id': identity,
                                'observed_at_utc': observed,
                                'status': 'OBSERVED',
                                'fact': order,
                            }

                def _flush_trades(item_row) -> None:
                    raw = item_row['trades_json']
                    if not isinstance(raw, str):
                        return
                    parsed = json.loads(raw)
                    if not isinstance(parsed, list):
                        return
                    day = item_row['trading_day']
                    gateway = item_row['gateway_identity']
                    observed = item_row['observed_at_utc']
                    for trade in parsed:
                        if not isinstance(trade, dict):
                            continue
                        identity = trade.get('trade_id')
                        if isinstance(identity, str) and identity:
                            trades_map[(day, gateway, identity)] = {
                                'trading_day': day,
                                'gateway_identity': gateway,
                                'record_id': identity,
                                'observed_at_utc': observed,
                                'status': 'OBSERVED',
                                'fact': trade,
                            }

                for row in db.execute(
                    f'''SELECT trading_day, gateway_identity, observed_at_utc,
                               json_extract(payload_json, '$.orders') AS orders_json,
                               json_extract(payload_json, '$.trades') AS trades_json
                        FROM broker_snapshots{complete_where}
                        ORDER BY snapshot_seq''',
                    params,
                ):
                    o_key = (row['trading_day'], row['gateway_identity'], row['orders_json'])
                    if o_key != last_orders_key:
                        if last_orders_row is not None:
                            _flush_orders(last_orders_row)
                        last_orders_key = o_key
                    last_orders_row = row

                    t_key = (row['trading_day'], row['gateway_identity'], row['trades_json'])
                    if t_key != last_trades_key:
                        if last_trades_row is not None:
                            _flush_trades(last_trades_row)
                        last_trades_key = t_key
                    last_trades_row = row

                if last_orders_row is not None:
                    _flush_orders(last_orders_row)
                if last_trades_row is not None:
                    _flush_trades(last_trades_row)
    except TraderError:
        raise
    except (sqlite3.Error, json.JSONDecodeError, ValueError, TypeError) as error:
        raise TraderError('E_STORAGE', '无法只读打开账户历史缓存 account-history.db') from error

    coverage = _build_cache_coverage(day_stats, from_day, to_day)
    return build_standalone_report(
        account_key,
        funds_records=list(funds_map.values()),
        order_records=list(orders_map.values()),
        trade_records=list(trades_map.values()),
        coverage=coverage,
        from_day=from_day,
        to_day=to_day,
    )


def _sheet_from_spec(spec: Sequence[tuple[str, str, bool]], rows: Sequence[Mapping]) -> tuple[list[tuple], list[int]]:
    headers = tuple(label for _, label, _ in spec)
    excel_rows = [headers]
    for row in rows:
        excel_rows.append(tuple(
            _excel_cell(row.get(field), numeric=is_numeric)
            for field, _, is_numeric in spec
        ))
    widths = _column_widths(headers, excel_rows[1:])
    return excel_rows, widths


def _overview_sheet_rows(overview: Mapping, *, title_day: str | None = None, empty_notice: str | None = None) -> tuple[list[tuple], list[int]]:
    items: list[tuple[str, object, bool]] = [
        ('账户', overview.get('account_key'), False),
        ('数据来源', overview.get('data_source'), False),
    ]
    if title_day is not None:
        items.append(('交易日', title_day, False))
    else:
        items.append(('起始交易日', overview.get('from_day') or '—', False))
        items.append(('结束交易日', overview.get('to_day') or '—', False))
        items.append(('已观察交易日数', overview.get('observed_days'), True))
        items.append(('不完整交易日数', overview.get('incomplete_days'), True))
    if empty_notice:
        items.append(('数据状态', empty_notice, False))
    items.extend([
        ('账户权益（元）', overview.get('balance'), True),
        ('昨结权益（元）', overview.get('pre_balance'), True),
        ('可用资金（元）', overview.get('available'), True),
        ('保证金（元）', overview.get('margin'), True),
        ('当日盈亏（元）', overview.get('today_pnl'), True),
        ('平仓盈亏（元）', overview.get('close_profit'), True),
        ('持仓盈亏（元）', overview.get('position_profit'), True),
        ('浮动盈亏（元）', overview.get('float_profit'), True),
        ('柜台手续费（元）', overview.get('commission'), True),
        ('风险度', overview.get('risk_ratio_pct'), False),
        ('成交笔数', overview.get('trade_count'), True),
        ('开仓手数', overview.get('open_qty'), True),
        ('平仓手数', overview.get('close_qty'), True),
        ('委托笔数', overview.get('order_count'), True),
    ])
    rows = [('项目', '值')]
    for label, value, is_numeric in items:
        rows.append((label, _excel_cell(value, numeric=is_numeric)))
    return rows, [24, 48]


def export_standalone_daily_report(
    report: Mapping,
    destination,
    day: str,
    *,
    allow_empty: bool = True,
    overwrite: bool = False,
) -> Path:
    """Export a DSV-style multi-sheet Excel daily report for one trading day."""
    day = _validate_day(day)
    if not isinstance(report, Mapping) or report.get('schema_version') != 'STANDALONE_ACCOUNT_REPORT/1':
        raise TraderError('E_EXPORT_SCHEMA', '不支持的 Standalone 报表结构')

    day_daily = [row for row in report.get('daily', ()) if row.get('trading_day') == day]
    day_trades = [row for row in report.get('trades', ()) if row.get('trading_day') == day]
    day_orders = [row for row in report.get('orders', ()) if row.get('trading_day') == day]
    if not (day_daily or day_trades or day_orders) and not allow_empty:
        raise TraderError('E_REPORT_DAY', f'所选交易日 {day} 没有已记录的数据')

    day_contracts = _aggregate_by_contract(day_trades)
    funds = day_daily[-1] if day_daily else {}
    day_overview = {
        'account_key': report.get('account_key'),
        'data_source': report.get('overview', {}).get('data_source', 'Standalone 柜台历史缓存'),
        'balance': funds.get('balance'),
        'pre_balance': funds.get('pre_balance'),
        'available': funds.get('available'),
        'margin': funds.get('margin'),
        'today_pnl': funds.get('today_pnl'),
        'close_profit': funds.get('close_profit'),
        'position_profit': funds.get('position_profit'),
        'float_profit': funds.get('float_profit'),
        'commission': funds.get('commission'),
        'risk_ratio_pct': funds.get('risk_ratio_pct'),
        'trade_count': len(day_trades),
        'open_qty': sum(row['open_qty'] for row in day_contracts),
        'close_qty': sum(row['close_qty'] for row in day_contracts),
        'order_count': len(day_orders),
    }
    empty_notice = None
    if not (day_daily or day_trades or day_orders):
        empty_notice = '所选柜台交易日无已缓存的资金、成交或委托记录'
    elif not day_trades:
        empty_notice = '所选柜台交易日无成交记录'

    history_daily = [row for row in report.get('daily', ()) if (row.get('trading_day') or '') <= day]
    overview_rows, overview_widths = _overview_sheet_rows(day_overview, title_day=day, empty_notice=empty_notice)
    contract_rows, contract_widths = _sheet_from_spec(STANDALONE_REPORT_TABLES['by_contract'], day_contracts)
    trade_rows, trade_widths = _sheet_from_spec(STANDALONE_REPORT_TABLES['trades'], list(reversed(day_trades)))
    order_rows, order_widths = _sheet_from_spec(STANDALONE_REPORT_TABLES['orders'], list(reversed(day_orders)))
    daily_rows, daily_widths = _sheet_from_spec(STANDALONE_REPORT_TABLES['daily'], history_daily)

    workbook = tabular_workbook([
        ('交易日报', overview_rows, overview_widths),
        ('按品种', contract_rows, contract_widths),
        ('交易明细', trade_rows, trade_widths),
        ('委托明细', order_rows, order_widths),
        ('每日权益', daily_rows, daily_widths),
    ])
    return write_export_bytes(workbook, destination, overwrite=overwrite)


def export_standalone_report(
    report: Mapping,
    destination,
    *,
    format: str | None = None,
    table: str = 'trades',
    overwrite: bool = False,
) -> Path:
    """Export a Standalone report as XLSX (all sheets), CSV (one table), or JSON."""
    if not isinstance(report, Mapping) or report.get('schema_version') != 'STANDALONE_ACCOUNT_REPORT/1':
        raise TraderError('E_EXPORT_SCHEMA', '不支持的 Standalone 报表结构')
    try:
        path = Path(destination)
    except (TypeError, ValueError) as error:
        raise TraderError('E_EXPORT_PATH', '导出目标路径无效') from error
    kind = path.suffix.lower().lstrip('.') if format is None else format.lower()
    if kind not in {'csv', 'json', 'xlsx'}:
        raise TraderError('E_EXPORT_FORMAT', '仅支持导出为 CSV、XLSX 或 JSON 格式')

    if kind == 'json':
        payload = (json.dumps(report, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        return write_export_bytes(payload, path, overwrite=overwrite)

    if kind == 'csv':
        if table not in STANDALONE_REPORT_TABLES:
            raise TraderError('E_EXPORT_FORMAT', f'不支持的报表表名：{table}')
        spec = STANDALONE_REPORT_TABLES[table]
        headers = [label for _, label, _ in spec]
        rows = [[row.get(field) for field, _, _ in spec] for row in report.get(table, ())]
        return export_table(headers, rows, path, format='csv', overwrite=overwrite)

    overview_rows, overview_widths = _overview_sheet_rows(report.get('overview', {}))
    daily_rows, daily_widths = _sheet_from_spec(STANDALONE_REPORT_TABLES['daily'], report.get('daily', ()))
    contract_rows, contract_widths = _sheet_from_spec(STANDALONE_REPORT_TABLES['by_contract'], report.get('by_contract', ()))
    trade_rows, trade_widths = _sheet_from_spec(STANDALONE_REPORT_TABLES['trades'], report.get('trades', ()))
    order_rows, order_widths = _sheet_from_spec(STANDALONE_REPORT_TABLES['orders'], report.get('orders', ()))
    workbook = tabular_workbook([
        ('账户概览', overview_rows, overview_widths),
        ('每日权益', daily_rows, daily_widths),
        ('按品种', contract_rows, contract_widths),
        ('成交明细', trade_rows, trade_widths),
        ('委托明细', order_rows, order_widths),
    ])
    return write_export_bytes(workbook, path, overwrite=overwrite)
