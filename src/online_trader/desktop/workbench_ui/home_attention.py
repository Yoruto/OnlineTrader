"""Account risk banner, warning destinations and summary funds."""

from collections.abc import Callable, Mapping, Sequence
from typing import TypedDict

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from online_trader.desktop.workbench_ui.account_settings import yuan
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord
from online_trader.desktop.workbench_ui.reasons import OWNER_RECOVERY_MESSAGES


class Attention(TypedDict):
    title: str
    items: list[str]
    reconcile: bool
    detail_target: str | None
    detail_text: str


def describe_owner_risk(view: ProjectionRecord | None) -> list[str]:
    """Build honest last-known account risk lines without inferring from strategy targets."""
    if not isinstance(view, Mapping):
        return ['尚未收到可用账户快照，请在期货交易软件确认实际持仓与委托']
    connection = view.get('connection') or {}
    synchronized = bool(connection.get('synchronized'))
    account_positions = connection.get('account_positions') or ()
    actual_total = sum(
        int(p.get('actual_long') or 0) + int(p.get('actual_short') or 0)
        for p in account_positions
        if isinstance(p, Mapping)
    )
    cycles_total = sum(
        int(c.get('remaining_quantity') or 0)
        for c in (view.get('cycles') or ())
        if isinstance(c, Mapping) and int(c.get('remaining_quantity') or 0) > 0
    )
    unknown_orders = [
        row
        for row in (view.get('orders') or ())
        if isinstance(row, Mapping) and (row.get('send_state') == 'UNKNOWN' or row.get('cancel_status') == 'UNKNOWN')
    ]
    external = view.get('external_positions') or ()
    facts = [f'最后已知实仓 {actual_total} 手']
    if cycles_total:
        facts.append(f'本地策略归属 {cycles_total} 手')
    if unknown_orders:
        facts.append(f'未确认委托 {len(unknown_orders)} 笔')
    if external:
        facts.append(f'外部持仓 {len(external)} 项')
    fact_summary = '，'.join(facts)
    if not synchronized:
        return [f'{fact_summary}，且最后已知交易事实同步不完整；无法确认实际持仓与成交结果，请立即在期货交易软件核对！']
    if actual_total > 0 or cycles_total > 0 or unknown_orders or external:
        return [f'{fact_summary}；后台停止或未知期间不会继续执行自动平仓或保护，请立即在期货交易软件核对并人工接管！']
    return [f'{fact_summary}（策略目标不等同于实际持仓）；由于状态已滞后，仍请在期货交易软件确认无残余委托。']


def _home_issue_banner(issue: str) -> Attention:
    if any(
        code in issue
        for code in (
            'E_INVALID_CONTRACT',
            'E_STARTUP_METADATA',
            'E_CALENDAR_INCOMPLETE',
            'E_RUNTIME_CONFIG',
            'E_DESKTOP_START_LIMITS',
        )
    ):
        return {
            'title': '后台服务启动失败',
            'items': [issue],
            'reconcile': False,
            'detail_target': 'parameters',
            'detail_text': '修改策略参数',
        }
    if '错误码：' in issue or '错误代码：' in issue:
        return {
            'title': '后台服务启动失败',
            'items': [issue],
            'reconcile': False,
            'detail_target': 'logs',
            'detail_text': '查看日志与诊断',
        }
    return {
        'title': '命令结果待核对',
        'items': [issue],
        'reconcile': False,
        'detail_target': 'receipts',
        'detail_text': '查看命令回执',
    }


