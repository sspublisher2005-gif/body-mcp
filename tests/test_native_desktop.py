"""The zero-install desktop path: Windows OCR, word-box clicking, honest refusals.

These tests never move the real cursor, never click and never type: every side
effect is replaced. One test reads a real window when a browser is open, because
the bug it guards was invisible to fakes. What they prove is the part that was
broken - the body either works with no install, or says exactly why it cannot.
"""
from __future__ import annotations

import asyncio
import sys

import pytest

from body_mcp import eyes, native, native_input, ocr, server, uia, windows
from body_mcp.ocr.locate import locate


def _words(*rows):
    """(line, text, left, top, width, height) -> OCR word boxes."""
    return [{"text": text, "line": line, "left": left, "top": top,
             "width": width, "height": height}
            for line, text, left, top, width, height in rows]


def test_windows_ocr_is_registered_and_ordered_before_installed_engines():
    assert "windows" in ocr.PROVIDERS
    order = ocr.DEFAULT_ORDER
    assert order.index("windows") < order.index("rapidocr")
    info = ocr.PROVIDERS["windows"].available()
    assert info["provider"] == "windows"
    assert "path" in info
    if not info["available"]:
        assert info["reason"], "an unavailable engine must say why"


def test_locate_prefers_an_exact_line_over_a_containing_one():
    words = _words(("0", "File", 10, 10, 40, 20),
                   ("1", "File", 200, 100, 30, 20),
                   ("1", "menu", 235, 100, 45, 20))
    hit = locate(words, "File")
    assert hit["ok"] is True
    assert hit["exact"] is True
    assert (hit["x"], hit["y"]) == (30, 20)  # centre of the exact "File" word


def test_locate_click_point_lands_inside_the_matched_box():
    words = _words(("0", "Open", 100, 50, 60, 24))
    hit = locate(words, "open")
    assert hit["ok"] is True
    assert 100 <= hit["x"] <= 160
    assert 50 <= hit["y"] <= 74


def test_locate_can_pick_a_later_occurrence():
    words = _words(("0", "Save", 10, 10, 40, 20),
                   ("1", "Save", 10, 60, 40, 20))
    first = locate(words, "Save", occurrence=1)
    second = locate(words, "Save", occurrence=2)
    assert first["y"] < second["y"]


def test_a_miss_lists_what_was_actually_readable():
    hit = locate(_words(("0", "Cancel", 5, 5, 50, 20)), "Deploy")
    assert hit["ok"] is False
    assert "Cancel" in hit["visible_words"]
    assert "Deploy" in hit["reason"]


def test_ocr_words_refuses_an_engine_without_positions(monkeypatch):
    class NoBoxes:
        name = "flat"

        def recognize(self, png, language="eng"):
            from body_mcp.ocr.base import OcrResult

            return OcrResult(text="hello", provider="flat")

    monkeypatch.setattr(eyes, "get_provider", lambda name=None: (NoBoxes(), {}))
    result = eyes.ocr_words(b"png")
    assert result["ok"] is False
    assert "word positions" in result["reason"]


def test_backend_is_native_when_pywinauto_is_absent(monkeypatch):
    monkeypatch.setattr(uia, "_pywinauto_ok", lambda: False)
    monkeypatch.setattr(uia.native, "available", lambda: True)
    assert uia._backend() == "native"


def test_no_desktop_layer_reports_both_remedies(monkeypatch):
    monkeypatch.setattr(uia, "_pywinauto_ok", lambda: False)
    monkeypatch.setattr(uia.native, "available", lambda: False)
    assert uia._backend() == "none"
    result = uia.inspect("anything")
    assert result["ok"] is False
    assert "pywinauto" in result["reason"]
    assert "desktop_read_text" in result["reason"]


def test_an_ambiguous_title_is_refused_not_guessed(monkeypatch):
    def fake_list():
        return {"ok": True, "windows": [
            {"hwnd": 1, "title": "Studio - Project A", "left": 0, "top": 0,
             "width": 800, "height": 600},
            {"hwnd": 2, "title": "Studio - Project B", "left": 0, "top": 0,
             "width": 800, "height": 600},
        ], "count": 2}

    monkeypatch.setattr(windows, "list_windows", fake_list)
    assert uia._rect_of("Studio") is None            # two candidates: ask again
    assert uia._rect_of("Studio - Project B")["hwnd"] == 2   # exact wins


