"""Windows Standalone Trading Runtime workbench entry point."""

import argparse
import os
from pathlib import Path
import sys

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from online_trader import __version__
from online_trader.errors import TraderError
from online_trader.runtime.instance import AccountLock
from online_trader.stdio_safety import install_resilient_stdio


def license_status_text():
    lines = (
        '程序：OnlineTrader',
        f'版本：{__version__}',
        '内核来源：OnlineTrader',
        '机器码：—',
        '状态：本地模拟功能可用',
        '到期：—',
        '功能：快期模拟、SimNow 模拟',
        '实盘开新仓：未启用',
    )
    return '\n'.join(lines) + '\n'


def main(argv=None, *, _recovered_ui_hang=False):
    install_resilient_stdio()
    parser = argparse.ArgumentParser(description='OnlineTrader 交易工作台')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--runtime-pipe', help='通过独立接口附着交易运行时')
    source.add_argument(
        '--runtime-root',
        type=Path,
        help='从便携配置附着或启动交易运行时，再打开同一工作台',
    )
    parser.add_argument('--runtime-account', help='runtime.json 中要启动的账户 ID')
    parser.add_argument('--autostart', action='store_true', help='打开工作台并显示守护启动反馈')
    parser.add_argument('--license', action='store_true', help='写入本机授权状态诊断后退出')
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
            (directory / '授权状态.txt').write_text(license_status_text(), encoding='utf-8')
        except OSError:
            return 2
        return 0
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
        if runtime_root is None and args.runtime_pipe is None:
            from online_trader.desktop.runtime_bootstrap import bundled_runtime_root

            runtime_root = bundled_runtime_root()
            if runtime_root is None:
                raise TraderError(
                    'E_RUNTIME_CONFIG',
                    '未找到 Standalone Runtime 配置；请使用带 runtime 目录的完整交付包，或通过 --runtime-root 指定目录。',
                )
        if runtime_root is not None:
            from online_trader.desktop.runtime_bootstrap import BootstrapController
            from online_trader.desktop.workbench import WorkbenchWindow
            from online_trader.desktop.workbench_instance import WorkbenchActivationServer

            with AccountLock('DESKTOP:ONLINE-TRADER'):
                activation = WorkbenchActivationServer(app)
                activation.listen()
                bootstrap = BootstrapController(runtime_root, account=args.runtime_account, parent=app)
                windows = []
                restart_for_update = False
                resolved_runtime_root = runtime_root.resolve()
                runtime_update_root = (
                    update_root
                    if update_root is not None and resolved_runtime_root.is_relative_to(update_root.resolve())
                    else None
                )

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
                        pipe,
                        runtime_view=True,
                        update_root=runtime_update_root,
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
        from online_trader.desktop.workbench_instance import WorkbenchActivationServer

        with AccountLock('DESKTOP:ONLINE-TRADER'):
            activation = WorkbenchActivationServer(app)
            activation.listen()
            from online_trader.desktop.workbench import run

            return run(args.runtime_pipe, runtime_view=True, activation_server=activation)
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
                    '（后台交易运行时与既有持仓保护不会受到影响。）',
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
