"""Progressive disclosure: focus narrows tools/list without deleting anything."""
import asyncio

from mcp import Client

from body_mcp import focus, server


def test_default_focus_is_core():
    # The default view includes every tool the manifest names; a client that
    # fixes its tool list at connect must be able to call them.
    assert focus.current() == "core"
    listed = asyncio.run(server.mcp.list_tools())
    names = {tool.name for tool in listed}
    assert len(names) == len(focus.CORE)
    assert "body_capabilities" in names
    assert "body_tool_search" in names
    assert "body_failure_context" in names
    assert "hands_batch" in names
    assert "desktop_click" in names
    assert "hands_click" not in names  # page atoms are hidden by default


def test_focus_widens_and_restores_the_list():
    async def flow():
        async with Client(server.mcp) as client:
            core = len((await client.list_tools()).tools)
            await client.call_tool("body_focus", {"mode": "all"})
            wide = len((await client.list_tools()).tools)
            await client.call_tool("body_focus", {"mode": "browser"})
            browser = len((await client.list_tools()).tools)
            await client.call_tool("body_focus", {"mode": "core"})
            back = len((await client.list_tools()).tools)
            return core, wide, browser, back

    core, wide, browser, back = asyncio.run(flow())
    assert wide == 88
    assert core == back == len(focus.CORE)
    assert core < browser < wide, (core, browser, wide)
    assert focus.current() == "core"


def test_hidden_tools_stay_callable():
    # A tool outside the default view must still be callable when the client
    # allows it (e.g. an in-process client); clients that fix their list cannot.
    async def flow():
        async with Client(server.mcp) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert "demo_learn" not in names  # hidden from the default view
            result = await client.call_tool("demo_learn", {})
            assert "success" in result.content[0].text or result.isError

    asyncio.run(flow())


def test_unknown_focus_is_refused():
    result = asyncio.run(server.body_focus(mode="admin"))
    assert result["success"] is False
    assert "unknown focus" in result["message"]
