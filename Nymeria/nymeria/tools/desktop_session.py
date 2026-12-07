"""Access to the desktop session this Nymeria process runs in.

The seam under ``screen_capture`` (and whatever later acts on the desktop):
whether a desktop exists here at all, which monitors and application windows
it holds, and the two capture primitives. Nothing in it is a tool.

Windows is the measured platform (2026-12-07, Windows 11, a 2560x1600 panel at
150% scaling); every choice below that looks arbitrary came out of that pass:

* Coordinates are PHYSICAL pixels throughout. python.exe is not DPI-aware, so
  an unprepared Win32 call answers in scaled units (1707x1067 on that panel)
  and a capture sized from them is cropped. Every Win32 call that MEASURES
  therefore runs inside :func:`_physical_pixels`, which switches the calling
  THREAD to per-monitor awareness and restores it after. The one deliberate
  exception is the window render itself (next but one bullet).
* The screen is captured by Pillow (``ImageGrab``), which makes the same
  switch itself and returned the true 2560x1600, from a worker thread too.
* A WINDOW is captured with ``PrintWindow`` + ``PW_RENDERFULLCONTENT``, not
  with Pillow's ``ImageGrab.grab(window=...)``. Pillow copies the window's
  device context, which is black for anything composited on the GPU: Windows
  Terminal, Chrome, Electron and Store apps all came back black, 7 of 10 real
  windows. ``PrintWindow`` asks the compositor and rendered every one of
  them, occluded and background windows included. A minimized window has no
  rendered surface under either method.
* The render runs in the WINDOW's own DPI context and is then stretched to
  the window's on-screen size: a program that is not scaling-aware otherwise
  paints its unscaled picture into the corner of a black image. It draws into
  a DIB section rather than the window's device context (which leaks when the
  window dies mid-capture), after a short no-op message proves the program is
  responding (``PrintWindow`` otherwise waits on a hung program indefinitely,
  holding a server thread).
* "Has a desktop" is the window station's name: ``WinSta0`` is the one
  interactive station, and a service or SSH login gets another.

Other systems get full-screen capture through the same Pillow call, best
effort and unverified; window and monitor enumeration are Windows-only for
now and say so through :func:`window_scoping_supported`.

``ctypes`` is touched only inside functions, so the module imports cleanly on
every OS, and the Win32 libraries are loaded as PRIVATE ``WinDLL`` instances:
prototypes set on the shared ``ctypes.windll`` handles would leak into every
other user of them in the process.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import sys
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Iterator, Optional


class DesktopCaptureError(RuntimeError):
    """A capture that could not be taken; the message is agent-facing."""


@dataclass(frozen=True)
class Monitor:
    """One display, in virtual-screen physical pixels. ``index`` is 1-based
    with the primary monitor first; ``scale`` is its display scaling (1.5 at
    150%)."""

    index: int
    left: int
    top: int
    width: int
    height: int
    primary: bool
    scale: float


@dataclass(frozen=True)
class DesktopWindow:
    """One top-level application window. The box is its VISIBLE frame in
    virtual-screen physical pixels (all zero while minimized); ``process`` is
    the executable's file name."""

    id: int
    process: str
    title: str
    left: int
    top: int
    width: int
    height: int
    minimized: bool
    foreground: bool


def _is_windows() -> bool:
    return sys.platform == "win32"


def window_scoping_supported() -> bool:
    """Whether windows and monitors can be enumerated and captured one by one
    on this OS (Windows only for now)."""
    return _is_windows()


