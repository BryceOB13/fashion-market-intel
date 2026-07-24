"""GOAT product-page adapter, against a page-shaped fixture.

    WHAT THE FIXTURE IS

A small hand-written document in the shape the adapter reads: a
Next.js page whose single __NEXT_DATA__ script carries
props.pageProps.productTemplate. The field names mirror the product
template the adapter was written against; the brand, product, SKU and
designer are invented, and no site configuration is included.

    WHAT IT DOES NOT PROVE

The product-template payload does not contain GOAT's separately fetched
variant buy bar. It therefore cannot prove a live ask mapping or that the
corpus contains GOAT price observations. It does prove that the page's
retail/reference metadata must not be promoted to an ask or a sale.
"""

from __future__ import annotations

import json
import pathlib
from datetime import datetime, timezone

import pytest

from fmi.capture.adapters import get_adapter

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "adapters" / "goat_product_next_data.html"
URL = "https://www.goat.com/sneakers/northfield-runner-1-slate-nf1000-001"


@pytest.fixture(scope="module")
def row():
    obs = get_adapter("GOAT").parse(
        FIXTURE.read_text(), URL, datetime(2026, 7, 24, tzinfo=timezone.utc)
    )
    return obs


def test_it_reads_the_next_data_payload(row):
    r = row.intake_row
    assert r["brand"] == "Northfield"
    assert r["item_name"] == "Northfield Runner 1 'Slate'"
    assert r["sku_style_code"] == "NF1000 001"
    assert r["materials"] == "Leather"
    assert r["colors"] == "Grey"
    assert r["category"] == "shoes"
    assert r["designer_names"] == "Avery Example"


def test_identity_is_the_url_slug_at_PRODUCT_grain(row):
    """GOAT's public page is a product, not a listing. Emitting a
    listing_id here would invent a grain the source does not have."""
    r = row.intake_row
    assert r["source_record_type"] == "product"
    assert r["product_id"] == "northfield-runner-1-slate-nf1000-001"
    assert not r.get("listing_id")


def test_product_template_prices_are_metadata_not_live_variant_asks(row):
    """The page carries summaries/reference data, not the variant buy bar."""
    assert "variant_price_endpoint_required" in row.qa_flags
    assert "reference_retail_price_observed" in row.qa_flags
    assert "legacy_summary_price_unverified" not in row.qa_flags
    assert "price_schema_drift" not in row.qa_flags
    assert "no_live_offer" not in row.qa_flags

    r = row.intake_row
    for field in ("lowest_ask", "asking_price", "sold_price", "sold_at"):
        assert r.get(field) is None, field

    metadata = json.loads(r["raw_json"])["goat_price_metadata"]
    assert metadata == {
        "lowestPriceCents": 0,
        "newLowestPriceCents": 0,
        "usedLowestPriceCents": 0,
        "specialDisplayPriceCents": 9000,
        "localizedSpecialDisplayPriceCents": {
            "currency": "USD",
            "amount": 9000,
            "amountUsdCents": 9000,
        },
        "specialType": "standard",
        "minimumOfferCents": 2500,
        "maximumOfferCents": 200000,
        "isOfferable": True,
        "sellingCount": 0,
        "usedForSaleCount": 0,
        "withDefectForSaleCount": 0,
    }


def test_no_sale_event_is_ever_fabricated(row):
    """An activity label is not a transaction. Without verified price
    and time semantics this source can never create one."""
    r = row.intake_row
    assert r.get("sold_at") is None
    assert r.get("sold_price") is None
    assert r["status"] == "unknown"


def test_the_fixture_is_synthetic_and_carries_no_site_configuration():
    text = FIXTURE.read_text()
    assert "__NEXT_DATA__" in text
    assert "SYNTHETIC FIXTURE" in text
    payload = json.loads(
        text.split('type="application/json">', 1)[1].split("</script>", 1)[0]
    )
    # Only the page props the adapter reads -- no runtime config, feature
    # flags or third-party keys ride along.
    assert "runtimeConfig" not in payload
    assert set(payload["props"]) == {"pageProps", "__N_SSP"}
    assert len(text) < 5_000
