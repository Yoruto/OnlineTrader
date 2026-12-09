"""Account selection, timed-start scheduling, and auxiliary desktop tool window coordination."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

from online_trader.desktop.workbench_shell.host import SessionToolsHost
from online_trader.desktop.workbench_ui.account_settings import AccountPickerState
from online_trader.errors import TraderError


class WorkbenchSessionToolsCoordinator:
    """Coordinate account lookup/selection, timed starts, and report/data/session dialogs."""

    def __init__(self, host: SessionToolsHost) -> None:
        self._host = host

    def resolve_runtime_root(self) -> Path | None:
        host = self._host
        if host._runtime_root is not None:
            return host._runtime_root
        run_dir = (host.view or {}).get('configuration', {}).get('run_directory')
        if isinstance(run_dir, str) and run_dir:
            candidate = Path(run_dir).resolve()
            if (candidate.parent.parent.name == 'desktop-starts'
                    and (candidate.parent.parent.parent / 'runtime.json').is_file()):
                return candidate.parent.parent.parent
        return None

    def portable_store_and_account(self) -> tuple[Any, str | None]:
        host = self._host
        root = host._resolve_runtime_root()
        if root is None:
            return None, None
        from online_trader.runtime.portable_config import PortableAccountStore

        store = PortableAccountStore(root, host._runtime_account)
        state = store.read()
        account_id = state['selected_id']
        if host.view is not None:
            account_key = host.view.get('account_key')
            matched = next(
                (row['account_id'] for row in state['accounts'] if row['account_key'] == account_key),
                None,
            )
            if matched is not None and matched != account_id:
                store = PortableAccountStore(root, matched)
                account_id = matched
        return store, account_id

    def resolve_history_sync_context(self) -> dict[str, Any] | None:
        """Resolve local history cache path, account provider, credentials, and authoritative calendar for Workbench sync."""
        host = self._host
        view = host.view
        if not isinstance(view, Mapping):
            return None
        store, account_id = self.portable_store_and_account()
        if store is None or not account_id:
            return None
        try:
            row = store.get(account_id)
            history_path = store.history_path(row)
        except (TraderError, KeyError, OSError):
            return None
        provider = str(row.get('provider') or '')
        account_key = row['account_key']
        if account_key != view.get('account_key'):
            return None
        credentials = None
        calendar_reader = None
        if provider == 'TQ_SIMNOW':
            try:
                credentials = store.credential_reference(account_id)
                from online_trader.runtime.startup_metadata import read_market_trading_days

                calendar_reader = partial(read_market_trading_days, credentials)
            except (TraderError, OSError):
                packet = getattr(host.paired_launcher, 'packet', None)
                if packet is not None and (Path(packet) / 'simnow-credentials.json').is_file():
                    credentials = Path(packet) / 'simnow-credentials.json'
        from online_trader.runtime.history_sync import load_authoritative_trading_days

        configuration = view.get('configuration') or {}
        run_dir = configuration.get('run_directory')
        trading_days = load_authoritative_trading_days(run_dir)
        contracts = tuple(
            sym.get('code') for sym in (configuration.get('strategy_symbols') or configuration.get('symbols') or ())
            if isinstance(sym, Mapping) and isinstance(sym.get('code'), str)
        )
        return {
            'history_path': Path(history_path),
            'account_key': account_key,
            'provider': provider,
            'credentials': credentials,
            'trading_days': trading_days,
            'calendar_reader': calendar_reader,
            'known_contracts': contracts,
        }

    def read_account_login(self) -> str | None:
        host = self._host
        account = host.selected_account
        try:
            if account is not None:
                value = host.store.credential_reference(account['account_id']).resolve()
                return value.get('simnow_username') or value['username']
            packet = getattr(host.paired_launcher, 'packet', None)
            if packet is not None:
                from online_trader.gateway.simnow import account_fingerprint, credentials

                username = credentials(packet / 'simnow-credentials.json')['simnow_username']
                if host.paired_account_key == 'SIM:SIMNOW:' + account_fingerprint(username):
                    return username
        except (TraderError, OSError):
            pass
        return account['masked_login'] if account is not None else None

    def display_account(self) -> tuple[str, str]:
        host = self._host
        key = host.view['account_key'] if host.view else host.paired_account_key
        display = host.view.get('account_display') if host.view else None
        if isinstance(display, Mapping):
            provider = {'TQ_SIMNOW': 'SimNow 模拟', 'TQKQ': '快期模拟'}.get(
                display.get('provider'), display.get('provider'),
            )
            masked = display.get('masked_login')
            if provider and masked:
                return provider, masked
        account = host.selected_account
        if account and key in (None, account['account_key']):
            environment = account['environment']
            return (
                {'ONLINE_SIM': '模拟账户', 'LIVE': '正常账户'}.get(environment, '账户类型未知'),
                host._account_login or account['masked_login'],
            )
        if key:
            account_type = (
                '模拟账户' if key.startswith('SIM:') else '正常账户' if key.startswith('LIVE:') else '账户类型未知'
            )
            login = host._account_login if key == host.paired_account_key else None
            return account_type, login or '未提供'
        if host._runtime_mode and host.view is None:
            return '未连接', '未同步'
        return '', '未选择'

    def open_accounts(self) -> None:
        host = self._host
        if host.store is None:
            host.notice_label.setText('请通过 --account-store 指定本产品账户目录。')
            return
        if host.paired_launcher is not None:
            return
        from online_trader.desktop.accounts import AccountDialog

        dialog = AccountDialog(host.store, host, use_account=host.use_account)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
        host.dashboard.reload_accounts()

    def select_account(self) -> None:
        host = self._host
        if host._runtime_mode:
            account_id = host.dashboard.accounts.selected_account_id()
            if account_id is not None:
                host.switch_runtime_account(account_id)
            return
        if host.store is None or host.paired_launcher is not None:
            return
        account_id = host.dashboard.accounts.selected_account_id()
        if account_id is None:
            return
        try:
            host.use_account(account_id)
        except TraderError as error:
            host.notice_label.setText(f'账号未切换 · {error} · {error.code}')
            host.dashboard.reload_accounts()

    @staticmethod
    def account_picker_options(rows: list[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
        options = []
        for account in sorted(rows, key=lambda item: item['provider'] != 'TQ_SIMNOW'):
            provider = 'SimNow' if account['provider'] == 'TQ_SIMNOW' else '快期模拟'
            options.append((f"{provider} · {account['alias']} · {account['masked_login']}", account['account_id']))
        return tuple(options)

    def account_picker_state(self) -> AccountPickerState:
        host = self._host
        if host._runtime_mode:
            return self.runtime_account_picker_state()
        state = host.store.read() if host.store is not None else None
        rows = state.get('accounts', []) if isinstance(state, dict) else []
        choices = self.account_picker_options(rows)
        if not choices:
            choices = (('SimNow（已绑定）' if host.paired_launcher else '请先添加模拟账号', None),)
        ready = host.paired_launcher is None and not host._startup_in_progress
        return AccountPickerState(
            choices=choices,
            selected_id=host.selected_account['account_id'] if host.selected_account is not None else None,
            can_switch=bool(rows) and ready,
            can_manage=host.store is not None and ready,
            can_attach=host.store is not None and ready,
        )

    def runtime_account_picker_state(self) -> AccountPickerState:
        host = self._host
        root = host._resolve_runtime_root()
        busy = host._closing or host._runtime_shutdown_in_progress or host._runtime_bootstrap is not None
        owner_exited = (getattr(host, '_owner_lifecycle', None) or {}).get('state') in {
            'OWNER_CRASHED',
            'OWNER_STOPPED',
        }
        can_reattach = bool(not busy and root is not None and (host.view is None or owner_exited))
        if root is not None:
            from online_trader.runtime.portable_config import PortableAccountStore

            try:
                state = PortableAccountStore(root, host._runtime_account).read()
                rows = state.get('accounts', [])
            except (TraderError, OSError, ValueError, TypeError) as error:
                rows = []
                if host._diagnostic_sink is not None:
                    host._diagnostic_sink.record(
                        'WORKBENCH_ACCOUNT_PICKER_FALLBACK',
                        component='LIFECYCLE',
                        severity='WARNING',
                        runtime_boot_id=host._boot,
                        payload={'reason': getattr(error, 'code', type(error).__name__)},
                    )
            if rows:
                active_key = host.view.get('account_key') if host.view is not None else None
                selected = next((item['account_id'] for item in rows if item['account_key'] == active_key), None)
                return AccountPickerState(
                    choices=self.account_picker_options(rows),
                    selected_id=selected or state.get('selected_id'),
                    can_switch=not busy,
                    can_attach=can_reattach,
                )
        display = host.view.get('account_display') if host.view is not None else None
        if not isinstance(display, Mapping):
            return AccountPickerState(choices=(('等待 Runtime 账号投影', None),), can_attach=can_reattach)
        provider = {'TQ_SIMNOW': 'SimNow', 'TQKQ': '快期模拟'}.get(
            display.get('provider'), display.get('provider') or '运行时账号',
        )
        alias = display.get('alias') or '已绑定'
        masked = display.get('masked_login') or '未提供'
        return AccountPickerState(
            choices=((f'{provider} · {alias} · {masked}', host.view['account_key']),),
            can_attach=can_reattach,
        )

    def attach_selected(self) -> None:
        host = self._host
        if host._runtime_mode:
            host.reattach_runtime()
            return
        if host.store is None or host.paired_launcher is not None:
            return
        try:
            host.use_account()
        except TraderError as error:
            host.notice_label.setText(f'账号未切换 · {error} · {error.code}')

    def use_account(self, account_id: str | None = None, expected_revision: int | None = None) -> None:
        host = self._host
        if (host._closing or host._worker is not None or host._startup_in_progress
                or (host._strategy_starter is not None and host._strategy_starter.is_preparing())):
            raise TraderError('E_ACCOUNT_BUSY', '请等待当前账户操作结束')
        state = host.store.read()
        if expected_revision is not None and state['revision'] != expected_revision:
            raise TraderError('E_REVISION_CONFLICT', '账户目录已变化，请刷新')
        if account_id is None:
            account_id = state['selected_id']
        if account_id is None:
            host.notice_label.setText('请先在账户管理中选择账户。')
            return
        attached_id = host.selected_account['account_id'] if host.selected_account else None
        if state['selected_id'] != account_id or attached_id not in (None, account_id):
            state = host.store.change(
                'select',
                expected_revision=state['revision'],
                account_id=account_id,
                attached_account_id=attached_id,
            )
        account = next(row for row in state['accounts'] if row['account_id'] == account_id)
        if attached_id == account_id and host.pipe_name == host.store.pipe_name(account):
            host.selected_account = account
            host._account_login = host._read_account_login()
            host.dashboard.reload_accounts()
            host.refresh()
            return
        host._attach_account(account)

    def attach_account(self, account: dict[str, Any]) -> None:
        host = self._host
        host.cancel_timed_start()
        host.selected_account = account
        host.pipe_name = host.store.pipe_name(account)
        if host._strategy_starter is not None:
            host._strategy_starter.status_timer.stop()
            host._strategy_starter.deleteLater()
            host._strategy_starter = None
        if host._session_dialog is not None:
            host._session_dialog.status_timer.stop()
            host._session_dialog.close()
            host._session_dialog.deleteLater()
            host._session_dialog = None
        host._account_login = host._read_account_login()
        host._boot = None
        host.view = None
        host.receipt_identity = None
        host._stale = True
        host._account_key = None
        host.snapshot_published_ns = None
        host._publication_after_ns = 0
        host._observe_connection_recovery(None)
        host._finished_run = None
        host._control_notice = None
        host.home_feedback = host.home_issue = ''
        host._last_account_record = {}
        host._base_cycle_ids = []
        host.monitor_diagnostics = None
        host._diagnostic_write_failed = False
        host.reset_account_tables_for_switch()
        host.account_label.setText('账户 · ' + host.display_account()[1])
        host.funds_label.setText('资金未知 · 等待所选账号同步')
        host.connection_label.setText('等待所选账户同步')
        host.connection_detail.setText('尚未连接 · 等待柜台同步')
        host.kernel_label.setText('内核：未知 · 新仓权限：未知')
        host.dashboard.reload_accounts()
        host.dashboard.reset_account_view()
        host._enable_commands(False)
        host._tray.set_status('idle')
        # Child report windows are account-bound and must not silently follow.
        if host._reports_window is not None:
            host._reports_window.close()
            host._reports_window = None
        host.refresh()

    def open_reports(self) -> None:
        host = self._host
        if not host._runtime_mode:
            host._open_status_reports()
            return
        from online_trader.desktop.reports import StandaloneReportsWindow

        host.dashboard.account_history.request_live_account_snapshot()
        if host._reports_window is None or not isinstance(host._reports_window, StandaloneReportsWindow):
            if host._reports_window is not None:
                host._reports_window.close()
            host._reports_window = StandaloneReportsWindow(
                host.dashboard.account_history.standalone_report_data,
                refresh_history=lambda: host.dashboard.account_history.request_account_history(force=True),
                refresh_live=host.dashboard.account_history.request_live_account_snapshot,
            )
        else:
            host._reports_window.refresh()
        host._reports_window.show()
        host._reports_window.raise_()
        host._reports_window.activateWindow()

    def open_data(self) -> None:
        host = self._host
        if host.store is None:
            host.notice_label.setText('请通过 --account-store 指定本产品账户目录，或使用 data desktop。')
            return
        from online_trader.desktop.data import DataDialog
        from online_trader.marketdata import ReferenceStore

        host._data_dialog = DataDialog(ReferenceStore(host.store.directory / 'reference'), host)
        host._data_dialog.show()

    def arrange_timed_start(self) -> None:
        host = self._host
        if host._scheduled_start is not None:
            host.cancel_timed_start()
            return
        if host.store is None or host.selected_account is None or host.paired_launcher is not None:
            host.show_home_feedback('请先选择要定时启动的模拟账户。')
            return

        def arrange() -> None:
            from online_trader.scheduling.reference import CalibratedClock

            profile = host.current_start_profile()
            settings = profile.to_record()['settings']
            schedule = settings['schedule']
            on_launch = settings['trade']['auto_start_on_launch']
            if not (schedule['enabled'] or on_launch):
                host.show_home_feedback('当前参数未启用定时启动或软件启动时自动启动。')
                return
            message = (
                f"模拟账户 {host.selected_account['masked_login']}，{len(settings['symbols'])} 个品种。\n"
                f"北京时间日盘 {schedule['day_start_time']}、夜盘 {schedule['night_start_time']}，"
                f"补启动 {schedule['catch_up_minutes']} 分钟。\n"
                '确认后仅启动一次，有效至授时当日北京时间 24:00。'
            )
            message_box = host.message_box_cls()
            if message_box.question(host, '安排定时启动', message) != message_box.Yes:
                return
            host._scheduled_start = {
                'account_id': host.selected_account['account_id'],
                'profile_hash': profile.content_hash,
                'ends': None,
                'on_launch': on_launch,
            }
            host._schedule_clock = CalibratedClock(lazy=True)
            host.dashboard.parameters.set_timed_start_scheduled(True)
            host.pause_button.setEnabled(True)
            host.show_home_feedback('已安排本次定时启动。')
            host.schedule_timer.start()
            host.check_timed_start(on_launch=on_launch)

        host._action(arrange)

    def cancel_timed_start(self, *, message: str = '已取消本次定时启动。') -> None:
        host = self._host
        if host._scheduled_start is not None:
            host._scheduled_start = None
            host._schedule_clock = None
            host.schedule_timer.stop()
            host.dashboard.parameters.set_timed_start_scheduled(False)
            host.show_home_feedback(message)
            if host.view is None:
                host.pause_button.setEnabled(False)

    def check_timed_start(self, now: Any = None, *, on_launch: bool = False) -> None:
        host = self._host
        scheduled = host._scheduled_start
        if scheduled is None:
            if host._guard_launch:
                host.show_home_feedback('守护已打开工作台，请安排本次策略启动。')
                host._guard_launch = False
            return
        if host._closing or host.selected_account is None or (
                host.selected_account['account_id'] != scheduled['account_id']):
            host.cancel_timed_start()
            return
        if host.view is not None:
            host.cancel_timed_start()
            host.show_home_feedback('原执行器已连接，请在主控核对策略状态。')
            return
        if host._startup_in_progress or host._worker is not None:
            return
        if now is None:
            clock = host._schedule_clock
            if clock is None:
                return
            clock.poll()
            if not clock.entry_ready():
                host.show_home_feedback('等待应用授时后开始核对定时启动。')
                return
            now = clock.now()
        if scheduled['ends'] is None:
            from online_trader.scheduling.calendar import CHINA_TIME

            local = now.astimezone(CHINA_TIME)
            scheduled['ends'] = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        if now >= scheduled['ends']:
            host.cancel_timed_start()
            return
        on_launch = scheduled.pop('on_launch', on_launch)
        from online_trader.runtime.desktop_bootstrap import timed_start_trigger
        try:
            profile = host.current_start_profile()
            if profile.content_hash != scheduled['profile_hash']:
                raise TraderError('E_REVISION_CONFLICT', '已安排的账号或策略参数发生变化。')
            trigger = timed_start_trigger(profile, now, on_launch=on_launch)
        except TraderError as error:
            host.cancel_timed_start()
            host.show_home_feedback(str(error))
            return
        if trigger:
            host.cancel_timed_start(message=f'定时启动已触发 · {trigger}')
            host.open_session(timed_trigger=trigger, now=now)

    def open_session(self, *, timed_trigger: Any = None, now: Any = None) -> None:
        del timed_trigger, now
        host = self._host
        if host.view is not None:
            host.start_strategy()
            return
        host.notice_label.setText('请先连接 Standalone Runtime 后再启动策略。')
