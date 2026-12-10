"""Runtime maintenance, account switching, parameter save/restart, and update-stop coordination."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from PySide6.QtCore import QEventLoop, Qt, QThread, Signal
from PySide6.QtWidgets import QApplication, QProgressDialog

from online_trader.configuration.dsv import MAX_SYMBOLS, DsvProfile
from online_trader.configuration.instrument_identity import validate_configured_contract
from online_trader.desktop.workbench_shell.host import MaintenanceHost
from online_trader.errors import TraderError


class RuntimeShutdownWorker(QThread):
    completed = Signal(bool, object)

    def __init__(
        self,
        shutdown_fn: Callable[..., tuple[bool, str | None]],
        pipe_name: str | None,
        *,
        pid: int | None,
        view: Mapping[str, Any] | None,
        timeout: float,
    ) -> None:
        super().__init__()
        self._shutdown_fn = shutdown_fn
        self._pipe_name = pipe_name
        self._pid = pid
        self._view = view
        self._timeout = timeout

    def run(self) -> None:
        try:
            ok, error = self._shutdown_fn(
                self._pipe_name, pid=self._pid, view=self._view, timeout=self._timeout,
            )
            self.completed.emit(bool(ok), error)
        except Exception as error:
            self.completed.emit(False, str(error))


class WorkbenchMaintenanceCoordinator:
    """Coordinate safe runtime shutdown, account switching, config restart, and update stop."""

    def __init__(self, host: MaintenanceHost) -> None:
        self._host = host

    @staticmethod
    def _owner_exited(host: MaintenanceHost) -> bool:
        return (getattr(host, '_owner_lifecycle', None) or {}).get('state') in {
            'OWNER_CRASHED',
            'OWNER_STOPPED',
        }

    def inspect_runtime_for_maintenance(self) -> tuple[dict[str, Any] | None, int | None, str | None]:
        from online_trader.runtime.instance import runtime_owner_exists
        from online_trader.runtime.shutdown import inspect_runtime_for_exit

        host = self._host
        view, pid, inspect_error = inspect_runtime_for_exit(host.pipe_name) if host.pipe_name else (None, None, None)
        if inspect_error is not None:
            return None, pid, inspect_error
        if view is not None:
            return view, pid, None
        if pid is not None:
            return None, pid, '后台交易服务仍在运行或运行锁尚未释放，暂无法确认状态。'
        try:
            if runtime_owner_exists():
                return None, None, '后台交易服务仍在运行或运行锁尚未释放，暂无法确认状态。'
        except (TraderError, OSError) as error:
            code = getattr(error, 'code', type(error).__name__)
            return None, None, f'无法确认后台交易服务运行锁状态（{code}：{error}）。'
        return None, None, None

    def switch_runtime_account(self, target_account_id: str) -> bool:
        host = self._host
        message_box = host.message_box_cls()
        if (host._closing or host._runtime_shutdown_in_progress
                or host._runtime_bootstrap is not None
                or (host._runtime_command_bus is not None and host._runtime_command_bus.has_inflight)):
            message_box.information(host, '切换交易账号', '请等待当前操作或连接步骤结束后再切换账号。')
            return False
        root = host._resolve_runtime_root()
        if root is None:
            message_box.warning(host, '切换交易账号', '当前会话未绑定 runtime 目录，无法执行账号切换。')
            return False
        from online_trader.desktop.runtime_bootstrap import BootstrapController
        from online_trader.runtime.portable_config import PortableAccountStore
        from online_trader.runtime.shutdown import maintenance_stop_runtime_and_wait
        try:
            store = PortableAccountStore(root)
            account = store.get(target_account_id)
        except (TraderError, OSError, KeyError) as error:
            message_box.warning(host, '切换交易账号', f'所选账号配置无效：{error}')
            host.dashboard.reload_accounts()
            return False

        if host.view is not None and not self._owner_exited(host) and host.view.get('account_key') == account['account_key']:
            host.show_home_feedback('当前已连接到所选账号。')
            host.dashboard.reload_accounts()
            return True

        view, pid, inspect_error = host._inspect_runtime_for_maintenance()
        if inspect_error is not None:
            message_box.warning(
                host,
                '未能切换账号',
                f'{inspect_error}\n\n为确保账户安全，未切换账号。',
            )
            host.dashboard.reload_accounts()
            return False
        if view is not None:
            resp = view.get('responsibility')
            if isinstance(resp, Mapping) and not resp.get('maintenance_allowed'):
                blockers = '、'.join(str(code) for code in (resp.get('blockers') or ())) or '存在未结交易责任'
                message_box.warning(
                    host,
                    '当前不可切换账号',
                    f'当前账户仍处于交易或保护收尾状态，不能安全切换（{blockers}）。\n\n'
                    '请先停止策略并等待所有已激活持仓与在途委托结清后再试；系统不会自动强行平仓。',
                )
                host.dashboard.reload_accounts()
                return False
            ok, stop_error = host._run_runtime_shutdown(
                lambda pipe, **kw: maintenance_stop_runtime_and_wait(
                    pipe, reason='SWITCH_ACCOUNT', **kw,
                ),
                pid=pid,
                view=view,
                title='OnlineTrader · 切换交易账号',
                label=f"正在安全停止当前会话并切换到 {account['alias']}…",
            )
            if not ok:
                message_box.critical(
                    host,
                    '当前会话未能安全停止',
                    f'{stop_error or "未能确认原后台服务安全退出。"}\n\n原会话与状态保持不变。',
                )
                host.dashboard.reload_accounts()
                return False

        host._detach_runtime_client()
        host.view = None
        host._boot = None
        host._stale = True
        host._account_key = None
        host.snapshot_published_ns = None
        host._publication_after_ns = 0
        host.receipt_identity = None
        host._control_notice = None
        host._last_account_record = {}
        host._base_cycle_ids = []
        host._runtime_account = account['account_id']
        host.pipe_name = store.pipe_name(account)
        host.home_issue = ''
        if host._reports_window is not None:
            host._reports_window.close()
            host._reports_window = None
        host.reset_account_tables_for_switch()
        host.funds_label.setText('资金未知 · 等待所选账号同步')
        host.connection_label.setText('等待所选账户同步')
        host.connection_detail.setText('尚未连接 · 等待柜台同步')
        host.kernel_label.setText('内核：未知 · 新仓权限：未知')
        host.dashboard.reset_account_view(preserve_logs=True)
        host.dashboard.render_home()
        host.dashboard.reload_accounts()
        host.show_home_feedback(f"正在切换到 {account['alias']}（仅监控，不自动开仓）…")

        controller = BootstrapController(
            store.directory,
            account=account['account_id'],
            attach_policy='attach-exact',
            expected_account_key=account['account_key'],
            parent=host,
        )
        host._runtime_bootstrap = controller

        def cleanup() -> None:
            if host._runtime_bootstrap is controller:
                host._runtime_bootstrap = None
            controller.deleteLater()

        def on_ready(new_pipe: str) -> None:
            cleanup()
            if host._closing:
                return
            host._attach_runtime_pipe(new_pipe)
            try:
                store.select_saved_account(account['account_id'])
                host.show_home_feedback(f"已切换到 {account['alias']}（监控模式，新增开仓保持关闭）。")
            except (TraderError, OSError):
                host.show_home_feedback(
                    f"已连接到 {account['alias']}（监控模式），但未能保存默认启动选择，可稍后重试。",
                )
            host.dashboard.reload_accounts()

        def on_failed(error: BaseException) -> None:
            cleanup()
            code = getattr(error, 'code', 'E_RUNTIME_START')
            host.home_issue = f'{error}\n\n错误代码：{code}'
            host.show_home_feedback(f'切换账号失败（{code}）；当前未连接，可重新选择账号或检查配置。')
            host.dashboard.render_home()
            host.dashboard.reload_accounts()
            host.message_box_cls().critical(host, '切换交易账号失败', host.home_issue)

        def on_cancelled() -> None:
            cleanup()
            host.show_home_feedback('已取消等待新账号连接；当前处于未连接状态。')
            host.dashboard.render_home()
            host.dashboard.reload_accounts()

        controller.ready.connect(on_ready)
        controller.failed.connect(on_failed)
        controller.cancelled.connect(on_cancelled)
        controller.start()
        return True

    def reattach_runtime(self, *, account: str | None = None) -> bool:
        host = self._host
        message_box = host.message_box_cls()
        if (host._closing or host._runtime_shutdown_in_progress
                or host._runtime_bootstrap is not None):
            message_box.information(host, '连接交易服务', '请等待当前连接或维护操作结束后再试。')
            return False
        if not host._runtime_mode:
            return False
        owner_exited = self._owner_exited(host)
        if host.view is not None and host._runtime_coordinator is not None and not owner_exited:
            host.show_home_feedback('当前已连接到后台 Runtime。')
            host.dashboard.reload_accounts()
            return True
        root = host._resolve_runtime_root()
        if root is None:
            message_box.warning(host, '连接交易服务', '当前会话未绑定 runtime 目录，无法重新连接 Runtime。')
            return False
        if owner_exited:
            host._detach_runtime_client()
            host.view = None
            host._boot = None
            host._owner_lifecycle = None
            host._stale = True
            host.snapshot_published_ns = None
            host._publication_after_ns = 0
        from online_trader.desktop.runtime_bootstrap import BootstrapController

        target_account = account if account is not None else host._runtime_account
        host.show_home_feedback('正在检查并重新连接后台 Runtime（新增开仓保持关闭）…')
        controller = BootstrapController(
            root,
            account=target_account,
            attach_policy='attach-any',
            parent=host,
        )
        host._runtime_bootstrap = controller
        host.dashboard.reload_accounts()

        def cleanup() -> None:
            if host._runtime_bootstrap is controller:
                host._runtime_bootstrap = None
            controller.deleteLater()

        def on_ready(new_pipe: str) -> None:
            cleanup()
            if host._closing:
                return
            host.home_issue = ''
            host._attach_runtime_pipe(new_pipe)
            host.show_home_feedback('已重新连接到后台 Runtime（未改变当前开仓权限）。')
            host.dashboard.render_home()
            host.dashboard.reload_accounts()

        def on_failed(error: BaseException) -> None:
            cleanup()
            code = getattr(error, 'code', 'E_RUNTIME_START')
            text = str(error)
            host.home_issue = text if f'错误码：{code}' in text else f'{text}\n\n错误代码：{code}'
            host.show_home_feedback(f'Runtime 未连接（{code}）；可核对配置、切换账号或查看诊断。')
            host.dashboard.render_home()
            host.dashboard.reload_accounts()
            host.message_box_cls().critical(host, '连接后台服务失败', host.home_issue)

        def on_cancelled() -> None:
            cleanup()
            host.show_home_feedback('已取消等待连接后台 Runtime；当前处于未连接状态。')
            host.dashboard.render_home()
            host.dashboard.reload_accounts()

        controller.ready.connect(on_ready)
        controller.failed.connect(on_failed)
        controller.cancelled.connect(on_cancelled)
        controller.start()
        return True

    def confirm_and_stop_runtime(self) -> bool:
        host = self._host
        if (not host._runtime_mode or not host.pipe_name
                or host._runtime_shutdown_verified or host._update_restart_in_progress):
            return True
        from online_trader.runtime.shutdown import inspect_runtime_for_exit, shutdown_runtime_and_wait

        message_box = host.message_box_cls()
        view, pid, inspect_error = inspect_runtime_for_exit(host.pipe_name)
        if view is None and pid is None and inspect_error is None:
            host._runtime_shutdown_verified = True
            return True
        if view is None:
            answer = message_box.warning(
                host,
                '交易服务仍在运行',
                f'{inspect_error or "无法读取后台交易服务状态。"}\n\n'
                '为确保账户安全，桌面工作台默认保持打开；请恢复连接后再试。\n\n'
                '若确认需立即关闭桌面界面（不会强杀后台交易服务，既有保护继续生效），请选择「Yes」。',
                message_box.StandardButton.Yes | message_box.StandardButton.No,
                message_box.StandardButton.No,
            )
            return answer == message_box.StandardButton.Yes

        open_cycles = [row for row in view.get('cycles', ()) if row.get('remaining_quantity', 0) > 0]
        active_orders = [row for row in view.get('orders', ()) if row.get('potential_remaining', 0) > 0]
        external_positions = view.get('external_positions') or []
        connection = view.get('connection') or {}
        recovery_required = bool(connection.get('recovery_required'))
        clock_fault = bool(connection.get('clock_fault'))
        if open_cycles or active_orders or external_positions or recovery_required or clock_fault:
            total_lots = sum(int(row.get('remaining_quantity', 0)) for row in open_cycles)
            detail = (
                f'当前后台交易服务仍在运行：\n'
                f'· 自有持仓周期：{len(open_cycles)} 个（共 {total_lots} 手）\n'
                f'· 未完结委托：{len(active_orders)} 笔\n'
                f'· 外部持仓差异：{len(external_positions)} 项'
            )
            if recovery_required or clock_fault:
                detail += '\n· 当前存在连接/持仓核对或时钟异常'
            detail += (
                '\n\n严格安全停机需先执行「全部平仓并停止」，等待所有自有持仓平清、活动撤单确认且后台 '
                'Runtime 与视图进程完全退出后才会关闭界面。\n\n是否执行全部平仓并安全退出？'
            )
            answer = message_box.warning(
                host,
                '确认安全平仓并退出 OnlineTrader',
                detail,
                message_box.StandardButton.Yes | message_box.StandardButton.No,
                message_box.StandardButton.No,
            )
            if answer != message_box.StandardButton.Yes:
                return False

        ok, stop_error = host._run_runtime_shutdown(
            shutdown_runtime_and_wait, pid=pid, view=view,
            title='OnlineTrader · 安全退出',
            label='正在停止后台交易服务并等待进程完全退出…',
        )
        if not ok:
            answer = message_box.critical(
                host,
                '交易服务仍在运行，未完成退出',
                f'{stop_error or "未能确认后台交易服务退出。"}\n\n'
                '为确保账户和持仓安全，桌面工作台默认保持打开，请检查实时持仓与状态后再试。\n\n'
                '若确认需立即关闭桌面界面（不会强杀后台交易服务，既有保护继续生效），请选择「Yes」。',
                message_box.StandardButton.Yes | message_box.StandardButton.No,
                message_box.StandardButton.No,
            )
            return answer == message_box.StandardButton.Yes
        host._runtime_shutdown_verified = True
        return True

    def run_runtime_shutdown(
        self,
        shutdown_fn: Callable[..., tuple[bool, str | None]],
        *,
        pid: int | None = None,
        view: Mapping[str, Any] | None = None,
        title: str,
        label: str,
    ) -> tuple[bool, str | None]:
        host = self._host
        progress = QProgressDialog(label, '', 0, 0, host)
        progress.setWindowTitle(title)
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.show()
        host._runtime_shutdown_in_progress = True
        outcome: list[Any] = [False, None]
        done = [False]
        loop = QEventLoop(host)
        worker = RuntimeShutdownWorker(
            shutdown_fn, host.pipe_name, pid=pid, view=view, timeout=20.0,
        )

        def finished(ok: bool, stop_error: Any) -> None:
            outcome[0] = ok
            outcome[1] = stop_error
            done[0] = True
            loop.quit()

        worker.completed.connect(finished)
        worker.finished.connect(loop.quit)
        try:
            worker.start()
            while not done[0]:
                loop.exec()
                if not done[0] and worker.isFinished():
                    QApplication.processEvents()
                    if not done[0]:
                        break
            worker.wait()
        finally:
            host._runtime_shutdown_in_progress = False
            progress.close()
        return bool(outcome[0]), outcome[1]

    def save_runtime_parameters(self, candidate_profile: Any) -> bool:
        if not isinstance(candidate_profile, DsvProfile):
            return False
        host = self._host
        message_box = host.message_box_cls()
        settings = candidate_profile.to_record()['settings']
        symbols = settings['symbols']
        if not 1 <= len(symbols) <= MAX_SYMBOLS:
            message = f'监控合约数量必须在 1 到 {MAX_SYMBOLS} 个之间，请调整后再保存。'
            host.dashboard.parameters.set_parameter_feedback(message, error=True)
            message_box.warning(host, '保存策略参数', message)
            return False
        if settings['trade']['max_volume'] <= 0 or not 0 < settings['trade']['max_daily_orders'] <= 2147483647:
            message = '请在交易参数中设置有效的最大手数和每品种最大报单数。'
            host.dashboard.parameters.set_parameter_feedback(message, error=True)
            message_box.warning(host, '保存策略参数', message)
            return False
        today = datetime.now(timezone(timedelta(hours=8))).date()
        invalid_codes = []
        for row in symbols:
            for key in ('code', 'code_new'):
                code_value = row.get(key)
                if not code_value:
                    continue
                try:
                    validate_configured_contract(code_value, today=today)
                except TraderError:
                    invalid_codes.append(code_value)
        if invalid_codes:
            message = f'以下合约代码无效、交易所归属不符或已过期：{"、".join(dict.fromkeys(invalid_codes))}。请修改或移除后再保存。'
            host.dashboard.parameters.set_parameter_feedback(message, error=True)
            message_box.warning(host, '保存策略参数', message)
            return False

        from online_trader.runtime.instance import runtime_owner_exists
        try:
            owner_exists = bool(runtime_owner_exists())
        except (TraderError, OSError):
            owner_exists = True
        runtime_not_running = (
            host._runtime_mode and host.view is None
            and host._runtime_coordinator is None
            and not owner_exists
        )
        current_profile = host.dashboard.parameters.profile
        current_settings = current_profile.to_record()['settings']
        new_codes = [row['code'] for row in symbols]
        old_codes = [row['code'] for row in current_settings['symbols']]
        added = [row for row in symbols if row['code'] not in set(old_codes)]
        removed = [row for row in current_settings['symbols'] if row['code'] not in set(new_codes)]
        startup_only_changed = (
            settings['schedule'] != current_settings['schedule']
            or any(settings['trade'][field] != current_settings['trade'][field]
                   for field in ('holidays', 'night_session_close'))
        )

        if not added and not removed and not startup_only_changed and not runtime_not_running:
            if candidate_profile.content_hash == current_profile.content_hash:
                if host.dashboard.parameters.has_saved_next_boot_profile:
                    try:
                        store, _ = host._portable_store_and_account()
                        if store is None:
                            raise TraderError('E_RUNTIME_CONFIG', '当前未挂载可写配置存储。')
                        store.save_profile(candidate_profile)
                    except (TraderError, OSError) as error:
                        message = f'未能恢复启动配置：{error}'
                        host.dashboard.parameters.set_parameter_feedback(message, error=True)
                        message_box.critical(host, '保存配置失败', message)
                        return False
                    host.dashboard.parameters.clear_next_boot_saved(candidate_profile)
                    host.dashboard.parameters.set_parameter_feedback('已将启动配置恢复为当前运行配置。')
                    return True
                host.dashboard.parameters.set_parameter_feedback('当前参数与运行中一致，无需重复保存。')
                return True
            host.send('SAVE_DSV_PARAMETERS', {'scope_type': 'ACCOUNT', 'scope_ids': []},
                      {'profile': candidate_profile.to_record()})
            return True

        view = host.view
        fresh_view = (host._runtime_mode and bool(host.pipe_name) and view is not None
                      and not host._stale and not host.published_snapshot_expired()
                      and not view.get('truncated'))
        live_allowed = bool(view and (view.get('configuration') or {}).get('live_parameter_save'))
        if (added and not removed and not startup_only_changed and fresh_view
                and live_allowed and host._runtime_command_bus is not None):
            host._pending_focus_contracts = tuple(row['code'] for row in added)
            host._pending_hot_add_profile = candidate_profile
            host.send('SAVE_DSV_PARAMETERS', {'scope_type': 'ACCOUNT', 'scope_ids': []},
                      {'profile': candidate_profile.to_record()})
            return True

        try:
            store, _ = host._portable_store_and_account()
        except (TraderError, OSError) as error:
            message = f'无法读取 Runtime 配置存储：{error}'
            host.dashboard.parameters.set_parameter_feedback(message, error=True)
            message_box.critical(host, '保存配置失败', message)
            return False
        if store is None:
            message = '当前连接未绑定可写 Runtime 配置目录，无法保存新增合约。\n请通过带 runtime 目录的正常入口启动工作台。'
            host.dashboard.parameters.set_parameter_feedback('未绑定可写 Runtime 目录，无法持久化启动配置。', error=True)
            message_box.warning(host, '保存策略参数', message)
            return False

        changes = []
        if added:
            changes.append('新增合约：' + '、'.join(f"{row['name']}({row['code']})" for row in added))
        if removed:
            changes.append('移除合约：' + '、'.join(f"{row['name']}({row['code']})" for row in removed))
        if startup_only_changed:
            changes.append('已修改交易日历或定时设置')
        summary = '\n'.join(f'· {line}' for line in changes)

        resp = (view or {}).get('responsibility')
        busy_reasons = []
        if not runtime_not_running:
            if not fresh_view:
                busy_reasons.append('当前后台状态快照未就绪或已过期')
            if isinstance(resp, Mapping):
                if not resp.get('maintenance_allowed'):
                    blockers = [str(code) for code in (resp.get('blockers') or ())]
                    busy_reasons.append('存在未结交易责任或异常：' + '、'.join(blockers or ['NOT_READY']))
            else:
                open_cycles = [row for row in (view or {}).get('cycles', ()) if row.get('remaining_quantity', 0) > 0]
                active_orders = [row for row in (view or {}).get('orders', ()) if row.get('potential_remaining', 0) > 0]
                external_positions = (view or {}).get('external_positions') or []
                conn = (view or {}).get('connection') or {}
                unaligned_positions = [
                    row for row in (conn.get('account_positions') or ())
                    if (not row.get('configured') and (row.get('actual_long') or row.get('actual_short')))
                    or row.get('excess_long') or row.get('excess_short')
                ]
                armed = bool(view and view.get('entry_authority') == 'ARMED')
                if armed:
                    busy_reasons.append('策略当前已启用开仓（请先按 F6 停止策略）')
                if open_cycles:
                    busy_reasons.append(f'存在 {len(open_cycles)} 个未平仓持仓周期')
                if active_orders:
                    busy_reasons.append(f'存在 {len(active_orders)} 笔未终结委托')
                if external_positions or unaligned_positions or conn.get('recovery_required') or conn.get('clock_fault'):
                    busy_reasons.append('存在未收敛持仓或连接/时钟异常')

        if busy_reasons:
            box = message_box(host)
            box.setIcon(message_box.Icon.Question)
            box.setWindowTitle('保存为下次启动配置')
            box.setText(
                f'{summary}\n\n由于{"、".join(busy_reasons)}，当前不能立即重启后台服务。\n'
                '是否先将以上修改保存到本地启动配置（OnlineTrader-overrides.json），待下次安全重启后生效？'
            )
            save_btn = box.addButton('保存为下次启动配置', message_box.ButtonRole.AcceptRole)
            box.addButton('取消', message_box.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is not save_btn:
                return False
            return host._persist_next_boot_profile(store, candidate_profile)

        box = message_box(host)
        box.setIcon(message_box.Icon.Question)
        if runtime_not_running:
            box.setWindowTitle('保存并启动后台服务')
            header = f'{summary}\n\n' if summary else ''
            box.setText(
                f'{header}当前后台交易服务尚未运行。是否保存最新参数配置并立即启动后台服务？'
            )
            restart_btn = box.addButton('保存并立即启动后台服务', message_box.ButtonRole.AcceptRole)
        else:
            box.setWindowTitle('保存并应用合约变更')
            box.setText(
                f'{summary}\n\n以上变更需要重启后台交易服务，以重新加载完整交易日历并订阅行情。\n'
                '当前处于安全停开且空仓状态，建议立即重启使其在监控面板生效。'
            )
            restart_btn = box.addButton('保存并立即重启生效', message_box.ButtonRole.AcceptRole)
        later_btn = box.addButton('仅保存，下次启动生效', message_box.ButtonRole.ActionRole)
        box.addButton('取消', message_box.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is later_btn:
            return host._persist_next_boot_profile(store, candidate_profile)
        if clicked is not restart_btn:
            return False
        return host._restart_runtime_with_profile(
            store, candidate_profile, focus_contracts=[row['code'] for row in added],
        )

    def persist_next_boot_profile(self, store: Any, candidate_profile: DsvProfile) -> bool:
        host = self._host
        try:
            store.save_profile(candidate_profile)
        except (TraderError, OSError) as error:
            message = f'未能保存启动配置：{error}'
            host.dashboard.parameters.set_parameter_feedback(message, error=True)
            host.message_box_cls().critical(host, '保存配置失败', message)
            return False
        host.dashboard.parameters.mark_next_boot_saved(candidate_profile)
        host.show_home_feedback('已保存新合约到启动配置（OnlineTrader-overrides.json），重启后台服务后生效。')
        return True

    def restart_runtime_with_profile(
        self, store: Any, candidate_profile: DsvProfile, *, focus_contracts: Sequence[str] = (),
    ) -> bool:
        host = self._host
        if host._runtime_shutdown_in_progress or host._runtime_bootstrap is not None:
            return False
        from online_trader.desktop.runtime_bootstrap import BootstrapController
        from online_trader.runtime.shutdown import maintenance_stop_runtime_and_wait

        message_box = host.message_box_cls()
        view, pid, inspect_error = host._inspect_runtime_for_maintenance()
        if inspect_error is not None:
            message_box.warning(
                host,
                '后台服务状态待核对',
                f'{inspect_error}\n\n为确保账户安全，原配置与监控状态保持不变。',
            )
            return False
        if view is not None or host.pipe_name:
            ok, stop_error = host._run_runtime_shutdown(
                lambda pipe, **kw: maintenance_stop_runtime_and_wait(
                    pipe, reason='RESTART_CONFIG', **kw,
                ),
                pid=pid, view=view or host.view,
                title='OnlineTrader · 应用新合约配置',
                label='正在安全停止当前后台服务并保存新合约配置…',
            )
            if not ok:
                message_box.critical(
                    host,
                    '后台服务未能安全停止',
                    f'{stop_error or "未能确认原后台服务安全退出。"}\n\n为确保账户安全，原配置与监控状态保持不变。',
                )
                return False
        try:
            store.save_profile(candidate_profile)
        except (TraderError, OSError) as error:
            message_box.critical(
                host,
                '保存新配置失败',
                f'后台服务已停止，但写入本地配置失败：{error}',
            )
            return False

        host._detach_runtime_client()
        host.view = None
        host._boot = None
        host._stale = True
        host.snapshot_published_ns = None
        host._publication_after_ns = 0
        host.receipt_identity = None
        host._control_notice = None
        host._last_account_record = {}
        host._base_cycle_ids = []
        host._pending_focus_contracts = tuple(focus_contracts)
        host.dashboard.reset_account_view(preserve_logs=True)
        host.dashboard.parameters.set_parameter_feedback('配置已保存，正在重启后台服务并同步最新合约…')
        host.show_home_feedback('正在重启后台交易服务并初始化新合约订阅…')

        controller = BootstrapController(store.directory, account=host._runtime_account, parent=host)
        host._runtime_bootstrap = controller

        def cleanup() -> None:
            if host._runtime_bootstrap is controller:
                host._runtime_bootstrap = None
            controller.deleteLater()

        def on_ready(new_pipe: str) -> None:
            cleanup()
            if host._closing:
                return
            host.home_issue = ''
            host._attach_runtime_pipe(new_pipe)
            host.dashboard.parameters.set_parameter_feedback('后台服务已重启，新合约已同步到监控面板。')
            host.show_home_feedback('新合约配置已生效，正在获取最新行情。')

        def on_failed(error: BaseException) -> None:
            cleanup()
            code = getattr(error, 'code', 'E_RUNTIME_START')
            text = str(error)
            message = text if f'错误码：{code}' in text else f'{text}\n\n错误代码：{code}'
            host.home_issue = message
            host.dashboard.render_home()
            host.dashboard.parameters.set_parameter_feedback('后台重启失败，请核对合约代码或网络后重试。', error=True)
            host.message_box_cls().critical(host, '重启交易服务失败', message)

        def on_cancelled() -> None:
            cleanup()
            host.dashboard.parameters.set_parameter_feedback('已取消等待后台重启；新配置已保存，下次启动生效。')
            host.show_home_feedback('已取消等待重启；新合约配置已保存，下次启动时生效。')

        controller.ready.connect(on_ready)
        controller.failed.connect(on_failed)
        controller.cancelled.connect(on_cancelled)
        controller.start()
        return True

    def prepare_update_restart(self) -> None:
        host = self._host
        if (host._startup_in_progress or host._worker is not None
                or host._runtime_bootstrap is not None
                or host._runtime_shutdown_in_progress
                or (host._runtime_command_bus is not None and host._runtime_command_bus.has_inflight)
                or (host._strategy_starter is not None and host._strategy_starter.is_preparing())
                or (host._session_dialog is not None
                    and getattr(host._session_dialog, 'is_preparing', lambda: False)())):
            raise TraderError('E_ACCOUNT_BUSY', '请等待当前账户操作结束后再更新')
        if not host._runtime_mode:
            return
        from online_trader.runtime.shutdown import maintenance_stop_runtime_and_wait

        view, pid, inspect_error = host._inspect_runtime_for_maintenance()
        if inspect_error is not None:
            raise TraderError('E_RUNTIME_STOP', inspect_error)
        if view is not None:
            resp = view.get('responsibility')
            if isinstance(resp, Mapping) and not resp.get('maintenance_allowed'):
                blockers = '、'.join(str(code) for code in (resp.get('blockers') or ())) or '存在未结交易责任'
                raise TraderError(
                    'E_NOT_READY',
                    f'当前存在未结交易责任或策略仍在运行（{blockers}），请先停止策略并结清持仓/委托后再更新',
                )
            ok, stop_error = host._run_runtime_shutdown(
                lambda pipe, **kw: maintenance_stop_runtime_and_wait(
                    pipe, reason='UPDATE', **kw,
                ),
                pid=pid,
                view=view,
                title='OnlineTrader · 准备软件更新',
                label='正在核对账户无未结责任并安全退出后台服务…',
            )
            if not ok:
                raise TraderError('E_RUNTIME_STOP', stop_error or '未能确认后台交易服务安全退出')
        host._update_restart_in_progress = True
        host._runtime_shutdown_verified = True
