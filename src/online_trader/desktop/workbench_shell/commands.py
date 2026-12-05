"""Trading command construction, confirmation prompts, and manual action coordination."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from online_trader.contracts.codec import strict_loads
from online_trader.desktop.runtime_client.state import OWNER_RECHECK_OPERATIONS
from online_trader.desktop.workbench_shell.host import CommandsHost
from online_trader.errors import TraderError


class WorkbenchCommandsCoordinator:
    """Coordinate Workbench trading commands while keeping all safety gates and confirmations intact."""

    def __init__(self, host: CommandsHost) -> None:
        self._host = host

    def pause_entries(self) -> None:
        host = self._host
        host.cancel_timed_start()
        if host.view is None:
            return
        scope = {'scope_type': 'ACCOUNT', 'scope_ids': []}
        config = host.view['configuration']
        if 'cancel_on_stop' not in config:
            if host.view['entry_authority'] == 'ARMED':
                host.send('PAUSE_NEW_ENTRIES', scope, {'cancel_owned_entry_remainders': False})
            return
        if config.get('strategy_stop_requested'):
            return
        params: dict[str, Any] = {}
        review = config.get('native_cancel_review', {})
        if (not host._stale and not host.published_snapshot_expired() and config['cancel_on_stop']
                and review.get('eligible') and review.get('external_count')):
            identity = host._command_binding()
            contracts = '、'.join(f'{code} {count} 笔' for code, count in sorted(review['by_contract'].items()))
            message = (
                f"停止策略时，是否同时撤销当前 {review['external_count']} 笔外部委托？\n"
                f'{contracts}\n选择否仍会停止策略，并按设置处理自有委托。'
            )
            message_box = host.message_box_cls()
            confirm = message_box.question(
                host, '停止策略并撤单', message, message_box.Yes | message_box.No, message_box.No,
            )
            if host._stale or host.view is None or identity != host._command_binding():
                host.notice_label.setText('停止请求未发送。请刷新并核对当前账户。')
                host.show_home_feedback(host.notice_label.text())
                return
            if confirm == message_box.Yes:
                params['evidence_hash'] = review['evidence_hash']
        host.send('STOP_DSV_STRATEGY', scope, params)

    def policy(self, kind: str) -> str:
        host = self._host
        if host.view is None:
            raise TraderError('E_NOT_READY', '请先刷新状态')
        items = [row['policy_id'] for row in host.view['policies'] if row['policy_kind'] == kind]
        if len(items) != 1:
            raise TraderError('E_RULE_UNAPPROVED', '缺少唯一适用的执行政策')
        return items[0]

    def send(self, operation: str, scope: Mapping[str, Any], parameters: Mapping[str, Any]) -> None:
        host = self._host
        if host.view is None or ((host._stale or host.view['truncated']) and operation not in OWNER_RECHECK_OPERATIONS):
            host.notice_label.setText('状态未知或已过期，请先刷新。')
            host.show_home_feedback(host.notice_label.text())
            return
        host._control_notice = None
        host.show_home_feedback('等待命令回执')
        host._start_job('command', (operation, scope, parameters))

    def run_action(self, callback: Callable[[], None]) -> None:
        host = self._host
        try:
            callback()
        except TraderError as error:
            host.notice_label.setText(str(error) + ' · ' + error.code)
            host.show_home_feedback(host.notice_label.text())
        except (OSError, KeyError, ValueError, TypeError):
            host.notice_label.setText('输入文件或当前选中记录不完整，请重新核对。')
            host.show_home_feedback(host.notice_label.text())

    def start_strategy(self) -> None:
        host = self._host
        owner_exited = (getattr(host, '_owner_lifecycle', None) or {}).get('state') in {
            'OWNER_CRASHED',
            'OWNER_STOPPED',
        }
        if getattr(host, '_runtime_mode', False) and (host.view is None or owner_exited):
            host.dashboard.show_account_settings()
            host.show_home_feedback(
                '当前尚未连接到后台 Runtime，请先在「账户」页点击「重新连接 Runtime」连接或启动服务（保持禁开）。'
            )
            return
        if host.view is None:
            if host.selected_account is None and host.paired_launcher is None:
                host.dashboard.show_account_settings()
                host.notice_label.setText('请先在账户管理中选用模拟账户。')
            else:
                host.cancel_timed_start()
                host.open_session()
        elif not host._stale:
            host.arm()

    def command_binding(self) -> tuple[Any, ...]:
        host = self._host
        config = host.view['configuration']
        return (host.pipe_name, host.view['account_key'], host._boot, config['rule_set_id'], config['config_revision'])

    def arm(self) -> None:
        host = self._host

        def action() -> None:
            identity = host._command_binding()
            policy_id = host.policy('AUTHORITY')
            if host._stale or host.view is None or identity != host._command_binding():
                host.notice_label.setText('启动请求未发送。请刷新并重新核对账户与参数。')
                host.show_home_feedback(host.notice_label.text())
                return
            if host.view['entry_authority'] == 'ARMED':
                return
            config = host.view['configuration']
            if config.get('strategy_stop_requested'):
                host.show_home_feedback(config.get('strategy_stop_wait') or '正在核对原策略的退出条件。')
                return
            symbol_dirty = host.dashboard.parameters.has_unsaved_symbol_changes()
            param_dirty = host.dashboard.parameters.has_unsaved_parameter_changes()
            if symbol_dirty or param_dirty:
                title = '存在未保存的品种草稿' if symbol_dirty and not param_dirty else '存在未保存的策略参数'
                target_desc = (
                    '「策略参数 → 监控合约」中有尚未保存生效的品种修改'
                    if symbol_dirty and not param_dirty
                    else '「策略参数」中有尚未保存生效的参数修改'
                )
                message_box = host.message_box_cls()
                answer = message_box.question(
                    host,
                    title,
                    f'您在{target_desc}。\n\n'
                    '如果直接启动策略，将按当前运行中的合约与参数执行。\n是否仍按当前运行配置启动策略？',
                    message_box.StandardButton.Yes | message_box.StandardButton.No,
                    message_box.StandardButton.No,
                )
                if answer != message_box.StandardButton.Yes:
                    host.dashboard.show_parameters(symbols=symbol_dirty and not param_dirty)
                    return
            host.send(
                'ARM_ENTRIES',
                {'scope_type': 'ACCOUNT', 'scope_ids': []},
                {'authority_policy_id': policy_id, 'rule_set_id': identity[-2], 'config_revision': identity[-1]},
            )

        host._action(action)

    def target_execution_core(self) -> bool:
        host = self._host
        return (
            host.view is not None
            and host.view.get('configuration', {}).get('execution_core') == 'DSV_TARGET_EXECUTION'
        )

    def _base_projection_records(self) -> Sequence[Mapping[str, Any]] | None:
        """Read the current base projection records for Standalone or legacy views."""
        host = self._host
        store = getattr(host, '_runtime_client_store', None)
        runtime = None if store is None else getattr(store, 'runtime', None)
        if isinstance(runtime, Mapping):
            runtime_view = runtime.get('view')
            identity_matches = (
                host.view is None
                or not isinstance(runtime_view, Mapping)
                or (
                    runtime_view.get('account_key') == host.view.get('account_key')
                    and runtime_view.get('kernel_boot_id') == host.view.get('kernel_boot_id')
                )
            )
            if identity_matches:
                base = runtime.get('base')
                if isinstance(base, Mapping):
                    records = base.get('records')
                    if isinstance(records, (list, tuple)):
                        return records
        if host.view is not None:
            status_projection = host.view.get('status_projection')
            if isinstance(status_projection, Mapping):
                records = status_projection.get('records')
                if isinstance(records, (list, tuple)):
                    return records
        return None

    def cycle_target_revision(self, row: Mapping[str, Any]) -> str | None:
        host = self._host
        rev = row.get('plan_revision')
        if rev is None and isinstance(row.get('target_execution'), Mapping):
            rev = row['target_execution'].get('target_revision')
        if rev is None and host.view is not None:
            cid = row.get('position_cycle_id')
            for item in host.view.get('cycles', ()):
                if item.get('position_cycle_id') == cid and item.get('plan_revision') is not None:
                    rev = item['plan_revision']
                    break
            if rev is None:
                records = self._base_projection_records() or ()
                for rec in records:
                    if rec.get('record_type') == 'CYCLE' and rec.get('position_cycle_id') == cid:
                        rev = rec.get('plan_revision')
                        break
        return None if rev is None else str(rev)

    def manual_close_params(
        self, cycle_id: str, quantity: int, row: Mapping[str, Any], *, include_price_mode: bool = True,
    ) -> dict[str, Any]:
        host = self._host
        target_rev = host._cycle_target_revision(row)
        takeover_token = (
            f'target-rev-{target_rev}' if host._target_execution_core() and target_rev is not None else None
        )
        params: dict[str, Any] = {
            'position_cycle_id': cycle_id,
            'quantity': quantity,
            'execution_policy_id': host.policy('EXECUTION'),
            'external_takeover_id': takeover_token,
        }
        if include_price_mode and host.view is not None and 'manual_close_price_mode' in host.view['configuration']:
            params['price_mode'] = host.dashboard.manual.price_mode()
        return params

    def close_selected(self) -> None:
        host = self._host
        if host.view is not None and host.view.get('detail_unavailable'):
            host._action(host._request_close_positions)
            return

        def action() -> None:
            selected = host.cycles.selectionModel().selectedRows()
            if len(selected) != 1:
                raise TraderError('E_SCOPE', '请选择一个自有持仓周期')
            index = selected[0].row()
            # Base STATUS row identities, not a potentially different detail ordering.
            cid = host._base_cycle_ids[index]
            row = next(r for r in host.view['cycles'] if r['position_cycle_id'] == cid)
            if row['remaining_quantity'] <= 0:
                raise TraderError('E_SCOPE', '所选周期没有可减持仓')
            binding = host._command_binding()
            params = host._manual_close_params(cid, 1, row, include_price_mode=False)
            qty, ok = host.input_dialog_cls().getInt(
                host, '平选定自有仓', row['contract_id'] + ' · 平仓手数', 1, 1, row['remaining_quantity'],
            )
            if ok:
                if host.view is None or binding != host._command_binding():
                    raise TraderError('E_SCOPE', '账户、执行器或参数已变化，请重新选择持仓。')
                params['quantity'] = qty
                host.send('MANUAL_CLOSE', {'scope_type': 'CYCLE', 'scope_ids': [cid]}, params)

        host._action(action)

    def close_manual_cycle(self, cycle_id: str, quantity: int | None = None) -> None:
        host = self._host

        def action() -> None:
            if host.view is None:
                raise TraderError('E_NOT_READY', '请先刷新持仓')
            cycle = next((row for row in host.view['cycles'] if row['position_cycle_id'] == cycle_id), None)
            if cycle is None or cycle['remaining_quantity'] <= 0:
                raise TraderError('E_SCOPE', '所选周期没有可平的自有持仓')
            remaining = cycle['remaining_quantity']
            amount = remaining if quantity is None else min(quantity, remaining)
            params = host._manual_close_params(cycle_id, amount, cycle, include_price_mode=True)
            host.send('MANUAL_CLOSE', {'scope_type': 'CYCLE', 'scope_ids': [cycle_id]}, params)

        host._action(action)

    def manual_close_all(self) -> None:
        host = self._host

        def action() -> None:
            if host.view is None or 'manual_close_price_mode' not in host.view['configuration']:
                raise TraderError('E_NOT_READY', '请先连接支持批量平仓的执行器')
            if host.view.get('detail_unavailable'):
                host._request_close_positions(bulk=True)
                return
            cycles = [
                row for row in host.view['cycles']
                if row['remaining_quantity'] > 0
                and row.get('management_state') not in {'TAKEOVER_PENDING', 'TAKEN_OVER'}
            ]
            host._confirm_manual_close_all(cycles)

        host._action(action)

    def request_close_positions(self, *, after: str | None = None, bulk: bool = False) -> None:
        host = self._host
        if host._runtime_command_bus is not None and host.view is not None:
            records = self._base_projection_records()
            if records is None:
                raise TraderError('E_NOT_READY', '当前无法读取自有持仓基线记录，请稍候重试或使用平仓后停开。')
            rows = sorted(
                (
                    {
                        'position_cycle_id': rec['position_cycle_id'],
                        'contract_id': rec['contract_id'],
                        'direction': rec['direction'],
                        'remaining_quantity': rec['remaining_quantity'],
                        'plan_revision': rec.get('plan_revision'),
                    }
                    for rec in records
                    if rec.get('record_type') == 'CYCLE' and int(rec.get('remaining_quantity', 0)) > 0
                    and rec.get('takeover_state') not in {'TAKEOVER_PENDING', 'TAKEN_OVER'}
                    and (after is None or rec['position_cycle_id'] > after)
                ),
                key=lambda item: item['position_cycle_id'],
            )
            page = {'positions': rows[:64], 'has_more': len(rows) > 64}
            host._review_close_positions((host._command_binding(), after, bulk), page)
            return
        host.show_home_feedback('正在向执行器查询可平持仓。')
        host._start_job('close_positions', (host._command_binding(), after, bulk))

    def review_close_positions(self, request: tuple[Any, ...], page: Mapping[str, Any]) -> None:
        host = self._host
        binding, after, bulk = request
        if host.view is None or binding != host._command_binding():
            raise TraderError('E_SCOPE', '账户、执行器或参数已变化，请重新查询持仓。')
        rows = page['positions']
        if bulk:
            if page['has_more']:
                raise TraderError('E_WORKBENCH_CAPACITY', '可平持仓超过单次批量平仓上限，请按持仓周期操作。')
            host._confirm_manual_close_all(rows)
            return
        if not rows and after is None:
            raise TraderError('E_SCOPE', '没有可平的自有持仓')
        choices = [
            f"{row['contract_id']} · {host.format_display_cell('direction', row['direction'])} · "
            f"{row['remaining_quantity']} 手 · {row['position_cycle_id']}"
            for row in rows
        ]
        if page['has_more']:
            choices.append('下一页')
        if after is not None:
            choices.append('返回第一页')
        input_dialog = host.input_dialog_cls()
        choice, ok = input_dialog.getItem(host, '选择自有持仓', '持仓周期', choices, editable=False)
        if not ok:
            return
        if host.view is None or binding != host._command_binding():
            raise TraderError('E_SCOPE', '账户、执行器或参数已变化，请重新查询持仓。')
        if choice in {'下一页', '返回第一页'}:
            host._request_close_positions(after=rows[-1]['position_cycle_id'] if choice == '下一页' else None)
            return
        cycle = rows[choices.index(choice)]
        maximum = cycle['remaining_quantity']
        cycle_id = cycle['position_cycle_id']
        parameters = host._manual_close_params(cycle_id, 1, cycle, include_price_mode=True)
        qty, ok = input_dialog.getInt(host, '平选定自有仓', cycle['contract_id'] + ' · 平仓手数', 1, 1, maximum)
        if not ok:
            return
        if host.view is None or binding != host._command_binding():
            raise TraderError('E_SCOPE', '账户、执行器或参数已变化，请重新查询持仓。')
        parameters['quantity'] = qty
        if 'manual_close_price_mode' in host.view['configuration']:
            parameters['price_mode'] = host.dashboard.manual.price_mode()
        host.send('MANUAL_CLOSE', {'scope_type': 'CYCLE', 'scope_ids': [cycle_id]}, parameters)

    def confirm_manual_close_all(self, cycles: Sequence[Mapping[str, Any]]) -> None:
        host = self._host
        if not cycles:
            raise TraderError('E_SCOPE', '没有可平的自有持仓')
        if len(cycles) > 64:
            raise TraderError('E_WORKBENCH_CAPACITY', '可平持仓超过单次批量平仓上限，请按持仓周期操作。')
        target_core = host._target_execution_core()
        positions: dict[str, int] = {}
        for row in cycles:
            cid = row['position_cycle_id']
            rev = host._cycle_target_revision(row)
            key = f'{cid}:rev:{rev}' if target_core and rev is not None else cid
            positions[key] = row['remaining_quantity']
        identity = host._command_binding()
        mode = host.dashboard.manual.price_mode()
        policy_id = host.policy('EXECUTION')
        message = f'按{mode}平掉 {len(positions)} 个自有持仓周期，共 {sum(positions.values())} 手？'
        message_box = host.message_box_cls()
        if message_box.question(host, '平所有自有持仓', message) != message_box.Yes:
            return
        if host.view is None or identity != host._command_binding():
            raise TraderError('E_SCOPE', '账户、执行器或参数已变化，请重新查询持仓。')
        host.send(
            'MANUAL_CLOSE_ALL',
            {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'positions': positions, 'price_mode': mode, 'execution_policy_id': policy_id},
        )

    def set_symbol_entries(self, enabled: bool) -> None:
        host = self._host

        def action() -> None:
            table = host.tables['markets']
            selected = sorted({index.row() for index in table.selectedIndexes() if not table.isRowHidden(index.row())})
            if not selected:
                raise TraderError('E_SCOPE', '请在行情页选择要启停的品种')
            codes = sorted({host.view['markets'][index]['contract_id'] for index in selected})
            scope = {'scope_type': 'CONTRACT', 'scope_ids': codes}
            if host._runtime_command_bus is not None:
                if len(codes) != 1:
                    raise TraderError('E_SCOPE', '请一次确认一个合约的开仓权限')
                origin = 'MANUAL' if host.view['configuration'].get('manual_workbench') else 'STRATEGY'
                state = host.view.get('entry_policies', {}).get(f'{origin}:{codes[0]}', {})
                reason, confirmed = host.input_dialog_cls().getText(host, '调整开仓权限', '请输入操作原因')
                if confirmed and reason.strip():
                    host.send(
                        'SET_ENTRY_POLICY',
                        scope,
                        {
                            'origin': origin,
                            'enabled': enabled,
                            'expected_policy_revision': state.get('revision', '0'),
                            'reason': reason.strip(),
                            'cancel_owned_entry_remainders': not enabled,
                        },
                    )
                return
            if enabled:
                config = host.view['configuration']
                host.send(
                    'ARM_ENTRIES',
                    scope,
                    {
                        'authority_policy_id': host.policy('AUTHORITY'),
                        'rule_set_id': config['rule_set_id'],
                        'config_revision': config['config_revision'],
                    },
                )
            else:
                host.send('PAUSE_NEW_ENTRIES', scope, {'cancel_owned_entry_remainders': True})

        host._action(action)

    def flatten(self) -> None:
        host = self._host

        def action() -> None:
            policy_id = host.policy('EXECUTION')
            is_standalone = bool(host.view and (host.view.get('connection') or {}).get('execution_mode') == 'STANDALONE')
            prompt = (
                '将当前账户自有周期剩余目标设为0并停止策略？'
                if is_standalone
                else '将当前账户所有自有周期的统一剩余目标设为0，并停止新增？外部持仓不会认领。'
            )
            message_box = host.message_box_cls()
            if message_box.question(host, '平仓后停开', prompt) == message_box.Yes:
                host.send(
                    'FLATTEN_THEN_STOP',
                    {'scope_type': 'ACCOUNT', 'scope_ids': []},
                    {'execution_policy_id': policy_id},
                )

        host._action(action)

    def cancel_selected(self) -> None:
        host = self._host
        if host.view is None:
            host.cancel_manual_children([])
            return
        binding = (host.view['account_key'], host.view['kernel_boot_id'])
        selected = host.dashboard.orders.selected_order_ids(binding=binding)
        if not selected and host._diagnostic_sink is not None:
            snapshot_id = host.view.get('snapshot_id') or host.view.get('checkpoint_event_seq') or '0'
            host._diagnostic_sink.record(
                'WORKBENCH_COMMAND_BLOCKED',
                component='COMMAND',
                priority='HIGH',
                reason_code='NO_VISIBLE_ORDER_SELECTION',
                runtime_boot_id=host._boot,
                account_pseudonym=host._diagnostic_account_pseudonym,
                correlation={'snapshot_id': str(snapshot_id)},
                payload={'operation': 'CANCEL_SELECTED'},
            )
        host.cancel_manual_children(selected)

    def cancel_manual_children(self, ids: Sequence[str]) -> None:
        host = self._host
        if not ids:
            host.notice_label.setText('请选择自有委托。')
            return
        available = {order['child_order_id'] for order in (host.view or {}).get('orders', [])}
        if not set(ids) <= available:
            host.notice_label.setText('所选自有委托已变化，请重新选择。')
            return
        host.send('CANCEL_SELECTED', {'scope_type': 'SELECTED_ORDERS', 'scope_ids': ids}, {'child_order_ids': ids})

    def cancel_entries(self) -> None:
        self._host.send('CANCEL_OWNED', {'scope_type': 'OWNED_ORDERS', 'scope_ids': []}, {'include_exits': False})

    def cancel_account(self) -> None:
        host = self._host

        def action() -> None:
            review = host.view['configuration'].get('native_cancel_review', {})
            if not review.get('eligible'):
                raise TraderError('E_FACT_BARRIER', '需要完整的柜台委托范围，且全部活动单必须在人工授权合约内')
            binding = host._command_binding()
            message = (
                f"暂停新增，并撤销账户当前 {review['active_count']} 笔活动委托（含外部单和保护委托）？"
                '已有持仓的保护目标继续生效。'
            )
            message += '\n' + '、'.join(f'{code} {count} 笔' for code, count in sorted(review['by_contract'].items()))
            message_box = host.message_box_cls()
            if message_box.question(host, '确认账户全部撤单', message) == message_box.Yes:
                if host.view is None or binding != host._command_binding():
                    raise TraderError('E_SCOPE', '账户、执行器或参数已变化，请重新核对委托。')
                host.send(
                    'CANCEL_NATIVE_ACCOUNT',
                    {'scope_type': 'ACCOUNT', 'scope_ids': []},
                    {'evidence_hash': review['evidence_hash']},
                )

        host._action(action)

    def reconcile(self) -> None:
        self._host.send(
            'REQUEST_RECONCILIATION',
            {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'requested_scope': 'FULL_ACCOUNT', 'position_cycle_id': None},
        )

    def resolve_cross_day_orders(self) -> None:
        host = self._host
        if host.view is None or host._stale or host.published_snapshot_expired() or host.view.get('truncated'):
            host.notice_label.setText('当前状态非最新完整快照，请等待状态恢复后再执行跨日人工处置。')
            host.show_home_feedback(host.notice_label.text())
            return
        connection = host.view.get('connection') or {}
        review_rows = [
            row
            for row in (connection.get('cross_day_manual_review') or ())
            if isinstance(row, Mapping) and row.get('child_order_id')
        ]
        if not review_rows:
            host.notice_label.setText('当前没有需要跨日人工处置的异常委托。')
            host.show_home_feedback(host.notice_label.text())
            return
        binding = host._command_binding()
        child_ids: list[str] = []
        expected_days: dict[str, str] = {}
        summary_lines: list[str] = []
        for row in review_rows:
            cid = str(row['child_order_id'])
            order_day = str(row.get('native_trading_day') or '')
            if not order_day or cid in expected_days:
                continue
            child_ids.append(cid)
            expected_days[cid] = order_day
            contract_id = str(row.get('contract_id') or '')
            effect = str(row.get('effect') or '')
            direction = str(row.get('direction') or '')
            qty = int(row.get('original_qty') or 0)
            filled = int(row.get('filled_qty') or 0)
            send_state = str(row.get('send_state') or '')
            broker_state = str(row.get('broker_state') or '')
            summary_lines.append(
                f'{cid} · {contract_id} {direction}/{effect} {filled}/{qty}手 '
                f'(交易日 {order_day}, 状态 {send_state}/{broker_state})',
            )
        if not child_ids:
            host.notice_label.setText('跨日异常委托缺少原交易日信息，无法提交人工处置。')
            host.show_home_feedback(host.notice_label.text())
            return
        preview_lines = summary_lines[:10]
        if len(summary_lines) > 10:
            preview_lines.append(f'... 另有 {len(summary_lines) - 10} 笔')
        message = (
            f'确认已人工核对以下 {len(child_ids)} 笔跨交易日异常委托对应的柜台历史委托、成交与当前持仓？\n'
            '提交处置后系统将把这些跨日未结占量标记为已人工处置，策略仍保持安全停开。\n\n'
            + '\n'.join(preview_lines)
        )
        message_box = host.message_box_cls()
        confirm = message_box.warning(
            host,
            '确认跨日异常委托人工处置',
            message,
            message_box.Yes | message_box.No,
            message_box.No,
        )
        if confirm != message_box.Yes:
            return
        note_text, ok = host.input_dialog_cls().getText(
            host,
            '跨日处置备注',
            '填写柜台核对依据或处置说明（可留空，最多 256 字）：',
        )
        if not ok:
            return
        note = note_text.strip()
        if len(note) > 256:
            host.notice_label.setText('跨日处置备注不能超过 256 个字符，未提交。')
            host.show_home_feedback(host.notice_label.text())
            return
        if host.view is None or host._stale or binding != host._command_binding():
            host.notice_label.setText('账户、执行器或跨日委托状态已变化，请重新核对后再提交。')
            host.show_home_feedback(host.notice_label.text())
            return
        host.send(
            'REQUEST_RECONCILIATION',
            {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {
                'cross_day_manual_resolve': {
                    'child_order_ids': child_ids,
                    'expected_order_days': expected_days,
                    'operator_confirmed': True,
                    'resolution_note': note or None,
                },
            },
        )

    def dispose_startup_pending(self) -> None:
        host = self._host
        if host.view is None or host._stale or host.published_snapshot_expired() or host.view.get('truncated'):
            host.notice_label.setText('当前状态非最新完整快照，请等待状态恢复后再处置待核对持仓。')
            host.show_home_feedback(host.notice_label.text())
            return
        connection = host.view.get('connection') or {}
        pending_rows = [
            row
            for row in (connection.get('startup_evidence_pending') or ())
            if isinstance(row, Mapping)
            and row.get('contract_id')
            and (int(row.get('actual_long') or 0) > 0 or int(row.get('actual_short') or 0) > 0)
        ]
        if not pending_rows:
            host.notice_label.setText('当前没有需要处置持仓的待核对合约；如缺少成交或 K 线证据，请点击“重新核对”。')
            host.show_home_feedback(host.notice_label.text())
            return
        binding = host._command_binding()
        input_dialog = host.input_dialog_cls()
        if len(pending_rows) == 1:
            chosen = pending_rows[0]
        else:
            labels = [
                f"{row['contract_id']} (多 {int(row.get('actual_long') or 0)} / 空 {int(row.get('actual_short') or 0)})"
                for row in pending_rows
            ]
            label, ok = input_dialog.getItem(host, '选择待核对合约', '请选择要处置持仓的合约：', labels, 0, False)
            if not ok:
                return
            chosen = pending_rows[labels.index(label)]
        cid = str(chosen['contract_id'])
        actual_long = int(chosen.get('actual_long') or 0)
        actual_short = int(chosen.get('actual_short') or 0)
        mode_labels = ['人工平仓（立即按限价平仓）', '明确授权收敛至 0（策略启动后自动平清）']
        mode_label, ok = input_dialog.getItem(host, f'处置待核对持仓 · {cid}', '选择处置方式：', mode_labels, 0, False)
        if not ok:
            return
        mode = 'MANUAL_CLOSE' if mode_labels.index(mode_label) == 0 else 'AUTHORIZE_CONVERGENCE'
        if actual_long > 0 and actual_short > 0:
            side_labels = [f'双向全部（多 {actual_long} / 空 {actual_short}）', f'仅平多头（{actual_long} 手）', f'仅平空头（{actual_short} 手）']
            side_label, ok = input_dialog.getItem(host, f'选择方向 · {cid}', '请选择处置方向：', side_labels, 0, False)
            if not ok:
                return
            side = ('BOTH', 'LONG', 'SHORT')[side_labels.index(side_label)]
        else:
            side = 'LONG' if actual_long > 0 else 'SHORT'
        close_qty: int | None = None
        price_mode: str | None = None
        if mode == 'MANUAL_CLOSE':
            if side in {'LONG', 'SHORT'}:
                side_qty = actual_long if side == 'LONG' else actual_short
                qty_val, ok = input_dialog.getInt(
                    host,
                    f'人工平仓手数 · {cid}',
                    f'{"多头" if side == "LONG" else "空头"}平仓手数（最多 {side_qty} 手）：',
                    side_qty,
                    1,
                    side_qty,
                )
                if not ok:
                    return
                close_qty = int(qty_val)
            price_modes = ['对手价', '最新价', '排队价']
            pm_label, ok = input_dialog.getItem(host, f'选择平仓价格 · {cid}', '平仓价格模式：', price_modes, 0, False)
            if not ok:
                return
            price_mode = pm_label
        action_desc = (
            f'人工平仓（{side}，{close_qty if close_qty is not None else "全部"} 手，{price_mode}）'
            if mode == 'MANUAL_CLOSE'
            else f'明确授权在策略启动后将 {side} 收敛至 0'
        )
        message = (
            f'确认对启动证据待核对合约 {cid}（实多 {actual_long} / 实空 {actual_short} 手）执行：\n'
            f'{action_desc}\n\n'
            '注意：本操作仅用于处置当前持仓，不会清除未确认成交证据、业务日停或当日自动开仓限制。'
        )
        message_box = host.message_box_cls()
        if message_box.warning(host, '确认处置待核对持仓', message, message_box.Yes | message_box.No, message_box.No) != message_box.Yes:
            return
        if host.view is None or host._stale or binding != host._command_binding():
            host.notice_label.setText('账户、执行器或参数已变化，请重新核对后再提交。')
            host.show_home_feedback(host.notice_label.text())
            return
        payload: dict[str, Any] = {
            'contract_id': cid,
            'mode': mode,
            'side': side,
            'expected_long_qty': actual_long,
            'expected_short_qty': actual_short,
            'operator_confirmed': True,
        }
        if close_qty is not None:
            payload['quantity'] = close_qty
        if price_mode is not None:
            payload['price_mode'] = price_mode
        host.send(
            'REQUEST_RECONCILIATION',
            {'scope_type': 'ACCOUNT', 'scope_ids': []},
            {'startup_pending_dispose': payload},
        )

    def query_order_archive(self) -> None:
        host = self._host
        message_box = host.message_box_cls()
        if (
            message_box.question(
                host,
                '查询原单留档',
                '查找缺失原单已有的完整终态记录。核对通过后，原内核可以继续管理原退出。',
            )
            == message_box.Yes
        ):
            host.send(
                'REQUEST_RECONCILIATION',
                {'scope_type': 'ACCOUNT', 'scope_ids': []},
                {'requested_scope': 'FULL_ACCOUNT', 'position_cycle_id': None, 'query_order_archive': True},
            )

    def import_historical_orders(self) -> None:
        host = self._host

        def action() -> None:
            filename, _ = host.file_dialog_cls().getOpenFileName(
                host, '选择已核对的柜台终态证据', '', 'JSON (*.json)',
            )
            if not filename:
                return
            with Path(filename).open('rb') as stream:
                raw = stream.read(131073)
            if len(raw) > 131072:
                raise TraderError('E_SCHEMA', '历史证据文件过大')
            packet = strict_loads(raw)
            if packet['account_key'] != host.view['account_key']:
                raise TraderError('E_SCOPE', '文件账户与当前工作台不符')
            message = (
                f"柜台来源 {packet['statement_reference']}\n"
                f"核对 {len(packet['orders'])} 笔历史原单及其逐笔成交。确认这些记录来自当前账户的柜台终态证据？"
            )
            message_box = host.message_box_cls()
            if message_box.question(host, '确认历史原单证据', message) == message_box.Yes:
                host.send(
                    'REQUEST_RECONCILIATION',
                    {'scope_type': 'ACCOUNT', 'scope_ids': []},
                    {'requested_scope': 'FULL_ACCOUNT', 'position_cycle_id': None, 'historical_orders': packet},
                )

        host._action(action)

    def receipt(self) -> None:
        host = self._host
        if host.receipt_identity is not None:
            host._start_job('status', host.receipt_identity)

    def manual_open(self, direction: str) -> None:
        host = self._host

        def action() -> None:
            config = host.view['configuration']
            input_dialog = host.input_dialog_cls()
            if config.get('manual_workbench'):
                code, ok = input_dialog.getItem(host, '人工开仓', '合约', config['scoped_contracts'], 0, False)
                if not ok:
                    return
                qty, ok = input_dialog.getInt(host, '人工开仓', code + ' · 手数', 1, 1, 2147483647)
                if not ok:
                    return
                price, ok = input_dialog.getText(
                    host, '人工限价', f"{code} · {'开多' if direction == 'LONG' else '开空'} {qty}手 · 限价",
                )
                if ok:
                    host.send(
                        'MANUAL_OPEN',
                        {'scope_type': 'CONTRACT', 'scope_ids': [code]},
                        {
                            'contract_id': code,
                            'direction': direction,
                            'quantity': qty,
                            'limit_price': price,
                            'order_policy_id': host.policy('EXECUTION'),
                            'protection_plan': None,
                        },
                    )
                return
            file, _ = host.file_dialog_cls().getOpenFileName(
                host, '选择已审批的人工计划（不从预览参数生成权限）', '', 'JSON (*.json)',
            )
            if not file:
                return
            path = Path(file)
            if path.stat().st_size > 65536:
                raise TraderError('E_SCHEMA', '计划文件过大')
            plan = strict_loads(path.read_bytes())
            if plan.get('direction') != direction or plan.get('account_key') != host.view['account_key']:
                raise TraderError('E_SCOPE', '计划账户或方向不符')
            binding = host._command_binding()
            price, ok = input_dialog.getText(
                host, '人工限价', f"{plan['contract_id']} · {plan['initial_open_quantity']}手 · 限价",
            )
            if ok:
                if host.view is None or binding != host._command_binding():
                    raise TraderError('E_SCOPE', '账户、执行器或参数已变化，请重新核对人工开仓计划。')
                host.send(
                    'MANUAL_OPEN',
                    {'scope_type': 'CONTRACT', 'scope_ids': [plan['contract_id']]},
                    {
                        'contract_id': plan['contract_id'],
                        'direction': direction,
                        'quantity': plan['initial_open_quantity'],
                        'limit_price': price,
                        'order_policy_id': host.policy('EXECUTION'),
                        'protection_plan': plan,
                    },
                )

        host._action(action)

    def submit_manual(self, code: str, direction: str, qty: int, price: str) -> None:
        host = self._host

        def action() -> None:
            from online_trader.domain.values import decimal_value

            if host._stale or not host.view or not host.view['configuration'].get('manual_workbench'):
                raise TraderError('E_NOT_READY', '当前执行范围未启用人工开仓')
            if code not in host.view['configuration']['scoped_contracts']:
                raise TraderError('E_SCOPE', '请选择已授权的合约')
            limit = price
            if price in {'', '0', 'OPPONENT'}:
                quote = next(
                    (row for row in host.view.get('markets', []) if row['contract_id'] == code and row.get('fresh')),
                    None,
                )
                field = ('ask1' if direction == 'LONG' else 'bid1') if price == 'OPPONENT' else 'last'
                if quote is None or quote.get(field) is None:
                    raise TraderError('E_NOT_READY', '所选合约没有新鲜的下单报价')
                limit = quote[field]
            decimal_value(limit, positive=True)
            binding = host._command_binding()
            message_box = host.message_box_cls()
            if (
                message_box.question(
                    host,
                    '确认人工开仓',
                    f"{code} · {'开多' if direction == 'LONG' else '开空'} {qty} 手 · 限价 {limit}",
                )
                == message_box.Yes
            ):
                if host.view is None or binding != host._command_binding():
                    raise TraderError('E_SCOPE', '账户、执行器或参数已变化，请重新确认开仓。')
                host.send(
                    'MANUAL_OPEN',
                    {'scope_type': 'CONTRACT', 'scope_ids': [code]},
                    {
                        'contract_id': code,
                        'direction': direction,
                        'quantity': qty,
                        'limit_price': limit,
                        'order_policy_id': host.policy('EXECUTION'),
                        'protection_plan': None,
                    },
                )

        host._action(action)

    def adopt_selected(self, *, lot_review: bool = False) -> None:
        host = self._host

        def action() -> None:
            selected = host.tables['external_positions'].selectionModel().selectedRows()
            if len(selected) != 1:
                raise TraderError('E_SCOPE', '请选择一条柜台持仓')
            index = selected[0].row()
            rows = host.view.get('external_positions', [])
            field = 'lot_review_available' if lot_review else 'eligible'
            if not 0 <= index < len(rows) or not rows[index].get(field, False):
                raise TraderError('E_SCOPE', '请选择一条当前可接管的柜台持仓')
            row = rows[index]
            code = row['contract_id']
            positions: list[str] = []
            params: dict[str, Any] = {key: row[key] for key in ('contract_id', 'direction', 'evidence_hash')}
            if lot_review:
                filename, _ = host.file_dialog_cls().getOpenFileName(
                    host, '选择已审核的原批次存续明细', '', 'JSON (*.json)',
                )
                if not filename:
                    return
                with Path(filename).open('rb') as stream:
                    raw = stream.read(131073)
                if len(raw) > 131072:
                    raise TraderError('E_SCHEMA', '批次证据文件过大')
                proof = strict_loads(raw)
                if proof['contract_id'] != code or proof['account_key'] != host.view['account_key']:
                    raise TraderError('E_SCOPE', '文件与所选账户或合约不符')
                params['lot_review'] = proof
                positions = [f"柜台来源 {proof['statement_reference']}"]
                for item in proof['original_lots']:
                    lot = row['original_lots'][item['lot_key']]
                    if lot['quantity'] != item['remaining_quantity']:
                        positions.append(
                            f"原批次 {item['lot_key']} · {lot['quantity']} → {item['remaining_quantity']} 手",
                        )
                positions.extend(
                    f"替换成交 {item['trade_id']} · {item['remaining_quantity']} 手"
                    for item in proof['replacement_lots']
                )
            for side, bucket in row['additions'].items():
                label = '多' if side == 'long' else '空'
                positions.append(
                    f"新增{label}仓周期 · 今 {bucket['today']} 手 · 昨 {bucket['historical']} 手 · "
                    f"保护参考价 {bucket['reference_price']}",
                )
            for reduction in row['reductions']:
                label = '今' if reduction['bucket'] == 'today' else '昨'
                positions.append(f"调减 {reduction['position_cycle_id']} · {label}仓 {reduction['quantity']} 手")
            message = (
                f'确认 {code} 的柜台持仓差异并暂停新增？\n'
                + '\n'.join(positions or ['持仓数量一致，仅确认本次外部委托变化。'])
            )
            message_box = host.message_box_cls()
            if message_box.question(host, '确认持仓归属调整', message) == message_box.Yes:
                host.send('ADOPT_EXTERNAL_POSITION', {'scope_type': 'CONTRACT', 'scope_ids': [code]}, params)

        host._action(action)
