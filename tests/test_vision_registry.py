from __future__ import annotations

import pytest

from fmi.vision import GreatsRegistry


@pytest.fixture(scope="module")
def registry() -> GreatsRegistry:
    return GreatsRegistry.load()


def test_registry_loads_full_roster(registry):
    assert len(registry) >= 25
    names = {great.name for great in registry.all()}
    assert "Virgil Abloh" in names
    assert "Rei Kawakubo" in names
    assert "Georg Simmel" in names


def test_every_profile_is_complete_and_quotes_are_sourced(registry):
    for great in registry.all():
        assert great.core_philosophy, great.name
        assert great.frameworks, great.name
        assert great.niche_tags, great.name
        assert great.consult_when, great.name
        assert great.quotes, great.name
        for quote in great.quotes:
            assert quote["text"], great.name
            assert quote["source_url"].startswith("http"), great.name
            # Quotes stay short: attributed reference, not reproduction.
            assert len(quote["text"].split()) <= 32, (great.name, quote["text"])


def test_get_matches_case_insensitive_substring(registry):
    assert registry.get("abloh").name == "Virgil Abloh"
    assert registry.get("KAWAKUBO").name == "Rei Kawakubo"
    assert registry.get("no such person") is None
    assert registry.get("") is None


def test_find_ranks_relevant_voices(registry):
    matches = registry.find("naming and positioning a streetwear collab drop")
    assert matches, "streetwear collab query must match someone"
    names = [great.name for _, great in matches]
    assert "Virgil Abloh" in names

    luxury = registry.find("luxury pricing strategy: should we raise prices?")
    luxury_names = [great.name for _, great in luxury]
    assert any("Kapferer" in name for name in luxury_names)

    assert registry.find("") == []


def test_find_scores_descend(registry):
    matches = registry.find("archive fashion provenance anonymity", limit=10)
    scores = [score for score, _ in matches]
    assert scores == sorted(scores, reverse=True)
