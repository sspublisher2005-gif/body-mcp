"""Desktop hands: drive native Windows apps the way a human does.

A person does not only use web pages - they click buttons in real windows, type into
real fields, and move between apps. This module gives the agent the same reach, in
two layers:

  1. **UI Automation** - controls found by their visible name, not blind
     coordinates. `pywinauto` is used when it is installed; otherwise the same
     Windows UI Automation is reached through `native.py` (no install at all).
  2. **Text on screen** - many apps (Qt, canvas, games, some Electron builds)
     expose no accessibility names, so `read_text` and `click_text` OCR the window
     and act on what a human can actually read (~2 s of OCR plus the capture).

Safety model (the same rules as the browser hands):
  - only windows the USER names may be touched (never "the topmost window"),
  - window selection is precise: exact title first, then the foreground match,
  - reading a window's controls is allowed; clicking or typing needs the
    `desktop_control` permission (default: ask),
  - a control is only invoked on an EXACT name match; a partial match is reported
    with the candidates instead of clicking the nearest guess,
  - anything whose name looks destructive (close, quit, cancel, delete, sign out)
    is refused unless the caller asked for it explicitly - a wrong guess must not
    close the user's work,
  - the window must really hold focus before a point is clicked, so a covered
    window cannot swallow the click,
  - typing refuses sensitive-looking fields (password boxes),
  - nothing is screenshotted or stored: the window title and control names are the
    only things that leave the machine.
"""
from __future__ import annotations

import contextlib
import re
import time

from . import native, native_input

MAX_CONTROLS = 120
MAX_NAME = 80
MAX_TEXT = 4000
# How recently the user may have touched input before a point click is still sent.
QUIET_MS = 400
SENSITIVE_HINTS = ("password", "passwort", "secret", "pin", "otp", "credit card",
                    "card number", "cvv", "security code")
# A click on one of these can destroy work. Never reached by a fuzzy match.
DESTRUCTIVE = ("close", "quit", "exit", "cancel", "delete", "remove", "discard",
               "don't save", "do not save", "sign out", "log out", "shut down",
               "restart", "reset", "uninstall", "erase", "format")


def _pywinauto_ok() -> bool:
    try:
        import pywinauto  # noqa: F401
    except Exception:
        return False
    return True


def _backend() -> str:
    """Which UI layer actually works here: 'pywinauto', 'native' or 'none'."""
    if _pywinauto_ok():
        return "pywinauto"
    if native.available():
        return "native"
    return "none"


def _no_backend() -> dict:
    return {"ok": False,
            "reason": "no desktop UI layer is available: install pywinauto "
                      "(`pip install pywinauto`) or run on Windows, where the built-in "
                      "UI Automation is used without any install. The OCR path "
                      "(desktop_read_text / desktop_click_text) needs neither."}


def _destructive(name: str) -> bool:
    lowered = (name or "").strip().lower()
    return any(word in lowered for word in DESTRUCTIVE)


def _desktop():
    try:
        from pywinauto import Desktop
    except Exception as exc:
        raise RuntimeError(_no_backend()["reason"]) from exc
    return Desktop


def _native_window(title: str) -> dict:
    """The one window the user named. Exact title wins; a partial one only if unique.

    Two matching windows are refused, never guessed between: with two Notepads open,
    a guess types into the wrong document. The OCR path always refused this; the UI
    Automation path used to take the first match.
    """
    from . import windows

    listed = windows.list_windows()
    if not listed.get("ok"):
        return {"ok": False, "reason": listed.get("reason")}
    needle = (title or "").strip().lower()
    if not needle:
        return {"ok": False, "reason": "name the window"}
    visible = [w for w in listed["windows"] if w["width"] > 8 and w["height"] > 8]
    exact = [w for w in visible if w["title"].strip().lower() == needle]
    partial = [w for w in visible if needle in w["title"].lower()]
    pool = exact or partial
    if len(pool) == 1:
        pick = pool[0]
        return {"ok": True, "target": {"title": pick["title"], "hwnd": pick["hwnd"],
                                       "region": (pick["left"], pick["top"],
                                                  pick["width"], pick["height"])}}
    if not pool:
        return {"ok": False,
                "reason": f"no visible window whose title matches {title!r} - name more "
                          "of its title, or list windows with body_windows"}
    return {"ok": False, "ambiguous": True,
            "reason": f"{len(pool)} windows match {title!r}; name more of the title so "
                      "the wrong one is not touched",
            "candidates": [w["title"] for w in pool[:8]]}


def _rect_of(title: str) -> dict | None:
    found = _native_window(title)
    return found["target"] if found.get("ok") else None


