"""REAL desktop acceptance: drive a native Windows app (Notepad) through UI Automation.

    python scripts/acceptance_desktop_control.py

Opens Notepad on a uniquely named temp file, inspects its real control tree, types
into it, reads the value back as the verification, and closes it again. No mocks.

The unique file name is deliberate: an earlier version matched any window whose
title contained "Notepad", so it drove the user's own open document.

Notepad restores its tabs after the hard kill this script uses, so a run leaves one
unmodified tab behind. That is cosmetic; the temp file itself is deleted.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from body_mcp import permissions, uia, windows  # noqa: E402

RESULTS = []
MARKER = "Body-MCP desktop acceptance"


def record(name: str, ok: bool, detail: str) -> None:
    RESULTS.append((name, ok))
    print(f"[{'PASS_REAL' if ok else 'FAIL':<10}] {name}: {detail}")


def main() -> int:
    permissions.acknowledge_consent()
    handle, path = tempfile.mkstemp(prefix="body_mcp_acceptance_", suffix=".txt")
    os.close(handle)
    title = f"{os.path.basename(path)} - Notepad"
    notepad = subprocess.Popen(["notepad.exe", path], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # A fixed sleep guessed wrong here (Notepad needs ~4.5 s on a slow laptop).
    # Wait for the real window instead; `inspect` (not `windows`) is the same
    # resolution path the later steps use.
    deadline = time.monotonic() + 20.0
    listing = {}
    while time.monotonic() < deadline:
        listing = uia.inspect(title)
        if listing.get("ok"):
            break
        time.sleep(1.0)
    try:
        controls = listing.get("controls", [])
        names = [c["name"] for c in controls][:12]
        record("inspect the window", bool(controls),
               f"{listing.get('count')} control(s), window={listing.get('window')!r}, "
               f"names={names}")

        editable = next((c["name"] for c in controls
                         if c["type"] in ("Edit", "Document", "Text")
                         and c["name"] and not c["sensitive"]), None)
        if not editable:
            record("find the editor field", False,
                   f"no Edit/Document/Text control in {[(c['type'], c['name']) for c in controls[:8]]}")
            return 1
        typed = uia.type_text(title, editable, MARKER)
        record("type into a real field", bool(typed.get("ok")),
               f"field={typed.get('into')!r} typed={typed.get('typed')} "
               f"{'' if typed.get('ok') else typed.get('reason')}")

        value = uia.read_value(title, editable)
        text = str(value.get("value") or "")
        record("read the value back (verification)", MARKER in text,
               f"value={text[:80]!r}")

        refused = uia.type_text(title, "Password", "hunter2")
        record("password-like field refused", refused.get("ok") is False,
               str(refused.get("reason"))[:100])

        missing = uia.click(title, "NoSuchButtonAnywhere")
        record("unknown control refused (no blind click)", missing.get("ok") is False,
               str(missing.get("reason"))[:100])

        unknown_window = uia.inspect("ThereIsNoSuchWindowAnywhere")
        record("unknown window refused", unknown_window.get("ok") is False,
               str(unknown_window.get("reason"))[:100])

        # The click path had only ever run against fakes. "Add New Tab" is a real
        # button with InvokePattern: no cursor movement, and the effect is visible
        # (Notepad retitles the window to its new empty tab).
        before = {w["hwnd"]: w["title"] for w in windows.list_windows()["windows"]}
        clicked = uia.click(title, "Add New Tab")
        time.sleep(1.0)
        after = {w["hwnd"]: w["title"] for w in windows.list_windows()["windows"]}
        retitled = any(after.get(h) != old for h, old in before.items())
        record("click a real button (InvokePattern, no cursor)",
               clicked.get("how") == "invoke" and retitled,
               f"how={clicked.get('how')} clicked={clicked.get('clicked')!r} "
               f"retitled={retitled} {clicked.get('reason') or ''}")
    finally:
        with __import__("contextlib").suppress(Exception):
            subprocess.run(["taskkill", "/PID", str(notepad.pid), "/T", "/F"],
                           capture_output=True, timeout=30)
        time.sleep(1)
        with __import__("contextlib").suppress(Exception):
            os.unlink(path)

    failures = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS)} checks, {len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
