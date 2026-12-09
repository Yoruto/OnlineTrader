"""Isolated read-only SimNow CTP settlement statement query worker and CFMMC parser.

Safety boundary (strict read-only historical query):
- Runs in a short-lived dedicated subprocess (``--ctp-settlement-worker``) so native
  CTP DLL hangs or crashes on teardown can never impact the Trading Owner.
- ONLY calls ``ReqAuthenticate``, ``ReqUserLogin``, and ``ReqQrySettlementInfo``.
- NEVER invokes order submission, cancellation, settlement confirmation, or any
  trading mutation API; never touches the temporary execution Journal or ControlServer.
- Credentials arrive strictly via stdin JSON and are never written to argv, environment,
  temp files, logs, stdout payloads, or error messages.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import importlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from online_trader.domain.values import decimal_text
from online_trader.errors import TraderError


SIMNOW_BROKER_ID = '9999'
SIMNOW_APP_ID = 'simnow_client_test'
SIMNOW_AUTH_CODE = '0000000000000000'
# Main SimNow trading-environment fronts only; 7x24 fronts (40001 / 10130) use a
# separate ledger and do not carry main-environment historical settlement statements.
SIMNOW_TRADE_FRONTS: tuple[str, ...] = (
    'tcp://182.254.243.31:30001',
    'tcp://182.254.243.31:30002',
    'tcp://182.254.243.31:30003',
    'tcp://180.168.146.187:10201',
    'tcp://180.168.146.187:10202',
)
_SETTLEMENT_PROTOCOL_VERSION = 'CTP_SETTLEMENT_WORKER/1'
_MAX_REQUEST_BYTES = 65_536
_CTP_QUERY_PACE_SECONDS = 1.15
_BEIJING = timezone(timedelta(hours=8))

_EXCHANGE_ALIASES: dict[str, str] = {
    'SHFE': 'SHFE',
    '上期所': 'SHFE',
    '上海期货交易所': 'SHFE',
    '上期': 'SHFE',
    'DCE': 'DCE',
    '大商所': 'DCE',
    '大连商品交易所': 'DCE',
    '大商': 'DCE',
    'CZCE': 'CZCE',
    '郑商所': 'CZCE',
    '郑州商品交易所': 'CZCE',
    '郑商': 'CZCE',
    'CFFEX': 'CFFEX',
    '中金所': 'CFFEX',
    '中国金融期货交易所': 'CFFEX',
    '中金': 'CFFEX',
    'INE': 'INE',
    '能源中心': 'INE',
    '上期能源': 'INE',
    '上海国际能源交易中心': 'INE',
    'GFEX': 'GFEX',
    '广期所': 'GFEX',
    '广州期货交易所': 'GFEX',
    '广期': 'GFEX',
}

_DATE_COMPACT_RE = re.compile(r'^(20\d{2})(\d{2})(\d{2})$')
_DATE_ISO_RE = re.compile(r'^(20\d{2})-(\d{2})-(\d{2})$')
_TIME_RE = re.compile(r'^(\d{1,2}):(\d{2}):(\d{2})$')
_KV_PAIR_RE = re.compile(
    r'([^\s:：][^:：]{0,48}?)\s*[:：]\s*([+-]?\d[\d,]*(?:\.\d+)?%?)'
)
_HEADER_CLIENT_RE = re.compile(r'(?:客户号|Client\s*ID)\s*[:：]\s*([A-Za-z0-9_.-]+)', re.IGNORECASE)
_HEADER_DATE_RE = re.compile(
    r'(?:交易日(?:期)?|结算日期?|\bSettlement\s+Date|(?P<generic>^\s*(?:日期(?:\s+Date)?|Date)))'
    r'\s*[:：]\s*(?P<day>20\d{2}-?\d{2}-?\d{2})(?!\d)', re.IGNORECASE,
)
_NON_SETTLEMENT_DATE_RE = re.compile(r'制表|打印|查询|\b(?:Creation|Print\w*|Query)\b', re.IGNORECASE)

_FUND_EXCLUDED_LABELS: tuple[str, ...] = (
    '货币质押',
    '质押',
    '行权',
    '交割',
    '期权',
    '基础保证金',
    'fxpledge',
    'pledge',
    'exercise',
    'delivery',
    'initialmargin',
)

_FUND_KEY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('pre_balance', ('期初结存', '上日结存', '上次结存', 'balance b/f', 'prev balance')),
    ('balance', ('客户权益', '期末结存', '当日结存', '动态权益', 'client equity', 'balance c/f')),
    ('available', ('可用资金', 'fund avail', 'available')),
    ('margin', ('保证金占用', 'margin occupied')),
    ('frozen_margin', ('冻结保证金', 'frozen margin')),
    ('close_profit', ('平仓盈亏', 'realized p/l', 'close profit')),
    ('position_profit', ('持仓盯市盈亏', '持仓盈亏', 'mtm p/l', 'position profit')),
    ('float_profit', ('浮动盈亏', 'float profit')),
    ('commission', ('手续费', 'commission')),
    ('risk_ratio', ('风险度', 'risk degree', 'risk ratio')),
    ('deposit_withdrawal', ('出入金', 'deposit/withdrawal')),
    ('deposit', ('入金', 'deposit')),
    ('withdraw', ('出金', 'withdrawal', 'withdraw')),
)

_FUNDS_OUTPUT_KEYS: tuple[str, ...] = (
    'balance',
    'pre_balance',
    'available',
    'margin',
    'frozen_margin',
    'close_profit',
    'position_profit',
    'float_profit',
    'commission',
    'risk_ratio',
    'deposit',
    'withdraw',
)


def probe_ctp_td_binding() -> tuple[bool, str | None]:
    """Resolve the module behind OpenCTP's exported trader API."""
    try:
        spec = importlib.util.find_spec('openctp_ctp.thosttraderapi')
    except (ImportError, ValueError, ModuleNotFoundError):
        spec = None
    if spec is not None:
        return True, spec.name
    return False, None


