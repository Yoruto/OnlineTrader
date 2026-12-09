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
from online_trader.gateway.native_days import ATTRIBUTION_CONFIRMED_OTHER_DAY, classify_trading_day_attribution
from online_trader.runtime.xlsx import tabular_workbook
from online_trader.runtime.account_cache import SCHEMA as HISTORY_SCHEMA
from online_trader.runtime.account_cache import _historical_trade_payload, _trade_commission_column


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
    'SYNCED': '官方结算单',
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


def _resolve_native_direction(direction, effect=None):
    if direction is None:
        return None
    upper = str(direction).upper()
    if upper in {'BUY', 'SELL'}:
        return upper
    if upper in {'LONG', 'SHORT'}:
        is_open = str(effect or '').upper() == 'OPEN'
        return 'BUY' if (upper == 'LONG') == is_open else 'SELL'
    return direction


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


def _confirmed_other_day(live_snapshot: Mapping, item: Mapping, snap_day: str) -> bool:
    """True only when the order timestamp is confirmed outside the snapshot trading day."""
    sessions = (live_snapshot.get('calendar_sessions') or {}).get(str(item.get('contract_id') or ''))
    if not sessions or item.get('source_time_ns') is None:
        return False
    attribution, _reason = classify_trading_day_attribution(
        None, str(item.get('contract_id') or ''), target_trading_day=snap_day,
        source_time_ns=item.get('source_time_ns'), session_windows=list(sessions),
    )
    return attribution == ATTRIBUTION_CONFIRMED_OTHER_DAY