def desktop_unavailable_reason() -> Optional[str]:
    """Why this process has no desktop to look at, or ``None`` when it has one.

    The reason finishes the sentence "this Nymeria process ...". It is the
    single answer behind both the tool's refusal and the fresh-profile default
    (``tools.platform_default_tool_names``).
    """
    # Function-local: keeps this module importable without the settings stack.
    from .execution_environment import detect_execution_environment

    try:
        if detect_execution_environment().in_container:
            return "runs inside a container, which has no desktop"
    except Exception:  # noqa: BLE001 - detection must never fail the caller
        pass
    if _is_windows():
        station = _window_station_name()
        if station and station.lower() != "winsta0":
            return (
                f"runs in a non-interactive Windows session (window station "
                f"{station!r}), such as a service or an SSH login, which has "
                "no desktop"
            )
        # A legacy service allowed to "interact with the desktop" sits in
        # WinSta0 too, but in session 0, which no user's screen belongs to.
        if _windows_session_id() == 0:
            return "runs as a Windows service (session 0), which has no desktop"
        return None
    if sys.platform == "darwin":
        return None
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return (
            "has no graphical session (neither DISPLAY nor WAYLAND_DISPLAY "
            "is set)"
        )
    return None


def list_monitors() -> list[Monitor]:
    """Every attached monitor, primary first then left to right, top to
    bottom. Empty where monitors cannot be enumerated (not Windows)."""
    if not _is_windows():
        return []
    return _win_list_monitors()


def list_windows() -> list[DesktopWindow]:
    """Application windows in z-order, frontmost first. Empty where windows
    cannot be enumerated (not Windows)."""
    if not _is_windows():
        return []
    return _win_list_windows()


def grab_screen(box: Optional[tuple[int, int, int, int]] = None) -> Any:
    """Capture the screen as an RGB image.

    ``box`` is ``(left, top, right, bottom)`` in virtual-screen physical
    pixels (a monitor's rectangle), Windows only; ``None`` is the default
    screen, which on Windows is the primary monitor, so the image's top-left
    is the origin on every system.
    """
    from PIL import ImageGrab

    try:
        if _is_windows():
            # Layered windows are part of what the user sees (overlays,
            # some tooltips); under the compositor including them costs nothing.
            # all_screens copies the WHOLE virtual desktop and crops, which
            # on a multi-monitor desk costs several times the primary alone
            # (measured 0.27 s against 0.07 s), so the common case, exactly
            # the primary monitor, takes Pillow's primary-only path. So does
            # ``None``: the virtual desktop's top-left is negative whenever a
            # monitor sits left of or above the primary, and a caller with no
            # monitor list could not report that origin.
            if box is None or box == _win_primary_box():
                image = ImageGrab.grab(include_layered_windows=True)
            else:
                image = ImageGrab.grab(
                    bbox=box, include_layered_windows=True, all_screens=True
                )
        else:
            image = ImageGrab.grab()
    except Exception as exc:  # noqa: BLE001 - Pillow raises OSError and others
        raise DesktopCaptureError(f"the screen could not be captured ({exc})") from exc
    return image if image.mode == "RGB" else image.convert("RGB")


def grab_window(window: DesktopWindow) -> Any:
    """Capture one window's visible frame as an RGB image, whatever covers it."""
    if not _is_windows():
        raise DesktopCaptureError("window capture is not supported on this OS yet")
    if window.minimized:
        raise DesktopCaptureError("the window is minimized, so it has no rendered surface")
    return _win_grab_window(window.id)


# --- Windows ------------------------------------------------------------------

_DPI_PER_MONITOR_AWARE_V2 = -4
_DPI_PER_MONITOR_AWARE = -3
_PW_RENDERFULLCONTENT = 0x00000002
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_UOI_NAME = 2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_MONITORINFOF_PRIMARY = 0x1
_MDT_EFFECTIVE_DPI = 0
_DIB_RGB_COLORS = 0
_WM_NULL = 0x0000
_SMTO_BLOCK = 0x0001
_SMTO_ABORTIFHUNG = 0x0002
_ERROR_ACCESS_DENIED = 5
_ERROR_INVALID_WINDOW_HANDLE = 1400
# How long a window gets to answer a no-op message before it is treated as
# not responding (measured: a responsive one answers in tens of milliseconds).
_RESPONSIVE_TIMEOUT_MS = 1500
# Most pixels one window capture may allocate (a 4-byte-a-pixel bitmap plus
# the 3-byte image decoded from it): above an 8K window's 33 million, and a
# bound on what a nonsense rectangle can cost the server.
_MAX_WINDOW_PIXELS = 50_000_000
# A Store app's frame belongs to this host process; the app itself owns a
# child window of the class below.
_STORE_APP_HOST = "applicationframehost.exe"
_STORE_APP_CORE_CLASS = "Windows.UI.Core.CoreWindow"
# The stand-in the system shows over a window that stopped responding. It has
# the hung window's title and no process of its own.
_GHOST_CLASS = "Ghost"


