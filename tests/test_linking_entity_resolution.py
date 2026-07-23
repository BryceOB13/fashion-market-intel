"""Tests for fmi.linking.entity_resolution.

Covers the entity_links contract of the Unified Schema sheet: resolution
runs in tiers (exact SKU or style code, exact alias or canonical name,
fuzzy candidates), every candidate carries a controlled link_method and a
confidence, confidence strictly orders the tiers, and the row builder
requires evidence_id for every non-exact method.
"""

import pytest

from fmi.linking.entity_resolution import EntityResolver, build_link_row
from fmi.vocab.controlled_values import LinkMethod

ENTITIES = [
    {
        "entity_id": "e1",
        "canonical_name": "Maison Margiela",
        "aliases": ["Margiela", "MMM", "Maison Martin Margiela"],
        "entity_type": "brand",
    },
    {
        "entity_id": "e2",
        "canonical_name": "Rick Owens",
        "aliases": ["Rick"],
        "entity_type": "brand",
    },
    {
        "entity_id": "e3",
        "canonical_name": "Comme des Garçons",
        "aliases": ["CDG"],
        "entity_type": "brand",
    },
]

STYLE_CODES = {"S50WB0001": "e1", "RU01B1234": "e2"}


@pytest.fixture
def resolver():
    return EntityResolver(ENTITIES, style_codes=STYLE_CODES)


class TestExactKeyTier:
    def test_style_code_match_is_exact_id(self, resolver):
        candidates = resolver.resolve(sku_style_code="S50WB0001")
        assert len(candidates) == 1
        top = candidates[0]
        assert top.entity_id == "e1"
        assert top.link_method is LinkMethod.EXACT_ID
        assert top.confidence == 1.0

    def test_style_code_case_insensitive(self, resolver):
        candidates = resolver.resolve(sku_style_code="s50wb0001")
        assert candidates[0].entity_id == "e1"
        assert candidates[0].link_method is LinkMethod.EXACT_ID

    def test_unknown_style_code_yields_nothing(self, resolver):
        assert resolver.resolve(sku_style_code="NOPE123") == []


class TestAliasTier:
    def test_canonical_name_match(self, resolver):
        candidates = resolver.resolve(text="Maison Margiela")
        assert candidates[0].entity_id == "e1"
        assert candidates[0].link_method is LinkMethod.ALIAS

    def test_alias_match(self, resolver):
        candidates = resolver.resolve(text="MMM")
        assert candidates[0].entity_id == "e1"
        assert candidates[0].link_method is LinkMethod.ALIAS

    def test_case_insensitive(self, resolver):
        assert resolver.resolve(text="mArGiElA")[0].entity_id == "e1"

    def test_accent_insensitive(self, resolver):
        candidates = resolver.resolve(text="comme des garcons")
        assert candidates[0].entity_id == "e3"
        assert candidates[0].link_method is LinkMethod.ALIAS

    def test_canonical_name_outranks_alias(self, resolver):
        canonical = resolver.resolve(text="Rick Owens")[0]
        alias = resolver.resolve(text="Rick")[0]
        assert canonical.confidence > alias.confidence

    def test_no_match_yields_nothing_without_fuzzy(self, resolver):
        assert resolver.resolve(text="Rik Owens") == []


class TestFuzzyTier:
    def test_typo_matches_when_fuzzy_enabled(self, resolver):
        candidates = resolver.resolve(text="Rik Owens", fuzzy=True)
        assert candidates
        top = candidates[0]
        assert top.entity_id == "e2"
        assert top.link_method is LinkMethod.RULE

    def test_fuzzy_confidence_below_alias_tier(self, resolver):
        fuzzy = resolver.resolve(text="Rik Owens", fuzzy=True)[0]
        alias = resolver.resolve(text="Rick")[0]
        exact = resolver.resolve(sku_style_code="RU01B1234")[0]
        assert fuzzy.confidence < alias.confidence < exact.confidence

    def test_fuzzy_threshold_filters_weak_matches(self, resolver):
        assert resolver.resolve(text="zzzz qqqq", fuzzy=True) == []

    def test_limit_respected(self, resolver):
        candidates = resolver.resolve(text="Margiela", fuzzy=True, limit=1)
        assert len(candidates) == 1


class TestOrdering:
    def test_candidates_sorted_best_first(self, resolver):
        candidates = resolver.resolve(
            text="Margiela", sku_style_code="RU01B1234", fuzzy=True
        )
        confidences = [c.confidence for c in candidates]
        assert confidences == sorted(confidences, reverse=True)
        assert candidates[0].link_method is LinkMethod.EXACT_ID
        assert candidates[0].entity_id == "e2"

    def test_exact_key_wins_over_alias_for_same_entity(self, resolver):
        candidates = resolver.resolve(text="Margiela", sku_style_code="S50WB0001")
        assert len(candidates) == 1
        assert candidates[0].link_method is LinkMethod.EXACT_ID
        assert candidates[0].confidence == 1.0


class TestBuildLinkRow:
    def test_non_exact_method_requires_evidence(self, resolver):
        candidate = resolver.resolve(text="Margiela")[0]
        with pytest.raises(ValueError):
            build_link_row(candidate, "listing", "L1")

    def test_non_exact_method_with_evidence_succeeds(self, resolver):
        candidate = resolver.resolve(text="Margiela")[0]
        row = build_link_row(candidate, "listing", "L1", evidence_id="ev1")
        assert row["entity_id"] == "e1"
        assert row["link_method"] == "alias"
        assert row["evidence_id"] == "ev1"
        assert row["source_object_type"] == "listing"
        assert row["source_object_id"] == "L1"
        assert 0.0 < row["confidence"] <= 1.0
        assert row["link_id"]

    def test_fuzzy_method_requires_evidence(self, resolver):
        candidate = resolver.resolve(text="Rik Owens", fuzzy=True)[0]
        with pytest.raises(ValueError):
            build_link_row(candidate, "listing", "L1")

    def test_exact_method_may_omit_evidence(self, resolver):
        candidate = resolver.resolve(sku_style_code="S50WB0001")[0]
        row = build_link_row(candidate, "product", "P1")
        assert row["link_method"] == "exact_id"
        assert row["evidence_id"] is None

    def test_invalid_source_object_type_rejected(self, resolver):
        candidate = resolver.resolve(sku_style_code="S50WB0001")[0]
        with pytest.raises(ValueError):
            build_link_row(candidate, "not_a_type", "X1")
