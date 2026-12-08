"""Attach the desktop to a Runtime, starting a disarmed owner when needed."""

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from uuid import uuid4

from PySide6.QtCore import QObject, QThread, Signal
from PySide6.QtWidgets import QProgressDialog

from online_trader.contracts.codec import strict_loads
from online_trader.errors import TraderError
from online_trader.runtime.executable import bundled_cli
from online_trader.runtime.portable_config import PortableAccountStore
from online_trader.runtime.instance_registry import read_runtime_instance
from online_trader.transport.workbench_snapshot import read_workbench_publication


EXISTING_RUNTIME = 'EXISTING_RUNTIME'
RUNTIME_UNCONFIRMED = 'RUNTIME_UNCONFIRMED'
CONFIRMED_NO_RUNTIME = 'CONFIRMED_NO_RUNTIME'


@dataclass(frozen=True, slots=True)
class RuntimeDiscoveryResult:
    """Explicit 3-state classification for host Runtime attach vs cold launch."""

    state: str
    pipe: str | None = None
    account_meta: dict[str, Any] | None = None
    store: Any = None
    selected: dict[str, Any] | None = None
    account_config_error: TraderError | None = None
    error: TraderError | None = None
    lock_held: bool = False


_CONNECTION_ERRORS = frozenset({'E_PIPE', 'E_PIPE_CLOSED', 'E_TIMEOUT'})
_PHASE_LABELS = {
    'STARTUP_CHECKING': '正在核对本机 Runtime、账号与启动请求…',
    'STARTUP_READING_MARKET': '正在连接行情并核对交易日与合约…',
    'STARTUP_PREPARED': '正在连接模拟柜台并同步账户状态…',
    'STARTUP_RECOVERING': '正在从柜台同步当前账户状态，新增开仓保持关闭…',
}
_FAILURE_HINTS = {
    'E_RUNTIME_CONFIG': 'Runtime 配置不完整或格式无效，请核对交付目录中的运行配置。',
    'E_STORAGE': '本次 Runtime 的临时存储或历史缓存不可用，请查看启动诊断。',
    'E_SCOPE': '账号、provider、配置或启动范围不一致，Runtime 已拒绝启动。',
    'E_INSTANCE_EXISTS': '这台电脑已有一个 Runtime，但在等待期内没有取得它的工作台接口；请查看已运行的 Runtime。其他电脑不受此限制。',
    'E_GATEWAY_CONNECT': '模拟账号或行情连接失败，请核对网络与账号配置。',
}
_launched_processes = []


def bundled_runtime_root():
    """Return an adjacent configured Runtime for a frozen desktop, if present."""
    if not getattr(sys, 'frozen', False):
        return None
    directory = Path(sys.executable).resolve().parent
    try:
        from online_trader.update_install import managed_root
        root = managed_root(sys.executable)
        if root is not None:
            stable = root / 'runtime'
            if (stable / 'runtime.json').is_file():
                return stable
            if (root / 'OnlineTrader.exe').is_file():
                directory = root
    except (OSError, ValueError, KeyError, TypeError):
        pass
    candidate = directory / 'runtime'
    return candidate if (candidate / 'runtime.json').is_file() else None


def _cli_command():
    packaged = bundled_cli()
    if packaged is not None:
        if not packaged.is_file():
            raise TraderError('E_DEPENDENCY', 'OnlineTraderCLI.exe is missing beside the desktop application')
        return [str(packaged)]
    executable = Path(sys.executable).resolve()
    if executable.name.casefold() == 'pythonw.exe':
        console = executable.with_name('python.exe')
        if console.is_file():
            executable = console
    return [str(executable), '-X', 'utf8', '-m', 'online_trader']


def _probe(pipe, expected_account_key):
    pub = read_workbench_publication(pipe, expected_account_key)
    if pub is None:
        return None
    view = pub.get('view')
    if not isinstance(view, dict):
        raise TraderError('E_RUNTIME_VIEW', 'Runtime did not provide an attributable account baseline')
    account_key = view.get('account_key')
    if account_key != expected_account_key:
        raise TraderError('E_SCOPE', 'Runtime baseline belongs to a different account')
    return {'kind': 'BASELINE', 'body': {'base': pub['base'], 'view': view, 'metadata': pub['metadata']}}


