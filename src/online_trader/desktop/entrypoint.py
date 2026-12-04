"""Windows workbench entry point. Opening the window is an offline action."""
import argparse
import json
from contextlib import nullcontext
from pathlib import Path
import os
import sys

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from online_trader import __version__
from online_trader.accounts import AccountStore
from online_trader.desktop.dingtalk import DingTalkSettings
from online_trader.errors import TraderError
from online_trader.runtime.instance import AccountLock
from online_trader.runtime.launch import SessionLauncher
from online_trader.stdio_safety import install_resilient_stdio


def license_status_text():
    lines = ('程序：OnlineTrader', f'版本：{__version__}', '内核来源：OnlineTrader',
             '机器码：—', '状态：本地模拟功能可用', '到期：—', '功能：快期模拟、SimNow 模拟',
             '实盘开新仓：未启用')
    return '\n'.join(lines) + '\n'


def bundled_defaults():
    if not getattr(sys, 'frozen', False):
        return None, None, None
    directory = Path(sys.executable).parent
    from online_trader.update_install import managed_root
    root = managed_root(sys.executable)
    if root is not None and (root / 'OnlineTrader.exe').is_file():
        directory = root
    profile = directory / 'OnlineTrader-parameters.json'
    config = directory / 'OnlineTrader-defaults.json'
    if not config.is_file():
        return profile if profile.is_file() else None, None, None
    try:
        data = json.loads(config.read_text(encoding='utf-8-sig'))
        accounts = data.get('simulation')
        ding = data.get('dingtalk')
        notification = DingTalkSettings.parse(**ding) if ding is not None else None
    except (ValueError, AttributeError, TypeError, TraderError):
        raise TraderError('E_CONFIG_FILE', '请检查程序目录中的 OnlineTrader-defaults.json。') from None
    return profile if profile.is_file() else None, accounts, notification


