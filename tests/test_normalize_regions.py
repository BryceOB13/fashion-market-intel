"""Tests for fmi.normalize.regions.

Covers resale_listings.region and country_code from the Unified Schema
sheet: coarse region plus ISO 3166-1 alpha-2 country only. City detail may
inform the country but is dropped from the normalized output by design
(Source Mappings sheet: geocode only to the permitted coarse region).
"""

import dataclasses

import pytest

from fmi.normalize.regions import (
    REGION_EU,
    REGION_UNKNOWN,
    RegionResult,
    normalize_region,
    region_for_country,
)


class TestNormalizeRegion:
    @pytest.mark.parametrize(
        "location, region, country",
        [
            ("Brooklyn, NY", "US", "US"),
            ("Los Angeles, California", "US", "US"),
            ("Paris, France", "EU", "FR"),
            ("Milano, Italia", "EU", "IT"),
            ("London, UK", "UK", "GB"),
            ("Tokyo", "JP", "JP"),
            ("Seoul", "KR", "KR"),
            ("Toronto, ON", "CA", "CA"),
            ("Sydney, Australia", "AU", "AU"),
            ("Berlin", "EU", "DE"),
            ("Dubai", "middle_east_africa", "AE"),
            ("Mexico City", "other_americas", "MX"),
            ("Zurich", "other_europe", "CH"),
            ("Singapore", "other_asia_pacific", "SG"),
        ],
    )
    def test_city_and_country_text(self, location, region, country):
        result = normalize_region(location)
        assert result.region == region
        assert result.country_code == country

    def test_free_form_text_scanned_for_country(self):
        result = normalize_region("shipped from japan")
        assert result.region == "JP"
        assert result.country_code == "JP"

    def test_accent_folding(self):
        result = normalize_region("São Paulo")
        assert result.country_code == "BR"
        assert result.region == "other_americas"

    def test_bare_europe_maps_to_eu_without_country(self):
        result = normalize_region("Europe")
        assert result.region == REGION_EU
        assert result.country_code is None

    @pytest.mark.parametrize("location", [None, "", "  ", "somewhere unknown"])
    def test_unrecognized_stays_unknown(self, location):
        result = normalize_region(location)
        assert result.region == REGION_UNKNOWN
        assert result.country_code is None

    def test_raw_location_preserved_verbatim(self):
        result = normalize_region(" Brooklyn, NY ")
        assert result.location_raw == " Brooklyn, NY "


class TestCityDetailDropped:
    def test_result_carries_nothing_finer_than_region_and_country(self):
        fields = {f.name for f in dataclasses.fields(RegionResult)}
        assert fields == {"region", "country_code", "location_raw"}

    def test_two_cities_in_one_country_normalize_identically(self):
        nyc = normalize_region("New York")
        la = normalize_region("Los Angeles")
        assert (nyc.region, nyc.country_code) == (la.region, la.country_code)


class TestRegionForCountry:
    @pytest.mark.parametrize(
        "code, region",
        [
            ("US", "US"),
            ("CA", "CA"),
            ("GB", "UK"),
            ("JP", "JP"),
            ("KR", "KR"),
            ("AU", "AU"),
            ("DE", "EU"),
            ("FR", "EU"),
            ("CH", "other_europe"),
            ("BR", "other_americas"),
            ("CN", "other_asia_pacific"),
            ("ZA", "middle_east_africa"),
            (None, REGION_UNKNOWN),
            ("ZZ", REGION_UNKNOWN),
        ],
    )
    def test_country_to_region(self, code, region):
        assert region_for_country(code) == region