def build_standalone_report(
    account_key: str,
    *,
    funds_records: Sequence[Mapping] = (),
    order_records: Sequence[Mapping] = (),
    trade_records: Sequence[Mapping] = (),
    coverage: Sequence[Mapping] = (),
    view: Mapping | None = None,
    live_snapshot: Mapping | None = None,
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
        if record.get('status') not in (None, 'OBSERVED', 'SYNCED', 'CURRENT_SESSION'):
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

    if (
        isinstance(live_snapshot, Mapping)
        and live_snapshot.get('account_key') in (None, account_key)
        and isinstance(live_snapshot.get('funds'), Mapping)
    ):
        snap_day = live_snapshot.get('trading_day')
        snap_funds = live_snapshot['funds']
        if _inside_range(snap_day, from_day, to_day) and snap_day not in funds_by_day and snap_funds.get('balance') is not None:
            funds_by_day[snap_day] = {
                'trading_day': snap_day,
                'observed_at_utc': live_snapshot.get('observed_at_utc') or datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
                'source': 'CURRENT_SESSION',
                **{key: snap_funds.get(key) for key in _FUND_KEYS},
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

    historical_trade_days = {row['trading_day'] for row in normalized_trades if row.get('trading_day')}
    live_trade_days: set[str] = set()
    if isinstance(live_snapshot, Mapping) and live_snapshot.get('account_key') in (None, account_key):
        snap_day = live_snapshot.get('trading_day')
        snap_observed = live_snapshot.get('observed_at_utc')
        for item in live_snapshot.get('trades') or ():
            if not isinstance(item, Mapping):
                continue
            day = item.get('trading_day') or snap_day
            if not _inside_range(day, from_day, to_day) or day in historical_trade_days:
                continue
            live_trade_days.add(day)
            source_ns = item.get('source_time_ns')
            raw_dir = _resolve_native_direction(item.get('direction'), item.get('effect'))
            normalized_trades.append({
                'trading_day': day,
                'trade_id': str(item.get('trade_id') or item.get('native_trade_id') or ''),
                'order_id': str(item.get('order_id') or item.get('native_order_id') or ''),
                'contract_id': str(item.get('contract_id') or ''),
                'side': _normalize_side(raw_dir),
                'offset': _normalize_offset(item.get('offset') or item.get('offset_kind') or item.get('effect')),
                'quantity': _decimal_str(_safe_decimal(item.get('quantity'))),
                'price': _decimal_str(_safe_decimal(item.get('price'))),
                'commission': _decimal_str(_safe_decimal(item.get('commission'))),
                'source_time_ns': str(source_ns) if source_ns is not None else None,
                'trade_time_bj': _format_beijing_ns(source_ns),
                'observed_at_utc': snap_observed,
                'observed_at_bj': _format_beijing_iso(snap_observed),
                'status': 'CURRENT_SESSION',
                'source_label': _source_label('CURRENT_SESSION'),
            })
    if isinstance(view, Mapping):
        view_day = (view.get('account_metrics') or {}).get('trading_day') if isinstance(view.get('account_metrics'), Mapping) else None
        for item in view.get('trades') or ():
            if not isinstance(item, Mapping):
                continue
            day = item.get('trading_day') or view_day
            if not _inside_range(day, from_day, to_day) or day in historical_trade_days or day in live_trade_days:
                continue
            source_ns = item.get('source_time_ns')
            raw_dir = _resolve_native_direction(item.get('direction'), item.get('effect'))
            trade_id = str(item.get('native_trade_id') or item.get('trade_id') or '')
            if not trade_id and isinstance(item.get('trade_key'), (list, tuple)) and len(item['trade_key']) >= 3:
                trade_id = str(item['trade_key'][2] or '')
            order_id = str(item.get('native_order_id') or item.get('order_id') or item.get('child_order_id') or '')
            normalized_trades.append({
                'trading_day': day,
                'trade_id': trade_id,
                'order_id': order_id,
                'contract_id': str(item.get('contract_id') or ''),
                'side': _normalize_side(raw_dir),
                'offset': _normalize_offset(item.get('offset') or item.get('offset_kind') or item.get('effect')),
                'quantity': _decimal_str(_safe_decimal(item.get('quantity'))),
                'price': _decimal_str(_safe_decimal(item.get('price'))),
                'commission': _decimal_str(_safe_decimal(item.get('commission'))),
                'source_time_ns': str(source_ns) if source_ns is not None else None,
                'trade_time_bj': _format_beijing_ns(source_ns),
                'observed_at_utc': item.get('observed_at_utc'),
                'observed_at_bj': _format_beijing_iso(item.get('observed_at_utc')),
                'status': 'CURRENT_SESSION',
                'source_label': _source_label('CURRENT_SESSION'),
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

    historical_order_days = {row['trading_day'] for row in normalized_orders if row.get('trading_day')}
    live_order_days: set[str] = set()
    if isinstance(live_snapshot, Mapping) and live_snapshot.get('account_key') in (None, account_key):
        snap_day = live_snapshot.get('trading_day')
        snap_observed = live_snapshot.get('observed_at_utc')
        for item in live_snapshot.get('orders') or ():
            if not isinstance(item, Mapping):
                continue
            day = item.get('trading_day')
            if not day:
                if snap_day and _confirmed_other_day(live_snapshot, item, snap_day):
                    continue
                day = snap_day
            if not _inside_range(day, from_day, to_day) or day in historical_order_days:
                continue
            live_order_days.add(day)
            qty = _safe_decimal(item.get('quantity'))
            rem = _safe_decimal(item.get('remaining'))
            filled = qty - rem if qty is not None and rem is not None and qty >= rem else None
            source_ns = item.get('source_time_ns')
            raw_dir = _resolve_native_direction(item.get('direction'), item.get('effect'))
            normalized_orders.append({
                'trading_day': day,
                'order_id': str(item.get('order_id') or item.get('native_order_id') or ''),
                'contract_id': str(item.get('contract_id') or ''),
                'side': _normalize_side(raw_dir),
                'offset': _normalize_offset(item.get('offset') or item.get('native_offset') or item.get('effect')),
                'quantity': _decimal_str(qty),
                'filled_qty': _decimal_str(filled),
                'remaining': _decimal_str(rem),
                'limit_price': _decimal_str(_safe_decimal(item.get('limit_price'))),
                'status': _normalize_order_status(item.get('status') or item.get('broker_state')),
                'source_time_ns': str(source_ns) if source_ns is not None else None,
                'order_time_bj': _format_beijing_ns(source_ns),
                'message': str(item.get('last_msg') or item.get('message') or item.get('native_message') or ''),
                'observed_at_utc': snap_observed,
                'observed_at_bj': _format_beijing_iso(snap_observed),
                'source_status': 'CURRENT_SESSION',
                'source_label': _source_label('CURRENT_SESSION'),
            })
    if isinstance(view, Mapping):
        view_day = (view.get('account_metrics') or {}).get('trading_day') if isinstance(view.get('account_metrics'), Mapping) else None
        for item in view.get('orders') or ():
            if not isinstance(item, Mapping):
                continue
            day = item.get('native_trading_day') or item.get('trading_day') or view_day
            if not _inside_range(day, from_day, to_day) or day in historical_order_days or day in live_order_days:
                continue
            qty = _safe_decimal(item.get('original_qty') if item.get('original_qty') is not None else item.get('quantity'))
            filled = _safe_decimal(item.get('filled_qty'))
            rem = _safe_decimal(item.get('potential_remaining'))
            if rem is None and qty is not None and filled is not None and qty >= filled:
                rem = qty - filled
            source_ns = item.get('source_time_ns')
            raw_dir = _resolve_native_direction(item.get('direction'), item.get('effect'))
            normalized_orders.append({
                'trading_day': day,
                'order_id': str(item.get('native_order_id') or item.get('order_id') or item.get('child_order_id') or ''),
                'contract_id': str(item.get('contract_id') or ''),
                'side': _normalize_side(raw_dir),
                'offset': _normalize_offset(item.get('native_offset') or item.get('offset') or item.get('effect')),
                'quantity': _decimal_str(qty),
                'filled_qty': _decimal_str(filled),
                'remaining': _decimal_str(rem),
                'limit_price': _decimal_str(_safe_decimal(item.get('limit_price'))),
                'status': _normalize_order_status(item.get('broker_state') or item.get('status')),
                'source_time_ns': str(source_ns) if source_ns is not None else None,
                'order_time_bj': _format_beijing_ns(source_ns),
                'message': str(item.get('native_message') or item.get('last_msg') or item.get('message') or ''),
                'observed_at_utc': item.get('observed_at_utc'),
                'observed_at_bj': _format_beijing_iso(item.get('observed_at_utc')),
                'source_status': 'CURRENT_SESSION',
                'source_label': _source_label('CURRENT_SESSION'),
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
        1 for item in filtered_coverage if item.get('status') in {'OBSERVED_PARTIAL', 'OBSERVED_INCOMPLETE', 'COMPLETE', 'PARTIAL'}
    )
    incomplete_days = sum(1 for item in filtered_coverage if item.get('status') in {'OBSERVED_INCOMPLETE', 'PARTIAL', 'FAILED'})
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
        1 for item in coverage if item.get('status') in {'OBSERVED_PARTIAL', 'OBSERVED_INCOMPLETE', 'COMPLETE', 'PARTIAL'}
    )
    incomplete_days = sum(1 for item in coverage if item.get('status') in {'OBSERVED_INCOMPLETE', 'PARTIAL', 'FAILED'})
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
    trades_map: dict[tuple, dict] = {}
    day_stats: dict[str, dict] = {}
    try:
        with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            scope = db.execute(
                'SELECT schema_version, account_key, environment, provider FROM broker_history_scope'
            ).fetchall()
            if len(scope) != 1 or scope[0]['schema_version'] != HISTORY_SCHEMA or scope[0]['account_key'] != account_key:
                raise TraderError('E_SCOPE', '账户历史缓存不属于当前所选账户')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            clauses: list[str] = []
            params: list[str] = []
            if from_day is not None:
                clauses.append('trading_day >= ?')
                params.append(from_day)
            if to_day is not None:
                clauses.append('trading_day <= ?')
                params.append(to_day)
            where_sql = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''

            if 'history_sync_status' in tables:
                for row in db.execute(
                    f'''SELECT trading_day,
                               COUNT(*) AS observations,
                               SUM(CASE WHEN status IN ('COMPLETE', 'COMPLETE_EMPTY') THEN 1 ELSE 0 END) AS complete_observations
                        FROM history_sync_status{where_sql}
                        GROUP BY trading_day''',
                    params,
                ):
                    day_stats[row['trading_day']] = {
                        'observations': int(row['observations'] or 0),
                        'complete': int(row['complete_observations'] or 0),
                    }

            if 'historical_funds' in tables:
                for row in db.execute(
                    f'SELECT trading_day, source_name, payload_json, observed_at_utc '
                    f'FROM historical_funds{where_sql} ORDER BY trading_day',
                    params,
                ):
                    funds_val = json.loads(row['payload_json']) if isinstance(row['payload_json'], str) else {}
                    day = row['trading_day']
                    funds_map[day] = {
                        'trading_day': day,
                        'gateway_identity': row['source_name'],
                        'observed_at_utc': row['observed_at_utc'],
                        'status': 'SYNCED',
                        'fact': funds_val if isinstance(funds_val, dict) else {},
                    }
                    day_stats.setdefault(day, {'observations': 1, 'complete': 1})

            if 'historical_trades' in tables:
                for row in db.execute(
                    'SELECT trading_day, contract_id, direction, offset, trade_id, source_name, payload_json, '
                    f'observed_at_utc, {_trade_commission_column(db)} AS stored_commission '
                    f'FROM historical_trades{where_sql} '
                    f'ORDER BY trading_day, contract_id, direction, offset, trade_id',
                    params,
                ):
                    trade_val = _historical_trade_payload(row)
                    day = row['trading_day']
                    key = (day, row['contract_id'], row['direction'], row['offset'], row['trade_id'])
                    trades_map[key] = {
                        'trading_day': day,
                        'gateway_identity': row['source_name'],
                        'record_id': f"{row['contract_id']}:{row['direction']}:{row['offset']}:{row['trade_id']}",
                        'observed_at_utc': row['observed_at_utc'],
                        'status': 'SYNCED',
                        'fact': trade_val,
                    }
                    day_stats.setdefault(day, {'observations': 1, 'complete': 1})
    except TraderError:
        raise
    except (sqlite3.Error, json.JSONDecodeError, ValueError, TypeError) as error:
        raise TraderError('E_STORAGE', '无法只读打开账户历史缓存 account-history.db') from error

    coverage = _build_cache_coverage(day_stats, from_day, to_day)
    return build_standalone_report(
        account_key,
        funds_records=list(funds_map.values()),
        order_records=[],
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
