"""Shared projected order and fill columns, time formatting and display order."""

from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from online_trader.desktop.workbench_ui.formatting import BEIJING, display_value

OrderRow = Mapping[str, Any]

ORDER_HEADERS = ('报单号', '合约', '方向', '开平', '委托量', '未成交', '委托价', '状态', '报单时间', '消息')
TRADE_HEADERS = ('成交号', '合约', '方向', '开平', '手数', '成交价', '手续费', '成交时间')
POSITION_HEADERS = (
    '合约',
    '方向',
    '持仓量',
    '成交价',
    '止损价',
    '止盈价',
    '实时价格',
    '盈利价差',
    '持仓盈亏',
    '浮盈比例',
    '保证金',
    '手续费',
)


def native_time(value: int | str | None) -> str:
    if value is None or not str(value).isdecimal():
        return '—'
    try:
        return datetime.fromtimestamp(int(value) // 1_000_000_000, BEIJING).strftime('%H:%M:%S')
    except (OSError, OverflowError, ValueError):
        return '—'


def time_ns_for_sort(value: int | str | None) -> int:
    """Parse nanosecond timestamp for descending time sort; missing values sort last."""
    return int(value) if value is not None and str(value).isdecimal() else -1


def sorted_orders(orders: Iterable[OrderRow]) -> list[OrderRow]:
    """Sort orders newest-first by broker timestamp while preserving relative order on ties."""
    return sorted(orders, key=lambda item: time_ns_for_sort(item.get('source_time_ns')), reverse=True)


def sorted_trades(trades: Iterable[OrderRow]) -> list[OrderRow]:
    """Sort trades newest-first by broker timestamp while preserving relative order on ties."""
    return sorted(trades, key=lambda item: time_ns_for_sort(item.get('source_time_ns')), reverse=True)


def native_side(item: OrderRow) -> str | None:
    direction = item.get('direction')
    if direction not in {'LONG', 'SHORT'}:
        return {'BUY': '买', 'SELL': '卖'}.get(direction)
    return '买' if (item['direction'] == 'LONG') == (item['effect'] == 'OPEN') else '卖'


def order_cells(item: OrderRow) -> list[str]:
    offset = {'CLOSETODAY': '平今', 'CLOSE': '平仓', 'CLOSEYESTERDAY': '平昨', 'OPEN': '开仓'}
    state = {
        'FILLED': '全部成交',
        'CANCELLED': '已撤单',
        'REJECTED': '已拒绝',
        'NOT_SEEN': '等待回报',
        'ALIVE': '挂单',
        'ACKED': '已报',
        'WORKING': '挂单中',
        'PARTIALLY_FILLED': '部分成交',
        'FINISHED': '已结束',
    }
    native_offset = offset.get(item.get('native_offset'), '开仓' if item['effect'] == 'OPEN' else '平仓')
    status = state.get(item.get('broker_state'), item.get('broker_state'))
    if item.get('terminal_conflict'):
        status = '事实冲突（需人工核对）'
    elif isinstance(item.get('local_ttl_expiry'), dict) and not item['local_ttl_expiry'].get('superseded_by_native'):
        status = '本地超时已释放'
    elif item.get('send_state') in {'UNKNOWN', 'SEND_POSSIBLE'}:
        status = '待核对（勿重复手动下单）'
    elif item.get('send_state') == 'DEFINITELY_NOT_SENT' and item.get('broker_state') in {None, 'NOT_SEEN'}:
        status = '确认未发单'
    elif item.get('cancel_status') in {'UNKNOWN', 'SEND_POSSIBLE'} and status:
        status = f'{status}（撤单待核对）'
    quantity, filled = item.get('original_qty'), item.get('filled_qty')
    return [
        display_value(value)
        for value in (
            item.get('native_order_id'),
            item['contract_id'],
            native_side(item),
            native_offset,
            quantity,
            quantity - filled if quantity is not None and filled is not None else None,
            item.get('limit_price'),
            status,
            native_time(item.get('source_time_ns')),
            item.get('native_message'),
        )
    ]


def trade_cells(item: OrderRow) -> list[str]:
    return [
        display_value(value)
        for value in (
            item.get('native_trade_id') or item['trade_key'],
            item['contract_id'],
            native_side(item),
            '开仓' if item['effect'] == 'OPEN' else '平仓',
            item['quantity'],
            item['price'],
            item.get('commission'),
            native_time(item.get('source_time_ns')),
        )
    ]


def position_cells(item: OrderRow) -> list[str]:
    floating = item.get('floating_profit')
    margin = item.get('margin')
    ratio = (
        f'{Decimal(floating) / Decimal(margin):+.2%}'
        if floating is not None and margin is not None and Decimal(margin) > 0
        else None
    )
    return [
        display_value(value)
        for value in (
            item['contract_id'],
            '多' if item['direction'] == 'LONG' else '空',
            item['remaining_quantity'],
            item.get('entry_price'),
            item.get('stop_price'),
            item.get('take_profit_price'),
            item.get('last_price'),
            item.get('price_difference'),
            floating,
            ratio,
            margin,
            item.get('commission'),
        )
    ]
