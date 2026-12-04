"""Auto-use: one compact manifest so an agent knows WHAT the body has, and WHEN to use it.

The problem this solves: an 88-tool MCP server is invisible to an agent that
doesn't know to look. It reaches for webfetch/websearch instead. `body_capabilities`
is the one tool an agent should call FIRST; it returns a short, machine-specific
answer plus the exact tool to reach for next.

It is derived from body_status() — never a second source of truth.
"""
from __future__ import annotations

# The work loop, stated once as a tool the agent can call.
LOOP = [
    "EYES: eyes_see_browser / eyes_see_desktop / desktop_watch_read / research_video",
    "BRAIN: decide the next SINGLE action, record it with body_workflow_note",
    "HANDS: hands_* (one action) / desktop_click / desktop_click_text / desktop_type",
    "VERIFY: reflex_verify (or the tool's data.verification.status) - UNCONFIRMED is not done",
    "LEARN: body_lessons before repeating a failed attempt",
    "REPORT: body_workflow_report with the evidence chain",
]

# WHY each group exists — the "when", not the "what". These strings are also
# used in the tool docstrings so the agent sees the trigger before selecting.
WHEN = {
    "eyes": "you need to see a page or the screen BEFORE acting (a guess is a wrong action)",
    "hands": "you need to change a page or a native app - one validated action at a time",
    "verify": "after every changing action - a click that didn't navigate is not done",
    "research": "you need evidence from public sources - never claim a platform was searched when access failed",
    "memory": "you need a durable fact or a past lesson - search before re-deriving",
    "privacy": "the task involves sensitive browsing or text that must stay on this machine",
    "worker": "text or an image should be processed locally instead of by a remote provider",
    "reflex": "an action needs human approval, or you must ask a yes/no question",
}

# WHEN NOT — the half nobody writes down. A body is an execution surface, not a
# reader: reaching for it costs a screenshot, an OCR pass or a click, so using it
# where a plain file/HTTP call works is slower and less reliable, not more.
WHEN_NOT = {
    "rule": ("Ask first: can I already do this without touching a screen? If yes, "
             "the body is the wrong tool - and say so instead of making the user "
             "watch a browser move for no reason."),
    "cases": [
        ("the file is already on this machine (PDF, DOCX, XLSX, code, image): read it "
         "with your own file tools; OCR is for pixels you cannot read any other way"),
        ("a public URL only needs its text: webfetch is one call; the browser is for "
         "pages that need clicks, your own logged-in session, or a screenshot"),
        ("the work is planning, reasoning, writing code or editing project files: "
         "that is the brain's job; the body does not decide or author"),
        ("a login wall, CAPTCHA, paywall, 2FA or rate limit blocks the page: stop and "
         "return needs_user with what the human must do - never try to get around it"),
        ("the user is not at the machine: a write action needs a human to approve it, "
         "and a native click needs the target window in front"),
        ("the machine is not Windows and the task needs native app control: report "
         "that plainly instead of pretending the capability exists"),
    ],
}


def _available(status: dict) -> dict:
    """Reduce a body_status dict to machine-specific yes/no facts."""
    data = status.get("data") or {}
    browser = data.get("browser") or {}
    voice = data.get("voice_output") or {}
    ocr = data.get("desktop_ocr") or {}
    worker = (data.get("state_perception") or {}).get("local_worker") or {}
    ears = data.get("ears") or {}
    return {
        "browser": bool(browser.get("playwright_importable")),
        "current_browser_attached": (browser.get("current_browser_cdp") or {}).get(
            "attached", False),
        "image_can_be_attached": True,  # no OCR needed - proven on this machine
        "desktop_ocr": ocr.get("status") == "available",
        "native_desktop_control": _desktop_backend() != "none",
        "desktop_click_by_text": _desktop_backend() != "none" or ocr.get("status") == "available",
        "text_to_speech": bool(voice.get("available")),
        "microphone": bool(ears.get("sounddevice_importable")),
        "speech_to_text_model": bool(ears.get("whisper_model_configured")),
        "local_worker": bool(worker.get("available")),
        "vpn_control_allowed": (data.get("permissions") or {}).get("capabilities", {}).get(
            "vpn_control") == "allow",
    }


