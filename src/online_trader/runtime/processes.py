"""Windows parent identity, including the venv launcher/runtime distinction."""

import ctypes
from ctypes import wintypes
import threading

from online_trader.errors import TraderError


def parent_pid(process_id: int) -> int | None:
    kernel=ctypes.WinDLL("kernel32",use_last_error=True)
    class Entry(ctypes.Structure):
        _fields_=[("dwSize",wintypes.DWORD),("cntUsage",wintypes.DWORD),("th32ProcessID",wintypes.DWORD),
            ("th32DefaultHeapID",ctypes.c_size_t),("th32ModuleID",wintypes.DWORD),("cntThreads",wintypes.DWORD),
            ("th32ParentProcessID",wintypes.DWORD),("pcPriClassBase",wintypes.LONG),("dwFlags",wintypes.DWORD),("szExeFile",wintypes.WCHAR*260)]
    kernel.CreateToolhelp32Snapshot.argtypes=[wintypes.DWORD,wintypes.DWORD];kernel.CreateToolhelp32Snapshot.restype=wintypes.HANDLE
    kernel.Process32FirstW.argtypes=[wintypes.HANDLE,ctypes.POINTER(Entry)]
    kernel.Process32NextW.argtypes=[wintypes.HANDLE,ctypes.POINTER(Entry)]
    kernel.CloseHandle.argtypes=[wintypes.HANDLE]
    handle=kernel.CreateToolhelp32Snapshot(2,0)
    if handle==ctypes.c_void_p(-1).value:raise TraderError("E_AUTH","Cannot verify process ancestry")
    try:
        entry=Entry();entry.dwSize=ctypes.sizeof(Entry)
        valid=kernel.Process32FirstW(handle,ctypes.byref(entry))
        while valid:
            if entry.th32ProcessID==process_id:return entry.th32ParentProcessID
            valid=kernel.Process32NextW(handle,ctypes.byref(entry))
        return None
    finally:kernel.CloseHandle(handle)


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _FileTime(ctypes.Structure):
    _fields_ = [('dwLowDateTime', wintypes.DWORD), ('dwHighDateTime', wintypes.DWORD)]


def process_creation_time(process_id: int) -> int | None:
    """Return the Windows 64-bit FILETIME creation timestamp for ``process_id``, or None if unavailable."""
    if not isinstance(process_id, int) or process_id <= 0:
        return None
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
    ]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, process_id)
    if not handle:
        return None
    try:
        created, exited, kernel_t, user_t = _FileTime(), _FileTime(), _FileTime(), _FileTime()
        if not kernel.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            return None
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


class TrustedClientGuard:
    """Verify Named Pipe peer PID, ancestry, and process creation time (fail-closed, thread-safe)."""

    def __init__(self, trusted_client_pid) -> None:
        self._source = trusted_client_pid
        self._lock = threading.Lock()
        self._pinned_pid: int | None = None
        self._pinned_created: int | None = None

    def allows(self, peer_pid: int) -> bool:
        if self._source is None:
            return True
        allowed = self._source() if callable(self._source) else self._source
        if not isinstance(allowed, int) or allowed <= 0:
            return False
        current_created = process_creation_time(allowed)
        # Fail-closed: if the trusted process creation time cannot be verified, deny access.
        if current_created is None:
            return False
        with self._lock:
            if self._pinned_pid != allowed:
                self._pinned_pid = allowed
                self._pinned_created = current_created
            elif current_created != self._pinned_created:
                # PID was recycled by a different process or the original process exited.
                return False
            pinned_created = self._pinned_created
        if peer_pid == allowed:
            return process_creation_time(peer_pid) == pinned_created
        if parent_pid(peer_pid) == allowed:
            return process_creation_time(allowed) == pinned_created
        return False
