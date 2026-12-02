"""Scoped, time-boxed consent grants — the convenience layer over approvals.

A scope says: 'for the next N minutes, read-type actions on this origin do not
need a fresh reflex_ask'. It NEVER covers consequential or write actions:
those always need a fresh approval (see permissions.ALWAYS_HUMAN_IN_LOOP).
Scopes are local, persisted to consents.json, expiring, and revocable.

Nothing here installs software or reaches the network. Scopes are a policy
shortcut, not a security boundary: the audit log records every grant and use.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import urllib.parse

_READ_CAPABILITIES = frozenset({
    "public_web", "private_browser", "desktop_capture",
    "memory", "model_selection", "network",
})


def _config_dir() -> str:
    override = os.environ.get("BODY_MCP_CONFIG_DIR")
    if override:
        return override
    return os.path.join(os.environ.get("USERPROFILE", os.path.expanduser("~")),
                        ".config", "body_mcp")


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


_lock = threading.RLock()
_scopes: list[dict] = []
_loaded = False


def _load() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    data = _read_json(os.path.join(_config_dir(), "consents.json"))
    if isinstance(data, dict) and isinstance(data.get("scopes"), list):
        now = time.time()
        _scopes.extend(s for s in data["scopes"]
                      if isinstance(s, dict) and s.get("origin")
                      and float(s.get("expires_at", 0)) > now)


def _save() -> None:
    path = os.path.join(_config_dir(), "consents.json")
    with contextlib.suppress(OSError):
        os.makedirs(_config_dir(), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "scopes": _scopes}, f, indent=2)


def _origin_of(target) -> str | None:
    s = str(target or "").strip()
    if "://" in s:
        try:
            return urllib.parse.urlsplit(s).netloc.lower() or None
        except ValueError:
            return None
    # allow a bare host
    if s and "/" not in s and "." in s:
        return s.lower()
    return None


def grant(origin, minutes: int = 60) -> dict:
    """Grant a read-type scope for `origin` for `minutes` (capped at 24 h)."""
    _load()
    o = _origin_of(origin)
    if not o:
        return {"ok": False, "reason": "origin could not be parsed from the target"}
    minutes = max(1, min(int(minutes), 24 * 60))
    expires = time.time() + minutes * 60
    entry = {"origin": o, "class": "read", "granted_at": time.time(),
             "expires_at": expires, "minutes": minutes}
    with _lock:
        _scopes[:] = [s for s in _scopes
                      if not (s["origin"] == o and s["class"] == "read")]
        _scopes.append(entry)
        _save()
    return {"ok": True, **entry}


def revoke(origin: str = "") -> int:
    _load()
    with _lock:
        if origin:
            o = _origin_of(origin) or str(origin).lower()
            before = len(_scopes)
            _scopes[:] = [s for s in _scopes if s["origin"] != o]
            removed = before - len(_scopes)
        else:
            removed = len(_scopes)
            _scopes[:] = []
        _save()
    return removed


def active() -> list[dict]:
    _load()
    now = time.time()
    with _lock:
        live = [dict(s) for s in _scopes if float(s.get("expires_at", 0)) > now]
        if len(live) != len(_scopes):
            _scopes[:] = [s for s in _scopes if float(s.get("expires_at", 0)) > now]
            _save()
        return live


def has_scope(target, capability: str) -> bool:
    """True iff a non-expired read scope covers (origin, capability)."""
    if capability not in _READ_CAPABILITIES:
        return False
    origin = _origin_of(target)
    if not origin:
        return False
    now = time.time()
    with _lock:
        return any(s["origin"] == origin
                   and s["class"] == "read"
                   and float(s.get("expires_at", 0)) > now
                   for s in _scopes)


def reset_for_tests() -> None:
    global _loaded
    with _lock:
        _scopes[:] = []
        _loaded = False
    with contextlib.suppress(OSError):
        os.remove(os.path.join(_config_dir(), "consents.json"))
