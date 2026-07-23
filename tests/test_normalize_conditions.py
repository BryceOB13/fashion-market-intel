"""Tests for fmi.normalize.conditions.

Covers resale_listings.condition_norm from the Unified Schema sheet and the
Source Mappings sheet instruction to map source condition labels to the
canonical scale without discarding the source value. The mapping is
versioned and per source; unmapped labels stay unknown.
"""

import pytest

from fmi.normalize.conditions import CONDITION_MAPPING_VERSION, normalize_condition
from fmi.vocab.controlled_values import ConditionNorm


class TestPerSourceMappings:
    @pytest.mark.parametrize(
        "raw, source, expected",
        [
            ("New/Never Worn", "Grailed", ConditionNorm.NEW),
            ("Gently Used", "Grailed", ConditionNorm.EXCELLENT),
            ("Used", "Grailed", ConditionNorm.GOOD),
            ("Very Worn", "Grailed", ConditionNorm.FAIR),
            ("Never worn, with tag", "Vestiaire", ConditionNorm.NEW_WITH_TAGS),
            ("Never worn", "Vestiaire", ConditionNorm.NEW),
            ("Very good condition", "Vestiaire", ConditionNorm.EXCELLENT),
            ("NWT", "Poshmark", ConditionNorm.NEW_WITH_TAGS),
            ("NWOT", "Poshmark", ConditionNorm.NEW),
            ("Like New", "Poshmark", ConditionNorm.LIKE_NEW),
            ("EUC", "Poshmark", ConditionNorm.EXCELLENT),
            ("GUC", "Poshmark", ConditionNorm.GOOD),
            ("Brand New", "Depop", ConditionNorm.NEW),
            ("Used - Excellent", "Depop", ConditionNorm.EXCELLENT),
            ("Used - Fair", "Depop", ConditionNorm.FAIR),
            ("New with defects", "GOAT", ConditionNorm.GOOD),
            ("Brand New", "GOAT", ConditionNorm.NEW),
            ("Pristine", "The RealReal", ConditionNorm.LIKE_NEW),
            ("Very Good", "The RealReal", ConditionNorm.GOOD),
            ("Fair", "The RealReal", ConditionNorm.FAIR),
        ],
    )
    def test_source_labels(self, raw, source, expected):
        result = normalize_condition(raw, source)
        assert result.condition_norm is expected

    @pytest.mark.parametrize(
        "source",
        ["The RealReal", "therealreal", "therealreal.com", "TheRealReal"],
    )
    def test_source_name_variants_share_one_table(self, source):
        result = normalize_condition("Pristine", source)
        assert result.condition_norm is ConditionNorm.LIKE_NEW

    def test_source_specific_label_needs_the_source(self):
        with_source = normalize_condition("Gently Used", "Grailed")
        without_source = normalize_condition("Gently Used", None)
        assert with_source.condition_norm is ConditionNorm.EXCELLENT
        assert without_source.condition_norm is ConditionNorm.UNKNOWN


class TestGenericFallback:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("deadstock", ConditionNorm.NEW),
            ("BNWT", ConditionNorm.NEW_WITH_TAGS),
            ("mint", ConditionNorm.LIKE_NEW),
            ("poor", ConditionNorm.POOR),
            ("damaged", ConditionNorm.POOR),
        ],
    )
    def test_generic_labels_without_source(self, raw, expected):
        assert normalize_condition(raw).condition_norm is expected

    def test_generic_fallback_when_source_table_misses(self):
        result = normalize_condition("deadstock", "Grailed")
        assert result.condition_norm is ConditionNorm.NEW


class TestUnknownAndPreservation:
    @pytest.mark.parametrize(
        "raw, source",
        [
            ("weird label", "Grailed"),
            ("weird label", None),
            (None, None),
            ("", "Poshmark"),
            ("   ", None),
        ],
    )
    def test_unmapped_stays_unknown(self, raw, source):
        result = normalize_condition(raw, source)
        assert result.condition_norm is ConditionNorm.UNKNOWN

    def test_raw_label_preserved_verbatim(self):
        result = normalize_condition("  New/Never Worn!! ", "Grailed")
        assert result.condition_raw == "  New/Never Worn!! "

    def test_source_preserved(self):
        result = normalize_condition("NWT", "Poshmark")
        assert result.source == "Poshmark"

    def test_mapping_version_present(self):
        assert CONDITION_MAPPING_VERSION
        result = normalize_condition("NWT", "Poshmark")
        assert result.mapping_version == CONDITION_MAPPING_VERSION
