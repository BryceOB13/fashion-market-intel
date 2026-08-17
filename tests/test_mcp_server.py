from __future__ import annotations

import pytest

pytest.importorskip("fastmcp")

from fmi import mcp_server


def test_tools_are_registered():
    # FastMCP registration must expose every layer.
    import asyncio

    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {tool.name for tool in tools}
    # Consolidated 2026-08-06: twelve tools to four. The old names are
    # still importable functions -- what changed is what an agent SEES.
    # docs/MCP_TOOLS.md maps every old name to its view.
    assert names == {"market_prices", "market_language",
                     "market_discourse", "greats"}, sorted(names)
    for old in ("list_greats", "consult_great", "find_greats",
                "market_price_distribution", "market_sold_summary",
                "language_term_value", "language_term_trajectory"):
        assert hasattr(mcp_server, old), f"{old} must stay importable"


def test_list_and_consult_greats():
    roster = mcp_server.list_greats()
    assert len(roster) >= 25
    assert all({"name", "era", "frameworks"} <= set(entry) for entry in roster)

    abloh = mcp_server.consult_great("abloh")
    assert abloh["name"] == "Virgil Abloh"
    assert abloh["quotes"][0]["source_url"].startswith("http")

    missing = mcp_server.consult_great("nobody at all")
    assert "error" in missing and "available" in missing


def test_find_greats_returns_scored_profiles():
    matches = mcp_server.find_greats("luxury pricing anti-laws", limit=2)
    assert matches
    assert all("match_score" in entry for entry in matches)


def test_plain_serializes_decimals():
    from decimal import Decimal

    assert mcp_server._plain(Decimal("1.5")) == 1.5
    assert mcp_server._plain({"a": [Decimal(2)]}) == {"a": [2.0]}


def test_reddit_tools_registered_and_labeled_as_opinion_tier(tmp_path, monkeypatch):
    import duckdb

    db = tmp_path / "trends.duckdb"
    conn = duckdb.connect(str(db))
    conn.execute(
        "CREATE TABLE comments (created_at TIMESTAMP, subreddit VARCHAR, txt VARCHAR)"
    )
    conn.execute(
        "INSERT INTO comments VALUES ('2024-06-01', 'streetwear', 'love a garment dyed tee')"
    )
    conn.execute("CREATE TABLE lexicon (entity VARCHAR, pat VARCHAR, tier VARCHAR)")
    conn.execute("INSERT INTO lexicon VALUES ('garment dye', 'garment dye', 'technique')")
    conn.execute(
        """CREATE TABLE lifecycle (entity VARCHAR, tier VARCHAR, mo TIMESTAMP,
           n INT, rate DOUBLE, z DOUBLE, accel DOUBLE, n_subs INT,
           gt_mainstream DOUBLE, stage VARCHAR)"""
    )
    conn.execute(
        "INSERT INTO lifecycle VALUES ('garment dye','technique','2026-02-01',5,0.1,1.4,-1.5,3,0.2,'mainstream')"
    )
    conn.execute("CREATE TABLE breakouts (entity VARCHAR, breakout_mo TIMESTAMP)")
    conn.close()
    monkeypatch.setenv("FMI_TRENDS_DB", str(db))

    trajectory = mcp_server.reddit_term_trajectory("garment dyed", since_year=2024)
    assert trajectory["by_year"][0]["mentions"] == 1
    assert "opinion" in trajectory["tier"]

    stage = mcp_server.reddit_entity_stage("garment dye")
    assert stage["recent_months"][0]["stage"] == "mainstream"
    assert "opinion" in stage["tier"]

    missing = mcp_server.reddit_entity_stage("nonexistent thing")
    assert "tracked_entities" in missing