def _discover_runtime():
    """Return a verified host Runtime endpoint, never a registry claim alone."""
    record = read_runtime_instance()
    if record is None:
        return None
    return record if _probe(record['pipe'], record['account_key']) is not None else None


def _try_load_portable_account(runtime_root: Path, account: str | None):
    """Load account catalogue only (never strategy profile); defer config errors."""
    try:
        store = PortableAccountStore(runtime_root, account)
        selected = store.get(store.read()['selected_id'])
        pipe = store.pipe_name(selected)
        return store, selected, pipe, None
    except (TraderError, OSError, KeyError, ValueError, TypeError) as error:
        wrapped = error if isinstance(error, TraderError) else TraderError(
            'E_RUNTIME_CONFIG', 'Account, provider or private login configuration is invalid',
        )
        return None, None, None, wrapped


def classify_runtime_state(
    runtime_root: Path | str,
    *,
    account: str | None = None,
    attach_policy: str = 'attach-any',
    expected_account_key: str | None = None,
) -> RuntimeDiscoveryResult:
    """Classify host Runtime into EXISTING_RUNTIME, RUNTIME_UNCONFIRMED, or CONFIRMED_NO_RUNTIME.

    Host discovery runs BEFORE loading local startup parameter/account config so
    corrupted local startup files never block attaching to a running Runtime.
    """
    resolved_root = Path(runtime_root).resolve()
    try:
        discovered = _discover_runtime()
    except TraderError as error:
        return RuntimeDiscoveryResult(state=RUNTIME_UNCONFIRMED, error=error)

    if discovered is not None:
        if attach_policy == 'attach-exact':
            expected_key = expected_account_key
            if expected_key is None:
                _, selected, _, config_error = _try_load_portable_account(resolved_root, account)
                if config_error is not None or selected is None:
                    return RuntimeDiscoveryResult(
                        state=RUNTIME_UNCONFIRMED,
                        error=TraderError(
                            'E_INSTANCE_EXISTS',
                            '本机已有 Runtime 正在运行，但无法核对目标切换账号配置；为确保安全未启动第二个实例。',
                        ),
                    )
                expected_key = selected['account_key']
            if discovered.get('account_key') != expected_key:
                return RuntimeDiscoveryResult(
                    state=RUNTIME_UNCONFIRMED,
                    error=TraderError(
                        'E_INSTANCE_EXISTS',
                        '当前本机仍有其他账号的 Runtime 正在运行，请先完成安全退出后再切换。',
                    ),
                )
        attached = {
            'alias': discovered['account_alias'],
            'masked_login': discovered['masked_login'],
            'account_key': discovered['account_key'],
        }
        return RuntimeDiscoveryResult(
            state=EXISTING_RUNTIME,
            pipe=discovered['pipe'],
            account_meta=attached,
        )

    store, selected, pipe, account_config_error = _try_load_portable_account(resolved_root, account)
    if selected is not None and pipe is not None:
        target_key = (
            expected_account_key
            if (attach_policy == 'attach-exact' and expected_account_key)
            else selected['account_key']
        )
        try:
            if _probe(pipe, target_key) is not None:
                return RuntimeDiscoveryResult(
                    state=EXISTING_RUNTIME,
                    pipe=pipe,
                    account_meta=selected,
                    store=store,
                    selected=selected,
                )
        except TraderError as error:
            return RuntimeDiscoveryResult(
                state=RUNTIME_UNCONFIRMED,
                pipe=pipe,
                account_meta=selected,
                store=store,
                selected=selected,
                error=error,
            )

    from online_trader.runtime.instance import runtime_owner_exists

    try:
        owner_exists = bool(runtime_owner_exists())
    except (TraderError, OSError) as error:
        code = getattr(error, 'code', 'E_INSTANCE_LOCK')
        return RuntimeDiscoveryResult(
            state=RUNTIME_UNCONFIRMED,
            pipe=pipe,
            store=store,
            selected=selected,
            account_config_error=account_config_error,
            error=TraderError(code, f'无法确认本机 Runtime 运行状态，为避免形成重复 Owner 已拒绝冷启动：{error}'),
        )

    if owner_exists:
        return RuntimeDiscoveryResult(
            state=RUNTIME_UNCONFIRMED,
            pipe=pipe,
            store=store,
            selected=selected,
            account_config_error=account_config_error,
            lock_held=True,
        )

    return RuntimeDiscoveryResult(
        state=CONFIRMED_NO_RUNTIME,
        pipe=pipe,
        store=store,
        selected=selected,
        account_config_error=account_config_error,
    )


