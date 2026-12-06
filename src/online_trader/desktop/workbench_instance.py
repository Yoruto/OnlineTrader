"""Same-user, non-trading activation channel for the sole Runtime Workbench."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from online_trader.errors import TraderError
from online_trader.runtime.instance_registry import read_runtime_instance


_SERVER_NAME = 'OnlineTrader.RuntimeWorkbench.v1'
_SHOW = b'SHOW_WORKBENCH\n'
_ACK = b'OK\n'
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0x00000000


def _instance_record_path() -> Path:
    base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
    return (base / 'OnlineTrader' / 'workbench-instance.json').resolve()


def _write_instance_record() -> None:
    path = _instance_record_path()
    payload = {
        'role': 'WORKBENCH_UI',
        'pid': os.getpid(),
        'executable': str(Path(sys.executable).resolve()),
        'created_utc': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
    except OSError:
        return


def _clear_instance_record(expected_pid: int | None = None) -> None:
    path = _instance_record_path()
    try:
        if not path.is_file():
            return
        if expected_pid is not None:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or data.get('pid') != expected_pid:
                return
        path.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        return


def _read_instance_record() -> dict | None:
    path = _instance_record_path()
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('role') != 'WORKBENCH_UI':
            return None
        pid = data.get('pid')
        if type(pid) is not int or pid <= 0:
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def _query_process_image(handle) -> str | None:
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    query = kernel.QueryFullProcessImageNameW
    query.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    query.restype = wintypes.BOOL
    size = wintypes.DWORD(1024)
    buf = ctypes.create_unicode_buffer(size.value)
    if not query(handle, 0, buf, ctypes.byref(size)):
        return None
    return buf.value


class WorkbenchActivationServer(QObject):
    activation_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.server = QLocalServer(self)
        self._sockets = set()
        self.server.newConnection.connect(self._accept)

    def listen(self):
        # The caller already owns the host-wide Workbench mutex, so an endpoint
        # with this name is stale and cannot belong to another live Workbench.
        QLocalServer.removeServer(_SERVER_NAME)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not self.server.listen(_SERVER_NAME):
            raise TraderError('E_INSTANCE_LOCK', 'Cannot open the Workbench activation channel')
        _write_instance_record()

    def close(self) -> None:
        self.server.close()
        _clear_instance_record(expected_pid=os.getpid())

    def _accept(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            self._sockets.add(socket)
            socket.readyRead.connect(lambda current=socket: self._read(current))
            socket.disconnected.connect(lambda current=socket: self._discard(current))
            self._read(socket)

    def _read(self, socket):
        if not socket.bytesAvailable():
            return
        if bytes(socket.readAll()) == _SHOW:
            self.activation_requested.emit()
            socket.write(_ACK)
            socket.flush()
        if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            socket.disconnectFromServer()

    def _discard(self, socket):
        # QLocalServer owns accepted sockets.  By the time disconnected is
        # delivered on Windows, Qt may already have destroyed the native
        # object; only release our Python reference here.
        self._sockets.discard(socket)


def _send_activation_once(*, connect_timeout_ms: int = 200, read_timeout_ms: int = 800) -> bool:
    socket = QLocalSocket()
    socket.connectToServer(_SERVER_NAME)
    if socket.waitForConnected(connect_timeout_ms):
        if socket.write(_SHOW) == len(_SHOW) and socket.waitForBytesWritten(300):
            if socket.waitForReadyRead(read_timeout_ms) and bytes(socket.readAll()).startswith(_ACK):
                socket.disconnectFromServer()
                return True
        socket.abort()
    return False


def try_activate_existing_workbench(connect_timeout_ms: int = 100) -> bool:
    """Fast single-shot check to restore an already-listening Workbench without startup delay."""
    return _send_activation_once(connect_timeout_ms=connect_timeout_ms, read_timeout_ms=500)


def request_existing_workbench(timeout_ms=1500):
    """Ask the existing Workbench to restore itself and verify its GUI thread responds."""
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if _send_activation_once(connect_timeout_ms=200, read_timeout_ms=800):
            return True
        time.sleep(0.05)
    return False


def terminate_unresponsive_workbench(timeout_s: float = 5.0) -> bool:
    """Safely terminate only a recorded, unresponsive Workbench UI process (never the Owner)."""
    if os.name != 'nt':
        return False
    record = _read_instance_record()
    if record is None:
        return False
    pid = record['pid']
    if pid == os.getpid():
        return False
    runtime_record = read_runtime_instance()
    if isinstance(runtime_record, dict) and runtime_record.get('pid') == pid:
        return False
    expected_exe = str(record.get('executable') or '').strip()
    if not expected_exe:
        return False
    expected_name = Path(expected_exe).name.casefold()
    if 'onlinetradercli' in expected_name:
        return False

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL

    handle = kernel.OpenProcess(_PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
    if not handle:
        return False
    try:
        actual_image = _query_process_image(handle)
        if not actual_image:
            return False
        actual_name = Path(actual_image).name.casefold()
        if actual_name != expected_name or 'onlinetradercli' in actual_name:
            return False
        if not kernel.TerminateProcess(handle, 1):
            return False
        wait_ms = max(500, int(timeout_s * 1000))
        exited = kernel.WaitForSingleObject(handle, wait_ms) == _WAIT_OBJECT_0
        if exited:
            _clear_instance_record(expected_pid=pid)
        return exited
    finally:
        kernel.CloseHandle(handle)