class _Win32:
    """Private handles on the Win32 libraries with the prototypes this module
    needs. Handles are pointer-sized, so every handle-returning function gets
    an explicit ``restype``: the ctypes default is a 32-bit int, which
    truncates a 64-bit handle."""

    def __init__(self) -> None:
        from ctypes import wintypes

        self.wintypes = wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        self.user32, self.gdi32, self.kernel32 = user32, gdi32, kernel32
        try:
            self.dwmapi: Any = ctypes.WinDLL("dwmapi")  # type: ignore[attr-defined]
        except OSError:
            self.dwmapi = None
        try:
            self.shcore: Any = ctypes.WinDLL("shcore")  # type: ignore[attr-defined]
        except OSError:
            self.shcore = None

        handle = ctypes.c_void_p
        rect_p = ctypes.POINTER(wintypes.RECT)
        self.enum_windows_proc = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined]
            wintypes.BOOL, handle, wintypes.LPARAM
        )
        self.enum_monitors_proc = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined]
            wintypes.BOOL, handle, handle, rect_p, wintypes.LPARAM
        )

        def proto(lib: Any, name: str, restype: Any, *argtypes: Any) -> None:
            fn = getattr(lib, name)
            fn.restype = restype
            fn.argtypes = list(argtypes)

        proto(user32, "GetProcessWindowStation", handle)
        proto(
            user32, "GetUserObjectInformationW", wintypes.BOOL,
            handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        proto(user32, "EnumWindows", wintypes.BOOL, self.enum_windows_proc, wintypes.LPARAM)
        proto(user32, "IsWindow", wintypes.BOOL, handle)
        proto(user32, "IsWindowVisible", wintypes.BOOL, handle)
        proto(user32, "IsIconic", wintypes.BOOL, handle)
        proto(user32, "GetWindowTextLengthW", ctypes.c_int, handle)
        proto(user32, "GetWindowTextW", ctypes.c_int, handle, wintypes.LPWSTR, ctypes.c_int)
        proto(user32, "GetWindowLongW", ctypes.c_long, handle, ctypes.c_int)
        proto(user32, "GetWindowRect", wintypes.BOOL, handle, rect_p)
        proto(user32, "GetForegroundWindow", handle)
        proto(
            user32, "GetWindowThreadProcessId", wintypes.DWORD,
            handle, ctypes.POINTER(wintypes.DWORD),
        )
        proto(user32, "GetClassNameW", ctypes.c_int, handle, wintypes.LPWSTR, ctypes.c_int)
        proto(
            user32, "FindWindowExW", handle,
            handle, handle, wintypes.LPCWSTR, wintypes.LPCWSTR,
        )
        proto(user32, "IsHungAppWindow", wintypes.BOOL, handle)
        proto(
            user32, "SendMessageTimeoutW", ctypes.c_ssize_t,
            handle, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t,
            ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_size_t),
        )
        proto(user32, "PrintWindow", wintypes.BOOL, handle, handle, ctypes.c_uint)
        proto(
            user32, "EnumDisplayMonitors", wintypes.BOOL,
            handle, rect_p, self.enum_monitors_proc, wintypes.LPARAM,
        )
        proto(user32, "GetMonitorInfoW", wintypes.BOOL, handle, ctypes.c_void_p)
        self.set_thread_dpi = getattr(user32, "SetThreadDpiAwarenessContext", None)
        if self.set_thread_dpi is not None:
            self.set_thread_dpi.restype = handle
            self.set_thread_dpi.argtypes = [handle]
        self.get_window_dpi_context = getattr(user32, "GetWindowDpiAwarenessContext", None)
        if self.get_window_dpi_context is not None:
            self.get_window_dpi_context.restype = handle
            self.get_window_dpi_context.argtypes = [handle]

        proto(gdi32, "CreateCompatibleDC", handle, handle)
        proto(
            gdi32, "CreateDIBSection", handle,
            handle, ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p),
            handle, wintypes.DWORD,
        )
        proto(gdi32, "SelectObject", handle, handle, handle)
        proto(gdi32, "DeleteObject", wintypes.BOOL, handle)
        proto(gdi32, "DeleteDC", wintypes.BOOL, handle)
        proto(gdi32, "GdiFlush", wintypes.BOOL)

        proto(kernel32, "GetCurrentProcessId", wintypes.DWORD)
        proto(
            kernel32, "ProcessIdToSessionId", wintypes.BOOL,
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        )
        proto(kernel32, "OpenProcess", handle, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        proto(kernel32, "CloseHandle", wintypes.BOOL, handle)
        proto(
            kernel32, "QueryFullProcessImageNameW", wintypes.BOOL,
            handle, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        )

        if self.dwmapi is not None:
            proto(
                self.dwmapi, "DwmGetWindowAttribute", ctypes.c_long,
                handle, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            )
        if self.shcore is not None and hasattr(self.shcore, "GetDpiForMonitor"):
            proto(
                self.shcore, "GetDpiForMonitor", ctypes.c_long,
                handle, ctypes.c_int, ctypes.POINTER(ctypes.c_uint),
                ctypes.POINTER(ctypes.c_uint),
            )


@lru_cache(maxsize=1)
def _win32() -> _Win32:
    return _Win32()


@contextlib.contextmanager
def _thread_dpi_context(context: Optional[int]) -> Iterator[None]:
    """Run the body with this THREAD in the given DPI awareness context, then
    restore what it was. ``None`` is per-monitor awareness: Win32 then answers
    in physical pixels. A no-op before Windows 10 1607, which has no
    per-thread awareness: there the process's own awareness stands."""
    setter = _win32().set_thread_dpi
    previous = None
    if setter is not None:
        if context is not None:
            previous = setter(ctypes.c_void_p(context))
        else:
            previous = setter(ctypes.c_void_p(_DPI_PER_MONITOR_AWARE_V2))
            if not previous:  # V2 arrived in 1703; 1607 only knows V1
                previous = setter(ctypes.c_void_p(_DPI_PER_MONITOR_AWARE))
    try:
        yield
    finally:
        if setter is not None and previous:
            setter(ctypes.c_void_p(previous))


def _physical_pixels() -> "contextlib.AbstractContextManager[None]":
    """This thread per-monitor DPI-aware for the body: physical pixels."""
    return _thread_dpi_context(None)


def _window_station_name() -> str:
    """This process's window station (``WinSta0`` when interactive), or ""
    when it cannot be read: unknown is not treated as "no desktop"."""
    try:
        w = _win32()
        station = w.user32.GetProcessWindowStation()
        if not station:
            return ""
        buffer = ctypes.create_unicode_buffer(256)
        needed = w.wintypes.DWORD()
        if not w.user32.GetUserObjectInformationW(
            station, _UOI_NAME, buffer, ctypes.sizeof(buffer), ctypes.byref(needed)
        ):
            return ""
        return buffer.value
    except Exception:  # noqa: BLE001 - detection must never fail the caller
        return ""


def _windows_session_id() -> Optional[int]:
    """The Windows session this process runs in (0 is the services session),
    or ``None`` when it cannot be read: unknown is not treated as "no
    desktop"."""
    try:
        w = _win32()
        session = w.wintypes.DWORD()
        if not w.kernel32.ProcessIdToSessionId(
            w.kernel32.GetCurrentProcessId(), ctypes.byref(session)
        ):
            return None
        return int(session.value)
    except Exception:  # noqa: BLE001 - detection must never fail the caller
        return None


def _win_list_monitors() -> list[Monitor]:
    w = _win32()
    wintypes = w.wintypes

    class MonitorInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    found: list[tuple[bool, int, int, int, int, float]] = []

    def visit(monitor: Any, _dc: Any, _rect: Any, _param: Any) -> bool:
        info = MonitorInfo()
        info.cbSize = ctypes.sizeof(MonitorInfo)
        if not w.user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return True
        rect = info.rcMonitor
        scale = 1.0
        if w.shcore is not None and hasattr(w.shcore, "GetDpiForMonitor"):
            dpi_x, dpi_y = ctypes.c_uint(), ctypes.c_uint()
            if w.shcore.GetDpiForMonitor(
                monitor, _MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)
            ) == 0 and dpi_x.value:
                scale = dpi_x.value / 96.0
        found.append(
            (
                bool(info.dwFlags & _MONITORINFOF_PRIMARY),
                rect.left,
                rect.top,
                rect.right - rect.left,
                rect.bottom - rect.top,
                scale,
            )
        )
        return True

    callback = w.enum_monitors_proc(visit)
    with _physical_pixels():
        w.user32.EnumDisplayMonitors(None, None, callback, 0)
    found.sort(key=lambda m: (not m[0], m[1], m[2]))
    return [
        Monitor(index=i, left=left, top=top, width=width, height=height, primary=primary, scale=scale)
        for i, (primary, left, top, width, height, scale) in enumerate(found, start=1)
    ]