def _candidate_handles(title: str) -> tuple[list[int], list[int]]:
    """Visible top-level window handles: (exact title matches, containing matches)."""
    try:
        import win32gui
    except Exception:
        return []
    exact: list[int] = []
    partial: list[int] = []
    needle = (title or "").strip().lower()

    def collect(handle, _extra):
        if not win32gui.IsWindowVisible(handle):
            return True
        text = (win32gui.GetWindowText(handle) or "").strip()
        if not text:
            return True
        lowered = text.lower()
        if lowered == needle:
            exact.append(handle)
        elif needle and needle in lowered:
            partial.append(handle)
        return True

    win32gui.EnumWindows(collect, None)
    return exact, partial


def _window_text(window) -> str:
    try:
        return window.window_text()
    except Exception:
        return ""


def _connect(title: str, timeout: float = 10.0):
    """ONE specific window: exact title, or a unique partial. Ambiguity is refused."""
    exact, partial = _candidate_handles(title)
    pool = exact or partial
    if len(pool) > 1:
        # Same rule as the native path: guessing between two windows can type into
        # the wrong document.
        raise RuntimeError(f"{len(pool)} windows match {title!r}; name more of its title "
                           "so the wrong one is not touched")
    chosen = pool[0] if pool else None
    Desktop = _desktop()
    if chosen is not None:
        try:
            window = Desktop(backend="uia").window(handle=chosen)
            window.wait("exists ready", timeout=timeout)
            return window
        except Exception:
            pass
    try:
        from pywinauto import Application

        app = Application(backend="uia").connect(title_re=f".*{re.escape(title)}.*", timeout=timeout)
        return app.top_window()
    except Exception as exc:
        raise RuntimeError(f"no window whose title matches {title!r} ({exc})") from exc


def _find_control(window, name: str):
    """A control by exact visible name, then by a containing name."""
    needle = (name or "").strip().lower()
    exact = []
    partial = []
    for control in window.descendants():
        try:
            control_name = (control.element_info.name or "").strip()
        except Exception:
            continue
        if not control_name:
            continue
        lowered = control_name.lower()
        if lowered == needle:
            exact.append(control)
        elif needle and needle in lowered:
            partial.append(control)
    return exact or partial


def _native_inspect(title: str, timeout: float = 10.0) -> dict:
    started = time.time()
    found = _native_window(title)
    if not found.get("ok"):
        return found
    result = native.uia("inspect", timeout=max(60.0, timeout + 30),
                        hwnd=found["target"]["hwnd"])
    if not result.get("ok"):
        return result
    controls = []
    for control in (result.get("controls") or [])[:MAX_CONTROLS]:
        name = (control.get("name") or "")[:MAX_NAME]
        controls.append({
            "name": name,
            # One vocabulary for both backends: "Edit", not "ControlType.Edit".
            "type": (control.get("type") or "").replace("ControlType.", ""),
            "enabled": bool(control.get("enabled")),
            "visible": bool(control.get("width")),
            "left": control.get("left"), "top": control.get("top"),
            "width": control.get("width"), "height": control.get("height"),
            "sensitive": any(hint in name.lower() for hint in SENSITIVE_HINTS),
        })
    out = {"ok": True, "window": result.get("window", ""),
           "controls": controls, "count": len(controls),
           # What the OS actually exposed vs what we return: a truncated tree must be
           # visible, otherwise "12 controls" reads as the whole window.
           "elements_seen": int(result.get("count") or 0),
           "truncated": int(result.get("count") or 0) > len(controls),
           "backend": "native", "method": "uia", "parallel_safe": True,
           "ms": int((time.time() - started) * 1000)}
    if result.get("blind"):
        out["blind"] = True
    return out


