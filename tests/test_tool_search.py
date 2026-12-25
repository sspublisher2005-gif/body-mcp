"""Local tool discovery: the Tool Search idea, reimplemented without a proprietary API."""
import asyncio

from body_mcp import server


def test_search_finds_a_tool_from_a_paraphrase():
    r = asyncio.run(server.body_tool_search("verify a click changed the page"))
    assert r["success"] is True
    names = [x["tool"] for x in r["data"]["results"]]
    assert "reflex_verify" in names or "hands_batch" in names, names
    assert all("why" in x for x in r["data"]["results"])


def test_search_respects_the_limit_and_is_bounded():
    r = asyncio.run(server.body_tool_search("browser", limit=3))
    assert len(r["data"]["results"]) <= 3


def test_no_match_falls_back_to_capabilities():
    r = asyncio.run(server.body_tool_search("zzzznotarealtool"))
    assert r["success"] is False
    assert "body_capabilities()" in r["message"]


def test_search_marks_hidden_tools_and_says_how_to_reveal_them():
    from body_mcp import focus

    focus.set_focus("core")
    try:
        r = asyncio.run(server.body_tool_search("youtube search", limit=5))
    finally:
        focus.set_focus("core")
    rows = {x["tool"]: x for x in r["data"]["results"]}
    assert "research_youtube_search" in rows, rows
    row = rows["research_youtube_search"]
    assert row["hidden"] is True
    assert "research" in row["reveal_with"]
    assert "reconnect" in r["data"]["note"]

    core = asyncio.run(server.body_tool_search("capabilities", limit=3))
    top = core["data"]["results"][0]
    assert top["hidden"] is False
    assert top["reveal_with"] == ["core"]