def attention_summary(
    view: ProjectionRecord | None,
    pending: Sequence[str],
    *,
    stale: bool,
    truncated: bool,
    issue: str,
    owner_lifecycle: ProjectionRecord,
    snapshot_age: int | None,
    disk_config_error: str | None = None,
) -> Attention | None:
    if view is None:
        if issue:
            return _home_issue_banner(issue)
        if disk_config_error:
            return {
                'title': '本地启动配置异常',
                'items': [disk_config_error],
                'reconcile': False,
                'detail_target': 'parameters',
                'detail_text': '修复启动配置',
            }
        return None
    connection = view['connection']
    connected = connection.get('broker_connected', False)
    synchronized = connection.get('synchronized', False)
    blocks = [row.get('reason_code') for row in view.get('blocks', ()) if row.get('active')]
    owner_faults = [code for code in blocks if code in OWNER_RECOVERY_MESSAGES]
    fallback_faults = [
        code
        for code in blocks
        if code not in {
            'BROKER_FACTS_INCOMPLETE',
            'CLOCK_FAULT',
            'E_FOREIGN_ACTIVE_ORDER',
            'RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT',
            'STARTUP_EVIDENCE_PENDING',
        }
        and not str(code).startswith('MARKET_FEED_')
    ]
    startup_pending = [
        row
        for row in (connection.get('startup_evidence_pending') or ())
        if isinstance(row, Mapping) and row.get('contract_id')
    ]
    external = view.get('external_positions') or []
    unknown_orders = [
        row
        for row in view.get('orders', ())
        if row.get('send_state') in {'UNKNOWN', 'SEND_POSSIBLE', 'CALL_RETURNED'}
        or row.get('cancel_status') == 'UNKNOWN'
    ]

    result: Attention = {'title': '', 'items': [], 'reconcile': False, 'detail_target': None, 'detail_text': '查看详情'}
    owner_state = owner_lifecycle.get('state')
    if owner_state in {'OWNER_CRASHED', 'OWNER_STOPPED', 'OWNER_UNRESPONSIVE', 'VIEW_RECONNECTING'}:
        risk_items = describe_owner_risk(view)
        if owner_state == 'OWNER_CRASHED':
            code = str(owner_lifecycle.get('error_code') or 'E_RUNTIME_OWNER_EXITED')
            detail = str(owner_lifecycle.get('detail') or '').strip()
            first = f'后台交易服务已异常退出（{code}）' + (f'：{detail}' if detail else '；保护与自动交易已停止')
            result.update(
                title='Runtime 后台服务已异常退出',
                items=[first, *risk_items],
                detail_target='logs',
                detail_text='查看日志与诊断',
            )
        elif owner_state == 'OWNER_STOPPED':
            result.update(
                title='Runtime 后台服务已停止',
                items=['后台交易服务已正常停止；如需继续监控或交易请重新启动 Runtime', *risk_items],
                detail_target='reattach',
                detail_text='重新启动 Runtime',
            )
        elif owner_state == 'OWNER_UNRESPONSIVE':
            age = snapshot_age
            age_text = f'（快照已 {age} 秒未更新）' if age is not None else ''
            result.update(
                title='无法确认后台 Runtime 状态',
                items=[
                    f'Runtime 进程锁仍被持有，但主循环状态未知{age_text}；不能确认自动保护是否正常运行',
                    *risk_items,
                ],
                detail_target='logs',
                detail_text='查看日志与诊断',
            )
        else:
            result.update(
                title='工作台正在重连后台视图',
                items=['Runtime 进程锁仍被持有，正在重连视图通道；在恢复最新快照前无法确认主循环健康状态', *risk_items],
                detail_target='logs',
                detail_text='查看日志与诊断',
            )
    elif stale:
        result.update(
            title='无法确认后台 Runtime 状态',
            items=[
                '工作台尚未收到最新状态快照，正在核对后台进程存活情况，暂无法确认执行状态',
                *describe_owner_risk(view),
            ],
            detail_target='logs',
            detail_text='查看日志与诊断',
        )
    elif truncated:
        result.update(
            title='状态数据不完整',
            detail_target='logs',
            detail_text='查看日志与诊断',
            items=['请查看“日志与诊断”，不要依据当前省略的数据重复操作'],
        )
    elif connection.get('storage_failed'):
        result.update(
            title='运行存储异常',
            detail_target='logs',
            detail_text='查看日志与诊断',
            items=['Runtime 已禁止继续交易；请保留现场并查看运行事件（E_STORAGE）'],
        )
    elif connection.get('clock_fault'):
        is_standalone = connection.get('execution_mode') == 'STANDALONE'
        items = (
            [
                '先检查并校准 Windows 系统时间，确认柜台交易日与未结委托/持仓后，再点击“重新核对”；'
                '若仍有未知结果委托，将先核对柜台状态再解除时钟锁定，不会自动重发订单',
            ]
            if is_standalone
            else ['先修复 Windows 时间或交易日证据，再点击“重新核对”；不会重发订单']
        )
        result.update(
            title='需要校准时间并核对',
            reconcile=True,
            detail_target='blocks',
            detail_text='查看阻挡详情',
            items=items,
        )
    elif 'CROSS_DAY_MANUAL_REVIEW_REQUIRED' in blocks:
        cross_day_items = connection.get('cross_day_manual_review') or ()
        contracts = len({row.get('contract_id') for row in cross_day_items if isinstance(row, Mapping)})
        count = len(cross_day_items)
        summary = (
            f'存在 {count} 笔、{contracts} 个合约的跨交易日未结异常委托，常规重新核对不会自动释放。'
            '请核对柜台历史委托成交与当前持仓后执行跨日人工处置。'
            if count
            else '存在跨交易日未结异常委托，常规重新核对不会自动释放；请核对柜台历史委托成交与当前持仓后执行人工处置。'
        )
        result.update(
            title='存在跨交易日异常委托，需人工处置',
            reconcile=False,
            detail_target='orders',
            detail_text='查看异常委托',
            items=[summary],
        )
    elif owner_faults:
        detail_map = {
            str(block.get('reason_code')): str(block.get('detail'))
            for block in (view.get('blocks') or ())
            if isinstance(block, dict) and block.get('reason_code') and block.get('detail')
        }
        if connection.get('owner_fault_code') and connection.get('owner_fault_detail'):
            detail_map.setdefault(str(connection['owner_fault_code']), str(connection['owner_fault_detail']))
        items = []
        for code in owner_faults:
            msg = f'{OWNER_RECOVERY_MESSAGES[code]}（{code}）'
            if detail_map.get(code):
                msg += f'：{detail_map[code]}'
            items.append(msg)
        result.update(
            title='需要人工核对', reconcile=True, detail_target='blocks', detail_text='查看阻挡详情', items=items
        )
    elif (
        'RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT' in blocks
        or (
            isinstance(connection.get('reconciliation_probe'), Mapping)
            and connection['reconciliation_probe'].get('state') == 'TIMED_OUT'
        )
    ):
        result.update(
            title='后台独立核对已超时，等待旧探测退出',
            reconcile=False,
            detail_target='blocks',
            detail_text='查看阻挡详情',
            items=[
                '上一次独立柜台核对已超时，旧探测线程尚未退出；为避免连接累积，暂不发起新探测。'
                '正常合约继续运行，异常合约保持隔离，请稍候等待线程退出或择机重启。'
            ],
        )
    elif connection.get('recovery_required') and (fallback_faults or (connected and synchronized)):
        if fallback_faults:
            suffix = '、'.join(str(code) for code in fallback_faults)
            item = f'Runtime 已停开并等待当前柜台事实复核（{suffix}）'
        else:
            item = 'Runtime 存在未归类的持久核对异常，请查看阻挡详情或命令回执'
        result.update(
            title='需要人工核对', reconcile=True, detail_target='blocks', detail_text='查看阻挡详情', items=[item]
        )
    elif not connected:
        if issue:
            result.update(_home_issue_banner(issue))
        else:
            result.update(
                title='柜台连接中断，正在自动重连',
                detail_target='blocks',
                detail_text='查看连接状态',
                items=['与期货柜台连接已断开，Runtime 正在后台自动重连（已暂停自动开仓）；恢复连接后将自动同步账户事实'],
            )
    elif not synchronized and unknown_orders:
        contracts = len({row.get('contract_id') for row in unknown_orders})
        result.update(
            title='全部合约已安全隔离，等待柜台核对',
            reconcile=True,
            detail_target='orders',
            detail_text='查看异常委托',
            items=[
                f'{len(unknown_orders)} 笔、{contracts} 个合约存在待确认或未知结果委托，合约已被安全隔离；'
                '可核对后点击“重新核对”，系统不会自动重复下单',
            ],
        )
    elif not synchronized:
        result.update(title='柜台自动同步中', items=['系统正在同步持仓、委托和成交，无需人工核对或重复启动'])
    elif unknown_orders:
        contracts = len({row.get('contract_id') for row in unknown_orders})
        result.update(
            title='委托结果核对中',
            detail_target='orders',
            detail_text='查看委托',
            items=[
                f'{len(unknown_orders)} 笔、{contracts} 个合约的报单或撤单结果尚未确认；'
                '系统会自动对照完整柜台快照，数量仍保留，请勿重复下单'
            ],
        )
    elif (
        connection.get('execution_mode') == 'STANDALONE'
        and isinstance(connection.get('cross_day_cleanup'), Mapping)
        and connection['cross_day_cleanup'].get('active')
    ):
        cleanup = connection['cross_day_cleanup']
        contracts = cleanup.get('contracts') or {}
        active_cids = [str(cid) for cid in contracts][:4]
        detail_cids = '、'.join(active_cids)
        if len(contracts) > 4:
            detail_cids += f' 等 {len(contracts)} 个合约'
        msg = (
            f'正在自动撤单并平仓清理跨交易日遗留非人工风险（{detail_cids}），完成后继续保持未启动（DISARMED），不会自动开新仓。'
            if detail_cids
            else '正在自动核对并清理跨交易日遗留非人工风险，完成后继续保持未启动（DISARMED），不会自动开新仓。'
        )
        result.update(
            title='正在自动清理跨交易日遗留风险',
            reconcile=False,
            detail_target='orders',
            detail_text='查看委托',
            items=[msg],
        )
    elif startup_pending:
        pending_cids = '、'.join(str(row['contract_id']) for row in startup_pending[:4])
        if len(startup_pending) > 4:
            pending_cids += f' 等 {len(startup_pending)} 个合约'
        has_holdings = any(
            int(row.get('actual_long') or 0) > 0 or int(row.get('actual_short') or 0) > 0
            for row in startup_pending
        )
        items = [f'{pending_cids} 启动历史成交或分钟 K 线证据暂不完整，已暂停该合约开新仓与自动收敛，其他正常合约不受影响。']
        if has_holdings:
            items.append('可先点击“重新核对”刷新证据，或在确认风险后点击“处置待核对持仓”。')
        result.update(
            title='部分合约启动证据待核对（已单合约隔离）',
            reconcile=True,
            detail_target='dispose_startup_pending' if has_holdings else 'markets',
            detail_text='处置待核对持仓' if has_holdings else '查看受影响合约',
            items=items,
        )
    elif connection.get('execution_mode') != 'STANDALONE' and 'E_FOREIGN_ACTIVE_ORDER' in blocks:
        result.update(
            title='存在未归属活动委托',
            detail_target='markets',
            detail_text='查看受影响合约',
            items=['当前存在未纳入本周期的活动委托，等待其完结后继续。'],
        )
    elif connection.get('execution_mode') != 'STANDALONE' and external:
        contracts = len({row.get('contract_id') for row in external})
        quantity = sum(int(row.get('quantity') or 0) for row in external)
        result.update(
            title='存在未归属持仓（Legacy 模式不主动平仓）',
            detail_target='external',
            detail_text='查看持仓差异',
            items=[f'{contracts} 个合约、共 {quantity} 手不属于当前策略周期。'],
        )
    elif issue:
        result.update(title='命令结果待核对', detail_target='orders', detail_text='查看当前委托', items=[issue])
    elif pending:
        result.update(title='订单处理中', detail_target='orders', detail_text='查看委托', items=list(pending))
    elif isinstance(view.get('config_recovery_notice'), dict):
        notice = view['config_recovery_notice']
        result.update(
            title='已自动校验策略参数（暂停自动启动）',
            detail_target='parameters',
            detail_text='核对策略参数',
            items=[str(notice.get('message') or '请核对当前参数后手动启动策略。')],
        )
    elif disk_config_error:
        result.update(
            title='本地下次启动配置异常（不影响当前运行）',
            detail_target='parameters',
            detail_text='修复启动配置',
            items=[disk_config_error],
        )
    else:
        return None

    if result['reconcile'] and not (
        connected and (synchronized or owner_faults or connection.get('clock_fault') or unknown_orders)
    ):
        result['items'].append('柜台仍在重新连接或同步；完成后“重新核对”按钮才可用')

    if pending and result['title'] not in {'订单处理中', '命令结果待核对'}:
        for item in pending:
            if item not in result['items']:
                result['items'].append(item)
    return result


