"""Regressions for the bugs found by the 2026-11-22 code reviews."""
import asyncio
import os
import time

from body_mcp import bridge, reflex, server, user_browser


def test_eyes_see_browser_has_a_real_description():
    from mcp.server.mcpserver.server import MCPServer

    tools = asyncio.run(MCPServer.list_tools(server.mcp))  # full registry, not the focus view
    tool = next(t for t in tools if t.name == "eyes_see_browser")
    assert tool.description and "refs" in tool.description


def test_other_browser_tools_refuse_without_a_connection(monkeypatch):
    monkeypatch.setenv("BODY_MCP_CONFIG_DIR", os.path.join(
        os.environ.get("TEMP", "/tmp"), "body_review_guard"))
    monkeypatch.setattr(user_browser, "connected", lambda: {"connected": False})
    r = asyncio.run(server.hands_open("https://example.com"))
    assert r["status"] == "needs_user"


def test_the_refusal_offers_a_connection_free_fallback():
    """A dead end is not an answer: the agent must be told what it can still do."""
    r = user_browser.refusal()
    fallback = r["data"]["fallback"]
    assert fallback["if_the_page_is_already_on_screen"]["tool"] == "eyes_see_desktop"
    assert "paste" in fallback["if_you_already_have_the_text"]
    # The fallback must state what it loses, not just that it exists.
    assert "DOM" in fallback["if_the_page_is_already_on_screen"]["you_lose"]


def test_private_screenshot_is_refused():
    r = asyncio.run(server.eyes_see_browser(url="https://example.com",
                                            private=True, screenshot=True))
    assert r["success"] is False
    assert "not supported" in r["message"]


def test_reflex_ask_shows_the_exact_action(monkeypatch):
    seen = {}

    class Ctx:
        client_capabilities = type("C", (), {"elicitation": True})()

        async def elicit(self, message, schema):
            seen["message"] = message
            return type("R", (), {"action": "accept", "data": type("D", (), {"answer": True})()})()

    asyncio.run(reflex.ask("Open the docs?", Ctx(),
                          action={"tool": "hands_click", "capability": "consequential",
                                  "target": "Confirm transfer"}))
    assert "hands_click" in seen["message"]
    assert "Confirm transfer" in seen["message"]


def test_bridge_token_is_required():
    path = os.path.join(os.path.dirname(bridge.__file__), "bridge.py")
    with open(path, encoding="utf-8") as handle:
        assert "compare_digest" in handle.read()


def test_unverified_batch_is_not_success():
    # Guard the contract at the helper level (no browser needed).
    from body_mcp import batch

    out = batch._make_result("t", "completed", [], evidence={"last_verify": None}, start=0)
    assert out["success"] is False
    out2 = batch._make_result("t", "completed", [], evidence={"last_verify": {"status": "CONFIRMED"}}, start=0)
    assert out2["success"] is True


def test_microphone_defaults_to_consent_not_allow():
    # Recording audio must never be ambient: the shipped default is 'ask'.
    from body_mcp import permissions

    assert permissions.DEFAULT_CAPABILITIES["mic"] == "ask"


def test_approval_is_bound_to_the_full_url_and_params():
    # Approving /records?id=1 must NOT authorize /records?id=2.
    from body_mcp.approvals import approvals

    async def flow():
        spec = {"tool": "hands_click", "capability": "consequential",
                "target": "Delete", "url": "https://app.example/records?id=1"}
        await approvals.issue(dict(spec))
        assert await approvals.consume(dict(spec, url="https://app.example/records?id=2")) is False
        assert await approvals.consume(dict(spec)) is True
        # An extra param changes the effect, so it must change the binding.
        await approvals.issue(dict(spec))
        assert await approvals.consume(dict(spec, params={"n": 2})) is False
        assert await approvals.consume(dict(spec)) is True

    asyncio.run(flow())