def _win_primary_box() -> Optional[tuple[int, int, int, int]]:
    """The primary monitor's ``(left, top, right, bottom)``, or ``None``."""
    for monitor in _win_list_monitors():
        if monitor.primary:
            return (
                monitor.left,
                monitor.top,
                monitor.left + monitor.width,
                monitor.top + monitor.height,
            )
    return None


def _win_frame_rect(w: _Win32, hwnd: int) -> Optional[tuple[int, int, int, int]]:
    """The window's VISIBLE frame ``(left, top, right, bottom)``.

    ``GetWindowRect`` includes the invisible resize border Windows 10 and 11
    put around every window (about 7 px a side at 100%), which would show as a
    black margin. The compositor's extended frame bounds are the frame as
    drawn; the window rect is the fallback when the compositor will not say.
    Call inside :func:`_physical_pixels`.
    """
    rect = w.wintypes.RECT()
    if w.dwmapi is not None and w.dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
    ) == 0 and rect.right > rect.left and rect.bottom > rect.top:
        return rect.left, rect.top, rect.right, rect.bottom
    if not w.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


def _win_class_name(w: _Win32, hwnd: int) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    return buffer.value if w.user32.GetClassNameW(hwnd, buffer, len(buffer)) else ""


def _win_program_name(w: _Win32, hwnd: int) -> str:
    """The executable that OWNS the window's content. A Store app's frame
    belongs to a shared host process, so every such window would otherwise
    list as that host and never match its own program name; the app itself
    owns the frame's core child window."""
    name = _win_process_name(w, hwnd)
    if name.lower() == _STORE_APP_HOST:
        core = w.user32.FindWindowExW(hwnd, None, _STORE_APP_CORE_CLASS, None)
        if core:
            name = _win_process_name(w, core) or name
    return name


