"""Strategy position groups and pending-status row builders."""

from collections.abc import Mapping, Sequence
from decimal import Decimal

from online_trader.desktop.workbench_ui.account_settings import yuan
from online_trader.desktop.workbench_ui.formatting import display_value
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord
from online_trader.desktop.workbench_ui.reasons import CLOCK_PROTECTION_REASONS

PositionKey = tuple[str, str]
PositionRow = tuple[str, str, str, str, str, str, str]


def position_rows(
    view: ProjectionRecord | None,
    cycles: Sequence[ProjectionRecord],
    *,
    available: bool,
    stale: bool,
    fallback_names: Mapping[str, str],
) -> tuple[list[str], list[PositionRow], list[PositionKey]]:
    keys: list[PositionKey] = []
    if view is None:
        return [], [], []
    connection = view['connection']
    pending = []
    by_cycle = {}
    failed_exits = {
        block.get('position_cycle_id')
        for block in view['blocks']
        if block.get('active') and block['reason_code'] == 'EXIT_REDUCTION_TERMINAL_UNFILLED'
    }
    protection = view['configuration'].get('strategy_diagnostics', {}).get('clock_protection', {})
    protection_blocked = protection.get('blocked_cycles', {}) if connection.get('clock_fault') else {}
    protection_active = protection.get('active_cycles', ()) if connection.get('clock_fault') else ()
    if available:
        if view['configuration'].get('stop_cancel_pending'):
            pending.append('停止时撤单待确认')
        if view['configuration'].get('strategy_stop_wait'):
            pending.append(view['configuration']['strategy_stop_wait'])
        for order in view['orders']:
            code = order['contract_id']
            quantity = order.get('potential_remaining', 0)
            if order.get('send_state') == 'UNKNOWN' or order.get('cancel_status') == 'UNKNOWN':
                message = '委托结果待核对'
            elif (
                order.get('send_state') != 'DEFINITELY_NOT_SENT'
                and order.get('cancel_status') in {'SEND_POSSIBLE', 'CALL_RETURNED'}
                and not order.get('terminal_confirmed')
            ):
                message = '撤单待确认'
            elif quantity and order.get('broker_state') in {'ACKED', 'ALIVE'}:
                effect = '开仓' if order['effect'] == 'OPEN' else '平仓'
                message = f'{effect}委托 {quantity} 手待成交'
            elif quantity:
                message = '委托待确认'
            else:
                continue
            item = f'{code} {message}'
            if item not in pending:
                pending.append(item)
            if order['effect'] == 'REDUCE' and order.get('position_cycle_id'):
                by_cycle.setdefault(order['position_cycle_id'], []).append(message)
    grouped = {}
    for cycle in cycles:
        cid, code = cycle['position_cycle_id'], cycle['contract_id']
        floating = cycle.get('floating_profit') if available else None
        current = not stale and not view['truncated']
        responsibility_label = {
            'EXIT_RECONCILING': '退出数量已保留，正在核对原委托',
            'EXIT_MANUAL_INTERVENTION_REQUIRED': '退出目标未完成，需要人工接管核对',
        }.get(cycle.get('exit_wait_reason'))
        if current and cid in protection_blocked:
            status = '本地自动保护待恢复'
            reason = protection_blocked[cid]
            pending.append(f'{code} {status} · {CLOCK_PROTECTION_REASONS.get(reason, reason)}')
        elif responsibility_label:
            status = '平仓待核对'
            pending.append(f'{code} {responsibility_label}')
        elif current and cid in protection_active:
            if cid in failed_exits:
                status = '平仓待核对'
                pending.append(f'{code} 平仓剩余目标待核对')
            else:
                status = '平仓待确认' if cycle.get('exit_pending') else '价格保护中'
        elif not available:
            status = '待核对'
        elif cycle.get('management_state') in {'TAKEN_OVER', 'TAKEOVER_PENDING'}:
            status = '已交接' if cycle['management_state'] == 'TAKEN_OVER' else '交接待确认'
            if status == '交接待确认':
                pending.append(f'{code} {status}')
        elif cid in failed_exits:
            status = '平仓待核对'
            pending.append(f'{code} 平仓剩余目标待核对')
        elif cycle.get('exit_pending'):
            messages = by_cycle.get(cid, [])
            status = '平仓待成交' if messages and all('待成交' in item for item in messages) else '平仓待确认'
            if not messages:
                wait_label = {
                    'EXIT_WAITING_FOR_SESSION': '退出已登记，等待交易时段',
                    'EXIT_WAITING_FOR_PRICE': '退出已登记，等待有效报价',
                    'EXIT_RETRY_SCHEDULED': '退出目标保留，等待安全重报',
                }.get(cycle.get('exit_wait_reason'))
                pending.append(f'{code} {wait_label or status}')
        elif (
            cycle.get('quality') != 'CONTIGUOUS'
            or connection.get('recovery_required')
            or (cycle.get('close_route_review') or {}).get('status') == 'BLOCKED'
        ):
            status = '保护待核对'
            pending.append(f'{code} {status}')
        else:
            status = '保护中'
        grouped.setdefault((code, cycle['direction']), []).append((cycle, floating, status))

    names = dict(fallback_names) | {
        item['code']: item['name'] for item in view['configuration'].get('strategy_symbols', [])
    }
    status_order = (
        '本地自动保护待恢复',
        '待核对',
        '平仓待核对',
        '平仓待确认',
        '交接待确认',
        '保护待核对',
        '平仓待成交',
        '已交接',
        '价格保护中',
        '保护中',
    )
    rows = []
    for (code, direction), items in grouped.items():
        name = names.get(code)
        quantity = sum(item[0]['remaining_quantity'] for item in items)
        floating = sum(Decimal(item[1]) for item in items) if all(item[1] is not None for item in items) else None
        status = min((item[2] for item in items), key=status_order.index)
        members = [item[0] for item in items]
        keys.append((code, direction))
        entries = [item.get('entry_price') for item in members]
        average = (
            sum(Decimal(price) * item['remaining_quantity'] for price, item in zip(entries, members)) / quantity
            if all(price is not None for price in entries)
            else None
        )
        last = members[0].get('last_price') if available else None
        rows.append(
            (
                f'{code}  {name}' if name else code,
                '多' if direction == 'LONG' else '空',
                f'{quantity} 手',
                yuan(f'{floating:+,.2f}' if floating is not None else None),
                status,
                format(average, ',.2f') if average is not None else '—',
                display_value(last),
            )
        )
    return list(dict.fromkeys(pending)), rows, keys