def test_a_destructive_control_is_refused_without_confirmation():
    result = uia.click("Some App", "Close")
    assert result["ok"] is False
    assert result["refused"] == "destructive"
    assert "confirm_destructive" in result["reason"]


def test_read_text_refuses_a_covered_window(monkeypatch):
    monkeypatch.setattr(uia, "_rect_of",
                        lambda title: {"title": title, "hwnd": 10,
                                       "region": (0, 0, 300, 200)})
    monkeypatch.setattr(windows, "list_windows",
                        lambda: {"ok": True, "windows": [
                            {"hwnd": 99, "title": "Something Else", "left": 0, "top": 0,
                             "width": 300, "height": 200}], "count": 1})
    monkeypatch.setattr(native_input, "foreground", lambda: 99)
    result = uia.read_text("Target")
    assert result["ok"] is False
    assert result["covered"] is True
    assert "Something Else" in result["reason"]


def test_click_text_hands_control_back_if_the_user_is_still_typing(monkeypatch):
    # 120 ms since the last keystroke: the user is mid-action, so do not click.
    monkeypatch.setattr(uia, "_rect_of",
                        lambda title: {"title": title, "hwnd": 10,
                                       "region": (0, 0, 400, 300)})
    monkeypatch.setattr(uia.native_input, "user_idle_ms", lambda: 120)
    monkeypatch.setattr(uia.native_input, "foreground", lambda: 10)
    monkeypatch.setattr(uia.native_input, "focus", lambda hwnd: {"ok": True})
    monkeypatch.setattr(eyes, "capture_png",
                        lambda **kwargs: {"ok": True, "png": b"png", "region": {}})
    monkeypatch.setattr(eyes, "ocr_words",
                        lambda png, language="eng": {"ok": True, "provider": "windows",
                                                     "words": _words(("0", "Run", 10, 10,
                                                                      40, 20))})
    clicked = []
    monkeypatch.setattr(uia.native_input, "click",
                        lambda x, y: clicked.append((x, y)) or {"ok": True})
    result = uia.click_text("Target", "Run")
    assert result["ok"] is False
    assert result["busy"] is True
    assert clicked == []  # nothing was clicked behind the user's back


def test_click_text_reports_unconfirmed_after_a_real_click(monkeypatch):
    monkeypatch.setattr(uia, "_rect_of",
                        lambda title: {"title": title, "hwnd": 10,
                                       "region": (100, 200, 400, 300)})
    monkeypatch.setattr(uia.native_input, "user_idle_ms", lambda: 5000)  # long idle
    monkeypatch.setattr(uia.native_input, "foreground", lambda: 10)
    monkeypatch.setattr(uia.native_input, "focus", lambda hwnd: {"ok": True})
    monkeypatch.setattr(eyes, "capture_png",
                        lambda **kwargs: {"ok": True, "png": b"png", "region": {}})
    monkeypatch.setattr(eyes, "ocr_words",
                        lambda png, language="eng": {"ok": True, "provider": "windows",
                                                     "words": _words(("0", "Play", 10, 10,
                                                                      40, 20))})
    monkeypatch.setattr(uia.native_input, "click",
                        lambda x, y: {"ok": True, "x": x, "y": y})
    result = uia.click_text("Target", "Play")
    assert result["ok"] is True
    assert result["point"] == [130, 220]          # region offset + box centre
    assert "UNCONFIRMED" in result["verification"]
    assert result["parallel_safe"] is False


def test_destructive_text_is_refused_before_reading_the_screen():
    result = uia.click_text("Some App", "Delete")
    assert result["ok"] is False
    assert result["refused"] == "destructive"


def test_the_new_tools_are_registered_and_need_consent():
    assert server.TOOL_COUNT == 88
    listed = asyncio.run(server.mcp.list_tools())
    names = {tool.name for tool in listed}
    assert {"desktop_read_text", "desktop_click_text"} <= names
    denied = asyncio.run(server.desktop_click_text(title="App", text="Delete"))
    assert denied["success"] is False
    assert denied["data"]["permission"] == "ask"


def test_permission_denial_does_not_fall_through_to_the_screen(monkeypatch):
    called = []
    monkeypatch.setattr(uia, "click_text", lambda *a, **k: called.append(a) or {"ok": True})
    asyncio.run(server.desktop_click_text(title="App", text="Run"))
    assert called == []