def _win_process_name(w: _Win32, hwnd: int) -> str:
    pid = w.wintypes.DWORD()
    w.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    process = w.kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not process:
        return ""  # an elevated or protected process: the title still names it
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        size = w.wintypes.DWORD(len(buffer))
        if not w.kernel32.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
            return ""
        return os.path.basename(buffer.value.replace("\\", "/"))
    finally:
        w.kernel32.CloseHandle(process)


def _win_list_windows() -> list[DesktopWindow]:
    w = _win32()
    handles: list[int] = []

    def visit(hwnd: Any, _param: Any) -> bool:
        handles.append(int(hwnd or 0))
        return True

    callback = w.enum_windows_proc(visit)
    windows: list[DesktopWindow] = []
    with _physical_pixels():
        w.user32.EnumWindows(callback, 0)  # top of the z-order first
        foreground = int(w.user32.GetForegroundWindow() or 0)
        for hwnd in handles:
            if not hwnd or not w.user32.IsWindowVisible(hwnd):
                continue
            length = w.user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                continue
            # Tool windows (the desktop itself, tray helpers) and CLOAKED
            # windows (suspended Store apps, windows on another virtual
            # desktop) are "visible" to the API and not to the user.
            if w.user32.GetWindowLongW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOOLWINDOW:
                continue
            if w.dwmapi is not None:
                cloaked = w.wintypes.DWORD()
                if w.dwmapi.DwmGetWindowAttribute(
                    hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
                ) == 0 and cloaked.value:
                    continue
            # The system's stand-in over a window that stopped responding: it
            # would list the hung program twice, once with no process.
            if _win_class_name(w, hwnd) == _GHOST_CLASS:
                continue
            title_buffer = ctypes.create_unicode_buffer(length + 1)
            w.user32.GetWindowTextW(hwnd, title_buffer, length + 1)
            minimized = bool(w.user32.IsIconic(hwnd))
            left = top = width = height = 0
            if not minimized:
                frame = _win_frame_rect(w, hwnd)
                if frame is None:
                    continue
                left, top = frame[0], frame[1]
                width, height = frame[2] - frame[0], frame[3] - frame[1]
                if width <= 1 or height <= 1:
                    continue
            windows.append(
                DesktopWindow(
                    id=hwnd,
                    process=_win_program_name(w, hwnd),
                    title=title_buffer.value,
                    left=left,
                    top=top,
                    width=width,
                    height=height,
                    minimized=minimized,
                    foreground=hwnd == foreground,
                )
            )
    return windows


