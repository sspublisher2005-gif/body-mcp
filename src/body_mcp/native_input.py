"""Native mouse and keyboard, in-process, with no dependency to install.

Every "computer use" stack needs to move the real cursor and send real keystrokes.
pyautogui, pywinauto and friends all end up calling the same two Win32 functions -
`SetCursorPos`/`mouse_event` and `SendInput` - so this module calls them directly
through ctypes. Zero installs, no subprocess, no model.

Two details that break naive implementations and are handled here:
  - **DPI**: an unaware process has its coordinates scaled, so a click lands
    somewhere else on a 125%/175% display. The process is made per-monitor aware
    once, so screen pixels from the capture match cursor pixels 1:1.
  - **Unicode**: `keybd_event` cannot send characters outside the ANSI range.
    `SendInput` with KEYEVENTF_UNICODE can, so any text (accents, CJK) types.

This module only moves the mouse and types. It never decides where or what - the
caller has already passed the permission gate and resolved a target.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import sys
import time

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_KEYBOARD = 1
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
VK_RETURN = 0x0D

_ready: bool | None = None


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_void_p)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_void_p)]


class _UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _UNION)]


def _api():
    if sys.platform != "win32":
        return None
    return ctypes.windll.user32


def set_dpi_aware() -> None:
    """Make this process per-monitor DPI aware (once). Never fatal."""
    global _ready
    if _ready is not None:
        return
    _ready = False
    api = _api()
    if api is None:
        return
    try:
        # -4 = PER_MONITOR_AWARE_V2 (Win10 1703+); fall back to the older call.
        api.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        _ready = True
        return
    except Exception:
        pass
    try:
        api.SetProcessDPIAware()
        _ready = True
    except Exception:
        pass


def available() -> bool:
    return sys.platform == "win32"


def foreground() -> int:
    """The window that currently receives input (0 when unknown)."""
    api = _api()
    if api is None:
        return 0
    try:
        return int(api.GetForegroundWindow() or 0)
    except Exception:
        return 0


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


def input_tick() -> int:
    """A counter that changes whenever the USER touches the mouse or keyboard.

    0 means "unknown", which callers must treat as "cannot prove the user is idle".
    Comparing the value before and after a slow step is how this module hands
    control back instead of fighting the human for the cursor.
    """
    api = _api()
    if api is None:
        return 0
    info = _LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    try:
        if not api.GetLastInputInfo(ctypes.byref(info)):
            return 0
    except Exception:
        return 0
    return int(info.dwTime)


def user_idle_ms() -> int | None:
    """Milliseconds since the last real user input (None when unknown)."""
    tick = input_tick()
    if not tick:
        return None
    try:
        uptime = int(ctypes.windll.kernel32.GetTickCount64() & 0xFFFFFFFF)
    except Exception:
        return None
    return max(0, uptime - tick)


def focus(hwnd: int) -> dict:
    """Bring one exact window to the front, then report who really has focus."""
    api = _api()
    if api is None:
        return {"ok": False, "reason": "bringing a window forward is Windows-only"}
    set_dpi_aware()
    handle = int(hwnd or 0)
    if handle <= 0:
        return {"ok": False, "reason": "no window handle to focus"}
    try:
        api.ShowWindow(handle, 9)  # SW_RESTORE, so a minimized window can be used
        api.SetForegroundWindow(handle)
    except Exception as exc:
        return {"ok": False, "reason": f"could not bring the window forward: {exc}"}
    time.sleep(0.15)
    current = foreground()
    return {"ok": current == handle, "hwnd": handle, "foreground": current,
            "reason": "" if current == handle else
            "another window still has focus (Windows blocks focus stealing); bring it "
            "forward yourself, then retry"}


def move(x: int, y: int) -> dict:
    api = _api()
    if api is None:
        return {"ok": False, "reason": "native cursor control is Windows-only"}
    set_dpi_aware()
    if not api.SetCursorPos(int(x), int(y)):
        return {"ok": False, "reason": f"the cursor could not be moved to {x},{y}"}
    return {"ok": True, "x": int(x), "y": int(y)}


def click(x: int, y: int) -> dict:
    api = _api()
    if api is None:
        return {"ok": False, "reason": "native cursor control is Windows-only"}
    set_dpi_aware()
    if not api.SetCursorPos(int(x), int(y)):
        return {"ok": False, "reason": f"the cursor could not be moved to {x},{y}"}
    time.sleep(0.04)  # let the app see the move before the press
    api.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    api.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    return {"ok": True, "x": int(x), "y": int(y), "button": "left"}


def _send(*inputs: _INPUT) -> int:
    api = _api()
    if api is None:
        return 0
    size = ctypes.sizeof(_INPUT)
    array = (_INPUT * len(inputs))(*inputs)
    return int(api.SendInput(len(inputs), array, size))


def _key(vk: int, scan: int, flags: int) -> _INPUT:
    key = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=None)
    return _INPUT(type=INPUT_KEYBOARD, u=_UNION(ki=key))


def type_text(text: str) -> dict:
    """Send real keystrokes for `text` (newlines press Enter). Any Unicode."""
    if _api() is None:
        return {"ok": False, "reason": "native keyboard input is Windows-only"}
    if not text:
        return {"ok": True, "typed": 0, "note": "nothing to type"}
    set_dpi_aware()
    sent = 0
    for character in text:
        if character == "\r":
            continue
        if character == "\n":
            sent += _send(_key(VK_RETURN, 0, 0))
            sent += _send(_key(VK_RETURN, 0, KEYEVENTF_KEYUP))
            continue
        sent += _send(_key(0, ord(character), KEYEVENTF_UNICODE))
        sent += _send(_key(0, ord(character), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
    if sent == 0:
        return {"ok": False,
                "reason": "SendInput rejected every keystroke - the target window may not "
                          "accept synthetic input (some elevated or secure-desktop windows "
                          "do not)"}
    return {"ok": True, "typed": len(text), "events": sent}


WM_SETTEXT = 0x000C


def set_text(hwnd: int, text: str) -> dict:
    """Set text on a classic Win32 edit field without focus or keystrokes.

    Notepad's editor (and many older dialogs) expose no writable UI Automation
    pattern. `WM_SETTEXT` writes straight to that child window, so the click lands
    in the field without the window having to come forward and without disturbing
    whatever the user is doing. Only used for edit-like classes; anything else is
    refused so a page or a canvas is never written to blindly.
    """
    api = _api()
    if api is None:
        return {"ok": False, "reason": "native window control is Windows-only"}
    hwnd = int(hwnd or 0)
    if hwnd <= 0:
        return {"ok": False,
                "reason": "that control exposes no native window handle, so it cannot be "
                          "written to without keystrokes"}
    kind = ctypes.create_unicode_buffer(256)
    api.GetClassNameW(hwnd, kind, 256)
    if "edit" not in kind.value.lower():
        return {"ok": False,
                "reason": f"that control is a {kind.value or 'unknown'} window, not a classic "
                          "edit field; it needs real keystrokes"}
    api.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, ctypes.c_wchar_p]
    api.SendMessageW.restype = wt.LPARAM
    api.SendMessageW(hwnd, WM_SETTEXT, 0, text)
    return {"ok": True, "how": "wm-settext", "hwnd": hwnd, "typed": len(text)}