def resolve_ctp_settlement_worker_command(python_executable: str | None = None) -> list[str]:
    """Build the read-only CTP settlement worker command for source and frozen EXE builds."""
    if python_executable is not None:
        return [python_executable, '-X', 'utf8', '-m', 'online_trader.gateway.ctp_settlement']
    if getattr(sys, 'frozen', False):
        exe = Path(sys.executable).resolve()
        cli_candidate = exe.with_name('OnlineTraderCLI.exe')
        launcher = cli_candidate if cli_candidate.is_file() else exe
        return [str(launcher), '--ctp-settlement-worker']
    return [sys.executable, '-X', 'utf8', '-m', 'online_trader.gateway.ctp_settlement']


def _schedule_exit_watchdog(timeout_seconds: float = 0.5) -> threading.Timer:
    timer = threading.Timer(timeout_seconds, os._exit, args=(0,))
    timer.daemon = True
    timer.start()
    return timer


def _decode_ctp_bytes(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, bytes):
        for encoding in ('gb18030', 'utf-8'):
            try:
                return value.decode(encoding)
            except UnicodeDecodeError:
                continue
        return value.decode('gb18030', errors='replace')
    return str(value)


def _normalize_iso_day(raw: str) -> str | None:
    text = raw.strip()
    compact = _DATE_COMPACT_RE.match(text)
    if compact:
        candidate = f'{compact.group(1)}-{compact.group(2)}-{compact.group(3)}'
    elif _DATE_ISO_RE.match(text):
        candidate = text
    else:
        return None
    try:
        return date.fromisoformat(candidate).isoformat()
    except ValueError:
        return None


def _to_compact_day(iso_day: str) -> str:
    parsed = date.fromisoformat(iso_day)
    return parsed.strftime('%Y%m%d')


