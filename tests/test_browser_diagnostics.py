"""Browser diagnostics, structured reflex_verify assertions, automatic failure context.

All of these run against the real Playwright browser and the bundled fixtures.
"""
import asyncio
import json
import os

from body_mcp import server


def fixture_url(name: str) -> str:
    path = os.path.join(os.path.dirname(__file__), "fixtures", name)
    return "file:///" + os.path.abspath(path).replace("\\", "/")


def test_snapshot_has_bounding_boxes_and_diagnostics():
    async def flow():
        result = await server.eyes_see_browser(fixture_url("test_page.html"))
        assert result["success"] is True
        data = result["data"]
        assert "diagnostics" in data
        diag = data["diagnostics"]
        for key in ("console_errors", "failed_requests", "http_errors", "dialogs",
                    "last_http_status"):
            assert key in diag, key
        button = next(b for b in data["buttons"] if b["text"] == "Search")
        assert isinstance(button["box"], list) and len(button["box"]) == 4
        assert button["box"][2] > 0 and button["box"][3] > 0

    asyncio.run(flow())


def test_diagnostics_capture_console_errors_failed_requests_and_dialogs():
    async def flow():
        result = await server.eyes_see_browser(fixture_url("diagnostics_page.html"),
                                               settle_ms=300)
        assert result["success"] is True
        diag = result["data"]["diagnostics"]
        assert any("console boom" in e["text"] for e in diag["console_errors"]), diag
        assert any("uncaught boom" in e["message"] for e in diag["page_errors"]), diag
        assert diag["failed_requests"] or diag["http_errors"], diag
        assert any("hello dialog" in d["message"] for d in diag["dialogs"]), diag
        assert all(d["action"] == "dismissed" for d in diag["dialogs"])

    asyncio.run(flow())


def test_structured_verify_asserts_url_title_selector_and_text():
    async def flow():
        seen = await server.eyes_see_browser(fixture_url("test_page.html"))
        url = seen["data"]["url"]
        ok = await server.reflex_verify(title_contains="Body-MCP",
                                        url_contains="test_page.html",
                                        selector="button",
                                        expected="Body-MCP Search")
        assert ok["found"] is True
        assert ok["data"]["status"] == "CONFIRMED"
        checks = {a["check"] for a in ok["data"]["assertions"]}
        assert checks == {"text_contains", "url_contains", "title_contains",
                          "element_visible"}

        changed = await server.reflex_verify(url_changed_from=url)
        assert changed["found"] is False
        assert changed["data"]["status"] == "FAILED"
        assert changed["data"]["assertions"][0]["check"] == "url_changed_from"

    asyncio.run(flow())


def test_structured_verify_reports_console_errors_as_a_failed_assertion():
    async def flow():
        await server.eyes_see_browser(fixture_url("diagnostics_page.html"), settle_ms=300)
        result = await server.reflex_verify(title_contains="Diagnostics",
                                            no_console_errors=True)
        assert result["found"] is False
        by_name = {a["check"]: a for a in result["data"]["assertions"]}
        assert by_name["title_contains"]["passed"] is True
        assert by_name["no_console_errors"]["passed"] is False
        assert "console error" in by_name["no_console_errors"]["evidence"]

    asyncio.run(flow())


def test_failed_tool_result_carries_failure_context_automatically():
    from mcp import Client

    async def flow():
        async with Client(server.mcp) as client:
            result = await client.call_tool("body_focus", {"mode": "bogus"})
            return json.loads(result.content[0].text)

    payload = asyncio.run(flow())
    assert payload["success"] is False
    ctx = payload["data"]["failure_context"]
    assert ctx["tool"] == "body_focus"
    assert "retry_rule" in ctx