def test_inspect_says_how_much_it_hid(monkeypatch):
    """A truncated tree must say so: "12 controls" otherwise reads as the window."""
    rows = [{"name": f"button {i}", "type": "ControlType.Button", "enabled": True,
             "left": 0, "top": 0, "width": 10, "height": 10} for i in range(400)]
    monkeypatch.setattr(uia, "_native_window",
                        lambda title: {"ok": True, "target": {"title": "Fake", "hwnd": 7,
                                                              "region": (0, 0, 10, 10)}})
    monkeypatch.setattr(uia.native, "uia",
                        lambda *a, **k: {"ok": True, "window": "Fake",
                                         "count": len(rows), "named": len(rows),
                                         "controls": rows})
    result = uia._native_inspect("Fake")
    assert result["count"] == uia.MAX_CONTROLS
    assert result["elements_seen"] == 400
    assert result["truncated"] is True
    assert result["method"] == "uia"
    assert result["parallel_safe"] is True
    # Both backends must speak one vocabulary: pywinauto says "Button", not
    # "ControlType.Button", so consumers cannot depend on the prefix.
    assert result["controls"][0]["type"] == "Button"


def test_two_windows_with_one_title_are_refused_not_guessed(monkeypatch):
    """Two Notepads open: a guess types into the wrong document."""
    def fake_list():
        return {"ok": True, "windows": [
            {"hwnd": 1, "pid": 10, "title": "Untitled - Notepad", "left": 0, "top": 0,
             "width": 800, "height": 600},
            {"hwnd": 2, "pid": 20, "title": "Untitled - Notepad", "left": 0, "top": 0,
             "width": 800, "height": 600},
        ], "count": 2}

    monkeypatch.setattr(windows, "list_windows", fake_list)
    found = uia._native_window("Notepad")
    assert found["ok"] is False
    assert found["ambiguous"] is True
    assert len(found["candidates"]) == 2
    assert uia._native_window("Untitled - Notepad")["ok"] is False


def test_the_pywinauto_path_refuses_ambiguity_too(monkeypatch):
    monkeypatch.setattr(uia, "_candidate_handles", lambda title: ([], [1, 2]))
    with pytest.raises(RuntimeError, match="match"):
        uia._connect("Notepad")


def test_inspect_reads_a_real_chromium_tree():
    """Regression, measured on this machine, not invented.

    A Chromium window exposes its chrome-level controls: Edge here reported 48
    elements with Minimize/Restore/Close named. The embedded PowerShell had
    `Push(@($kids[$i], $depth + 1))`, and because the comma operator binds tighter
    than `+`, that became `@($kids[$i], $depth) + 1`: the depth never incremented,
    so `$depth -gt 0` never fired, the walk crawled the entire tree and returned
    nothing while claiming `blind: true`. A perfectly readable app was reported as
    having no accessibility tree, and the agent gave up.

    Skips when no browser is open; never clicks, only reads.
    """
    if sys.platform != "win32":
        pytest.skip("UI Automation is Windows-only")
    listed = windows.list_windows().get("windows") or []
    target = next((w for w in listed if w["width"] > 400 and w["height"] > 300
                   and any(k in w["title"] for k in ("Chrome", "Edge"))), None)
    if target is None:
        pytest.skip("no Chromium window is open to measure against")
    result = uia.inspect(target["title"])
    assert result["ok"] is True, result
    assert result["count"] > 0, "a readable window must not report zero controls"
    assert not result.get("blind"), "this window exposes names, so blind would be a lie"
    names = {c["name"] for c in result["controls"]}
    assert names & {"Minimize", "Maximize", "Close", "Restore"}, sorted(names)[:10]


def _fake_window(title="Fake", hwnd=11):
    return {"ok": True, "target": {"title": title, "hwnd": hwnd, "region": (0, 0, 10, 10)}}


