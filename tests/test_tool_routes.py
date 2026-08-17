"""Every enum route behind the market tools actually works.

    WHAT A TOOL COUNT DOES NOT TELL YOU

Consolidating the tool surface changed what an agent SEES. It proved
nothing about what happens when a route is called: a dispatcher can
route to a function that raises, returns an error dict, or takes two
and a half minutes, and the tool list looks identical either way.

The first smoke run over the consolidated surface (2026-08-06) produced
these findings on the market server, each pinned below:

  145,000ms  market_discourse/term did a leading-wildcard LIKE over 67M
             raw comments, while the sibling entity view read a
             precomputed rollup in 13ms. An agent could trigger a
             two-and-a-half-minute stall by asking a reasonable
             question.
     37 KB   greats/find returned FULL profiles per hit -- ~9k tokens of
             context to answer "who should I read".
     33 KB   greats/list did the same for all 37 profiles.

The enum members are read FROM THE MODULE, so a value added without a
branch fails here rather than passing silently.
"""
from __future__ import annotations

import json

import pytest

from envmarks import requires_local_corpus

from fmi import mcp_server as M


def _ok(result) -> bool:
    return not (isinstance(result, dict) and "error" in result)


# ------------------------------------------------- every enum route

@pytest.mark.parametrize("mode", M._GREATS_MODES)
def test_every_greats_mode_answers(mode):
    assert _ok(M.greats(mode, query="" if mode == "list" else "Virgil Abloh"))


# ------------------------------------------------ the measured findings

@requires_local_corpus
def test_the_discourse_term_view_reads_the_rollup_not_67M_raw_comments():
    """The worst finding: 145,000ms against the sibling view's 13ms.

    A tracked entity now resolves through `mentions_comments`, the same
    precomputed table `entity` uses. What matters is the SOURCE, not the
    wall time -- timing assertions are flaky and the source is not.
    """
    out = M.market_discourse("term", "gorpcore")
    assert _ok(out)
    assert "rollup" in out["source"]
    assert out["by_year"]


@requires_local_corpus
def test_an_untracked_term_is_refused_rather_than_scanned():
    """An agent must not be able to trigger a two-minute table scan by
    asking a reasonable question. The refusal names the cost, lists the
    tracked entities, and offers the explicit opt-in."""
    out = M.market_discourse("term", "zzz-definitely-not-tracked")
    assert not _ok(out)
    assert "145" in out["why"]
    assert out["tracked_entities"]
    assert any("scan_raw=True" in opt for opt in out["options"])


def test_the_greats_index_is_an_index():
    """33KB to answer "who is in here" is about 8k tokens. The index
    carries name, era span and filterable tags; `consult` opens one."""
    out = M.greats("list")
    assert len(json.dumps(out)) < 12_000, len(json.dumps(out))
    assert set(out[0]) == {"name", "era", "niche_tags"}


def test_find_returns_summaries_and_points_at_consult():
    """`find_greats` returns as_dict() per hit -- 8.4KB each. Three hits
    was 37KB of context to answer a routing question."""
    out = M.greats("find", query="luxury pricing strategy")
    assert len(json.dumps(out)) < 8_000, len(json.dumps(out))
    assert all("consult_for_full_profile" in row for row in out)
    assert all("quotes" not in row for row in out)