class HomeAttentionPanel:
    def __init__(self, *, reconcile: Callable[[], None], open_detail: Callable[[str], None]) -> None:
        self._reconcile = reconcile
        self._show_detail = open_detail
        self._home_detail_target: str | None = None
        self._last_reconcile_eligible = False

    def sync_reconcile_enabled(self, *, can_reconcile: bool) -> None:
        self.home_reconcile_button.setEnabled(self._last_reconcile_eligible and can_reconcile)

    def build(self, layout: QVBoxLayout) -> None:
        frame = QFrame(objectName='workspaceFunds')
        frame.setAccessibleName('资金概览')
        funds = QHBoxLayout(frame)
        funds.setContentsMargins(5, 5, 5, 5)
        funds.setSpacing(2)
        layout.addWidget(frame)
        self.dashboard_money = {}
        for key, caption in (
            ('equity', '账户权益'),
            ('available', '可用资金'),
            ('today_pnl', '当日权益变动'),
            ('float_profit', '浮动盈亏'),
        ):
            if self.dashboard_money:
                divider = QFrame(objectName='fundDivider')
                divider.setFixedSize(1, 20)
                funds.addWidget(divider)
            value = QLabel(f'{caption}   —', objectName='fundMetric')
            value.setAlignment(Qt.AlignCenter)
            funds.addWidget(value, 1)
            self.dashboard_money[key] = value, caption
        self.home_attention = QFrame(objectName='homeAttention')
        attention = QHBoxLayout(self.home_attention)
        attention.setContentsMargins(0, 0, 5, 0)
        attention.setSpacing(6)
        self.home_pending = QLabel(objectName='homePending')
        self.home_pending.setTextFormat(Qt.PlainText)
        self.home_pending.setWordWrap(True)
        attention.addWidget(self.home_pending, 1)
        self.home_reconcile_button = QPushButton('重新核对')
        self.home_reconcile_button.setObjectName('homeAttentionAction')
        self.home_reconcile_button.setToolTip('使用当前 Runtime 的最新柜台事实重新核对；不会重发订单')
        self.home_reconcile_button.clicked.connect(self._reconcile)
        attention.addWidget(self.home_reconcile_button)
        self.home_detail_button = QPushButton('查看详情')
        self.home_detail_button.setObjectName('homeAttentionAction')
        self.home_detail_button.clicked.connect(self._open_detail)
        attention.addWidget(self.home_detail_button)
        self._home_detail_target = None
        layout.addWidget(self.home_attention)

    def _open_detail(self) -> None:
        if self._home_detail_target is not None:
            self._show_detail(self._home_detail_target)

    def render(
        self,
        funds: Mapping[str, str | None],
        attention: Attention | None,
        *,
        view: ProjectionRecord | None,
        connected: bool,
        synced: bool,
        can_reconcile: bool,
    ) -> None:
        for key, (value, caption) in self.dashboard_money.items():
            amount = funds.get(key)
            value.setText(f'{caption}   {yuan(amount)}')
            for name, enabled in (
                ('gain', bool(amount and amount.startswith('+'))),
                ('loss', bool(amount and amount.startswith('-'))),
            ):
                if value.property(name) != enabled:
                    value.setProperty(name, enabled)
                    value.style().unpolish(value)
                    value.style().polish(value)

        self.home_attention.setVisible(attention is not None)
        if attention is not None:
            items = attention['items']
            text = attention['title']
            if items:
                text += '  ·  ' + '；'.join(items[:2])
                if len(items) > 2:
                    text += f'；另有 {len(items) - 2} 项'
            self.home_pending.setText(text)
            self.home_pending.setToolTip('\n'.join([attention['title'], *items]))
            self.home_pending.show()
            self.home_reconcile_button.setVisible(attention['reconcile'])
            conn = (view or {}).get('connection', {}) if isinstance(view, Mapping) else {}
            owner_fault_present = bool(
                conn.get('owner_fault_code')
                or any(
                    isinstance(b, dict) and b.get('active', True) and b.get('reason_code') in OWNER_RECOVERY_MESSAGES
                    for b in ((view or {}).get('blocks') or ())
                )
            )
            has_clock_fault = bool(conn.get('clock_fault'))
            has_unknown_orders = any(
                row.get('send_state') in {'UNKNOWN', 'SEND_POSSIBLE', 'CALL_RETURNED'}
                or row.get('cancel_status') == 'UNKNOWN'
                for row in ((view or {}).get('orders') or ())
            )
            has_startup_pending = bool(conn.get('startup_evidence_pending'))
            self._last_reconcile_eligible = bool(
                attention['reconcile']
                and connected
                and (synced or owner_fault_present or has_clock_fault or has_unknown_orders or has_startup_pending)
            )
            self.home_reconcile_button.setEnabled(self._last_reconcile_eligible and can_reconcile)
            self._home_detail_target = attention['detail_target']
            self.home_detail_button.setText(attention['detail_text'])
            self.home_detail_button.setVisible(attention['detail_target'] is not None)
        else:
            self._last_reconcile_eligible = False
            self.home_pending.clear()
            self.home_pending.hide()
            self.home_reconcile_button.hide()
            self.home_detail_button.hide()
            self._home_detail_target = None