def inspect(title: str, timeout: float = 10.0) -> dict:
    """List the named controls of a window (name, type, position, state)."""
    backend = _backend()
    if backend == "native":
        return _native_inspect(title, timeout)
    if backend == "none":
        return _no_backend()
    try:
        window = _connect(title, timeout)
        controls = []
        for control in window.descendants():
            try:
                info = control.element_info
                name = (info.name or "")[:MAX_NAME]
                control_type = info.control_type or ""
                rect = control.rectangle()
                controls.append({
                    "name": name,
                    "type": control_type,
                    "enabled": bool(control.is_enabled()),
                    "visible": bool(control.is_visible()),
                    "left": rect.left, "top": rect.top,
                    "width": rect.width(), "height": rect.height(),
                    "sensitive": any(hint in name.lower() for hint in SENSITIVE_HINTS),
                })
            except Exception:
                continue
            if len(controls) >= MAX_CONTROLS:
                break
        return {"ok": True, "window": _window_text(window), "controls": controls,
                "count": len(controls), "elements_seen": len(controls),
                "truncated": len(controls) >= MAX_CONTROLS,
                "backend": "pywinauto", "method": "uia", "parallel_safe": True}
    except RuntimeError as exc:
        return {"ok": False, "reason": str(exc)}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def focus(title: str, timeout: float = 10.0) -> dict:
    """Bring a named window to the front (this DOES take the user's focus)."""
    if _backend() == "pywinauto":
        try:
            window = _connect(title, timeout)
            try:
                window.set_focus()
            except Exception:
                window.restore()
                window.set_focus()
            return {"ok": True, "focused": _window_text(window), "backend": "pywinauto"}
        except RuntimeError as exc:
            return {"ok": False, "reason": str(exc)}
        except Exception as exc:
            return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
    target = _rect_of(title)
    if target is None:
        return {"ok": False, "reason": f"no single visible window matches {title!r}"}
    result = native_input.focus(target["hwnd"])
    result["focused"] = target["title"]
    result["backend"] = "native"
    return result


def click(title: str, name: str, timeout: float = 10.0,
          confirm_destructive: bool = False) -> dict:
    """Invoke a control by its visible name (never by a fuzzy match)."""
    if _destructive(name) and not confirm_destructive:
        return {"ok": False, "refused": "destructive",
                "reason": f"{name!r} looks destructive (close/quit/cancel/delete/...). "
                          "Nothing was clicked. If that is really what the user asked "
                          "for, call again with confirm_destructive=true."}
    backend = _backend()
    if backend == "native":
        return _native_click(title, name, timeout)
    if backend == "none":
        return _no_backend()
    try:
        window = _connect(title, timeout)
        matches = _find_control(window, name)
        if not matches:
            return {"ok": False, "reason": f"no control named {name!r} in that window"}
        if not any(((m.element_info.name or "").strip().lower()
                    == (name or "").strip().lower()) for m in matches):
            return {"ok": False, "ambiguous": True,
                    "reason": f"no control named exactly {name!r}",
                    "candidates": [(m.element_info.name or "")[:MAX_NAME] for m in matches[:12]]}
        control = matches[0]
        try:
            control.invoke()
        except Exception:
            control.click_input()
        time.sleep(0.2)
        return {"ok": True, "clicked": (control.element_info.name or name)[:MAX_NAME],
                "window": _window_text(window), "backend": "pywinauto"}
    except RuntimeError as exc:
        return {"ok": False, "reason": str(exc)}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def _quiet_now() -> dict:
    """Is the user's hand off the mouse and keyboard *right now*?

    An earlier version required the input tick to be unchanged across the whole
    capture+OCR step (~0.4 s). On a machine where anything at all touches input -
    a real person working nearby, a touchpad, a pen, a gamepad - that made every
    click-by-text refuse forever (measured: six refusals in a row). The intent is
    "do not fight the human", not "the human must be perfectly still", so ask how
    long ago the last input was instead. 400 ms is long enough that a click that
    the user just made has finished and short enough to stay out of their way.
    """
    idle = native_input.user_idle_ms()
    if idle is None:
        return {"ok": False,
                "reason": "cannot tell whether the user is working right now, so no "
                          "click was sent"}
    if idle < QUIET_MS:
        return {"ok": False, "busy": True,
                "reason": f"the user touched the mouse or keyboard {idle} ms ago; "
                          "control was handed back - nothing was clicked",
                "parallel_safe": False}
    return {"ok": True, "idle_ms": idle}