def _read_small_json(path):
    try:
        with Path(path).open('rb') as stream:
            raw = stream.read(65_537)
        if len(raw) > 65_536:
            return None
        value = strict_loads(raw.decode('utf-8-sig'))
        return value if type(value) is dict else None
    except (OSError, TraderError, ValueError, UnicodeError):
        return None


def _read_first_json(path):
    try:
        with Path(path).open('rb') as stream:
            raw = stream.readline(65_537)
        if len(raw) > 65_536:
            return None
        value = strict_loads(raw.decode('utf-8-sig'))
        return value if type(value) is dict else None
    except (OSError, TraderError, ValueError, UnicodeError):
        return None


def _run_directory(runtime_root, stdout_path):
    value = _read_first_json(stdout_path)
    if value is None:
        return None
    raw = value.get('run')
    if type(raw) is not str:
        return None
    path = Path(raw).resolve()
    starts = (runtime_root / 'desktop-starts').resolve()
    return path if path.is_relative_to(starts) else None


def _startup_record(run_directory):
    if run_directory is None:
        return None, None
    failure = run_directory / 'startup-failure.json'
    if failure.is_file():
        return _read_small_json(failure), failure
    phases = list(run_directory.glob('phase-*.json'))
    latest = max(phases, key=lambda item: item.stat().st_mtime_ns, default=None)
    return (_read_small_json(latest), latest) if latest is not None else (None, None)


