"""Progressive disclosure: narrow tools/list to a role, keep all tools callable.

Problem: 88 tool schemas flood the agent's context and make tool selection
worse (the exact reason an agent reached for webfetch instead of the body).

Solution: BodyMCPServer.list_tools() consults this module. The default view is
CORE (20 tools: control plane, eyes, native desktop, batch, browser entry),
measured at 14.4 KB of tool JSON against 49.9 KB for all 88 (wire bytes, not
tokens). An agent widens it with body_focus("browser"|"windows-desktop"|
"research"|"all") and the server re-lists via notifications/tools/list_changed.

Why so small: the default view is paid for on EVERY turn. Research, memory,
voice, privacy, workflow, console and the browser page atoms stay registered
and discoverable through body_tool_search(), but they are not forced into the
first prompt of a user who only wants the desktop driven.

Hidden tools are NOT deleted and remain callable by name — focus is a view.
body_tool_search() deliberately searches the FULL registry, so a narrow default
can never strand a capability.
"""
from __future__ import annotations

# The default view MUST contain every tool the server's own instructions and
# capability manifest tell the agent to call. A client that filters calls by
# tools/list cannot call a hidden tool, so "callable by name" was a lie in
# OpenCode. Narrow roles are opt-in via body_focus(), not the default.
CORE = {
    # control plane: everything the handshake or body_capabilities() tells an
    # agent to call. A client that fixes tools/list at connect must see these.
    "body_capabilities", "body_status", "body_cancel", "body_focus",
    "body_tool_search", "body_failure_context", "reflex_ask", "reflex_verify",
    # eyes (the first step of the loop)
    "eyes_see_browser", "eyes_see_desktop",
    # the browser the user actually uses: CDP attach or the extension bridge
    "browser_bridge", "attach_browser", "body_open_external",
    # native desktop - the zero-install UIA/OCR path
    "desktop_inspect", "desktop_read_text", "desktop_click",
    "desktop_click_text", "desktop_type", "desktop_read_value",
    # one validated call for a whole browser sequence
    "hands_batch",
}

FOCUS = {
    "all": None,  # None = no filtering
    "core": set(),  # the default view: CORE only
    "browser": {
        "eyes_see_browser", "hands_open", "hands_click", "hands_type",
        "hands_press", "hands_scroll", "hands_batch", "hands_parallel",
        "attach_browser", "list_tabs", "select_tab", "detach_browser",
        "browser_bridge", "body_windows", "body_open_external",
        "desktop_watch_start", "desktop_watch_read", "desktop_watch_stop",
        "desktop_monitors", "privacy_session_start", "privacy_session_open",
        "privacy_session_snapshot", "privacy_session_end",
    },
    "windows-desktop": {
        "eyes_see_desktop", "desktop_inspect", "desktop_click", "desktop_type",
        "desktop_read_value", "desktop_read_text", "desktop_click_text",
        "desktop_monitors", "legs_open_app",
        "desktop_watch_start", "desktop_watch_read", "desktop_watch_stop",
        "demo_learn", "body_speak", "body_stop_speaking", "body_voice_engines",
        "ears_listen", "body_windows",
    },
    "research": {
        "research_sources", "research_source", "research_any", "research_collect",
        "research_video", "research_youtube_search", "reflex_interview",
        "eyes_see_browser", "memory_search", "memory_write", "memory_note",
        "body_local_worker", "body_local_models", "body_local_worker",
        "body_privacy_preflight", "privacy_session_start", "privacy_session_open",
        "privacy_session_snapshot", "privacy_session_end", "privacy_vpn_connect",
    },
}

_current = "core"


def set_focus(mode: str) -> dict:
    if mode not in FOCUS:
        return {"ok": False,
                "reason": f"unknown focus {mode!r}; choose from {', '.join(FOCUS)}"}
    global _current
    before = _current
    _current = mode
    allow = FOCUS[mode]
    visible = None if allow is None else len(CORE | allow)
    return {"ok": True, "focus": mode, "previous": before,
            "visible": visible,
            "note": ("fewer tools are listed to the client; hidden tools remain "
                     "callable by name. Use body_focus('all') to restore.")}


def current() -> str:
    return _current


def visible_tools(names) -> list:
    """Filter an iterable of tool names for the current focus."""
    allow = FOCUS[_current]
    if allow is None:
        return list(names)
    keep = CORE | allow
    return [name for name in names if name in keep]


def reveal_modes(name: str) -> list[str]:
    """Which focus modes show a tool. 'core' is the default view; hidden tools
    need one of these (plus a client reconnect if the client pinned tools/list)."""
    if name in CORE:
        return ["core"]
    modes = [mode for mode in ("browser", "windows-desktop", "research")
             if name in (FOCUS.get(mode) or set())]
    modes.append("all")
    return modes


def search_tools(tools, query: str, k: int = 5) -> list[dict]:
    """Relevance-ranked tool discovery from names + descriptions (no external API).

    Idea from Anthropic's Tool Search (proprietary beta API); reimplemented here
    with the standard library so it stays local and free. `tools` is the list of
    MCP tool objects from list_tools().
    """
    words = [w for w in query.lower().replace("_", " ").split() if len(w) > 2]
    if not words:
        return []
    scored = []
    for tool in tools:
        name = (tool.name or "").lower()
        description = (tool.description or "").lower()
        hits = sum(1 for w in words if w in name or w in description)
        if hits:
            scored.append((hits, name, (tool.description or "").strip()[:160]))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [{"tool": name, "hits": hits, "why": why} for hits, name, why in scored[:k]]