def _native_click(title: str, name: str, timeout: float = 10.0) -> dict:
    found = _native_window(title)
    if not found.get("ok"):
        return found
    target = found["target"]
    result = native.uia("click", timeout=max(60.0, timeout + 30), hwnd=target["hwnd"],
                        name=name, allow_partial=False)
    if not result.get("ok"):
        return result
    result["backend"] = "native"
    if result.get("how") != "point":
        return result
    # No Invoke pattern: this control only understands a real click. That takes the
    # user's pointer, so it is gated on the user not working right now.
    focused = native_input.focus(target["hwnd"])
    if not focused.get("ok"):
        return {"ok": False, "reason": "the window could not be brought to the front, so a "
                                       "click could land on another app - nothing was clicked",
                "detail": focused}
    quiet = _quiet_now()
    if not quiet.get("ok"):
        return quiet
    rect = result.get("rect") or {}
    point = native_input.click(rect.get("left", 0) + rect.get("width", 0) // 2,
                               rect.get("top", 0) + rect.get("height", 0) // 2)
    point["clicked"] = result.get("clicked")
    point["how"] = "point"
    point["backend"] = "native"
    point["verification"] = ("UNCONFIRMED - the click was sent; read the window again "
                             "to confirm the effect")
    return point


def type_text(title: str, name: str, text: str, timeout: float = 10.0) -> dict:
    """Type into a named field (refuses password-like fields)."""
    if any(hint in (name or "").lower() for hint in SENSITIVE_HINTS):
        return {"ok": False,
                "reason": f"refusing to type into {name!r} - it looks like a password or "
                          "card field; the user must type those"}
    backend = _backend()
    if backend == "native":
        found = _native_window(title)
        if not found.get("ok"):
            return found
        result = native.uia("type", timeout=max(60.0, timeout + 30),
                            hwnd=found["target"]["hwnd"], name=name, text=text)
        hwnd = found["target"]["hwnd"]
        if not result.get("ok"):
            if not result.get("needs_keys"):
                return result
            # The field exposes no writable UI Automation pattern (Notepad and most
            # classic dialogs). Two honest paths, in order: WM_SETTEXT on the field's
            # own window (no focus change at all), else real keystrokes - and those
            # only when the target already owns the keyboard, because otherwise the
            # text lands in whatever the user is using.
            how = ""
            if int(result.get("hwnd") or 0):
                written = native_input.set_text(int(result["hwnd"]), text)
                if written.get("ok"):
                    how = written["how"]
            if not how:
                if native_input.foreground() != hwnd and not native_input.focus(hwnd).get("ok"):
                    return {"ok": False, "needs_user": True,
                            "reason": "this field has no writable UI Automation pattern and the "
                                      "window is not in front, so keystrokes would land in "
                                      "whatever the user has focused; bring it forward and retry"}
                typed = native_input.type_text(text)
                if not typed.get("ok"):
                    return typed
                how = "keystrokes"
            result = {"ok": True, "how": how, "typed": len(text),
                      "into": result.get("into"), "window": result.get("window")}
        result["backend"] = "native"
        result.setdefault("typed", len(text))
        return result
    if backend == "none":
        return _no_backend()
    try:
        window = _connect(title, timeout)
        matches = _find_control(window, name)
        if not matches:
            return {"ok": False, "reason": f"no field named {name!r} in that window"}
        control = matches[0]
        with contextlib.suppress(Exception):
            control.set_focus()
        # the caret needs the window to actually have focus before keystrokes land
        time.sleep(0.3)
        try:
            control.set_edit_text(text)
        except Exception:
            control.type_keys(text, with_spaces=True, pause=0.03)
        time.sleep(0.3)
        return {"ok": True, "typed": len(text),
                "into": (control.element_info.name or name)[:MAX_NAME],
                "window": _window_text(window), "backend": "pywinauto"}
    except RuntimeError as exc:
        return {"ok": False, "reason": str(exc)}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def read_value(title: str, name: str, timeout: float = 10.0) -> dict:
    """Read the current value of a named field (the verification step)."""
    backend = _backend()
    if backend == "native":
        found = _native_window(title)
        if not found.get("ok"):
            return found
        result = native.uia("read", timeout=max(60.0, timeout + 30),
                            hwnd=found["target"]["hwnd"], name=name)
        if result.get("ok"):
            result["value"] = (result.get("value") or "")[:500]
            result["backend"] = "native"
        return result
    if backend == "none":
        return _no_backend()
    try:
        window = _connect(title, timeout)
        matches = _find_control(window, name)
        if not matches:
            return {"ok": False, "reason": f"no field named {name!r} in that window"}
        control = matches[0]
        value = ""
        try:
            value = control.get_value()
        except Exception:
            try:
                value = control.window_text()
            except Exception:
                value = ""
        return {"ok": True, "value": (value or "")[:500], "window": _window_text(window),
                "backend": "pywinauto"}
    except RuntimeError as exc:
        return {"ok": False, "reason": str(exc)}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def read_text(title: str, language: str = "eng") -> dict:
    """Read one window by looking at it: OCR of just that window.

    This is the path for apps UI Automation cannot see (Qt, canvas, games, some
    Electron builds). It captures, reads and discards - nothing is written to disk
    and the user's mouse and keyboard are not touched, so it can run while the user
    keeps working.
    """
    from . import eyes, windows

    target = _rect_of(title)
    if target is None:
        return {"ok": False,
                "reason": f"no single visible window matches {title!r} - name more of "
                          "its title, or list windows with body_windows"}
    # OCR reads the pixels that are actually on screen: if another window covers the
    # target, the text would belong to a different app. Refuse instead of mislabeling.
    front = native_input.foreground()
    if front and front != target["hwnd"]:
        covering = next((w["title"] for w in windows.list_windows().get("windows", [])
                         if w["hwnd"] == front), "")
        return {"ok": False, "covered": True, "window": target["title"],
                "reason": f"{target['title']!r} is not in front ({covering!r} is), so "
                          "reading it would report another app's pixels",
                "hint": ("bring that window to the front yourself, then retry; or use "
                         "eyes_see_desktop to read the whole screen as it is (the body has "
                         "no focus tool: stealing your focus on purpose is not something it "
                         "does)")}
    shot = eyes.capture_png(region=target["region"])
    if not shot.get("ok"):
        return {"ok": False, "reason": shot.get("reason")}
    found = eyes.ocr_words(shot["png"], language=language)
    if not found.get("ok"):
        return {"ok": False, "reason": found.get("reason"),
                "visible_words": found.get("visible_words"),
                "provider": found.get("provider")}
    text = found.get("text") or ""
    return {"ok": True, "window": target["title"], "text": text[:MAX_TEXT],
            "truncated": len(text) > MAX_TEXT,
            "words": len(found.get("words") or []),
            "provider": found.get("provider"), "language": found.get("language"),
            "ms": found.get("duration_ms"), "capture": shot.get("region"),
            "method": "ocr", "parallel_safe": True,
            "note": "read from the screen; no click, no keystroke, nothing stored"}


def click_text(title: str, text: str, occurrence: int = 1, language: str = "eng",
               confirm_destructive: bool = False) -> dict:
    """Click text you can see in a window, by reading it first.

    The universal fallback: works on any app a human can read, including the ones
    with no accessibility tree. Two rules keep it safe:
      - the window must hold focus, otherwise the click is refused (it would land on
        whatever is on top),
      - if the user touches the mouse or keyboard anywhere in that time, the click is
        abandoned and control is handed back.
    Text that looks destructive needs `confirm_destructive`.
    """
    from . import eyes
    from .ocr.locate import locate

    if _destructive(text) and not confirm_destructive:
        return {"ok": False, "refused": "destructive",
                "reason": f"{text!r} looks destructive (close/quit/cancel/delete/...). "
                          "Nothing was clicked. If that is really what the user asked "
                          "for, call again with confirm_destructive=true."}
    target = _rect_of(title)
    if target is None:
        return {"ok": False,
                "reason": f"no single visible window matches {title!r} - name more of "
                          "its title, or list windows with body_windows"}
    focused = native_input.focus(target["hwnd"])
    if not focused.get("ok"):
        return {"ok": False,
                "reason": "the window could not be brought to the front, so a click could "
                          "land on another app - nothing was clicked",
                "detail": focused}
    # A minimized window reports the -32000 sentinel rect until it is restored, and
    # focus() just restored it: re-read the geometry or the click lands off-window.
    target = _rect_of(title) or target
    shot = eyes.capture_png(region=target["region"])
    if not shot.get("ok"):
        return {"ok": False, "reason": shot.get("reason")}
    found = eyes.ocr_words(shot["png"], language=language)
    if not found.get("ok"):
        return {"ok": False, "reason": found.get("reason"),
                "provider": found.get("provider")}
    hit = locate(found.get("words") or [], text, occurrence)
    if not hit.get("ok"):
        return {"ok": False, "reason": hit.get("reason"), "window": target["title"],
                "visible_words": hit.get("visible_words"),
                "hint": "read the window first with desktop_read_text to see exact wording"}
    left, top, width, height = target["region"]
    x, y = left + hit["x"], top + hit["y"]
    if not (left <= x < left + width and top <= y < top + height):
        return {"ok": False, "reason": "the match resolved outside the window - refused"}
    if native_input.foreground() != target["hwnd"]:
        return {"ok": False,
                "reason": "another window came to the front while this was reading, so the "
                          "click was abandoned - nothing was clicked"}
    quiet = _quiet_now()
    if not quiet.get("ok"):
        return quiet
    clicked = native_input.click(x, y)
    if not clicked.get("ok"):
        return clicked
    return {"ok": True, "clicked": hit["text"], "point": [x, y],
            "window": target["title"], "matches": hit.get("matches"),
            "exact": hit.get("exact"), "method": "ocr+point", "parallel_safe": False,
            "verification": ("UNCONFIRMED - the click was sent; read the window again "
                             "to confirm it did what you meant")}

