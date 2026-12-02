"""Scoped, time-boxed consent grants (read actions only; writes always ask)."""

from body_mcp import consent_scopes, permissions


def setup_function():
    consent_scopes.reset_for_tests()


def test_grant_creates_a_scope_and_has_scope_reflects_it():
    r = consent_scopes.grant("https://example.com/page", minutes=30)
    assert r["ok"] is True
    assert r["origin"] == "example.com"
    assert consent_scopes.has_scope("https://example.com/other", "public_web") is True
    # a different origin is not covered
    assert consent_scopes.has_scope("https://other.example/x", "public_web") is False


def test_scope_never_covers_consequential_or_write_actions():
    consent_scopes.grant("https://example.com", minutes=30)
    # read capabilities covered
    assert consent_scopes.has_scope("https://example.com/x", "public_web") is True
    # consequential / app_launch / desktop_control stay human-in-the-loop
    for cap in ("consequential", "app_launch", "desktop_control", "chrome_attach", "mic"):
        assert consent_scopes.has_scope("https://example.com/x", cap) is False, cap


def test_revoke_removes_one_or_all_scopes():
    consent_scopes.grant("https://a.example", minutes=10)
    consent_scopes.grant("https://b.example", minutes=10)
    assert len(consent_scopes.active()) == 2
    assert consent_scopes.revoke("https://a.example") == 1
    assert len(consent_scopes.active()) == 1
    assert consent_scopes.revoke() == 1
    assert consent_scopes.active() == []


def test_permissions_check_returns_scope_for_reads():
    # A cautious profile sets public_web to 'ask'; a scope then waives it.
    original = permissions.load_profile

    def patched():
        p = original()
        p["capabilities"]["public_web"] = "ask"
        return p

    permissions.load_profile = patched
    try:
        consent_scopes.grant("https://example.com", minutes=10)
        d = permissions.check("public_web", tool="eyes_see_browser",
                              target="https://example.com/x", risk="low",
                              action="see page")
        assert d.allowed is True
        assert d.decision == "scope"
    finally:
        permissions.load_profile = original


def test_permissions_check_still_asks_for_writes_even_with_a_scope():
    consent_scopes.grant("https://example.com", minutes=10)
    d = permissions.check("consequential", tool="hands_click",
                          target="https://example.com/btn", risk="high",
                          action="click")
    assert d.allowed is False
    assert d.decision in ("ask", "needs_consent")


def test_grant_rejects_unparseable_origin():
    r = consent_scopes.grant("not a url", minutes=10)
    assert r["ok"] is False
    # bare host without scheme is accepted; garbage with spaces is not
    r2 = consent_scopes.grant("has spaces and no dots", minutes=10)
    assert r2["ok"] is False


def test_scope_persists_across_reload():
    consent_scopes.grant("https://example.com", minutes=10)
    # simulate a fresh process: drop in-memory state, keep the file
    consent_scopes._loaded = False
    consent_scopes._scopes[:] = []
    consent_scopes._load()
    assert consent_scopes.has_scope("https://example.com/x", "public_web") is True
    consent_scopes.reset_for_tests()