def _launch_owner(runtime_root, mode, account=None):
    # Do not pin the first Workbench PID: Workbench may close and re-attach with a new PID,
    # and same-user ops CLI commands must remain reachable. Windows Named Pipe owner_sid ACL
    # + account/boot/revision/whitelist checks guard the local boundary.
    command = [*_cli_command(), 'runtime', 'run', '--root', str(runtime_root), '--mode', mode,
               '--desktop-bootstrap']
    if account is not None:
        command.extend(('--account', account))
    logs = runtime_root / 'logs' / 'desktop-bootstrap'
    stdout = None
    stderr = None
    try:
        logs.mkdir(parents=True, exist_ok=True)
        launch_id = 'desktop-' + uuid4().hex
        stdout_path = logs / (launch_id + '.stdout.log')
        stderr_path = logs / (launch_id + '.stderr.log')
        stdout = stdout_path.open('xb')
        stderr = stderr_path.open('xb')
    except OSError:
        if stdout is not None:
            stdout.close()
        if stderr is not None:
            stderr.close()
        raise TraderError('E_STORAGE', 'Cannot create the Runtime desktop bootstrap log') from None
    environment = os.environ.copy()
    if getattr(sys, 'frozen', False):
        environment['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    try:
        process = subprocess.Popen(
            command, cwd=runtime_root, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
            env=environment, close_fds=True, creationflags=flags,
        )
    except OSError:
        raise TraderError('E_DEPENDENCY', 'Cannot launch the configured Trading Runtime') from None
    finally:
        stdout.close()
        stderr.close()
    _launched_processes.append(process)
    return process, stdout_path, stderr_path


def _failure_error(record, diagnostic, stderr_path):
    code = record.get('error_code', 'E_RUNTIME_START_EXITED') if record else 'E_RUNTIME_START_EXITED'
    detail = (record.get('detail') or '').strip() if record else ''
    recorded = (record.get('message') or '').strip() if record else ''
    message = detail or recorded or _FAILURE_HINTS.get(code)
    if not message:
        message = 'Trading Runtime 启动进程已退出，但没有建立可用的工作台接口。'
    evidence = diagnostic or stderr_path
    return TraderError(code, f'{message}\n\n错误码：{code}\n诊断：{evidence}')


class BootstrapWorker(QThread):
    """Perform Runtime discovery and bounded startup without blocking Qt."""

    phase_changed = Signal(str, str, str)
    ready = Signal(str)
    failed = Signal(object)
    cancelled = Signal()

    def __init__(self, root, *, account=None, mode='strategy', timeout=90,
                 attach_policy='attach-any', expected_account_key=None, parent=None):
        super().__init__(parent)
        self.root = Path(root)
        self.account = account
        self.mode = mode
        self.timeout = timeout
        self.attach_policy = attach_policy
        self.expected_account_key = expected_account_key

    def _phase(self, state, message, selected=None):
        detail = '' if selected is None else f"{selected['alias']} · {selected['masked_login']}"
        self.phase_changed.emit(state, message, detail)

    def run(self):
        try:
            self._phase('DISCOVERING', '正在核对本机 Runtime 运行状态…')
            runtime_root = self.root.resolve()
            if self.isInterruptionRequested():
                self.cancelled.emit()
                return

            discovery = classify_runtime_state(
                runtime_root,
                account=self.account,
                attach_policy=self.attach_policy,
                expected_account_key=self.expected_account_key,
            )
            if self.isInterruptionRequested():
                self.cancelled.emit()
                return

            if discovery.state == EXISTING_RUNTIME and discovery.pipe is not None:
                self._phase('ATTACHING', '正在附着已有 Runtime；不会改变当前权限…', discovery.account_meta)
                self._phase('READY', '已取得本机唯一 Runtime 基线。', discovery.account_meta)
                self.ready.emit(discovery.pipe)
                return

            stderr_path = runtime_root / 'logs' / 'desktop-bootstrap'
            if discovery.state == RUNTIME_UNCONFIRMED:
                if discovery.error is not None:
                    raise discovery.error
                if self.attach_policy == 'attach-exact':
                    raise TraderError(
                        'E_INSTANCE_EXISTS',
                        '原 Runtime 进程尚未完全释放运行锁，请稍后重试。',
                    )
                selected = discovery.selected
                pipe = discovery.pipe
                expected_key = (
                    self.expected_account_key
                    if self.expected_account_key
                    else (selected['account_key'] if selected is not None else None)
                )
                self._phase('WAITING_BASELINE', '检测到本机 Runtime 运行锁，正在等待其工作台接口就绪…', selected)
                deadline = time.monotonic() + self.timeout
                lock_released_at = None
                from online_trader.runtime.instance import runtime_owner_exists
                while time.monotonic() < deadline:
                    if self.isInterruptionRequested():
                        self._phase('CANCELLED_UI', '桌面已取消等待；后台 Runtime 保持独立运行。', selected)
                        self.cancelled.emit()
                        return
                    discovered = _discover_runtime()
                    if discovered is not None:
                        attached = {'alias': discovered['account_alias'],
                                    'masked_login': discovered['masked_login']}
                        self._phase('READY', 'Runtime 已就绪，正在打开唯一交易工作台。', attached)
                        self.ready.emit(discovered['pipe'])
                        return
                    if pipe is not None and expected_key is not None and _probe(pipe, expected_key) is not None:
                        self._phase('READY', 'Runtime 已就绪，正在打开交易工作台。', selected)
                        self.ready.emit(pipe)
                        return
                    try:
                        owner_exists = bool(runtime_owner_exists())
                    except (TraderError, OSError) as error:
                        code = getattr(error, 'code', 'E_INSTANCE_LOCK')
                        raise TraderError(code, f'无法确认本机 Runtime 状态：{error}') from None
                    if not owner_exists:
                        lock_released_at = lock_released_at or time.monotonic()
                        if time.monotonic() - lock_released_at >= 2.0:
                            raise TraderError(
                                'E_RUNTIME_START_EXITED',
                                '原正在启动的 Runtime 已退出且未建立工作台接口；请查看日志或核对配置后重试。'
                                f'\n\n错误码：E_RUNTIME_START_EXITED\n诊断：{stderr_path}',
                            )
                    else:
                        lock_released_at = None
                    self.msleep(200)
                raise TraderError(
                    'E_INSTANCE_EXISTS',
                    f"{_FAILURE_HINTS['E_INSTANCE_EXISTS']}\n\n错误码：E_INSTANCE_EXISTS\n诊断：{stderr_path}",
                )

            # CONFIRMED_NO_RUNTIME: local startup configuration is required only to launch a new Owner.
            if discovery.account_config_error is not None:
                raise discovery.account_config_error
            store = discovery.store
            selected = discovery.selected
            pipe = discovery.pipe
            if store is None or selected is None or pipe is None:
                raise TraderError('E_RUNTIME_CONFIG', 'Account, provider or private login configuration is invalid')
            store.profile()
            if self.isInterruptionRequested():
                self.cancelled.emit()
                return

            expected_key = self.expected_account_key or selected['account_key']
            self._phase('LAUNCHING', '未发现可附着 Runtime，正在启动 DISARMED Owner…', selected)
            process, stdout_path, stderr_path = _launch_owner(runtime_root, self.mode, self.account)
            deadline = time.monotonic() + self.timeout
            run_directory = None
            exited_at = None
            instance_failure = None
            last_phase = None
            self._phase('WAITING_BASELINE', '正在等待 Runtime 建立可归属的状态基线…', selected)
            while time.monotonic() < deadline:
                if self.isInterruptionRequested():
                    self._phase('CANCELLED_UI', '桌面已取消等待；已启动的 Owner 保持独立运行。', selected)
                    self.cancelled.emit()
                    return
                discovered = _discover_runtime()
                if discovered is not None and (
                    self.attach_policy != 'attach-exact' or discovered.get('account_key') == expected_key
                ):
                    attached = {'alias': discovered['account_alias'],
                                'masked_login': discovered['masked_login']}
                    self._phase('READY', 'Runtime 已就绪，正在打开唯一交易工作台。', attached)
                    self.ready.emit(discovered['pipe'])
                    return
                value = _probe(pipe, expected_key if self.attach_policy == 'attach-exact' else selected['account_key'])
                if value is not None:
                    self._phase('READY', 'Runtime 已就绪，正在打开交易工作台。', selected)
                    self.ready.emit(pipe)
                    return
                run_directory = run_directory or (_run_directory(runtime_root, stdout_path)
                                                  if stdout_path is not None else None)
                record, diagnostic = _startup_record(run_directory)
                if record is not None:
                    phase = record.get('phase') or record.get('status')
                    if phase == 'STARTUP_FAILED':
                        if record.get('error_code') == 'E_INSTANCE_EXISTS':
                            instance_failure = (record, diagnostic)
                            self._phase(
                                'WAITING_BASELINE',
                                '该账号已有执行 Owner，正在等待它的工作台接口；不会启动第二个 Owner…',
                                selected,
                            )
                            self.msleep(200)
                            continue
                        raise _failure_error(record, diagnostic, stderr_path)
                    if phase != last_phase and phase in _PHASE_LABELS:
                        last_phase = phase
                        self._phase('WAITING_BASELINE', _PHASE_LABELS[phase], selected)
                if process is not None and process.poll() is not None:
                    exited_at = exited_at or time.monotonic()
                    # A concurrent launcher may have won the account lock. Its
                    # E_INSTANCE_EXISTS record keeps this worker on attach-only
                    # waiting until the original deadline.
                    if time.monotonic() - exited_at >= 3 and instance_failure is None:
                        record, diagnostic = _startup_record(run_directory)
                        raise _failure_error(record, diagnostic, stderr_path)
                self.msleep(200)
            if instance_failure is not None:
                raise _failure_error(instance_failure[0], instance_failure[1], stderr_path)
            raise TraderError(
                'E_RUNTIME_START_TIMEOUT',
                '等待 Trading Runtime 就绪超时。启动进程可能仍在继续；为避免形成第二个 Owner，未自动重启或终止它。'
                f'\n\n错误码：E_RUNTIME_START_TIMEOUT\n诊断：{stderr_path}',
            )
        except Exception as error:
            failure = error if isinstance(error, TraderError) else TraderError(
                'E_RUNTIME_START', 'Trading Runtime 启动检查失败，请查看 bootstrap 日志')
            self.phase_changed.emit('FAILED', str(failure), '')
            self.failed.emit(failure)


_DETACHED_BOOTSTRAP_WORKERS: set[QThread] = set()


class BootstrapController(QObject):
    """Own the bootstrap UI and worker, but never the Runtime Owner lifetime."""

    ready = Signal(str)
    failed = Signal(object)
    cancelled = Signal()
    state_changed = Signal(str)

    def __init__(self, root, *, account=None, mode='strategy', timeout=90,
                 attach_policy='attach-any', expected_account_key=None, parent=None):
        super().__init__(parent)
        self.progress = QProgressDialog('', '', 0, 0)
        self.progress.setWindowTitle('OnlineTrader · 启动交易服务')
        self.progress.setCancelButtonText('取消等待')
        self.progress.setMinimumDuration(0)
        self.progress.setAutoClose(False)
        self.progress.setAutoReset(False)
        self.worker = BootstrapWorker(
            root, account=account, mode=mode, timeout=timeout,
            attach_policy=attach_policy, expected_account_key=expected_account_key,
            parent=self)
        self._terminal = False
        self._cancel_requested = False
        self.worker.phase_changed.connect(self._phase_changed)
        self.worker.ready.connect(self._ready)
        self.worker.failed.connect(self._failed)
        self.worker.cancelled.connect(self._cancelled)
        self.progress.canceled.connect(self.cancel)

    def start(self):
        if self.worker.isRunning():
            return
        self._terminal = False
        self._cancel_requested = False
        self.progress.setCancelButtonText('取消等待')
        self.progress.setLabelText('正在读取交易服务权威状态…\n新启动保持禁开')
        self.progress.show()
        self.worker.start()

    def cancel(self):
        if self._terminal or self._cancel_requested:
            return
        self._cancel_requested = True
        self.progress.setCancelButton(None)
        self.progress.setLabelText(
            '正在取消桌面等待…\n已启动的 Runtime Owner 将保持独立运行')
        if self.worker.isRunning():
            self.worker.requestInterruption()
        else:
            self._cancelled()

    def shutdown(self, timeout_ms: int = 3000):
        worker = self.worker
        if worker is not None and worker.isRunning():
            worker.requestInterruption()
            if not worker.wait(timeout_ms):
                for sig in (worker.phase_changed, worker.ready, worker.failed, worker.cancelled):
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError):
                        pass
                # Detach from parent so Qt never destroys a still-running QThread on window close.
                worker.setParent(None)
                _DETACHED_BOOTSTRAP_WORKERS.add(worker)

                def _release_detached(target: QThread = worker) -> None:
                    _DETACHED_BOOTSTRAP_WORKERS.discard(target)
                    target.deleteLater()

                worker.finished.connect(_release_detached)
                if not worker.isRunning():
                    _release_detached()
        self._terminal = True
        self.progress.close()

    def _phase_changed(self, state, message, detail):
        self.state_changed.emit(state)
        suffix = f'\n{detail}' if detail else ''
        safety = '' if state in {'READY', 'FAILED', 'CANCELLED_UI'} else '\n新增开仓保持关闭'
        self.progress.setLabelText(message + suffix + safety)

    def _ready(self, pipe):
        if self._terminal:
            return
        if self._cancel_requested:
            self._cancelled()
            return
        self._terminal = True
        self.progress.close()
        self.ready.emit(pipe)

    def _failed(self, error):
        if self._terminal:
            return
        self._terminal = True
        self.progress.close()
        self.failed.emit(error)

    def _cancelled(self):
        if self._terminal:
            return
        self._terminal = True
        self.progress.close()
        self.cancelled.emit()
