"""Tests for fmi.normalize.sizes.

Covers resale_listings.size_system and size_normalized from the Unified
Schema sheet: the mapping is versioned, the raw label is preserved beside
the normalized form, and labels the mapping cannot support stay unknown
rather than being guessed.
"""

import pytest

from fmi.normalize.sizes import SIZE_MAPPING_VERSION, normalize_size
from fmi.vocab.controlled_values import SizeSystem


class TestAlpha:
    @pytest.mark.parametrize(
        "label, normalized",
        [
            ("M", "M"),
            ("m", "M"),
            ("Medium", "M"),
            ("XL", "XL"),
            ("extra large", "XL"),
            ("XXS", "XXS"),
            ("2XL", "XXL"),
            ("Size L", "L"),
        ],
    )
    def test_alpha_labels(self, label, normalized):
        result = normalize_size(label)
        assert result.size_system is SizeSystem.ALPHA
        assert result.size_normalized == normalized


class TestOneSize:
    @pytest.mark.parametrize("label", ["One Size", "OS", "o/s", "free size"])
    def test_one_size_variants(self, label):
        result = normalize_size(label)
        assert result.size_system is SizeSystem.ONE_SIZE
        assert result.size_normalized == "one_size"


class TestPrefixedSystems:
    @pytest.mark.parametrize(
        "label, system, normalized",
        [
            ("US 10", SizeSystem.US, "10"),
            ("UK 8", SizeSystem.UK, "8"),
            ("EU 44", SizeSystem.EU, "44"),
            ("EUR 42", SizeSystem.EU, "42"),
            ("IT 48", SizeSystem.EU, "48"),
            ("FR 38", SizeSystem.EU, "38"),
            ("JP 3", SizeSystem.JP, "3"),
        ],
    )
    def test_prefixed_labels(self, label, system, normalized):
        result = normalize_size(label)
        assert result.size_system is system
        assert result.size_normalized == normalized

    def test_us_prefix_with_footwear_department(self):
        result = normalize_size("US 10", "Footwear")
        assert result.size_system is SizeSystem.FOOTWEAR
        assert result.size_normalized == "10"


class TestWaist:
    @pytest.mark.parametrize(
        "label, waist",
        [("32x32", "32"), ("30/32", "30"), ("W30", "30"), ("30W", "30")],
    )
    def test_waist_formats(self, label, waist):
        result = normalize_size(label)
        assert result.size_system is SizeSystem.WAIST
        assert result.size_normalized == waist

    def test_bare_number_with_bottoms_department(self):
        result = normalize_size("28", "Bottoms")
        assert result.size_system is SizeSystem.WAIST
        assert result.size_normalized == "28"


class TestFootwear:
    def test_bare_number_with_sneaker_department(self):
        result = normalize_size("9.5", "Sneakers")
        assert result.size_system is SizeSystem.FOOTWEAR
        assert result.size_normalized == "9.5"

    def test_trailing_zero_dropped(self):
        result = normalize_size("10.0", "Footwear")
        assert result.size_normalized == "10"


class TestUnknown:
    @pytest.mark.parametrize(
        "label, dept",
        [
            ("mystery", None),
            (None, None),
            ("", None),
            ("28", None),
            ("8.5", None),
            ("banana", "Footwear"),
        ],
    )
    def test_unsupported_stays_unknown(self, label, dept):
        result = normalize_size(label, dept)
        assert result.size_system is SizeSystem.UNKNOWN
        assert result.size_normalized is None

    def test_raw_label_preserved_verbatim(self):
        result = normalize_size("  Mystery Label ")
        assert result.size_label_raw == "  Mystery Label "

    def test_raw_label_preserved_on_success(self):
        result = normalize_size("MEDIUM")
        assert result.size_label_raw == "MEDIUM"
        assert result.size_normalized == "M"


class TestVersioning:
    def test_mapping_version_present_on_every_result(self):
        assert SIZE_MAPPING_VERSION
        for label in ["M", "US 10", "mystery", None]:
            assert normalize_size(label).mapping_version == SIZE_MAPPING_VERSION
