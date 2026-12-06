"""Windows process-handle identity and exit-wait primitives for Runtime lifecycle."""

from __future__ import annotations

import ctypes
import os
import sys
import time


WAIT_OBJECT_0 = 0x00000000
STILL_ACTIVE = 259
SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _FileTime(ctypes.Structure):
    _fields_ = [('dwLowDateTime', ctypes.c_uint32), ('dwHighDateTime', ctypes.c_uint32)]


def process_handle_creation_time(handle: int | None) -> int | None:
    """Return process creation timestamp (100ns ticks) from an already-opened Win32 handle."""
    if sys.platform != 'win32' or not handle:
        return None
    kernel32 = ctypes.windll.kernel32
    created, exited, kernel_t, user_t = _FileTime(), _FileTime(), _FileTime(), _FileTime()
    if kernel32.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel_t),
        ctypes.byref(user_t),
    ):
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    return None


def process_creation_time(pid: int | None) -> int | None:
    """Return the Windows process creation timestamp (100ns ticks) to guard against PID reuse."""
    if sys.platform != 'win32' or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        return process_handle_creation_time(handle)
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int | None, *, expected_started_ns: int | None = None) -> bool:
    """Return True if ``pid`` is active and matches ``expected_started_ns`` when supplied."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == 'win32':
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            if expected_started_ns is not None:
                actual = process_handle_creation_time(handle)
                if actual is not None and actual != expected_started_ns:
                    return False
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return kernel32.WaitForSingleObject(handle, 0) != WAIT_OBJECT_0
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def wait_pid_exit(
    pid: int | None,
    timeout: float = 15.0,
    *,
    expected_started_ns: int | None = None,
) -> bool:
    """Wait up to ``timeout`` seconds for the verified process ``pid`` to exit."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True
    if not pid_alive(pid, expected_started_ns=expected_started_ns):
        return True
    if sys.platform == 'win32':
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return not pid_alive(pid, expected_started_ns=expected_started_ns)
        try:
            if expected_started_ns is not None:
                # Verify creation time directly on the held handle to eliminate PID-reuse TOCTOU.
                actual = process_handle_creation_time(handle)
                if actual is not None and actual != expected_started_ns:
                    return True
            wait_ms = max(0, int(timeout * 1000))
            if kernel32.WaitForSingleObject(handle, wait_ms) == WAIT_OBJECT_0:
                return True
            return not pid_alive(pid, expected_started_ns=expected_started_ns)
        finally:
            kernel32.CloseHandle(handle)
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)