def main(argv=None, *, _recovered_ui_hang=False):
    install_resilient_stdio()
    parser = argparse.ArgumentParser(description='OnlineTrader 交易工作台')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--simnow-packet', type=Path)
    source.add_argument('--account-store', type=Path)
    source.add_argument('--runtime-pipe', help='通过独立接口附着交易运行时')
    source.add_argument('--runtime-root', type=Path,
                        help='从便携配置附着或启动交易运行时，再打开同一工作台')
    parser.add_argument('--runtime-account', help='runtime.json 中要启动的账户 ID')
    parser.add_argument('--dsv-config', type=Path, help='读取原 DSV 已保存的业务参数')
    parser.add_argument('--allow-multi', action='store_true', help='允许打开多个工作台窗口')
    parser.add_argument('--autostart', action='store_true', help='打开工作台并显示守护启动反馈')
    parser.add_argument('--license', action='store_true', help='写入本机授权状态诊断后退出')
    parser.add_argument('--compare-fills', nargs='?', const='', metavar='CSV',
                        help='打开本地成交对照，或预填指定 CSV')
    parser.add_argument('--diagnostic-reporter', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--diagnostic-runtime-root', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.diagnostic_reporter is not None:
        if args.diagnostic_runtime_root is None:
            parser.error('--diagnostic-reporter requires --diagnostic-runtime-root')
        from online_trader.diagnostics.reporter import report
        return report(args.diagnostic_runtime_root, args.diagnostic_reporter)
    if args.diagnostic_runtime_root is not None:
        parser.error('--diagnostic-runtime-root requires --diagnostic-reporter')
    if args.license:
        directory = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path.cwd()
        try:
            (directory/'授权状态.txt').write_text(license_status_text(), encoding='utf-8')
        except OSError:
            return 2
        return 0
    if args.dsv_config is not None and args.simnow_packet is not None:
        parser.error('--dsv-config and --simnow-packet cannot be combined')
    if args.compare_fills is not None and args.simnow_packet is not None:
        parser.error('--compare-fills and --simnow-packet cannot be combined')
    app = QApplication.instance() or QApplication([])
    if not os.environ.get('QT_STYLE_OVERRIDE'):
        app.setStyle('Fusion')
    app.setApplicationName('OnlineTrader')
    try:
        update_root = None
        if getattr(sys, 'frozen', False):
            from online_trader.update_install import assert_payload_managed_launch, managed_root
            assert_payload_managed_launch(sys.executable, sys.argv[1:] if argv is None else argv)
            update_root = managed_root(sys.executable)
        runtime_root = args.runtime_root
        if (runtime_root is None and args.simnow_packet is None and args.account_store is None
                and args.runtime_pipe is None and args.dsv_config is None and args.compare_fills is None):
            from online_trader.desktop.runtime_bootstrap import bundled_runtime_root
            runtime_root = bundled_runtime_root()
            if runtime_root is None:
                raise TraderError(
                    'E_RUNTIME_CONFIG',
                    '未找到 Standalone Runtime 配置；默认入口不会回落到旧工作台。'
                    '请使用带 runtime 目录的完整交付包，Legacy 维护需显式指定旧入口参数。',
                )
        if runtime_root is not None:
            from online_trader.desktop.runtime_bootstrap import BootstrapController
            from online_trader.desktop.workbench_instance import WorkbenchActivationServer
            from online_trader.desktop.workbench import WorkbenchWindow
            if args.allow_multi:
                parser.error('--allow-multi is not supported by the Standalone Runtime Workbench')
            with AccountLock('DESKTOP:ONLINE-TRADER'):
                activation = WorkbenchActivationServer(app)
                activation.listen()
                bootstrap = BootstrapController(runtime_root, account=args.runtime_account, parent=app)
                windows = []
                restart_for_update = False
                resolved_runtime_root = runtime_root.resolve()
                runtime_update_root = (update_root if update_root is not None
                                       and resolved_runtime_root.is_relative_to(update_root.resolve()) else None)

                def _ensure_window(pipe=None):
                    if windows:
                        window = windows[0]
                        if pipe:
                            window._attach_runtime_pipe(pipe)
                        return window

                    def request_restart():
                        nonlocal restart_for_update
                        window.prepare_update_restart()
                        restart_for_update = True
                        window._tray.close_window()

                    window = WorkbenchWindow(
                        pipe, runtime_view=True, update_root=runtime_update_root,
                        update_restart=request_restart if runtime_update_root is not None else None,
                        runtime_root=resolved_runtime_root,
                        runtime_account=args.runtime_account,
                    )
                    window.setAttribute(Qt.WA_DeleteOnClose)
                    window.destroyed.connect(app.quit)
                    windows.append(window)
                    window.show()
                    return window

                def runtime_ready(pipe):
                    window = _ensure_window(pipe)
                    QTimer.singleShot(0, window.refresh)

                def runtime_failed(error):
                    window = _ensure_window(None)
                    code = getattr(error, 'code', 'E_RUNTIME_START')
                    text = str(error)
                    window.home_issue = text if f'错误码：{code}' in text else f'{text}\n\n错误代码：{code}'
                    window.show_home_feedback(f'Runtime 未连接（{code}）；可切换账号、修改配置或查看诊断。')
                    window.dashboard.render_home()
                    window.dashboard.reload_accounts()

                def activate_workbench():
                    if windows:
                        windows[0]._tray.show_window()
                    else:
                        bootstrap.progress.show()
                        bootstrap.progress.raise_()
                        bootstrap.progress.activateWindow()

                app.setQuitOnLastWindowClosed(False)
                activation.activation_requested.connect(activate_workbench)
                bootstrap.ready.connect(runtime_ready)
                bootstrap.failed.connect(runtime_failed)
                bootstrap.cancelled.connect(lambda: app.exit(1))
                app.aboutToQuit.connect(bootstrap.shutdown)
                app.aboutToQuit.connect(activation.close)
                bootstrap.start()
                result = app.exec()
                activation.close()
                bootstrap.shutdown()
                if restart_for_update:
                    from online_trader.update_install import RESTART_FOR_UPDATE
                    return RESTART_FOR_UPDATE
                return result
        if args.runtime_account is not None:
            parser.error('--runtime-account requires --runtime-root or an adjacent packaged runtime')
        if args.runtime_pipe is not None:
            if args.allow_multi:
                parser.error('--allow-multi is not supported by the Standalone Runtime Workbench')
            from online_trader.desktop.workbench_instance import WorkbenchActivationServer
            with AccountLock('DESKTOP:ONLINE-TRADER'):
                activation = WorkbenchActivationServer(app)
                activation.listen()
                # Runtime attachment deliberately reuses the established dev
                # WorkbenchWindow/WorkbenchLayout.  Only the state and command
                # transport changes; users keep the exact same interface.
                from online_trader.desktop.workbench import run
                return run(args.runtime_pipe, runtime_view=True, activation_server=activation)
        from online_trader.desktop.workbench import run
        if args.simnow_packet is not None:
            launcher = SessionLauncher.for_simnow(args.simnow_packet)
            with (nullcontext() if args.allow_multi else AccountLock('DESKTOP:ONLINE-TRADER')):
                return run(launcher.review()['pipe'], paired_launcher=launcher)
        store = AccountStore(args.account_store or Path(os.environ['LOCALAPPDATA']) / 'OnlineTrader' / 'accounts')
        profile, accounts, notification = (None, None, None)
        if args.compare_fills is None and args.account_store is None:
            profile, accounts, notification = bundled_defaults()
        account_id = store.read()['selected_id']
        account = store.get(account_id) if account_id is not None else None
        if args.compare_fills is not None:
            from online_trader.desktop.reconciliation import run as run_comparison
            return run_comparison(store.ledger_path(account) if account else None,
                                  account['account_key'] if account else None,
                                  statement_path=Path(args.compare_fills) if args.compare_fills else None)
        pipe = store.pipe_name(account) if account else None
        with (nullcontext() if args.allow_multi else AccountLock('DESKTOP:ONLINE-TRADER')):
            if accounts is not None:
                account_id = store.initialize_simulation_accounts(accounts, packaged=True)['selected_id']
                pipe = store.pipe_name(store.get(account_id)) if account_id is not None else None
            if (getattr(sys, 'frozen', False) and not args.allow_multi
                    and args.account_store is None and args.dsv_config is None):
                if update_root is not None:
                    return run(pipe, store=store, account_id=account_id,
                               dsv_config=profile, autostart=args.autostart, update_root=update_root,
                               notification=notification)
            return run(pipe, store=store, account_id=account_id, dsv_config=args.dsv_config or profile,
                       autostart=args.autostart, notification=notification)
    except (TraderError, OSError) as error:
        if isinstance(error, TraderError) and error.code == 'E_INSTANCE_EXISTS':
            from online_trader.desktop.workbench_instance import (
                request_existing_workbench,
                terminate_unresponsive_workbench,
            )
            if request_existing_workbench():
                return 0
            if args.autostart:
                return 0
            if not _recovered_ui_hang:
                box = QMessageBox(None)
                box.setIcon(QMessageBox.Icon.Warning)
                box.setWindowTitle('工作台界面无响应')
                box.setText(
                    '检测到已有 OnlineTrader 工作台进程正在运行，但界面当前无响应（疑似卡死）。\n\n'
                    '是否仅安全重启工作台界面并重新连接后台服务？\n'
                    '（后台交易运行时与既有持仓保护不会受到影响。）'
                )
                restart_btn = box.addButton('仅重启工作台界面', QMessageBox.ButtonRole.AcceptRole)
                box.addButton('取消', QMessageBox.ButtonRole.RejectRole)
                box.exec()
                if box.clickedButton() is restart_btn:
                    if terminate_unresponsive_workbench():
                        return main(argv, _recovered_ui_hang=True)
                    QMessageBox.critical(
                        None,
                        '无法安全重启工作台界面',
                        '未能安全确认或结束无响应的工作台界面进程。为避免误伤后台交易运行时，已停止自动操作；'
                        '请稍候重试，或确认无持仓风险后再排查。',
                    )
                    return 2
                return 0
        QMessageBox.critical(None, 'OnlineTrader 启动失败', str(error))
        return 2