def _desktop_backend() -> str:
    """Which desktop UI layer is really present (never assume the platform)."""
    try:
        from . import uia

        return uia._backend()
    except Exception:
        return "none"


# Tool names this manifest tells the agent to call. Every one MUST be in the
# default view; otherwise the agent is told to use a tool its client cannot see.
ADVERTISED_TOOLS = {
    "body_capabilities", "body_tool_search", "body_failure_context", "body_focus",
    "body_status", "body_lessons", "body_workflow_note", "body_workflow_report",
    "reflex_ask", "reflex_verify", "memory_search", "memory_write",
    "eyes_see_browser", "eyes_see_desktop", "desktop_watch_read", "research_video",
    "hands_click", "hands_type", "hands_open", "hands_press", "hands_scroll",
    "hands_batch", "desktop_click", "desktop_click_text", "desktop_read_text",
    "desktop_type", "browser_bridge",
    "research_any", "research_source", "research_collect",
}


def build(status: dict, visible: set[str] | None = None) -> dict:
    facts = _available(status)
    usable = [name for name, ok in facts.items() if ok]
    blocked = [name for name, ok in facts.items() if not ok]

    not_in_view = sorted(ADVERTISED_TOOLS - visible) if visible is not None else []
    if "eyes_see_browser" in (visible or ADVERTISED_TOOLS):
        next_step = "eyes_see_browser(url) to look before acting"
    elif "eyes_see_desktop" in (visible or ADVERTISED_TOOLS):
        next_step = "eyes_see_desktop() to look before acting"
    else:
        next_step = ("no eye tool is in your current view - call body_focus('all') "
                     "and reconnect your client before acting")

    return {
        "success": True,
        "message": ("Body-MCP is the body, not the brain. Call the tools below; "
                    "the coding agent still makes every decision."),
        "data": {
            "identity": ("I am the body. Eyes, ears, hands, voice, memory, research and "
                         "privacy - over MCP, local-first. I never plan, write project "
                         "files or decide; that is the coding agent's job."),
            "work_loop": LOOP,
            "use_instead_of_web_tools": {
                "why": ("if I can read a page or research a source with a body tool, "
                        "I must not reach for webfetch/websearch instead"),
                "tools": [name for name in ("eyes_see_browser", "research_any",
                                            "research_source", "research_video",
                                            "research_collect")
                          if visible is None or name in visible],
            },
            "when_to_use": WHEN,
            "when_not_to_use": WHEN_NOT,
            "parallel_work": {
                "rule": ("One cursor and one keyboard exist, so plan around it: reading, "
                         "browsing and researching run while the user keeps working; a "
                         "native click or keystroke cannot. The input tools hand control "
                         "back the moment the user touches the mouse or keyboard."),
                "safe_while_the_user_works": [
                    "eyes_see_browser", "eyes_see_desktop", "desktop_read_text",
                    "desktop_read_value", "desktop_inspect", "body_windows",
                    "research_any", "research_source", "research_collect",
                    "memory_search", "memory_write", "body_status", "body_capabilities",
                ],
                "takes_the_mouse_or_keyboard": [
                    "hands_click", "hands_type", "desktop_click", "desktop_click_text",
                    "desktop_type", "legs_open_app",
                ],
            },
            "available_here": usable,
            "blocked_here": blocked,
            "callable_tools": sorted(visible) if visible is not None else sorted(ADVERTISED_TOOLS),
            "not_in_your_view": not_in_view,
            "view_note": ("This manifest only lists tools your client was shown at "
                          "connect. If a name is missing, your client fixes its tool "
                          "list and cannot call hidden tools - reconnect with a wider view."),
            "next_step": next_step,
            "verification_states": ["CONFIRMED", "UNCONFIRMED", "PARTIAL", "FAILED",
                                    "BLOCKED", "CANCELLED", "needs_user"],
            "truth_rule": ("UNCONFIRMED is not done. A click that did not navigate is "
                           "not a completed click. Say what could not be verified."),
            "note": ("This manifest is derived from body_status() - the same machine "
                     "check, never a second source of truth."),
        },
    }