def _win_grab_window(hwnd: int) -> Any:
    from PIL import Image

    w = _win32()
    wintypes = w.wintypes

    class BitmapInfoHeader(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class BitmapInfo(ctypes.Structure):
        _fields_ = [("bmiHeader", BitmapInfoHeader), ("bmiColors", wintypes.DWORD * 3)]

    def measured(what: str) -> tuple[int, int, int, int]:
        rect = wintypes.RECT()
        if not w.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            raise DesktopCaptureError("the window's position could not be read")
        size = (rect.right - rect.left, rect.bottom - rect.top)
        if size[0] <= 0 or size[1] <= 0 or size[0] * size[1] > _MAX_WINDOW_PIXELS:
            raise DesktopCaptureError(
                f"the window reports an unusable {what} size ({size[0]}x{size[1]})"
            )
        return rect.left, rect.top, rect.right, rect.bottom

    with _physical_pixels():
        if not w.user32.IsWindow(hwnd):
            raise DesktopCaptureError("the window no longer exists")
        if w.user32.IsIconic(hwnd):
            raise DesktopCaptureError("the window is minimized, so it has no rendered surface")
        # Hidden since it was listed: PrintWindow would hand back a black image
        # that reads as a locked screen.
        if not w.user32.IsWindowVisible(hwnd):
            raise DesktopCaptureError("the window is no longer visible")
        rect = measured("screen")
        frame = _win_frame_rect(w, hwnd) or rect
    screen_size = (rect[2] - rect[0], rect[3] - rect[1])

    # PrintWindow waits on the TARGET's UI thread, so a program that stopped
    # responding would hold this server thread until it recovers (measured: a
    # 30 s hang cost a 30 s capture; a deadlocked program never returns, and
    # the tool timeout frees the agent, not the thread). A no-op message with
    # a short timeout tells the two apart first.
    answered = ctypes.c_size_t()
    if w.user32.IsHungAppWindow(hwnd) or not w.user32.SendMessageTimeoutW(
        hwnd, _WM_NULL, 0, 0, _SMTO_ABORTIFHUNG | _SMTO_BLOCK,
        _RESPONSIVE_TIMEOUT_MS, ctypes.byref(answered),
    ):
        if not w.user32.IsWindow(hwnd):
            raise DesktopCaptureError("the window closed before it could be captured")
        raise DesktopCaptureError(
            "the program is not responding, so its window cannot be rendered"
        )

    # Rendered in the WINDOW's own DPI context, not in physical pixels. A
    # window whose program is not scaling-aware (Tk, Java, much older
    # software) draws at its unscaled size and the compositor stretches it on
    # screen; asked for it at physical size, PrintWindow paints that small
    # original into the top-left corner and leaves the rest black (measured:
    # a 504x389 window came back with 336x259 of content at 150%). In its own
    # context the window fills its own rectangle, and the stretch the
    # compositor does on screen is done below. For a scaling-aware window the
    # two contexts agree and nothing is resized.
    own_context = None
    if w.get_window_dpi_context is not None:
        own_context = w.get_window_dpi_context(hwnd) or None
    with _thread_dpi_context(own_context):
        own = measured("drawing")
        width, height = own[2] - own[0], own[3] - own[1]
        # Into a DIB section on a screen-compatible memory DC, never the
        # window's own DC: a window destroyed while its DC is held cannot be
        # released again, and each such capture leaked a GDI object for good
        # (measured, 10 of 10). The section also hands over its pixels
        # directly, with no second copy to read them back.
        info = BitmapInfo()
        info.bmiHeader.biSize = ctypes.sizeof(BitmapInfoHeader)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height  # negative: rows top-down
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        memory_dc = w.gdi32.CreateCompatibleDC(None)
        if not memory_dc:
            raise DesktopCaptureError("no drawing surface could be allocated for the window")
        bitmap = previous = None
        try:
            bits = ctypes.c_void_p()
            bitmap = w.gdi32.CreateDIBSection(
                memory_dc, ctypes.byref(info), _DIB_RGB_COLORS, ctypes.byref(bits), None, 0
            )
            if not bitmap or not bits.value:
                raise DesktopCaptureError("no bitmap could be allocated for the window")
            previous = w.gdi32.SelectObject(memory_dc, bitmap)
            if not w.user32.PrintWindow(hwnd, memory_dc, _PW_RENDERFULLCONTENT):
                code = ctypes.get_last_error()  # type: ignore[attr-defined]
                if code == _ERROR_INVALID_WINDOW_HANDLE or not w.user32.IsWindow(hwnd):
                    raise DesktopCaptureError("the window closed before it could be captured")
                if code == _ERROR_ACCESS_DENIED:
                    # Measured on a Windows Security credential prompt: the OS
                    # shields such windows on purpose.
                    raise DesktopCaptureError(
                        "Windows refused to render the window (protected windows, "
                        "such as credential prompts, cannot be captured)"
                    )
                raise DesktopCaptureError(
                    f"Windows could not render the window (error {code})"
                )
            w.gdi32.GdiFlush()
            # frombytes COPIES out of the section, which is freed just below.
            # It reads the ctypes array through the buffer protocol (no
            # intermediate bytes object); the stubs only name bytes.
            pixels: Any = (ctypes.c_char * (width * height * 4)).from_address(bits.value)
            image = Image.frombytes("RGB", (width, height), pixels, "raw", "BGRX", 0, 1)
        finally:
            if previous:
                w.gdi32.SelectObject(memory_dc, previous)
            if bitmap:
                w.gdi32.DeleteObject(bitmap)
            w.gdi32.DeleteDC(memory_dc)

    if image.size != screen_size:
        image = image.resize(screen_size, Image.Resampling.BICUBIC)
    crop = (
        max(0, frame[0] - rect[0]),
        max(0, frame[1] - rect[1]),
        min(screen_size[0], frame[2] - rect[0]),
        min(screen_size[1], frame[3] - rect[1]),
    )
    if crop[2] > crop[0] and crop[3] > crop[1] and crop != (0, 0, *screen_size):
        image = image.crop(crop)
    return image