def _parse_decimal(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    cleaned = raw.strip().replace(',', '').replace(' ', '')
    if not cleaned or cleaned in {'-', '--', '—', 'N/A', 'nan', 'NaN'}:
        return None
    is_percent = cleaned.endswith('%')
    if is_percent:
        cleaned = cleaned[:-1].strip()
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    if is_percent:
        value = value / Decimal('100')
    return value


def _decimal_str(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return decimal_text(value)


def _parse_nonneg_int(raw: str | None) -> int | None:
    dec = _parse_decimal(raw)
    if dec is None or dec < 0:
        return None
    try:
        integer = int(dec)
    except (ValueError, OverflowError):
        return None
    return integer if Decimal(integer) == dec else None


def _normalize_exchange(raw: str | None) -> str | None:
    if not raw:
        return None
    token = raw.strip()
    if not token:
        return None
    upper = token.upper()
    if upper in _EXCHANGE_ALIASES:
        return _EXCHANGE_ALIASES[upper]
    return _EXCHANGE_ALIASES.get(token)


def _normalize_direction(raw: str | None) -> str | None:
    if not raw:
        return None
    token = raw.strip().upper()
    if token in {'买', '买入', 'B', 'BUY', 'LONG', '多'}:
        return 'BUY'
    if token in {'卖', '卖出', 'S', 'SELL', 'SHORT', '空'}:
        return 'SELL'
    return None


def _normalize_offset(raw: str | None) -> str | None:
    if not raw:
        return None
    token = raw.strip().upper().replace(' ', '')
    if token in {'开', '开仓', 'O', 'OPEN'}:
        return 'OPEN'
    if token in {'平今', '平今仓', 'CT', 'CLOSETODAY', 'CLOSE_TODAY'}:
        return 'CLOSETODAY'
    if token in {'平昨', '平昨仓', 'CY', 'CLOSEYESTERDAY', 'CLOSE_YESTERDAY'}:
        return 'CLOSEYESTERDAY'
    if token in {'平', '平仓', 'C', 'CLOSE', '强平', 'FORCECLOSE'}:
        return 'CLOSE'
    return None


def _build_contract_id(
    instrument: str,
    exchange: str | None,
    instrument_exchange_map: Mapping[str, str],
) -> str:
    code = instrument.strip()
    if '.' in code:
        prefix, bare = code.split('.', 1)
        norm_ex = _normalize_exchange(prefix) or prefix.strip().upper()
        return f'{norm_ex}.{bare.strip()}'
    norm_ex = _normalize_exchange(exchange) or instrument_exchange_map.get(code)
    if norm_ex is None:
        norm_ex = instrument_exchange_map.get(code.lower())
    return f'{norm_ex}.{code}' if norm_ex else code


def _trade_time_ns(action_day: str | None, time_text: str | None) -> str | None:
    if not action_day or not time_text:
        return None
    iso_day = _normalize_iso_day(action_day)
    if iso_day is None:
        return None
    match = _TIME_RE.match(time_text.strip())
    if not match:
        return None
    hour, minute, second = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    dt = datetime.fromisoformat(iso_day).replace(
        hour=hour, minute=minute, second=second, tzinfo=_BEIJING
    )
    return str(int(dt.timestamp() * 1_000_000_000))


def _detect_section(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith('|') or set(stripped) <= {'-', '=', ' '}:
        return None
    lower = stripped.casefold()
    if '资金状况' in stripped or 'account summary' in lower:
        return 'FUNDS'
    if '成交记录' in stripped or 'transaction record' in lower:
        return 'TRADES'
    if '持仓明细' in stripped or 'positions detail' in lower:
        return 'POSITIONS_DETAIL'
    if '持仓汇总' in stripped:
        return 'POSITIONS_SUMMARY'
    if _KV_PAIR_RE.search(stripped):
        return None
    if re.search(r'\bpositions\b', lower):
        return 'POSITIONS_SUMMARY'
    if (
        '平仓明细' in stripped
        or 'close detail' in lower
        or '出入金明细' in stripped
        or 'deposit/withdrawal' in lower
        or '交割' in stripped
        or '期权' in stripped
    ):
        return 'OTHER'
    return None


def _parse_pipe_row(line: str) -> list[str] | None:
    stripped = line.strip()
    if not stripped.startswith('|') or not stripped.endswith('|'):
        return None
    cells = [cell.strip() for cell in stripped.strip('|').split('|')]
    if not cells or all(not c for c in cells):
        return None
    return cells


def _is_summary_row(cells: Sequence[str]) -> bool:
    for cell in cells[:3]:
        token = cell.strip().casefold()
        if token.startswith('合计') or token.startswith('total') or token.startswith('共'):
            return True
    return False


def _match_fund_field(label: str) -> str | None:
    compact = re.sub(r'\s+', '', label)
    compact_lower = compact.casefold()
    if any(excluded in compact_lower for excluded in _FUND_EXCLUDED_LABELS):
        return None
    lower = ' '.join(label.split()).casefold()
    for field_name, patterns in _FUND_KEY_RULES:
        for pattern in patterns:
            if pattern.isascii():
                if pattern in lower:
                    return field_name
            elif pattern in compact:
                return field_name
    return None


def _parse_funds_lines(lines: Sequence[str], trading_day: str) -> dict[str, Any] | None:
    values: dict[str, str | None] = {key: None for key in _FUNDS_OUTPUT_KEYS}
    found_any = False
    has_explicit_deposit = False
    has_explicit_withdraw = False
    deposit_withdrawal_net: Decimal | None = None
    priority_balance_seen = False

    for line in lines:
        for raw_label, raw_value in _KV_PAIR_RE.findall(line):
            field = _match_fund_field(raw_label)
            if field is None:
                continue
            dec = _parse_decimal(raw_value)
            if dec is None:
                continue
            if field == 'deposit_withdrawal':
                deposit_withdrawal_net = dec
                found_any = True
                continue
            if field == 'balance':
                compact_label = re.sub(r'\s+', '', raw_label)
                is_equity = '客户权益' in compact_label or 'client equity' in raw_label.casefold()
                if priority_balance_seen and not is_equity:
                    continue
                if is_equity:
                    priority_balance_seen = True
                values['balance'] = _decimal_str(dec)
                found_any = True
                continue
            if field == 'deposit':
                has_explicit_deposit = True
            elif field == 'withdraw':
                has_explicit_withdraw = True
            if values.get(field) is None:
                values[field] = _decimal_str(dec)
                found_any = True

    if deposit_withdrawal_net is not None:
        if not has_explicit_deposit:
            values['deposit'] = _decimal_str(deposit_withdrawal_net if deposit_withdrawal_net > 0 else Decimal('0'))
        if not has_explicit_withdraw:
            values['withdraw'] = _decimal_str(-deposit_withdrawal_net if deposit_withdrawal_net < 0 else Decimal('0'))

    if not found_any or not any(values[k] is not None for k in ('balance', 'pre_balance', 'available', 'margin')):
        return None
    return {'trading_day': trading_day, **values}


def _extract_table_rows(lines: Sequence[str]) -> tuple[list[str], list[list[str]]]:
    """Parse a pipe-delimited CFMMC table with 1 or 2 header lines into ``(headers, data_rows)``."""
    headers: list[str] = []
    data_rows: list[list[str]] = []
    seen_header_divider = False
    saw_any_header_row = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if set(stripped) <= {'-', '=', ' ', '+'}:
            if saw_any_header_row:
                seen_header_divider = True
            continue
        cells = _parse_pipe_row(stripped)
        if cells is None:
            continue
        if not seen_header_divider:
            saw_any_header_row = True
            if not headers:
                headers = list(cells)
            else:
                # Merge bilingual 2-row headers column by column.
                width = max(len(headers), len(cells))
                headers = [
                    f'{headers[i] if i < len(headers) else ""} {cells[i] if i < len(cells) else ""}'.strip()
                    for i in range(width)
                ]
            continue
        if _is_summary_row(cells):
            continue
        data_rows.append(cells)
    return headers, data_rows


def _find_column(headers: Sequence[str], keywords: Sequence[str]) -> int | None:
    for idx, header in enumerate(headers):
        compact = re.sub(r'\s+', '', header)
        lower = ' '.join(header.split()).casefold()
        for keyword in keywords:
            if keyword.isascii():
                if keyword in lower:
                    return idx
            elif keyword in compact:
                return idx
    return None


def _cell(row: Sequence[str], index: int | None) -> str:
    if index is None or index < 0 or index >= len(row):
        return ''
    return row[index].strip()


def _extract_header_trading_day(header_lines: Sequence[str]) -> str | None:
    """Extract the statement's trading day from header lines, ignoring Creation Date / 制表时间."""
    fallback = None
    for raw_line in header_lines:
        if _NON_SETTLEMENT_DATE_RE.search(raw_line):
            continue
        match = _HEADER_DATE_RE.search(raw_line)
        if match:
            parsed = _normalize_iso_day(match.group('day'))
            if parsed is not None:
                if match.group('generic'):
                    fallback = fallback or parsed
                else:
                    return parsed
    return fallback


def parse_ctp_settlement_statement(
    text: str,
    *,
    expected_day: str,
    expected_user_id: str | None = None,
    known_contracts: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Parse one CFMMC / CTP settlement statement text into canonical account-history records.

    Trade commission is a float or None. Other decimal values use canonical text.
    """
    trading_day = _normalize_iso_day(expected_day)
    if trading_day is None:
        raise TraderError('E_HISTORY_DATE', f'无效的结算单交易日：{expected_day}')

    instrument_exchange_map: dict[str, str] = {}
    for cid in known_contracts or ():
        if isinstance(cid, str) and '.' in cid:
            ex, bare = cid.split('.', 1)
            norm_ex = _normalize_exchange(ex)
            if norm_ex and bare.strip():
                instrument_exchange_map[bare.strip()] = norm_ex
                instrument_exchange_map[bare.strip().lower()] = norm_ex

    if not text or not text.strip():
        return {
            'trading_day': trading_day,
            'statement_day': None,
            'client_id': None,
            'funds': None,
            'positions': [],
            'trades': [],
        }

    header_lines: list[str] = []
    sections: dict[str, list[str]] = {
        'FUNDS': [],
        'TRADES': [],
        'POSITIONS_SUMMARY': [],
        'POSITIONS_DETAIL': [],
    }
    current_section: str | None = None
    for raw_line in text.splitlines():
        detected = _detect_section(raw_line)
        if detected is not None:
            current_section = detected
            continue
        if current_section is None:
            header_lines.append(raw_line)
        elif current_section in sections:
            sections[current_section].append(raw_line)

    header_blob = '\n'.join(header_lines)
    client_match = _HEADER_CLIENT_RE.search(header_blob)
    client_id = client_match.group(1).strip() if client_match else None
    if expected_user_id and client_id and client_id != expected_user_id.strip():
        raise TraderError(
            'E_SCOPE',
            f'CTP 结算单客户号（{client_id}）与当前登录账号不一致，已拒绝写入缓存。',
        )

    parsed_header_day = _extract_header_trading_day(header_lines)
    if parsed_header_day != trading_day:
        # Brokers such as SimNow may return the latest prior statement when the requested
        # trading day has no statement; never attribute another day's rows to expected_day.
        return {
            'trading_day': trading_day,
            'statement_day': parsed_header_day,
            'client_id': client_id,
            'funds': None,
            'positions': [],
            'trades': [],
        }

    # 1. Pre-scan exchange mappings from trades and position details so summary rows resolve full contract_ids.
    trade_headers, trade_rows = _extract_table_rows(sections['TRADES'])
    detail_headers, detail_rows = _extract_table_rows(sections['POSITIONS_DETAIL'])
    summary_headers, summary_rows = _extract_table_rows(sections['POSITIONS_SUMMARY'])

    for tbl_headers, tbl_rows in ((trade_headers, trade_rows), (detail_headers, detail_rows), (summary_headers, summary_rows)):
        ex_col = _find_column(tbl_headers, ('交易所', 'exchange'))
        inst_col = _find_column(tbl_headers, ('合约', 'instrument'))
        if ex_col is None or inst_col is None:
            continue
        for row in tbl_rows:
            norm_ex = _normalize_exchange(_cell(row, ex_col))
            inst = _cell(row, inst_col)
            if norm_ex and inst and '.' not in inst:
                instrument_exchange_map.setdefault(inst, norm_ex)
                instrument_exchange_map.setdefault(inst.lower(), norm_ex)

    # 2. Funds
    funds = _parse_funds_lines(sections['FUNDS'], trading_day)

    # 3. Trades
    trades: list[dict[str, Any]] = []
    if trade_headers and trade_rows:
        t_date_col = _find_column(trade_headers, ('成交日期', '日期', 'date'))
        t_time_col = _find_column(trade_headers, ('成交时间', '时间', 'time'))
        t_ex_col = _find_column(trade_headers, ('交易所', 'exchange'))
        t_inst_col = _find_column(trade_headers, ('合约', 'instrument'))
        t_dir_col = _find_column(trade_headers, ('买/卖', '买卖', '方向', 'b/s', 'direction'))
        t_price_col = _find_column(trade_headers, ('成交价', '价格', 'price'))
        t_qty_col = _find_column(trade_headers, ('手数', '数量', 'lots', 'volume'))
        t_offset_col = _find_column(trade_headers, ('开/平', '开平', 'o/c', 'offset'))
        t_fee_col = _find_column(trade_headers, ('手续费', 'commission', 'fee'))
        t_id_col = _find_column(trade_headers, ('成交序号', '成交编号', 'trans.no', 'trade id', 'trade_id'))
        t_order_col = _find_column(trade_headers, ('委托号', '报单编号', 'order'))

        for row_idx, row in enumerate(trade_rows, start=1):
            inst = _cell(row, t_inst_col)
            if not inst:
                continue
            direction = _normalize_direction(_cell(row, t_dir_col))
            offset = _normalize_offset(_cell(row, t_offset_col))
            quantity = _parse_nonneg_int(_cell(row, t_qty_col))
            price = _decimal_str(_parse_decimal(_cell(row, t_price_col)))
            fee = _parse_decimal(_cell(row, t_fee_col))
            commission = float(fee) if fee is not None else None
            if commission is not None and not math.isfinite(commission):
                commission = None
            if direction is None or quantity is None or quantity <= 0 or price is None:
                continue
            contract_id = _build_contract_id(inst, _cell(row, t_ex_col), instrument_exchange_map)
            raw_tid = _cell(row, t_id_col)
            trade_id = raw_tid if raw_tid else f'ctp-{trading_day}-{row_idx}'
            raw_oid = _cell(row, t_order_col) or None
            action_day = _cell(row, t_date_col) or None
            source_time_ns = _trade_time_ns(action_day, _cell(row, t_time_col))
            trades.append({
                'trading_day': trading_day,
                'trade_id': trade_id,
                'order_id': raw_oid,
                'contract_id': contract_id,
                'direction': direction,
                'offset': offset or 'OPEN',
                'quantity': quantity,
                'price': price,
                'commission': commission,
                'source_time_ns': source_time_ns,
            })

    # 4. Positions (prefer Positions Summary, fall back to aggregating Positions Detail)
    pos_totals: dict[str, dict[str, int]] = {}
    if summary_headers and summary_rows:
        p_ex_col = _find_column(summary_headers, ('交易所', 'exchange'))
        p_inst_col = _find_column(summary_headers, ('合约', 'instrument'))
        p_long_col = _find_column(summary_headers, ('买持', '多头持仓', 'long pos', 'long'))
        p_short_col = _find_column(summary_headers, ('卖持', '空头持仓', 'short pos', 'short'))
        for row in summary_rows:
            inst = _cell(row, p_inst_col)
            if not inst:
                continue
            long_qty = _parse_nonneg_int(_cell(row, p_long_col)) or 0
            short_qty = _parse_nonneg_int(_cell(row, p_short_col)) or 0
            if long_qty == 0 and short_qty == 0:
                continue
            contract_id = _build_contract_id(inst, _cell(row, p_ex_col), instrument_exchange_map)
            slot = pos_totals.setdefault(contract_id, {'long': 0, 'short': 0})
            slot['long'] += long_qty
            slot['short'] += short_qty
    elif detail_headers and detail_rows:
        d_ex_col = _find_column(detail_headers, ('交易所', 'exchange'))
        d_inst_col = _find_column(detail_headers, ('合约', 'instrument'))
        d_dir_col = _find_column(detail_headers, ('买/卖', '买卖', '方向', 'b/s', 'direction'))
        d_qty_col = _find_column(detail_headers, ('手数', '持仓量', 'lots', 'volume'))
        d_long_col = _find_column(detail_headers, ('买持', 'long pos'))
        d_short_col = _find_column(detail_headers, ('卖持', 'short pos'))
        for row in detail_rows:
            inst = _cell(row, d_inst_col)
            if not inst:
                continue
            contract_id = _build_contract_id(inst, _cell(row, d_ex_col), instrument_exchange_map)
            if d_long_col is not None or d_short_col is not None:
                long_qty = _parse_nonneg_int(_cell(row, d_long_col)) or 0
                short_qty = _parse_nonneg_int(_cell(row, d_short_col)) or 0
                if long_qty or short_qty:
                    slot = pos_totals.setdefault(contract_id, {'long': 0, 'short': 0})
                    slot['long'] += long_qty
                    slot['short'] += short_qty
                continue
            direction = _normalize_direction(_cell(row, d_dir_col))
            qty = _parse_nonneg_int(_cell(row, d_qty_col)) or 0
            if direction is None or qty <= 0:
                continue
            slot = pos_totals.setdefault(contract_id, {'long': 0, 'short': 0})
            if direction == 'BUY':
                slot['long'] += qty
            else:
                slot['short'] += qty

    positions = [
        {
            'trading_day': trading_day,
            'contract_id': cid,
            'long': counts['long'],
            'short': counts['short'],
        }
        for cid, counts in sorted(pos_totals.items())
        if counts['long'] > 0 or counts['short'] > 0
    ]

    return {
        'trading_day': trading_day,
        'statement_day': parsed_header_day,
        'client_id': client_id,
        'funds': funds,
        'positions': positions,
        'trades': trades,
    }


def _query_one_front(
    tdapi: Any,
    *,
    front_url: str,
    broker_id: str,
    user_id: str,
    password: str,
    app_id: str,
    auth_code: str,
    trading_days: Sequence[str],
    connect_timeout_seconds: float,
    query_timeout_seconds: float,
) -> dict[str, Any]:
    """Connect to one CTP front in strictly read-only mode and query settlement statements."""

    class _ReadOnlySettlementSpi(tdapi.CThostFtdcTraderSpi):
        def __init__(self) -> None:
            super().__init__()
            self.connected = threading.Event()
            self.authenticated = threading.Event()
            self.logged_in = threading.Event()
            self.query_done = threading.Event()
            self.auth_error: str | None = None
            self.login_error: str | None = None
            self.query_error: str | None = None
            self.disconnect_reason: int | None = None
            self.chunks: list[tuple[int, str]] = []
            self._lock = threading.Lock()

        def reset_query(self) -> None:
            with self._lock:
                self.chunks = []
                self.query_error = None
            self.query_done.clear()

        def OnFrontConnected(self) -> None:  # noqa: N802
            self.connected.set()

        def OnFrontDisconnected(self, nReason: int) -> None:  # noqa: N802, N803
            self.disconnect_reason = int(nReason)

        def OnRspAuthenticate(  # noqa: N802
            self,
            pRspAuthenticateField: Any,  # noqa: N803
            pRspInfo: Any,  # noqa: N803
            nRequestID: int,  # noqa: N803
            bIsLast: bool,  # noqa: N803
        ) -> None:
            err_id = getattr(pRspInfo, 'ErrorID', 0) if pRspInfo is not None else 0
            if err_id:
                msg = _decode_ctp_bytes(getattr(pRspInfo, 'ErrorMsg', '')).strip()
                self.auth_error = f'CTP_AUTH_ERROR({err_id}): {msg}'
            self.authenticated.set()

        def OnRspUserLogin(  # noqa: N802
            self,
            pRspUserLogin: Any,  # noqa: N803
            pRspInfo: Any,  # noqa: N803
            nRequestID: int,  # noqa: N803
            bIsLast: bool,  # noqa: N803
        ) -> None:
            err_id = getattr(pRspInfo, 'ErrorID', 0) if pRspInfo is not None else 0
            if err_id:
                msg = _decode_ctp_bytes(getattr(pRspInfo, 'ErrorMsg', '')).strip()
                self.login_error = f'CTP_LOGIN_ERROR({err_id}): {msg}'
            self.logged_in.set()

        def OnRspQrySettlementInfo(  # noqa: N802
            self,
            pSettlementInfo: Any,  # noqa: N803
            pRspInfo: Any,  # noqa: N803
            nRequestID: int,  # noqa: N803
            bIsLast: bool,  # noqa: N803
        ) -> None:
            err_id = getattr(pRspInfo, 'ErrorID', 0) if pRspInfo is not None else 0
            with self._lock:
                if err_id:
                    msg = _decode_ctp_bytes(getattr(pRspInfo, 'ErrorMsg', '')).strip()
                    self.query_error = f'CTP_QRY_SETTLEMENT_ERROR({err_id}): {msg}'
                if pSettlementInfo is not None:
                    seq_no = int(getattr(pSettlementInfo, 'SequenceNo', 0) or 0)
                    content = _decode_ctp_bytes(getattr(pSettlementInfo, 'Content', b''))
                    if content:
                        self.chunks.append((seq_no, content))
            if bIsLast:
                self.query_done.set()

    with tempfile.TemporaryDirectory(prefix='ot-ctp-settle-') as flow_dir:
        flow_prefix = str(Path(flow_dir) / 'flow') + os.sep
        Path(flow_prefix).mkdir(parents=True, exist_ok=True)
        api = tdapi.CThostFtdcTraderApi.CreateFtdcTraderApi(flow_prefix)
        spi = _ReadOnlySettlementSpi()
        api.RegisterSpi(spi)
        api.RegisterFront(front_url)
        api.Init()
        try:
            if not spi.connected.wait(timeout=connect_timeout_seconds):
                return {'ok': False, 'stage': 'CONNECT', 'error': f'连接 SimNow 前置超时（{front_url}）'}

            req_id = 1
            auth_req = tdapi.CThostFtdcReqAuthenticateField()
            auth_req.BrokerID = broker_id
            auth_req.UserID = user_id
            auth_req.AppID = app_id
            auth_req.AuthCode = auth_code
            auth_req.UserProductInfo = 'OnlineTrad'
            ret = int(api.ReqAuthenticate(auth_req, req_id))
            if ret != 0:
                return {'ok': False, 'stage': 'AUTH', 'error': f'CTP ReqAuthenticate 返回错误码 {ret}'}
            if not spi.authenticated.wait(timeout=connect_timeout_seconds):
                return {'ok': False, 'stage': 'AUTH', 'error': 'SimNow 穿透式认证超时'}
            if spi.auth_error:
                return {'ok': False, 'stage': 'AUTH', 'error': spi.auth_error}

            req_id += 1
            login_req = tdapi.CThostFtdcReqUserLoginField()
            login_req.BrokerID = broker_id
            login_req.UserID = user_id
            login_req.Password = password
            login_req.UserProductInfo = 'OnlineTrad'
            ret = int(api.ReqUserLogin(login_req, req_id))
            if ret != 0:
                return {'ok': False, 'stage': 'LOGIN', 'error': f'CTP ReqUserLogin 返回错误码 {ret}'}
            if not spi.logged_in.wait(timeout=connect_timeout_seconds):
                return {'ok': False, 'stage': 'LOGIN', 'error': 'SimNow 只读登录超时'}
            if spi.login_error:
                return {'ok': False, 'stage': 'LOGIN', 'error': spi.login_error}

            raw_statements: dict[str, str] = {}
            day_errors: dict[str, str] = {}
            last_query_mono = 0.0

            for iso_day in trading_days:
                now_mono = time.monotonic()
                if last_query_mono > 0.0:
                    remaining_pace = _CTP_QUERY_PACE_SECONDS - (now_mono - last_query_mono)
                    if remaining_pace > 0.0:
                        time.sleep(remaining_pace)
                spi.reset_query()
                req_id += 1
                qry = tdapi.CThostFtdcQrySettlementInfoField()
                qry.BrokerID = broker_id
                qry.InvestorID = user_id
                qry.TradingDay = _to_compact_day(iso_day)
                qry.AccountID = user_id
                qry.CurrencyID = 'CNY'
                last_query_mono = time.monotonic()
                ret = int(api.ReqQrySettlementInfo(qry, req_id))
                if ret != 0:
                    day_errors[iso_day] = f'CTP ReqQrySettlementInfo 返回错误码 {ret}'
                    continue
                if not spi.query_done.wait(timeout=query_timeout_seconds):
                    day_errors[iso_day] = f'查询 {iso_day} 结算单超时'
                    continue
                if spi.query_error:
                    day_errors[iso_day] = spi.query_error
                    continue
                ordered = [text for _, text in sorted(spi.chunks, key=lambda item: item[0])]
                raw_statements[iso_day] = ''.join(ordered)

            return {
                'ok': True,
                'front_url': front_url,
                'statements': raw_statements,
                'day_errors': day_errors,
            }
        finally:
            try:
                api.RegisterSpi(None)
                api.Release()
            except Exception:
                # Native DLL teardown in the isolated child process is also guarded by
                # _schedule_exit_watchdog in worker_main().
                pass


def query_simnow_settlements_inprocess(
    *,
    user_id: str,
    password: str,
    trading_days: Sequence[str],
    broker_id: str = SIMNOW_BROKER_ID,
    app_id: str = SIMNOW_APP_ID,
    auth_code: str = SIMNOW_AUTH_CODE,
    fronts: Sequence[str] = SIMNOW_TRADE_FRONTS,
    known_contracts: Sequence[str] | None = None,
    connect_timeout_seconds: float = 8.0,
    query_timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Query and parse SimNow CTP settlement statements for ``trading_days`` (strictly read-only)."""
    normalized_days: list[str] = []
    for raw_day in trading_days:
        iso = _normalize_iso_day(str(raw_day))
        if iso is not None and iso not in normalized_days:
            normalized_days.append(iso)
    if not normalized_days:
        return {
            'protocol': _SETTLEMENT_PROTOCOL_VERSION,
            'ok': True,
            'front_url': None,
            'days': {},
            'day_errors': {},
            'error': None,
            'error_code': None,
        }

    _, module_name = probe_ctp_td_binding()
    if module_name is None:
        return {
            'protocol': _SETTLEMENT_PROTOCOL_VERSION,
            'ok': False,
            'front_url': None,
            'days': {},
            'day_errors': {},
            'error': '未安装 openctp_ctp.tdapi，无法查询 SimNow CTP 结算单。',
            'error_code': 'E_DEPENDENCY',
        }

    tdapi = importlib.import_module(module_name)
    last_error = '无可用的 SimNow 交易前置地址'
    last_stage = 'CONNECT'
    for front_url in fronts:
        outcome = _query_one_front(
            tdapi,
            front_url=str(front_url),
            broker_id=broker_id,
            user_id=user_id,
            password=password,
            app_id=app_id,
            auth_code=auth_code,
            trading_days=normalized_days,
            connect_timeout_seconds=connect_timeout_seconds,
            query_timeout_seconds=query_timeout_seconds,
        )
        if not outcome.get('ok'):
            last_error = str(outcome.get('error') or last_error)
            last_stage = str(outcome.get('stage') or 'CONNECT')
            # Stop immediately on credential/auth failures rather than hammering every front.
            if last_stage in {'AUTH', 'LOGIN'} and '超时' not in last_error:
                break
            continue

        parsed_days: dict[str, dict[str, Any]] = {}
        day_errors: dict[str, str] = dict(outcome.get('day_errors') or {})
        for iso_day, statement_text in (outcome.get('statements') or {}).items():
            try:
                parsed_days[iso_day] = parse_ctp_settlement_statement(
                    statement_text,
                    expected_day=iso_day,
                    expected_user_id=user_id,
                    known_contracts=known_contracts,
                )
            except TraderError as error:
                day_errors[iso_day] = f'{error.code}: {error}'
        return {
            'protocol': _SETTLEMENT_PROTOCOL_VERSION,
            'ok': True,
            'front_url': outcome.get('front_url'),
            'days': parsed_days,
            'day_errors': day_errors,
            'error': None,
            'error_code': None,
        }

    error_code = 'E_CREDENTIALS' if last_stage in {'AUTH', 'LOGIN'} else 'E_GATEWAY_CONNECT'
    return {
        'protocol': _SETTLEMENT_PROTOCOL_VERSION,
        'ok': False,
        'front_url': None,
        'days': {},
        'day_errors': {},
        'error': last_error,
        'error_code': error_code,
    }


def fetch_simnow_settlements_subprocess(
    *,
    user_id: str,
    password: str,
    trading_days: Sequence[str],
    broker_id: str = SIMNOW_BROKER_ID,
    app_id: str = SIMNOW_APP_ID,
    auth_code: str = SIMNOW_AUTH_CODE,
    fronts: Sequence[str] = SIMNOW_TRADE_FRONTS,
    known_contracts: Sequence[str] | None = None,
    timeout_seconds: float | None = None,
    python_executable: str | None = None,
    worker_command_override: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run ``query_simnow_settlements_inprocess`` inside an isolated read-only subprocess."""
    days_list = [str(day) for day in trading_days]
    if timeout_seconds is None:
        timeout_seconds = max(30.0, 20.0 + len(days_list) * 3.0)

    cmd = (
        list(worker_command_override)
        if worker_command_override is not None
        else resolve_ctp_settlement_worker_command(python_executable)
    )
    payload = {
        'protocol': _SETTLEMENT_PROTOCOL_VERSION,
        'user_id': user_id,
        'password': password,
        'trading_days': days_list,
        'broker_id': broker_id,
        'app_id': app_id,
        'auth_code': auth_code,
        'fronts': [str(front) for front in fronts],
        'known_contracts': [str(c) for c in (known_contracts or ())],
    }
    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    try:
        completed = subprocess.run(
            cmd,
            input=json.dumps(payload, separators=(',', ':')),
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=timeout_seconds,
            creationflags=creationflags,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            'protocol': _SETTLEMENT_PROTOCOL_VERSION,
            'ok': False,
            'front_url': None,
            'days': {},
            'day_errors': {},
            'error': 'SimNow CTP 结算单子进程查询超时。',
            'error_code': 'E_TIMEOUT',
        }
    except OSError as error:
        return {
            'protocol': _SETTLEMENT_PROTOCOL_VERSION,
            'ok': False,
            'front_url': None,
            'days': {},
            'day_errors': {},
            'error': f'无法启动 CTP 结算单查询子进程：{type(error).__name__}',
            'error_code': 'E_SUBPROCESS',
        }

    stdout = (completed.stdout or '').strip()
    if not stdout:
        return {
            'protocol': _SETTLEMENT_PROTOCOL_VERSION,
            'ok': False,
            'front_url': None,
            'days': {},
            'day_errors': {},
            'error': f'CTP 结算单查询子进程未返回数据（exit={completed.returncode}）。',
            'error_code': 'E_SUBPROCESS',
        }
    last_line = stdout.splitlines()[-1]
    try:
        decoded = json.loads(last_line)
    except json.JSONDecodeError:
        return {
            'protocol': _SETTLEMENT_PROTOCOL_VERSION,
            'ok': False,
            'front_url': None,
            'days': {},
            'day_errors': {},
            'error': 'CTP 结算单查询子进程返回了无效 JSON。',
            'error_code': 'E_SCHEMA',
        }
    if not isinstance(decoded, dict):
        return {
            'protocol': _SETTLEMENT_PROTOCOL_VERSION,
            'ok': False,
            'front_url': None,
            'days': {},
            'day_errors': {},
            'error': 'CTP 结算单查询子进程返回格式异常。',
            'error_code': 'E_SCHEMA',
        }
    return decoded


def worker_main() -> int:
    """Isolated subprocess entrypoint: read one stdin JSON request, print one stdout JSON response."""
    watchdog: threading.Timer | None = None
    try:
        raw = sys.stdin.read(_MAX_REQUEST_BYTES + 1)
        if not raw or len(raw) > _MAX_REQUEST_BYTES:
            result: dict[str, Any] = {
                'protocol': _SETTLEMENT_PROTOCOL_VERSION,
                'ok': False,
                'front_url': None,
                'days': {},
                'day_errors': {},
                'error': '结算单查询请求为空或超出大小限制。',
                'error_code': 'E_SCHEMA',
            }
        else:
            request = json.loads(raw)
            if not isinstance(request, dict) or request.get('protocol') != _SETTLEMENT_PROTOCOL_VERSION:
                result = {
                    'protocol': _SETTLEMENT_PROTOCOL_VERSION,
                    'ok': False,
                    'front_url': None,
                    'days': {},
                    'day_errors': {},
                    'error': '不支持的结算单查询协议版本。',
                    'error_code': 'E_SCHEMA',
                }
            else:
                result = query_simnow_settlements_inprocess(
                    user_id=str(request.get('user_id') or ''),
                    password=str(request.get('password') or ''),
                    trading_days=list(request.get('trading_days') or ()),
                    broker_id=str(request.get('broker_id') or SIMNOW_BROKER_ID),
                    app_id=str(request.get('app_id') or SIMNOW_APP_ID),
                    auth_code=str(request.get('auth_code') or SIMNOW_AUTH_CODE),
                    fronts=tuple(request.get('fronts') or SIMNOW_TRADE_FRONTS),
                    known_contracts=tuple(request.get('known_contracts') or ()),
                )
        sys.stdout.write(json.dumps(result, separators=(',', ':')) + '\n')
        sys.stdout.flush()
        watchdog = _schedule_exit_watchdog(0.5)
        return 0
    except Exception as error:
        failure = {
            'protocol': _SETTLEMENT_PROTOCOL_VERSION,
            'ok': False,
            'front_url': None,
            'days': {},
            'day_errors': {},
            'error': f'结算单查询子进程异常：{type(error).__name__}',
            'error_code': getattr(error, 'code', 'E_SUBPROCESS'),
        }
        try:
            sys.stdout.write(json.dumps(failure, separators=(',', ':')) + '\n')
            sys.stdout.flush()
        except OSError:
            pass
        watchdog = _schedule_exit_watchdog(0.5)
        return 1
    finally:
        if watchdog is not None:
            # Leave watchdog armed so hung CTP C++ background threads cannot block process exit.
            pass


if __name__ == '__main__':
    raise SystemExit(worker_main())
