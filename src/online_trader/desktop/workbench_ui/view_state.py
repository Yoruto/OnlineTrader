"""Pure-Python display state derivation shared across Workbench views (zero Qt dependencies)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from online_trader.desktop.workbench_ui.market_status import ProjectionRecord


@dataclass(frozen=True, slots=True)
class ConnectionDisplay:
    state: str
    description: str
    health: str
    clock: str
    sync_label: str
    available: bool
    armed: bool
    fault: bool


@dataclass(frozen=True, slots=True)
class MarketHealthDisplay:
    label: str
    good: bool
    alert: bool


def derive_tray_status(view: ProjectionRecord, *, stale: bool) -> str:
    """Return tray icon status ('error' / 'running' / 'idle') for the accepted projection."""
    connection = view['connection']
    if stale or connection.get('fault') or connection.get('recovery_required') or connection.get('clock_fault'):
        return 'error'
    return 'running' if view.get('entry_authority') == 'ARMED' else 'idle'


def derive_connection_display(
    view: ProjectionRecord | None,
    *,
    stale: bool,
    truncated: bool,
    owner_lifecycle: ProjectionRecord | None,
    connection_recovery_source: str | None,
    open_position_qty: int,
) -> ConnectionDisplay:
    """Derive unified connection, strategy, and clock display labels from accepted state."""
    connection = view['connection'] if view else {}
    config = view['configuration'] if view else {}
    connected = bool(connection.get('broker_connected', False))
    synced = bool(connection.get('synchronized', False))
    stale_view = bool(stale and view is not None)
    truncated_view = bool(view and truncated)
    fault = any(connection.get(key) for key in ('fault', 'storage_failed', 'clock_fault'))
    available = bool(view and connected and synced and not (stale_view or fault or truncated_view))
    armed = bool(view and view.get('entry_authority') == 'ARMED')

    owner_state = (owner_lifecycle or {}).get('state')
    if owner_state == 'OWNER_CRASHED':
        code = str((owner_lifecycle or {}).get('error_code') or 'E_RUNTIME_OWNER_EXITED')
        state = '后台已异常退出'
        description = f'Runtime 进程已退出（{code}）；保护与策略已停止，请核对柜台账户'
    elif owner_state == 'OWNER_STOPPED':
        state, description = '后台已停止', 'Runtime 后台服务已正常停止'
    elif owner_state == 'OWNER_UNRESPONSIVE':
        state = '后台状态未知'
        description = 'Runtime 进程锁仍被持有，但快照未按期更新；无法确认主循环是否正常'
    elif owner_state == 'VIEW_RECONNECTING':
        state = '视图重连中'
        description = 'Runtime 进程锁仍被持有，正在重连视图通道；尚无法确认主循环状态'
    elif connection_recovery_source == 'owner':
        state, description = '工作台重连中', '正在恢复原执行器的状态查询'
    elif connection_recovery_source == 'broker':
        state, description = '柜台重连中', '等待原执行器完成柜台同步'
    elif stale_view or fault or truncated_view:
        state = '状态待核对'
        description = (
            '工作台未收到最新投影；正在核对后台进程与最新状态'
            if stale_view
            else '柜台或执行器状态待核对'
        )
        if truncated_view:
            description = '状态数据不完整，请在日志与诊断中核对'
    elif not connected:
        state, description = '尚未连接', '连接设置位于「账户与设置」'
    elif not synced or connection.get('recovery_required'):
        if view and view.get('strategy_intent') == 'RUNNING' and connection.get('recovery_required'):
            state = '策略已因异常暂停'
            description = '账户已连接 · 策略意图仍为运行，等待恢复核对（点击“重新核对”或停止策略）'
        else:
            state, description = '正在核对', '账户已连接 · 等待柜台或持仓核对'
    elif armed and config.get('manual_workbench'):
        state, description = '人工开仓已启用', '账户已连接'
    elif armed:
        count = len(config.get('scoped_contracts') or view['markets'])
        state, description = '策略运行中', f'账户已连接 · 正在监控 {count} 个合约'
    elif (config.get('strategy_diagnostics') or {}).get('utc_resume_pending'):
        state, description = '授时恢复待续开', '等待授时和行情恢复 · 停止策略可取消续开'
    else:
        state = '已停止新开仓'
        mode = (view or {}).get('runtime_mode')
        if mode == 'DRAINING':
            description = (
                f'收尾保护中 · 仍有 {open_position_qty} 手已激活持仓或未终态委托'
                if open_position_qty
                else '收尾保护中 · 等待未终态委托或异常核对结清'
            )
        elif mode == 'MONITORING':
            description = '监控模式（未启动策略）· 账户已连接，可预览目标或切换账号/更新'
        else:
            description = (
                f'仍有 {open_position_qty} 手策略持仓 · 保护状态见「持仓与监控」'
                if open_position_qty
                else '账户已连接 · 等待启动'
            )

    clock_diagnostic = (config.get('strategy_diagnostics') or {}).get('ntp')
    clock = (
        '异常'
        if connection.get('clock_fault') or clock_diagnostic == 'NTP_SKEW'
        else '待核对'
        if not available or clock_diagnostic == 'NTP_UNAVAILABLE'
        else '无已知异常'
    )
    health = (
        '已退出'
        if owner_state == 'OWNER_CRASHED'
        else '已停止'
        if owner_state == 'OWNER_STOPPED'
        else '状态未知'
        if owner_state in {'OWNER_UNRESPONSIVE', 'VIEW_RECONNECTING'}
        else '重连中'
        if connection_recovery_source
        else '待核对'
        if stale_view or fault or truncated_view
        else '已连接'
        if connected
        else '未连接'
    )
    sync_label = (
        '已同步'
        if available and synced
        else '同步中'
        if available and connected
        else '未同步'
    )
    return ConnectionDisplay(
        state=state,
        description=description,
        health=health,
        clock=clock,
        sync_label=sync_label,
        available=available,
        armed=armed,
        fault=fault,
    )


def derive_market_health_display(
    quote_states: Iterable[str],
    *,
    available: bool,
    stale: bool,
    owner_state: str | None,
    snapshot_age: int | None,
) -> MarketHealthDisplay:
    """Derive toolbar market-health label and indicator flags without mixing UI staleness with Owner quote lag."""
    states = tuple(quote_states)
    lagging = sum(state == '行情已滞后' for state in states)
    backlogged = sum(state == '本机处理积压' for state in states)
    if owner_state == 'OWNER_CRASHED' and snapshot_age is not None:
        label = f'后台已退出 · 快照滞后 {snapshot_age} 秒'
    elif owner_state == 'OWNER_STOPPED':
        label = '后台已停止'
    elif stale and snapshot_age is not None:
        label = f'界面未更新 {snapshot_age} 秒'
    elif not available or not states:
        label = '待同步'
    elif all(state == '休市' for state in states):
        label = '休市'
    elif backlogged:
        label = f'{backlogged} 个合约处理积压'
    elif lagging:
        label = f'{lagging} 个合约滞后'
    elif '等待行情' in states:
        label = '等待行情'
    else:
        label = '已更新'
    return MarketHealthDisplay(
        label=label,
        good=label == '已更新',
        alert=label.endswith('个合约滞后') or owner_state in {'OWNER_UNRESPONSIVE', 'VIEW_RECONNECTING'},
    )
