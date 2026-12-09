"""Runtime IPC attachment, subscription callbacks, command-bus tracking, and recovery state machine."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import time
from typing import Any

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import QMessageBox

from online_trader.desktop.runtime_client.state import OWNER_RECHECK_OPERATIONS
from online_trader.desktop.workbench_shell.host import RuntimeBridgeHost
from online_trader.errors import TraderError
from online_trader.runtime.market_latency import append_latency
from online_trader.transport.status_client import StatusClient
from online_trader.transport.workbench_snapshot import MAX_AGE_NS, read_workbench_publication


RECONNECT_TIMEOUT_NS = 30_000_000_000
CONNECTION_ERRORS = frozenset({'E_TIMEOUT', 'E_PIPE', 'E_PIPE_CLOSED'})


class WorkbenchRequest(QThread):
    result = Signal(object)
    failed = Signal(object)

    def __init__(
        self,
        pipe: str,
        factory: Any,
        action: str,
        args: Any,
        account_key: str | None,
        boot: str | None,
        *,
        publication_after_ns: int = 0,
        direct_refresh: bool = False,
    ) -> None:
        super().__init__()
        self.pipe = pipe
        self.factory = factory
        self.action = action
        self.args = args
        self.account_key = account_key
        self.boot = boot
        self.publication_after_ns = publication_after_ns
        self.direct_refresh = direct_refresh
        self._arm_receipt_from_lookup = False

    def run(self) -> None:
        client = None
        previous_receipt = None
        try:
            if self.action == 'refresh' and self.factory is StatusClient and not self.direct_refresh:
                value = read_workbench_publication(self.pipe, self.account_key)
                if value is not None and value['published_ns'] >= self.publication_after_ns:
                    if not self.isInterruptionRequested():
                        self.result.emit({'action': self.action, 'value': value})
                    return
            client = self.factory(
                self.pipe, expected_account_key=self.account_key, expected_kernel_boot_id=self.boot,
            )
            if self.action == 'refresh':
                requested_ns = time.monotonic_ns()
                view = client.workbench()
                metadata = client.last_metadata
                base = view.get('status_projection')
                if base is None:
                    client.expected_kernel_boot_id = metadata['kernel_boot_id']
                    base = client.snapshot()
                    metadata = client.last_metadata
                accounts = [row for row in base['records'] if row['record_type'] == 'ACCOUNT']
                if (len(accounts) != 1 or accounts[0]['record_id'] != view['account_key']
                        or accounts[0]['record_revision'] != view['checkpoint_event_seq']
                        or metadata['kernel_boot_id'] != view['kernel_boot_id']):
                    raise TraderError('E_SNAPSHOT', '账户与工作台快照版本不一致，请重新刷新。')
                value = {'base': base, 'metadata': metadata, 'view': view, 'published_ns': requested_ns}
            elif self.action == 'status':
                value = client.command_status(self.args)
            elif self.action == 'monitor':
                value = {'monitor': client.workbench_monitor(), 'metadata': client.last_metadata}
            elif self.action == 'close_positions':
                value = client.workbench_positions(self.args[1])
            elif self.action == 'recover':
                raise TraderError('E_UNSUPPORTED', 'Legacy recovery path has been retired')
            else:
                if self.args[0] != 'ARM_ENTRIES':
                    value = client.command(*self.args)
                else:
                    value = self._submit_arm(client)
                if (self.args[0] == 'ARM_ENTRIES' and value['status'] == 'REJECTED'
                        and value['error_code'] == 'E_CONTEXT_EXPIRED' and not self._arm_receipt_from_lookup
                        and not self.isInterruptionRequested()):
                    try:
                        view = client.workbench()
                    except TraderError:
                        view = None
                    if view is not None and self._can_reissue_arm(view) and not self.isInterruptionRequested():
                        previous_receipt = value
                        client.last_command = None
                        value = self._submit_arm(client)
            if not self.isInterruptionRequested():
                self.result.emit({'action': self.action, 'value': value, 'previous_receipt': previous_receipt})
        except Exception as error:
            if not self.isInterruptionRequested():
                self.failed.emit({
                    'code': getattr(error, 'code', 'E_INTERNAL'),
                    'identity': None if client is None else client.last_command,
                    'reason': str(error) if isinstance(error, TraderError) else None,
                    'previous_receipt': previous_receipt,
                })

    def _submit_arm(self, client: Any) -> Any:
        try:
            return client.command(*self.args)
        except TraderError as error:
            if error.code not in CONNECTION_ERRORS or client.last_command is None or self.isInterruptionRequested():
                raise
            receipt = client.command_status(client.last_command)
            # A timeout only permits reading the original receipt.
            self._arm_receipt_from_lookup = True
            return receipt

    def _can_reissue_arm(self, view: Mapping[str, Any]) -> bool:
        parameters = self.args[2]
        config, connection = view['configuration'], view['connection']
        return (
            self.account_key == view['account_key'] and self.boot == view['kernel_boot_id']
            and view['entry_authority'] == 'DISARMED' and not view['truncated']
            and config['rule_set_id'] == parameters['rule_set_id']
            and config['config_revision'] == parameters['config_revision']
            and {'policy_kind': 'AUTHORITY', 'policy_id': parameters['authority_policy_id']} in view['policies']
            and not config.get('strategy_stop_requested') and not config.get('stop_cancel_pending')
            and connection['broker_connected'] and connection['synchronized']
            and not any(connection[key] for key in ('fault', 'recovery_required', 'storage_failed', 'clock_fault'))
        )


class WorkbenchRuntimeBridge:
    """Coordinate Runtime IPC attachment, pending commands, snapshot freshness, and reconnect recovery."""

    def __init__(self, host: RuntimeBridgeHost) -> None:
        self._host = host

    def _message_box_cls(self) -> type[Any]:
        resolver = getattr(self._host, 'message_box_cls', None)
        return resolver() if callable(resolver) else QMessageBox

    def attach_runtime_pipe(self, pipe_name: str) -> None:
        from online_trader.desktop.runtime_client import (
            ClientStateStore, CommandBus, RuntimeClientCoordinator,
        )

        host = self._host
        host._detach_runtime_client()
        host.pipe_name = pipe_name
        host._runtime_shutdown_verified = False
        host._owner_lifecycle = None
        host._owner_crash_notified_boot = None
        client_store = ClientStateStore(host)
        coordinator = RuntimeClientCoordinator(
            pipe_name,
            client_store,
            host,
            get_history_context=host.resolve_history_sync_context,
            get_runtime_root=host.resolve_runtime_root,
        )
        command_bus = CommandBus(coordinator, client_store, host)
        client_store.runtime_changed.connect(host._runtime_client_state_changed)
        client_store.connection_changed.connect(host._runtime_client_connection_changed)
        coordinator.publication_observed.connect(host._runtime_observed)
        coordinator.lifecycle_changed.connect(host._runtime_lifecycle_changed)
        coordinator.query_result.connect(host._runtime_query_result)
        coordinator.query_failed.connect(host._runtime_query_failed)
        command_bus.command_changed.connect(host._runtime_command_changed)
        command_bus.feedback.connect(host.show_home_feedback)
        host._runtime_client_store = client_store
        host._runtime_coordinator = coordinator
        host._runtime_command_bus = command_bus
        # The first generic disable pass ran before the Runtime command
        # path existed and therefore preserved the legacy "start without
        # a view" affordance.  Re-evaluate with the fail-closed Runtime
        # store before any subscription baseline can arrive.
        host._enable_commands(False)
        coordinator.start()

    def detach_runtime_client(self) -> None:
        host = self._host
        host._pending_parameter_command_ids.clear()
        host._pending_hot_add_profile = None
        host._pending_parameter_fallback.clear()
        if host._runtime_coordinator is not None:
            host._runtime_coordinator.close()
            host._runtime_coordinator.deleteLater()
        host._runtime_coordinator = None
        if host._runtime_command_bus is not None:
            host._runtime_command_bus.deleteLater()
        host._runtime_command_bus = None
        if host._runtime_client_store is not None:
            host._runtime_client_store.deleteLater()
        host._runtime_client_store = None
        host.pipe_name = None

    def start_job(self, action: str, args: Any = None) -> None:
        host = self._host
        if host._closing:
            return
        if host._runtime_command_bus is not None:
            if action == 'refresh':
                if host._runtime_client_store.connection_state.value != 'READY':
                    host.show_home_feedback('正在等待 Runtime 状态流重新同步。')
            elif action == 'command':
                host._start_runtime_submit(*args)
            elif action == 'status':
                host._start_runtime_receipt(args)
            else:
                host.show_home_feedback('此操作尚未提供独立运行时入口。')
            return
        if host._runtime_mode:
            if action == 'refresh':
                host.show_home_feedback('当前尚未连接到 Runtime，请切换账号或重新启动连接。')
            else:
                host.show_home_feedback('当前尚未连接到 Runtime，无法提交控制操作。')
            return
        if (action == 'command' and host.published_snapshot_expired()
                and args[0] not in OWNER_RECHECK_OPERATIONS):
            host._stale = True
            host._enable_commands(False)
            host.show_home_feedback('上次确认的快照已过期，请等待更新。')
            return
        if host._worker is not None:
            if action != 'refresh':
                if host._worker.action == 'refresh' and host._deferred_request is None and host.view is not None:
                    host._deferred_request = (host._command_binding(), action, args)
                    host.notice_label.setText('请求已接收，等待当前刷新完成。')
                else:
                    host.notice_label.setText('当前请求仍在处理，请等待回执。')
                host.show_home_feedback(host.notice_label.text())
            return
        if host.pipe_name is None:
            host.notice_label.setText('请在账户管理中新增并选择账户。')
            return
        if action != 'refresh':
            host.refresh_button.setEnabled(False)
            host._enable_commands(False)
        account = (
            host.paired_account_key
            or (
                host.selected_account['account_key']
                if host.selected_account is not None
                else host.view['account_key'] if host.view is not None else None
            )
        )
        direct_refresh = action == 'refresh' and host._connection_retry_pending
        if direct_refresh:
            host._connection_retry_pending = False
        boot = args[2][1] if action == 'recover' else None if action == 'refresh' else host._boot
        worker = WorkbenchRequest(
            host.pipe_name, host._factory, action, args, account, boot,
            publication_after_ns=host._publication_after_ns, direct_refresh=direct_refresh,
        )
        host._worker = worker
        if action == 'recover':
            host.dashboard.accounts.set_recovery_busy(True)
        worker.result.connect(host._job_result)
        worker.failed.connect(host._job_failed)
        worker.finished.connect(host._finished)
        worker.start()

    def runtime_updated(self, result: Mapping[str, Any]) -> None:
        host = self._host
        incoming = result.get('value', {}).get('view', {})
        if host._boot is not None and incoming.get('kernel_boot_id') != host._boot:
            host.show_home_feedback('Runtime 已重启，正在重新核对当前状态。')
        host._job_result(result)
        host._sync_runtime_pending()
        host.dashboard.account_history.ensure_account_history()
        host._enable_commands(not host._closing and not host._stale and not host.view['truncated'])

    def runtime_client_state_changed(self, state: Mapping[str, Any]) -> None:
        host = self._host
        if host._closing:
            return
        stamp = host._runtime_client_store.published_ns
        value = dict(state) | {
            'published_ns': stamp,
            'metadata': {
                'kernel_boot_id': state['view']['kernel_boot_id'],
                'received_at_utc': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
            },
        }
        if host._diagnostic_sink is not None:
            view = state['view']
            boot_id = view.get('kernel_boot_id')
            if host._diagnostic_account_pseudonym is None and host._runtime_root is not None:
                account_key = view.get('account_key')
                if isinstance(account_key, str) and account_key:
                    try:
                        from online_trader.diagnostics import account_pseudonym
                        host._diagnostic_account_pseudonym = account_pseudonym(
                            host._runtime_root, account_key,
                        )
                    except Exception:
                        pass
            configuration = view.get('configuration') or {}
            signature = (
                boot_id,
                str(configuration.get('config_revision') or '0'),
                view.get('entry_authority'),
                bool(view.get('truncated')),
                len(view.get('cycles') or ()),
                len(view.get('orders') or ()),
            )
            now_ns = time.monotonic_ns()
            changed = signature != host._diagnostic_snapshot_signature
            if changed or now_ns - host._diagnostic_snapshot_summary_ns >= 30_000_000_000:
                host._diagnostic_sink.record(
                    'WORKBENCH_SNAPSHOT_CHANGED' if changed else 'WORKBENCH_SNAPSHOT_SUMMARY',
                    component='PROJECTION', priority='HIGH' if changed else 'LOW',
                    runtime_boot_id=boot_id,
                    account_pseudonym=host._diagnostic_account_pseudonym,
                    configuration_revision=signature[1],
                    correlation={
                        'snapshot_id': str(view.get('snapshot_id') or view.get('checkpoint_event_seq') or '0'),
                    },
                    payload={
                        'entry_authority': signature[2],
                        'truncated': signature[3],
                        'cycle_count': signature[4],
                        'order_count': signature[5],
                    },
                )
                host._diagnostic_snapshot_signature = signature
                host._diagnostic_snapshot_summary_ns = now_ns
        host._runtime_updated({
            'action': 'refresh',
            'value': value,
            'changed_domains': host._runtime_client_store.last_changed_domains,
        })

    def runtime_client_connection_changed(self, state: str, reason: str) -> None:
        host = self._host
        signature = (str(state), str(reason or ''))
        if host._diagnostic_sink is not None and signature != host._diagnostic_connection_signature:
            host._diagnostic_sink.record(
                'WORKBENCH_CONNECTION_CHANGED', component='IPC',
                severity='INFO' if state == 'READY' else 'WARNING', priority='HIGH',
                runtime_boot_id=host._boot,
                account_pseudonym=host._diagnostic_account_pseudonym,
                payload={'connection_state': str(state), 'reason': str(reason or '')},
            )
            host._diagnostic_connection_signature = signature
        if host._closing or state == 'READY':
            if state == 'READY':
                host._owner_lifecycle = None
            return
        host._runtime_unavailable(reason or state)

    def runtime_command_changed(self, pending: Any) -> None:
        host = self._host
        if host._closing:
            return
        if host._diagnostic_sink is not None:
            receipt = dict(pending.receipt) if pending.receipt is not None else {}
            host._diagnostic_sink.record(
                'WORKBENCH_COMMAND_CHANGED', component='COMMAND', priority='HIGH',
                runtime_boot_id=host._boot,
                account_pseudonym=host._diagnostic_account_pseudonym,
                correlation={'command_id': pending.command_id},
                payload={
                    'operation': pending.operation,
                    'status': pending.status.value,
                    'reason': pending.reason,
                    'receipt_status': receipt.get('status'),
                },
            )
        if pending.receipt is not None:
            receipt = dict(pending.receipt)
            host.receipt_identity = {key: receipt[key] for key in ('command_id', 'payload_hash') if key in receipt}
            host._publication_after_ns = time.monotonic_ns()
            host._show_receipt(receipt)
            if pending.status.value in {'COMPLETED', 'REJECTED'}:
                host.receipt_identity = None
        elif pending.status.value != 'LOCAL_NOT_ENQUEUED' and pending.reason != 'USER_ACKNOWLEDGED_UNKNOWN':
            host.receipt_identity = {'command_id': pending.command_id}
        is_param_cmd = (
            pending.command_id in host._pending_parameter_command_ids
            or pending.operation == 'SAVE_DSV_PARAMETERS'
        )
        if is_param_cmd and pending.status.value in {'COMPLETED', 'REJECTED'}:
            host._pending_parameter_command_ids.discard(pending.command_id)
            fallback = host._pending_parameter_fallback.pop(pending.command_id, None)
            if pending.reason == 'USER_ACKNOWLEDGED_UNKNOWN':
                if fallback is not None:
                    host._pending_focus_contracts = ()
                host.dashboard.set_parameter_feedback('已解除原参数保存命令的本地锁定，请以当前工作台显示的有效参数为准。')
                if host.view is not None:
                    host.render_view()
            elif pending.status.value == 'COMPLETED':
                if fallback is not None:
                    host.dashboard.set_parameter_feedback('新合约已加入运行中策略，正在监控面板同步行情。')
                else:
                    host.dashboard.set_parameter_feedback('参数已保存并立即生效。')
            else:
                if fallback is not None:
                    host._pending_focus_contracts = ()
                reason = (pending.receipt or {}).get('reason') or pending.reason or '保存未通过校验'
                receipt_code = (pending.receipt or {}).get('error_code') or ''
                invalid_contract_rejection = (
                    receipt_code == 'E_INVALID_CONTRACT'
                    or 'E_INVALID_CONTRACT' in str(reason)
                    or any(token in str(reason) for token in ('已到期', '不存在', '不是已确认的期货合约', '合约身份', '合约乘数'))
                )
                host.dashboard.set_parameter_feedback(f'参数保存未生效：{reason}', error=True)
                store = None
                if fallback is not None and not invalid_contract_rejection:
                    try:
                        store, _ = host._portable_store_and_account()
                    except (TraderError, OSError) as error:
                        host.dashboard.set_parameter_feedback(
                            f'参数保存未生效：{reason}（读取启动配置存储失败：{error}）', error=True,
                        )
                        store = None
                message_box = self._message_box_cls()
                if store is not None:
                    box = message_box(host)
                    box.setIcon(message_box.Icon.Warning)
                    box.setWindowTitle('热新增合约未生效')
                    box.setText(
                        f'运行时未能直接加入新合约：{reason}\n\n'
                        '是否先保存到本地启动配置（OnlineTrader-overrides.json），待下次安全重启后生效？'
                    )
                    save_btn = box.addButton('保存为下次启动配置', message_box.ButtonRole.AcceptRole)
                    box.addButton('取消', message_box.ButtonRole.RejectRole)
                    box.exec()
                    if box.clickedButton() is save_btn:
                        host._persist_next_boot_profile(store, fallback)
                elif invalid_contract_rejection or host.dashboard.is_parameter_tab_active():
                    message_box.warning(host, '保存参数未生效', f'后台拒绝了本次参数保存：\n{reason}')
        elif is_param_cmd and pending.status.value in {'SUBMISSION_UNKNOWN', 'OUTCOME_UNKNOWN'}:
            reason = pending.reason or '结果未知'
            host.dashboard.set_parameter_feedback(
                f'参数提交结果未知（{reason}），请查询回执或核对后解除锁定。',
                error=True,
            )
        host._sync_runtime_pending()
        host._enable_commands(
            not host._closing and not host._stale and host.view is not None and not host.view['truncated'],
        )

    def sync_runtime_pending(self) -> None:
        host = self._host
        bus = host._runtime_command_bus
        if bus is None or host.view is None:
            return
        rows = sorted(
            (item for item in bus.store.pending.values() if item.account_key == host.view['account_key']),
            key=lambda item: item.command_id,
        )
        if rows:
            current = next(
                (
                    item for item in rows
                    if host.receipt_identity is not None and item.command_id == host.receipt_identity.get('command_id')
                ),
                rows[0],
            )
            host.receipt_identity = {'command_id': current.command_id}
        elif host.receipt_identity is not None and 'payload_hash' not in host.receipt_identity:
            host.receipt_identity = None

    def enqueue_runtime_history(self, request: Mapping[str, Any]) -> None:
        host = self._host
        coordinator = host._runtime_coordinator
        if coordinator is None or host._closing:
            raise TraderError('E_RUNTIME_CONNECTION', 'Runtime history query is unavailable')
        coordinator.queries.enqueue(request)

    def runtime_query_result(self, response: Mapping[str, Any]) -> None:
        host = self._host
        if host._closing:
            return
        kind = response.get('kind')
        if kind == 'history':
            host.dashboard.account_history.apply_account_history(response)
        elif kind == 'account':
            host.dashboard.account_history.apply_live_account_snapshot(response)

    def runtime_query_failed(self, response: Mapping[str, Any]) -> None:
        host = self._host
        if host._closing:
            return
        kind = response.get('kind')
        if kind == 'history':
            host.dashboard.account_history.fail_account_history(response)
        elif kind == 'account':
            host.dashboard.account_history.fail_live_account_snapshot(response)

    def refresh_history_reports(self) -> None:
        from online_trader.desktop.reports import StandaloneReportsWindow

        reports = self._host._reports_window
        if isinstance(reports, StandaloneReportsWindow) and reports.isVisible():
            reports.refresh()

    def runtime_observed(self, stamp: int) -> None:
        host = self._host
        if host._closing or host.view is None:
            return
        host.snapshot_published_ns = stamp
        if host._stale and not host.published_snapshot_expired():
            host._stale = False
            if host._diagnostic_sink is not None:
                host._diagnostic_sink.record(
                    'WORKBENCH_SNAPSHOT_RECOVERED', component='PROJECTION', priority='HIGH',
                    runtime_boot_id=host._boot,
                    account_pseudonym=host._diagnostic_account_pseudonym,
                )
            host.render_view()
            host._enable_commands(not host.view['truncated'])

    def runtime_unavailable(self, code: str) -> None:
        host = self._host
        if host._closing:
            return
        # A subscription reconnect must not make a still-current publication
        # flash between READY and STALE.  The subscription retries continuously; if
        # the outage persists, a later failure will cross MAX_AGE_NS and take
        # the existing fail-closed path below.
        if host.view is not None and not host.published_snapshot_expired():
            return
        became_stale = not host._stale
        host._stale = True
        if host.connection_recovery_source == 'broker':
            host._observe_connection_recovery(None)
        if became_stale and host._diagnostic_sink is not None:
            host._diagnostic_sink.record(
                'WORKBENCH_SNAPSHOT_EXPIRED', component='PROJECTION',
                severity='WARNING', priority='HIGH', reason_code='SNAPSHOT_EXPIRED',
                runtime_boot_id=host._boot,
                account_pseudonym=host._diagnostic_account_pseudonym,
                payload={'snapshot_age_seconds': host.published_snapshot_age()},
            )
        host._enable_commands(False)
        lifecycle_state = (host._owner_lifecycle or {}).get('state')
        if lifecycle_state not in {'OWNER_CRASHED', 'OWNER_STOPPED'}:
            host.show_home_feedback(f'工作台未收到最新投影，正在确认后台 Runtime 状态 · {code}')
        # A stale client projection is a Workbench/view condition, not a market
        # quote verdict.  Repaint immediately so the last owner quote cannot
        # remain labelled as current or be mistaken for an owner-side entry
        # refusal while the subscription reconnects.
        if host.view is not None:
            host.render_view()

    def runtime_lifecycle_changed(self, lifecycle: Any) -> None:
        host = self._host
        if host._closing or not isinstance(lifecycle, dict):
            return
        state = lifecycle.get('state')
        if state == 'OWNER_REPLACED':
            pipe = lifecycle.get('pipe')
            if isinstance(pipe, str) and pipe:
                host._owner_lifecycle = None
                host._stale = True
                host._observe_connection_recovery(None)
                host.show_home_feedback('检测到新启动的 Runtime 实例，正在连接...')
                QTimer.singleShot(0, lambda p=pipe: host._attach_runtime_pipe(p))
            return
        if state == 'HEALTHY':
            host._owner_lifecycle = None
            return
        host._owner_lifecycle = dict(lifecycle)
        if state in {'OWNER_CRASHED', 'OWNER_STOPPED'}:
            host._observe_connection_recovery(None)
            host.connection_retry_timer.stop()
            host._stale = True
            host._enable_commands(False)
            if state == 'OWNER_CRASHED':
                code = str(lifecycle.get('error_code') or 'E_RUNTIME_OWNER_EXITED')
                boot_key = str(lifecycle.get('runtime_boot_id') or code)
                host._tray.set_status('error')
                if boot_key != host._owner_crash_notified_boot:
                    host._owner_crash_notified_boot = boot_key
                    host._sounds.observe_request_error()
                    if host._tray.icon is not None:
                        host._tray.icon.showMessage(
                            'OnlineTrader · Runtime 异常退出',
                            f'后台交易服务已异常退出（{code}），请立即核对期货账户实际持仓与委托。',
                        )
                host.show_home_feedback(f'Runtime 后台服务已异常退出 · {code}')
            else:
                host._tray.set_status('idle')
                host.show_home_feedback('Runtime 后台服务已停止。')
        elif state in {'OWNER_UNRESPONSIVE', 'VIEW_RECONNECTING'}:
            if host.connection_recovery_source == 'broker':
                host._observe_connection_recovery(None)
            host._stale = True
            host._enable_commands(False)
        if host.view is not None:
            host.render_view()

    def start_runtime_submit(self, operation: str, scope: Mapping[str, Any], parameters: Mapping[str, Any]) -> None:
        host = self._host
        hot_add_profile = (
            host._pending_hot_add_profile if operation == 'SAVE_DSV_PARAMETERS' else None
        )
        if operation == 'SAVE_DSV_PARAMETERS':
            host._pending_hot_add_profile = None
        stale_or_truncated = (
            host.view is None or host._stale or host.published_snapshot_expired() or host.view['truncated']
        )
        if host.view is None or (stale_or_truncated and operation not in OWNER_RECHECK_OPERATIONS):
            if hot_add_profile is not None:
                host._pending_focus_contracts = ()
            host.show_home_feedback('请先取得当前完整 Runtime 状态，再提交命令。')
            if host._diagnostic_sink is not None:
                host._diagnostic_sink.record(
                    'WORKBENCH_COMMAND_BLOCKED', component='COMMAND', priority='HIGH',
                    reason_code='SNAPSHOT_UNAVAILABLE', runtime_boot_id=host._boot,
                    account_pseudonym=host._diagnostic_account_pseudonym,
                    payload={'operation': operation},
                )
            return
        bus = host._runtime_command_bus
        if bus is None:
            if hot_add_profile is not None:
                host._pending_focus_contracts = ()
            host.show_home_feedback('Runtime CommandBus 尚未就绪；命令未发送。')
            if host._diagnostic_sink is not None:
                host._diagnostic_sink.record(
                    'WORKBENCH_COMMAND_BLOCKED', component='COMMAND', priority='HIGH',
                    reason_code='COMMAND_BUS_UNAVAILABLE', runtime_boot_id=host._boot,
                    account_pseudonym=host._diagnostic_account_pseudonym,
                    payload={'operation': operation},
                )
            return
        try:
            command_id = bus.submit(operation, scope, parameters)
        except TraderError as error:
            if hot_add_profile is not None:
                host._pending_focus_contracts = ()
            host.show_home_feedback(f'Runtime 命令未提交 · {error.code} · {error}')
            if operation == 'SAVE_DSV_PARAMETERS':
                host.dashboard.parameters.set_parameter_feedback(f'参数未提交 · {error.code} · {error}', error=True)
            if host._diagnostic_sink is not None:
                host._diagnostic_sink.record(
                    'WORKBENCH_COMMAND_SUBMIT_FAILED', component='COMMAND',
                    severity='WARNING', priority='HIGH',
                    error_code=error.code if error.code.startswith('E_') else 'E_COMMAND_SUBMIT',
                    runtime_boot_id=host._boot,
                    account_pseudonym=host._diagnostic_account_pseudonym,
                    payload={'operation': operation},
                )
            if error.code == 'E_PENDING_COMMAND':
                host._prompt_unresolved_command_recovery(
                    bus, operation, blocked_command_id=getattr(error, 'blocked_command_id', None),
                )
            return
        if host._diagnostic_sink is not None:
            host._diagnostic_sink.record(
                'WORKBENCH_COMMAND_SUBMITTED', component='COMMAND', priority='HIGH',
                runtime_boot_id=host._boot,
                account_pseudonym=host._diagnostic_account_pseudonym,
                correlation={'command_id': command_id},
                payload={'operation': operation, 'scope_type': scope.get('scope_type')},
            )
        if operation == 'SAVE_DSV_PARAMETERS':
            host._pending_parameter_command_ids.add(command_id)
            if hot_add_profile is not None:
                host._pending_parameter_fallback[command_id] = hot_add_profile
            host.dashboard.parameters.set_parameter_feedback('正在提交参数到运行中的 Runtime…')
        host.receipt_identity = {'command_id': command_id}
        host.show_home_feedback(f'正在提交 Runtime 命令 · {command_id}')
        host._enable_commands(False)

    def start_runtime_receipt(self, identity: Any) -> None:
        host = self._host
        command_id = identity.get('command_id') if isinstance(identity, dict) else None
        if not command_id:
            host.show_home_feedback('没有可查询的 Runtime 命令。')
            return
        bus = host._runtime_command_bus
        if bus is None:
            host.show_home_feedback('Runtime CommandBus 尚未就绪；回执未查询。')
            return
        try:
            bus.query(command_id)
        except TraderError as error:
            host.show_home_feedback(f'Runtime 回执未查询 · {error.code} · {error}')

    def prompt_unresolved_command_recovery(
        self, bus: Any, operation: str, *, blocked_command_id: str | None = None,
    ) -> None:
        host = self._host
        if host.view is None or not blocked_command_id:
            return
        account_key = host.view.get('account_key')
        candidate = bus.store.pending.get(blocked_command_id)
        if (candidate is None
                or candidate.account_key != account_key
                or candidate.operation != operation
                or candidate.status.value not in {'OUTCOME_UNKNOWN', 'SUBMISSION_UNKNOWN'}):
            return
        reason_text = f'（原因：{candidate.reason}）' if candidate.reason else ''
        message_box = self._message_box_cls()
        box = message_box(host)
        box.setIcon(message_box.Icon.Warning)
        box.setWindowTitle('存在结果未知的历史命令')
        box.setText(
            f'原命令 {candidate.command_id} 仍保留在本机未决列表{reason_text}，'
            '因此当前同类操作已被拦截以防重复提交。\n\n'
            '建议先点击「查询原回执」核实；若原命令未落盘或后台已重启，'
            '请在确认当前持仓与委托无误后点击「已核对，解除锁定」。'
        )
        query_btn = box.addButton('查询原回执', message_box.ButtonRole.ActionRole)
        clear_btn = box.addButton('已核对，解除锁定', message_box.ButtonRole.AcceptRole)
        box.addButton('取消', message_box.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is query_btn:
            host._start_runtime_receipt({'command_id': candidate.command_id})
        elif clicked is clear_btn:
            try:
                bus.acknowledge_unknown(candidate.command_id)
            except TraderError as ack_error:
                host.show_home_feedback(f'解除未决命令锁定失败 · {ack_error.code} · {ack_error}')

    def force_recover_workbench(self) -> None:
        host = self._host
        if host.paired_launcher is not None or host.store is None or host.selected_account is None:
            host._recovery_feedback('请选择普通工作台的模拟账号。')
            return
        if host._closing or host._startup_in_progress or host._worker is not None or host._deferred_request is not None:
            host._recovery_feedback('当前请求仍在处理，请等到回执后再恢复。')
            return
        if host.home_issue and host.receipt_identity is not None:
            host._recovery_feedback('存在结果待核对的命令，请先查询上次回执。')
            return
        if host.view is not None:
            config = host.view['configuration']
            identity = (host.view['account_key'], host._boot, config['rule_set_id'], config['config_revision'])
            run = host.dashboard.latest_run()
        elif host._finished_run is not None:
            account, boot, run = host._finished_run
            identity = (account, boot, None, None)
        else:
            host._connection_retry_pending = True
            host.refresh()
            host._recovery_feedback('正在直连查询原执行器，请在取得运行状态后再恢复。')
            return
        if run is None:
            host._recovery_feedback('找不到原执行器的运行记录，请在日志与诊断核对。')
            return
        host.cancel_timed_start()
        host._recovery_feedback('正在直查原执行器，核对空仓、委托和账本。')
        host._start_job('recover', (host.store, host.selected_account['account_id'], identity, run))

    def recovery_feedback(self, message: str) -> None:
        host = self._host
        host.dashboard.accounts.set_recovery_status(message)
        host.dashboard.add_activity('强制恢复工作台 · ' + message)

    def recovery_sync_timeout(self, launch: Any) -> None:
        host = self._host
        if host._recovery_launch == launch and not host._closing:
            host._recovery_launch = None
            host._startup_in_progress = False
            host._recovery_feedback('恢复进程启动后尚未取得新执行器的同步回执，请查看运行日志。')
            host._enable_commands(False)

    def observe_connection_recovery(self, source: str | None) -> None:
        host = self._host
        if source is None:
            host.connection_retry_timer.stop()
            host.connection_recovery_source = None
            host._connection_retry_pending = False
            host._connection_retry_timed_out = False
        else:
            if host.connection_recovery_source is None:
                now = time.monotonic_ns()
                host._connection_interrupted_ns = now
                host._connection_retry_deadline_ns = now + RECONNECT_TIMEOUT_NS
                host.connection_retry_timer.start()
            host.connection_recovery_source = source
        host._update_connection_recovery()

    def _is_standalone_broker_recovery(self) -> bool:
        host = self._host
        return (
            host.connection_recovery_source == 'broker'
            and (host._runtime_command_bus is not None or host._runtime_mode)
        )

    def reconnect(self) -> None:
        host = self._host
        if host._closing or host.connection_recovery_source is None:
            return
        if self._is_standalone_broker_recovery():
            connection = (host.view or {}).get('connection') or {}
            if connection.get('broker_connected') and host.runtime_operation_allowed('REQUEST_RECONCILIATION'):
                host.reconcile()
                host.show_home_feedback('已向 Runtime 提交柜台重新核对请求，等待完整同步。')
            elif connection.get('broker_connected'):
                host.show_home_feedback('当前暂不允许发起重新核对，请等待 Runtime 状态恢复。')
            else:
                host.show_home_feedback('柜台连接已断开，Runtime 正在后台自动重连，无需手动重复连接。')
                host.notice_label.setText('柜台连接已断开，Runtime 正在后台自动重连。')
            host._update_connection_recovery()
            return
        host._restart_connection_query(time.monotonic_ns(), timed_out=False)
        host._update_connection_recovery()

    def restart_connection_query(self, now: int, *, timed_out: bool) -> None:
        host = self._host
        host._connection_retry_timed_out = timed_out
        host._connection_retry_deadline_ns = now + RECONNECT_TIMEOUT_NS
        host._connection_retry_pending = True
        host.refresh()

    def update_connection_recovery(self) -> None:
        host = self._host
        lifecycle_state = (host._owner_lifecycle or {}).get('state')
        if (
            host._closing
            or host.connection_recovery_source is None
            or lifecycle_state in {'OWNER_CRASHED', 'OWNER_STOPPED'}
            or (host.pipe_name is not None and host._stale)
        ):
            host.dashboard.show_connection_recovery('')
            return
        now = time.monotonic_ns()
        elapsed = (now - host._connection_interrupted_ns) // 1_000_000_000
        if self._is_standalone_broker_recovery():
            connection = (host.view or {}).get('connection') or {}
            if connection.get('broker_connected'):
                host.dashboard.show_connection_recovery(
                    f'等待柜台恢复同步 {elapsed} 秒 · 可点击「立即重连」提交重新核对',
                )
            else:
                host.dashboard.show_connection_recovery(
                    f'柜台连接已断开 {elapsed} 秒 · Runtime 正在后台自动重连（点击「立即重连」查看状态说明）',
                )
            return
        if now >= host._connection_retry_deadline_ns:
            host._restart_connection_query(now, timed_out=True)
        remaining = (host._connection_retry_deadline_ns - now + 999_999_999) // 1_000_000_000
        source = (
            '等待执行器响应' if host.connection_recovery_source == 'owner' else '等待柜台恢复同步'
        )
        action = '上次等待超时 · ' if host._connection_retry_timed_out else ''
        host.dashboard.show_connection_recovery(
            f'{source} {elapsed} 秒 · {action}{remaining} 秒后重新发起连接查询',
        )

    def published_snapshot_expired(self) -> bool:
        stamp = self._host.snapshot_published_ns
        return stamp is not None and time.monotonic_ns() - stamp >= MAX_AGE_NS

    def published_snapshot_age(self) -> int | None:
        stamp = self._host.snapshot_published_ns
        if stamp is not None:
            return (time.monotonic_ns() - stamp) // 1_000_000_000
        return None

    def snapshot_age_tier(self) -> tuple[str, int | None]:
        stamp = self._host.snapshot_published_ns
        if stamp is None:
            return 'UNKNOWN_BACKEND', None
        age_ns = max(0, time.monotonic_ns() - stamp)
        age_sec = age_ns // 1_000_000_000
        if age_ns < 2_000_000_000:
            return 'NORMAL', age_sec
        if age_ns < 5_000_000_000:
            return 'SLOW', age_sec
        if age_ns < 15_000_000_000:
            return 'STALE', age_sec
        return 'UNKNOWN_BACKEND', age_sec

    def refresh_monitor(self) -> None:
        host = self._host
        view = host.view
        if (host._closing or host._stale or host.monitor_worker is not None
                or (host._worker is not None and host._worker.action != 'refresh')
                or not host.pipe_name or view is None or 'strategy_monitor' not in view['configuration']):
            return
        worker = WorkbenchRequest(host.pipe_name, host._factory, 'monitor', None, view['account_key'], host._boot)
        worker.setParent(host)
        worker.result.connect(host._monitor_result)
        worker.failed.connect(host._monitor_failed)
        worker.finished.connect(host._monitor_finished)
        worker.finished.connect(worker.deleteLater)
        host.monitor_worker = worker
        worker.start()

    def monitor_result(self, worker: Any, result: Mapping[str, Any]) -> None:
        host = self._host
        value = result['value']['monitor']
        if (host._closing or host._stale or worker is not host.monitor_worker or host.view is None
                or worker.pipe != host.pipe_name or worker.account_key != host.view['account_key']
                or worker.boot != host._boot):
            return
        if value is not None and int(value['checkpoint_event_seq']) < int(host.view['checkpoint_event_seq']):
            return
        if value is None:
            return
        if (value['account_key'], value['kernel_boot_id']) != (worker.account_key, worker.boot):
            return
        host.dashboard.render_strategy_monitor(value)
        metadata = result['value']['metadata']
        if value['diagnostics'] is not None:
            host.monitor_diagnostics = value['diagnostics'] | {
                'account_key': value['account_key'],
                'kernel_boot_id': value['kernel_boot_id'],
                'request_started_monotonic_ns': metadata['request_started_monotonic_ns'],
                'reply_sent_at_utc': metadata['reply_sent_at_utc'],
                'received_at_utc': metadata['received_at_utc'],
                'received_monotonic_ns': metadata['received_monotonic_ns'],
                'qt_rendered_monotonic_ns': str(time.monotonic_ns()),
                'qt_rendered_at_utc': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
            }
            directory = host.dashboard.latest_run()
            if directory is not None and directory.is_dir():
                try:
                    path = directory / f'workbench-latency-{host._diagnostic_instance}.jsonl'
                    append_latency(path, host.monitor_diagnostics)
                except (OSError, TraderError):
                    if not host._diagnostic_write_failed:
                        host.dashboard.add_activity('行情诊断写入失败', category='error')
                    host._diagnostic_write_failed = True
        else:
            host.monitor_diagnostics = None

    def monitor_failed(self, worker: Any, _error: Any) -> None:
        host = self._host
        if (not host._closing and worker is host.monitor_worker and host.view is not None
                and worker.pipe == host.pipe_name and worker.boot == host._boot
                and worker.account_key == host.view['account_key'] and host.snapshot_published_ns is None):
            host.dashboard.render_strategy_monitor(None)

    def monitor_finished(self, worker: Any) -> None:
        host = self._host
        if worker is host.monitor_worker:
            host.monitor_worker = None
            if host._closing:
                QTimer.singleShot(0, host.close)

    def show_receipt(self, receipt: Mapping[str, Any]) -> None:
        host = self._host
        notice = f"命令回执：{receipt['status']} · {receipt['error_code']} · {receipt['reason']}"
        if notice != host._control_notice:
            error = receipt['status'] in {'FAILED', 'REJECTED', 'NEEDS_RECONCILIATION'}
            host.dashboard.add_activity(notice, category='error' if error else None)
        host._control_notice = notice
        host.notice_label.setText(notice)
        status = receipt['status']
        host.home_issue = '命令结果待核对，请查看交易详情中的命令回执' if status == 'NEEDS_RECONCILIATION' else ''
        host.home_feedback = f"命令回执 · {receipt['reason']}"

    def job_result(self, result: Mapping[str, Any]) -> None:
        host = self._host
        if host._closing:
            return
        if result['action'] == 'refresh':
            value = result['value']
            if host._worker is not None and host._worker.direct_refresh:
                # A cached view captured before this reply must not undo a direct refresh.
                host._publication_after_ns = max(host._publication_after_ns, time.monotonic_ns())
            if host._stale and host.receipt_identity is None:
                host.home_feedback = ''
            if host._boot is not None and host._boot != value['view']['kernel_boot_id']:
                if not host._runtime_mode:
                    host.receipt_identity = None
                host._control_notice = None
                host.home_feedback = host.home_issue = ''
                host.monitor_diagnostics = None
                host._diagnostic_write_failed = False
            changed_domains = result.get('changed_domains')
            was_stale = host._stale
            same_identity = (
                host._boot == value['view']['kernel_boot_id']
                and host.view is not None
                and host.view['account_key'] == value['view']['account_key']
            )
            if not same_identity or was_stale:
                changed_domains = None
            need_selection = changed_domains is None or bool(
                changed_domains & {'cycles', 'markets', 'external_positions', 'base'}
            )
            selected = host._selected_identities() if same_identity and need_selection else {}
            if changed_domains is None or 'base' in changed_domains:
                host._last_account_record = next(
                    row for row in value['base']['records'] if row['record_type'] == 'ACCOUNT'
                )
                host._apply_status_snapshot_result(
                    {'action': 'snapshot', 'value': value['base'], 'metadata': value['metadata']},
                )
                host._base_cycle_ids = [
                    r['record_id'] for r in value['base']['records'] if r['record_type'] == 'CYCLE'
                ]
            host.view = value['view']
            host._boot = host.view['kernel_boot_id']
            host.snapshot_published_ns = value.get('published_ns')
            host._stale = host.published_snapshot_expired()
            if host._stale != was_stale:
                changed_domains = None
            connection = host.view['connection']
            launch = host._recovery_launch
            if (launch is not None and host._boot != launch[0] and host.view['account_key'] == launch[1]
                    and not host._stale and not host.view['truncated']
                    and connection['broker_connected'] and connection['synchronized']):
                host._recovery_launch = None
                host._startup_in_progress = False
                state = (
                    '开仓保持停用。'
                    if host.view['entry_authority'] == 'DISARMED'
                    else '新执行器已同步，但开仓权限已被其他操作修改。'
                )
                host._recovery_feedback('新执行器柜台同步已完成。' + state)
            if host._stale or host.view['truncated']:
                if host.connection_recovery_source is not None:
                    host._observe_connection_recovery('owner')
            elif not connection['broker_connected'] or not connection['synchronized']:
                host._observe_connection_recovery('broker')
            else:
                host._observe_connection_recovery(None)
            if host.receipt_identity:
                receipt = next(
                    (
                        row for row in host.view['commands']
                        if all(row.get(key) == expected for key, expected in host.receipt_identity.items())
                    ),
                    None,
                )
                if receipt:
                    host._show_receipt(receipt)
                    changed_domains = None
            host.render_view(changed_domains=changed_domains)
            if need_selection:
                host._restore_selection(selected)
        elif result['action'] == 'close_positions':
            host._close_positions_result = (host._worker.args, result['value'])
        elif result['action'] == 'recover':
            host._stale = True
            host._connection_retry_pending = True
            host._publication_after_ns = time.monotonic_ns()
            _, _, identity, _ = host._worker.args
            host._recovery_launch = (identity[1], identity[0], result['value']['launch']['pid'])
            host._startup_in_progress = True
            launch = host._recovery_launch
            QTimer.singleShot(30_000, lambda: host._recovery_sync_timeout(launch))
            host._recovery_feedback('恢复进程已启动，正在等待柜台同步。开仓保持停用。')
        else:
            if result.get('previous_receipt') is not None:
                host._show_receipt(result['previous_receipt'])
            receipt = result['value']
            host.receipt_identity = {k: receipt[k] for k in ('command_id', 'payload_hash')}
            host._publication_after_ns = time.monotonic_ns()
            host._stale = True
            host._show_receipt(receipt)
            host.dashboard.render_home()

    def job_failed(self, error: Mapping[str, Any]) -> None:
        host = self._host
        if error.get('previous_receipt') is not None:
            host._show_receipt(error['previous_receipt'])
        if host._worker is not None and host._worker.action == 'recover':
            if error['identity'] is not None:
                host.receipt_identity = error['identity']
                host.home_issue = '恢复退出命令结果待核对，请查询原回执'
            host._recovery_feedback(f"{error.get('reason') or '恢复未完成，请核对运行日志。'} · {error['code']}")
            host._connection_retry_pending = True
            return
        if host._worker is not None and host._worker.action == 'close_positions':
            message = f"未能从执行器查询可平持仓 · {error['code']}"
            host.notice_label.setText(message)
            host.show_home_feedback(message)
            return
        if host.view is not None and error['code'] in CONNECTION_ERRORS:
            from online_trader.desktop.runtime_logs import read_record, supplied_run_directory

            run = host.dashboard.latest_run() or supplied_run_directory(host.view)
            result = read_record(run / 'result.json', limit=4 * 1024 * 1024) if run is not None else None
            if result is None and run is not None:
                try:
                    phase_path = max(run.glob('phase-*.json'), key=lambda path: path.stat().st_mtime_ns, default=None)
                except OSError:
                    phase_path = None
                phase = read_record(phase_path) if phase_path is not None else None
                if phase and phase.get('phase') == 'DSV_STOPPED':
                    result = phase | {'status': 'DSV_STOPPED'}
                else:
                    target_status = read_record(run / 'target-owner-status.json')
                    if target_status and target_status.get('phase') == 'STOPPED':
                        result = {
                            'account_key': target_status.get('account_key'),
                            'kernel_boot_id': target_status.get('runtime_boot_id'),
                            'status': 'DSV_STOPPED',
                        }
            identity = (result.get('snapshot') or result) if result else None
            if (isinstance(identity, dict) and isinstance(host._boot, str)
                    and (identity.get('account_key'), identity.get('kernel_boot_id')) == (
                        host.view['account_key'], host._boot,
                    )
                    and result.get('status') in {'DSV_STOPPED', 'DSV_SCOPE_FINISHED'}):
                host._finished_run = (host.view['account_key'], host._boot, run)
                host.view = None
                host.snapshot_published_ns = None
                host._publication_after_ns = 0
                host._observe_connection_recovery(None)
                host._boot = None
                host.receipt_identity = None
                host._control_notice = None
                host.monitor_diagnostics = None
                host._stale = True
                host._last_account_record = {}
                host._base_cycle_ids = []
                host.dashboard.reset_account_view(preserve_logs=True)
                host._tray.set_status('idle')
                host.connection_label.setText('本次策略运行已结束')
                host.connection_detail.setText('已退出柜台连接')
                host.notice_label.setText('策略运行已结束，可再次启动。')
                host.show_home_feedback('可用当前账号和参数再次启动。')
                return
        if host.view is not None or error['identity'] is not None:
            host._sounds.observe_request_error()
        if host.view is not None:
            host._tray.set_status('error')
        if error['identity'] is not None:
            host.receipt_identity = error['identity']
            host._publication_after_ns = time.monotonic_ns()
        host._failed(error['code'])
        if (host.view is not None and host._worker is not None and host._worker.action == 'refresh'
                and error['code'] in CONNECTION_ERRORS):
            host._observe_connection_recovery('owner')
        if host.view is not None:
            host.dashboard.add_activity('状态刷新失败 · ' + error['code'], category='error')
            host.dashboard.connection_monitor.set_quote_status('合约行情 · 上次快照已过期')
            host.dashboard.render_strategy_monitor(None)
            host.dashboard.manual.set_connection_status('连接或请求失败 · 等待重新同步')
        if host.paired_launcher is not None and host.view is None and error['code'] == 'E_TIMEOUT':
            host.connection_label.setText('SimNow 执行器尚未连接')
            host.notice_label.setText('通过「连接 SimNow 模拟盘」核对并启动今晚的范围。')
        if error['identity'] is not None:
            host._control_notice = '请求结果未知，已保留原命令身份。请查询上次回执。'
            host.notice_label.setText(host._control_notice)
            host.home_issue = '命令结果待核对，请查看交易详情中的命令回执'
        if host.view is None and error['identity'] is None and error['code'] in CONNECTION_ERRORS:
            host.connection_label.setText('尚未连接模拟盘')
            host.notice_label.setText('点击「启动策略」后，程序会按所选账号和当前参数准备连接。')
            if host._strategy_starter is not None and host._strategy_starter.status_text:
                host.show_home_feedback(host._strategy_starter.status_text)
            elif host._session_dialog is not None and hasattr(host._session_dialog, 'status'):
                host.show_home_feedback(host._session_dialog.status.text())
            else:
                host.show_home_feedback('尚未连接模拟盘')
        else:
            host.show_home_feedback(f"未取得最新状态 · {error['code']}")

    def finished(self) -> None:
        host = self._host
        action = host._worker.action if host._worker is not None else None
        host._complete_status_worker()
        if action == 'recover':
            host.dashboard.accounts.set_recovery_busy(False)
        host._enable_commands(
            not host._closing and not host._stale and host.view is not None and not host.view['truncated'],
        )
        host.command_buttons['receipt'].setEnabled(
            not host._closing and host._worker is None and host.receipt_identity is not None,
        )
        positions_result, host._close_positions_result = host._close_positions_result, None
        deferred, host._deferred_request = host._deferred_request, None
        if host._closing:
            return
        if positions_result is not None:
            host._action(lambda: host._review_close_positions(*positions_result))
        if deferred is None:
            if host._connection_retry_pending or (action in ('command', 'status') and host.timer.isActive()):
                host.refresh()
            return
        identity, action, args = deferred
        if (host.view is None or identity != host._command_binding() or
                (action == 'command' and (host._stale or host.view['truncated'])
                 and args[0] not in OWNER_RECHECK_OPERATIONS)):
            host._control_notice = '请求未发送。请核对当前账户、执行器与参数状态。'
            host.notice_label.setText(host._control_notice)
            host.show_home_feedback(host._control_notice)
        elif not (action == 'command' and args[0] == 'ARM_ENTRIES' and args[1]['scope_type'] == 'ACCOUNT'
                  and host.view['entry_authority'] == 'ARMED'):
            host._control_notice = None
            host._start_job(action, args)
