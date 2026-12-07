"""Is a process alive? One answer for every platform.

``os.kill(pid, 0)`` is the POSIX idiom and a trap on Windows: signal 0 IS
``CTRL_C_EVENT`` there, so the "probe" sends Ctrl+C, and Windows delivers it to
every process sharing the caller's console when ``pid`` is not a process-group
id. Measured 2026-12-07: one such probe on the caller's own pid ended the
whole pytest run and the shell that started it, with no output. Windows is
asked through a process handle instead.

Stdlib only and import-light: the Docker health check
(``core/service_health.py``) runs this in a fresh process every few seconds.
"""

from __future__ import annotations

import os
from typing import Any

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5


def pid_alive(pid: Any) -> bool:
    """Whether ``pid`` names a live process. Never signals it, on any OS.

    A process that exists but belongs to someone else counts as alive.
    Anything that is not a positive int is not a process.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _windows_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    # A private handle: prototypes set on the shared ``ctypes.windll`` one
    # leak into every other ctypes user in the process. The explicit
    # pointer-sized restype keeps a 64-bit handle whole.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # Protected and other users' processes refuse the handle: they exist.
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED  # type: ignore[attr-defined]
    try:
        exit_code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            # An exited process stays openable while anyone holds a handle to
            # it; its exit code is what says it is gone.
            return exit_code.value == _STILL_ACTIVE
        return True
    finally:
        kernel32.CloseHandle(handle)