def test_audit_redaction_masks_api_tokens_in_paths():
    from body_mcp import permissions

    out = permissions.redact_target("https://api.example/v1/sk_live_abc123def456/key")
    assert "sk_live_abc123def456" not in out
    assert "<token>" in out
    assert "eyJhbGciOiJIUzI1NiJ9" not in permissions.redact_target(
        "https://x/y/eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghij")


def test_tool_search_finds_tools_hidden_by_the_default_focus():
    # A narrow default must never strand a capability.
    from body_mcp import focus

    async def flow():
        focus.set_focus("core")
        try:
            result = await server.body_tool_search("click browser element", limit=5)
            names = {row["tool"] for row in result["data"]["results"]}
            assert "hands_click" in names, names
        finally:
            focus.set_focus("core")

    asyncio.run(flow())


def test_model_version_probes_are_time_bounded(monkeypatch):
    # body_models used to run 12 x 5s --version probes and blow the 45s stdio guard.
    from body_mcp import registry

    seen = {}

    def fake_run(args, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return type("R", (), {"stdout": "v1\n", "stderr": ""})()

    monkeypatch.setattr(registry.subprocess, "run", fake_run)
    monkeypatch.setattr(registry.shutil, "which", lambda name: "/usr/bin/fake")
    registry._version_cache.clear()
    registry._version("opencode", time.monotonic() + 10)
    assert seen["timeout"] == registry.VERSION_PROBE_TIMEOUT_S
    # An exhausted budget must skip the probe entirely.
    seen.clear()
    registry._version_cache.clear()
    assert registry._version("opencode", time.monotonic() - 1) is None
    assert "timeout" not in seen


def test_manifest_never_advertises_an_uncallable_tool():
    # Bug #2 from the Studio tester: body_capabilities named tools that the
    # client could not see. Every advertised name must be in the default view.
    from body_mcp import capabilities

    visible = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert visible >= capabilities.ADVERTISED_TOOLS, (
        sorted(capabilities.ADVERTISED_TOOLS - visible))
    data = asyncio.run(server.body_capabilities())["data"]
    assert data["not_in_your_view"] == [], data["not_in_your_view"]
    assert set(data["callable_tools"]) == visible
    assert set(data["use_instead_of_web_tools"]["tools"]) <= visible


def test_body_focus_requires_an_explicit_mode():
    # Bug #4: body_focus({group:...}) used to silently succeed and reset to all.
    async def flow():
        from mcp import Client

        async with Client(server.mcp) as client:
            result = await client.call_tool("body_focus", {"group": "windows-desktop"})
            return result.is_error or "mode" in result.content[0].text.lower()

    assert asyncio.run(flow()) is True


def test_body_status_distinguishes_registered_from_visible():
    # Bug #5: four conflicting counts. The status now states both plus the focus.
    s = asyncio.run(server.body_status())["data"]["server"]
    assert s["tools_registered"] == 88
    assert s["tools_in_your_view"] == len(asyncio.run(server.mcp.list_tools()))
    assert s["focus"] == "core"


def test_tools_with_ask_capabilities_use_authorize_not_check(monkeypatch):
    # mic and user_preferences default to "ask". permissions.check() just reports
    # the ask decision and never consumes an approval, so ears_listen, body_speak
    # and the consent tools could never run under the default profile. They must
    # call authorize() and hand back the required_action spec.
    from body_mcp import permissions

    original = permissions.load_profile

    def default_profile():
        p = original()
        p["capabilities"]["mic"] = "ask"
        p["capabilities"]["user_preferences"] = "ask"
        return p

    monkeypatch.setattr(permissions, "load_profile", default_profile)
    for call, kwargs in (
        (server.body_speak, {"text": "hello"}),
        (server.ears_listen, {"seconds": 1}),
        (server.body_consent_list, {}),
        (server.body_consent_grant, {"origin": "https://example.com", "minutes": 5}),
    ):
        result = asyncio.run(call(**kwargs))
        assert result["success"] is False, call.__name__
        assert result["data"]["permission"] == "ask", call.__name__
        assert "required_action" in result["data"], call.__name__
        assert "reflex_ask" in result["message"], call.__name__