def test_type_uses_wm_settext_when_uia_cannot_write(monkeypatch):
    """Notepad exposes no writable pattern; WM_SETTEXT writes without stealing focus."""
    monkeypatch.setattr(uia, "_native_window", _fake_window)
    monkeypatch.setattr(uia.native, "uia",
                        lambda *a, **k: {"ok": False, "needs_keys": True, "hwnd": 42,
                                         "into": "Text editor", "reason": "no ValuePattern"})
    written = {}
    monkeypatch.setattr(uia.native_input, "set_text",
                        lambda hwnd, text: written.update(hwnd=hwnd, text=text)
                        or {"ok": True, "how": "wm-settext", "typed": len(text)})
    monkeypatch.setattr(uia.native_input, "type_text",
                        lambda text: pytest.fail("typed into a window it does not own"))
    result = uia.type_text("Fake", "Text editor", "hello")
    assert result["ok"] is True
    assert result["how"] == "wm-settext"
    assert written == {"hwnd": 42, "text": "hello"}


def test_type_never_sends_keys_when_the_target_is_not_in_front(monkeypatch):
    """Typing into whatever happens to have focus is how text lands in the wrong app."""
    monkeypatch.setattr(uia, "_native_window", _fake_window)
    monkeypatch.setattr(uia.native, "uia",
                        lambda *a, **k: {"ok": False, "needs_keys": True, "hwnd": 0,
                                         "into": "Text editor", "reason": "no pattern"})
    monkeypatch.setattr(uia.native_input, "set_text",
                        lambda *a: {"ok": False, "reason": "not a classic edit field"})
    monkeypatch.setattr(uia.native_input, "foreground", lambda: 999)
    monkeypatch.setattr(uia.native_input, "focus", lambda hwnd: {"ok": False})
    monkeypatch.setattr(uia.native_input, "type_text",
                        lambda text: pytest.fail("keystrokes went to an unknown window"))
    result = uia.type_text("Fake", "Text editor", "hello")
    assert result["ok"] is False
    assert result["needs_user"] is True
    assert "front" in result["reason"]


def test_type_sends_keys_when_the_target_owns_the_keyboard(monkeypatch):
    monkeypatch.setattr(uia, "_native_window", _fake_window)
    monkeypatch.setattr(uia.native, "uia",
                        lambda *a, **k: {"ok": False, "needs_keys": True, "hwnd": 0,
                                         "into": "Text editor", "reason": "no pattern"})
    monkeypatch.setattr(uia.native_input, "set_text", lambda *a: {"ok": False, "reason": "no"})
    monkeypatch.setattr(uia.native_input, "foreground", lambda: 11)
    monkeypatch.setattr(uia.native_input, "type_text",
                        lambda text: {"ok": True, "typed": len(text), "events": 10})
    result = uia.type_text("Fake", "Text editor", "hello")
    assert result["ok"] is True
    assert result["how"] == "keystrokes"
    assert result["typed"] == 5


def test_a_write_that_cannot_be_verified_is_reported_failed(monkeypatch):
    """A field with no readable pattern must say so, not echo its own name as a value."""
    monkeypatch.setattr(uia, "_native_window", _fake_window)
    monkeypatch.setattr(uia.native, "uia",
                        lambda *a, **k: {"ok": False,
                                         "reason": "this control exposes no readable value"})
    result = uia.read_value("Fake", "Text editor")
    assert result["ok"] is False
    assert result.get("value") is None
    assert "no readable value" in result["reason"]


def test_set_text_refuses_a_handle_that_is_not_an_edit_field():
    assert native_input.set_text(0, "x")["ok"] is False


def test_a_reply_is_parsed_out_of_noise():
    assert native._parse('{ "ok": true }') == {"ok": True}
    assert native._parse('warning: something\n{"ok": true}\n') == {"ok": True}
    assert native._parse("not json at all") is None
    assert native._parse('[1, 2]') is None


def test_the_worker_kill_switch_really_disables_it(monkeypatch):
    monkeypatch.setenv("BODY_MCP_NO_WORKER", "1")
    assert native.worker_enabled() is False
    monkeypatch.setenv("BODY_MCP_NO_WORKER", "0")
    assert native.worker_enabled() is (sys.platform == "win32")


@pytest.mark.skipif(not native.available(), reason="needs Windows PowerShell")
def test_the_warm_worker_answers_one_reply_per_request():
    """One process, many requests - and no reply left behind for the next call.

    A first implementation used `return` inside Out(), which ended Out() only:
    the rest of the branch re-ran and wrote a second reply, so every other
    request read the previous one's leftovers (measured: 1, failed, 1, ...).
    """
    replies = [native.uia("ping") for _ in range(4)]
    assert all(reply.get("ok") for reply in replies), replies
    assert {reply.get("ui") for reply in replies} == {"uiautomationclient"}
