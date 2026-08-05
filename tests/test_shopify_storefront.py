"""Shopify brand-direct storefront adapter, tested on synthetic payloads.

The two fixtures under tests/fixtures/shopify_storefront/ are
hand-written documents in the public `/products.json` shape, for two
invented brands (one quoting USD, one GBP). They are synthetic on
purpose -- no third-party catalogue is redistributed here -- but every
product in them reproduces a behaviour that was first observed on live
storefronts, because brands do not agree with each other:
`compare_at_price` was measured meaning several different things across
shops, and each of those meanings has a product here.

The assertions that matter most are the refusals. One shop convention
ships compare_at "0.00" and another ships compare_at == price; both are
"not marked down" written two different ways, and a parser that reads
either as an original price fabricates a discount across a whole brand.
A compare_at BELOW the price is not an original price at all. And
`/products.json` states no currency anywhere, so an unregistered host
has to be a hard refusal rather than a USD guess.
"""

from __future__ import annotations

import json
import pathlib
from datetime import datetime, timezone

import pytest

from fmi.capture.adapters.base import AdapterContractError
from fmi.capture.adapters.shopify_storefront import (
    ShopifyStorefrontAdapter,
    parse_body_html,
)
from fmi.capture.brands.live_retail import (
    LIVE_RETAIL_BRANDS,
    LiveRetailBrand,
    ProbeStatus,
    brand_for_host,
    live_brands,
    products_json_url,
)
from fmi.spec import intake_columns

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "shopify_storefront"
OBS = datetime(2026, 8, 5, 12, 0, 0, tzinfo=timezone.utc)



def _synthetic_brand(name: str, host: str, currency: str) -> LiveRetailBrand:
    return LiveRetailBrand(
        name=name, host=host, currency=currency, tier_guess="mid",
        department_focus="mens", status=ProbeStatus.LIVE,
        probe_note="synthetic test brand; not a real storefront",
    )


# slug -> brand. The invented hosts are deliberately NOT in the registry:
# the brand (and, decisively, the currency) is injected, exactly as a
# caller with a pre-resolved brand would do it.
BRAND_FIXTURES: dict[str, LiveRetailBrand] = {
    "harbor_and_pine": _synthetic_brand(
        "Harbor & Pine", "harborandpine.example", "USD"),
    "fenwick_mill": _synthetic_brand(
        "Fenwick Mill", "fenwickmill.example", "GBP"),
}
PRODUCT_COUNTS = {"harbor_and_pine": 10, "fenwick_mill": 4}


def payload(slug: str) -> str:
    return (FIXTURES / f"{slug}_products.json").read_text(encoding="utf-8")


def endpoint(slug: str) -> str:
    return f"https://{BRAND_FIXTURES[slug].host}/products.json?limit=12"


def observations_for(slug: str):
    return ShopifyStorefrontAdapter(BRAND_FIXTURES[slug]).parse_all(
        payload(slug), endpoint(slug), OBS)


def rows_for(slug: str) -> list[dict]:
    return [o.intake_row for o in observations_for(slug)]


def by_handle(slug: str, handle: str) -> tuple[dict, list[str]]:
    for observation in observations_for(slug):
        if observation.intake_row["listing_id"] == handle:
            return observation.intake_row, observation.qa_flags
    raise AssertionError(f"{slug} fixture has no product with handle {handle!r}")


def extras(row: dict) -> dict:
    return json.loads(row["raw_json"]) if row.get("raw_json") else {}


# --- fixtures are well-formed -----------------------------------------------


def test_every_fixture_is_a_products_json_shaped_payload():
    # Named rather than counted, so a deleted fixture says which one.
    for slug in BRAND_FIXTURES:
        doc = json.loads(payload(slug))
        products = doc["products"]
        assert len(products) == PRODUCT_COUNTS[slug], slug
        for product in products:
            assert product["handle"] and product["title"] and product["variants"]


def test_products_json_states_no_currency_anywhere():
    """The observation the whole currency design rests on.

    The public /products.json shape carries no currency field, and the
    fixtures mirror that shape: the currency can only come from the
    brand record, never from the payload.
    """
    for slug in BRAND_FIXTURES:
        blob = payload(slug)
        for token in ("currency", "USD", "GBP", "EUR", "DKK"):
            assert token not in blob, f"{slug} payload now mentions {token}"


# --- the intake contract ----------------------------------------------------


@pytest.mark.parametrize("slug", sorted(BRAND_FIXTURES))
def test_rows_match_the_intake_contract(slug):
    rows = rows_for(slug)
    assert len(rows) == PRODUCT_COUNTS[slug]
    for row in rows:
        assert set(row) == set(intake_columns())
        # Retail is not resale. No sale fact can come out of a storefront.
        assert row["sold_at"] is None
        assert row["sold_at_raw"] is None
        assert row["sold_price"] is None
        assert row["asking_price"] is not None
        assert row["source"] == "Shopify brand storefront"
        assert row["source_record_type"] == "product"
        assert row["capture_method"] == "http_get"


@pytest.mark.parametrize("slug", sorted(BRAND_FIXTURES))
def test_currency_comes_from_the_registry_not_the_payload(slug):
    brand = BRAND_FIXTURES[slug]
    for row in rows_for(slug):
        assert row["currency"] == brand.currency


def test_gbp_brands_are_not_read_as_dollars():
    """One shop quotes GBP, the other USD.

    Two currencies, identical payload shape. This is the failure mode
    the registry exists to prevent.
    """
    assert rows_for("fenwick_mill")[0]["currency"] == "GBP"
    assert rows_for("harbor_and_pine")[0]["currency"] == "USD"


@pytest.mark.parametrize("slug", sorted(BRAND_FIXTURES))
def test_canonical_url_is_built_from_the_handle(slug):
    host = BRAND_FIXTURES[slug].host
    for row in rows_for(slug):
        assert row["final_url"] == f"https://{host}/products/{row['listing_id']}"
        # requested_url stays the endpoint we actually fetched; one fetch
        # produced twelve rows and collapsing the two would lose that.
        assert row["requested_url"] == endpoint(slug)


# --- brand identity ---------------------------------------------------------


def test_brand_is_the_registry_name_never_the_vendor_field():
    """A brand's own products can name their mills in `vendor`.

    On live storefronts `vendor` was observed carrying mill and maker
    names rather than the brand; the fixture reproduces that with five
    distinct vendor values. Keying brand off vendor would shatter one
    brand into five.
    """
    vendors = set()
    for row in rows_for("harbor_and_pine"):
        assert row["brand"] == "Harbor & Pine"
        assert row["brand_raw"] == "Harbor & Pine"
        vendors.add(extras(row)["vendor_raw"])
    assert "Mill A" in vendors
    assert len(vendors) > 1
    # The mill name is kept, because it is a manufacturing signal.
    assert "Outfitter C" in vendors


def test_unknown_host_is_refused_rather_than_defaulted_to_usd():
    with pytest.raises(AdapterContractError, match="not in the live-retail registry"):
        ShopifyStorefrontAdapter().parse_all(
            payload("harbor_and_pine"),
            "https://someshop.example.com/products.json",
            OBS,
        )


# --- markdown semantics -----------------------------------------------------


def test_markdown_sets_original_price_and_leaves_the_ask_alone():
    """A marked-down pant: 85 now, 165 before."""
    row, flags = by_handle("fenwick_mill", "stripe-work-pant-brown")
    assert row["asking_price"] == "85"
    assert row["original_price"] == "165"
    assert row["currency"] == "GBP"
    assert "retail_markdown_observed" in flags
    assert extras(row)["markdown_percent"] == pytest.approx(48.48, abs=0.01)


def test_zero_compare_at_is_a_sentinel_not_an_original_price():
    """Some shops write "0.00" for "not marked down"."""
    row, flags = by_handle(
        "fenwick_mill", "penny-loafer-chocolate"
    )
    assert row["asking_price"] == "165"
    assert row["original_price"] is None
    assert "compare_at_zero_sentinel" in flags
    assert "retail_markdown_observed" not in flags
    # Discarded from the price columns, kept verbatim in extras.
    assert extras(row)["compare_at_price_raw"] == "0.00"


def test_compare_at_equal_to_price_is_not_a_markdown():
    """Some shops badge every undiscounted variant with compare_at == price."""
    row, flags = by_handle("harbor_and_pine", "poplin-shirt-clay")
    assert row["asking_price"] == "145"
    assert row["original_price"] is None
    assert "compare_at_equals_price" in flags
    assert extras(row)["compare_at_price_raw"] == "145.00"


def test_compare_at_below_price_is_refused():
    """A bomber at price 1395.00 with compare_at 315.16.

    Accepting it would report an original price a fifth of the ask.
    """
    row, flags = by_handle("fenwick_mill", "field-bomber-indigo")
    assert row["asking_price"] == "1395"
    assert row["original_price"] is None
    assert "compare_at_below_price" in flags
    assert extras(row)["compare_at_price_raw"] == "315.16"


def test_null_compare_at_leaves_original_price_unset():
    row, flags = by_handle("harbor_and_pine", "ribbed-sock-charcoal")
    assert row["asking_price"] == "35"
    assert row["original_price"] is None
    assert "retail_markdown_observed" not in flags


@pytest.mark.parametrize("slug", sorted(BRAND_FIXTURES))
def test_original_price_is_never_below_the_ask(slug):
    """The invariant, asserted over every row rather than by example."""
    for row in rows_for(slug):
        if row["original_price"] is None:
            continue
        assert float(row["original_price"]) > float(row["asking_price"])


# --- representative variant -------------------------------------------------


def test_representative_variant_is_the_cheapest_one_in_stock():
    """The ask must be a price a shopper can actually transact at."""
    doc = json.loads(payload("fenwick_mill"))
    product = next(
        p for p in doc["products"] if p["handle"] == "stripe-work-pant-brown"
    )
    in_stock = [v for v in product["variants"] if v["available"]]
    assert in_stock, "fixture assumption broken: this product has stock"
    cheapest = min(in_stock, key=lambda v: float(v["price"]))
    row, _flags = by_handle("fenwick_mill", "stripe-work-pant-brown")
    assert row["variant_id"] == str(cheapest["id"])
    assert row["size_label"] == cheapest["title"]


def test_sold_out_product_still_yields_a_row_but_is_flagged():
    """Some products ship with every variant unavailable.

    The price is still recorded -- it is the shop's stated price -- but
    the row says out loud that nothing is buyable, so a downstream
    "live ask" reader cannot mistake it for one.
    """
    row, flags = by_handle("harbor_and_pine", "suede-tassel-loafer")
    assert "no_variant_available" in flags
    assert row["status"] == "unavailable"
    assert row["asking_price"] is not None
    assert extras(row)["available_variant_count"] == 0


def test_in_stock_product_is_active():
    row, flags = by_handle("harbor_and_pine", "ribbed-sock-charcoal")
    assert row["status"] == "active"
    assert "no_variant_available" not in flags


# --- composition ------------------------------------------------------------


@pytest.mark.parametrize(
    "slug,handle,expected_materials",
    [
        (
            "harbor_and_pine",
            "ribbed-sock-charcoal",
            "82% Cotton, 17% Polyamide, 1% Elastane",
        ),
        (
            "harbor_and_pine",
            "long-sleeve-polo-oat",
            "60% Baby Alpaca, 35% Recycled Polyamide, 5% Merino Wool",
        ),
        ("harbor_and_pine", "camp-shirt-pink-rayon", "100% Rayon"),
        ("harbor_and_pine", "pleated-twill-trouser", "100% Virgin Wool"),
        ("fenwick_mill", "stripe-work-pant-brown", "100% Cotton"),
        ("fenwick_mill", "bench-shirt-ecru", "100% cotton"),
        ("harbor_and_pine", "poplin-shirt-clay", "100% cotton"),
    ],
)
def test_composition_is_extracted_from_body_html(
    slug, handle, expected_materials
):
    row, _flags = by_handle(slug, handle)
    assert row["materials"] == expected_materials


def test_composition_keeps_qualifiers_and_drops_fabric_names():
    """"Baby Alpaca" and "Merino Wool" keep their qualifier; "poplin" is not a fibre."""
    row, _flags = by_handle("harbor_and_pine", "long-sleeve-polo-oat")
    structured = extras(row)["materials_structured"]
    assert [(f["percent"], f["material"]) for f in structured] == [
        (60.0, "Baby Alpaca"),
        (35.0, "Recycled Polyamide"),
        (5.0, "Merino Wool"),
    ]
    assert extras(row)["materials_percent_total"] == 100.0

    shirt, _ = by_handle("harbor_and_pine", "poplin-shirt-clay")
    assert "poplin" not in (shirt["materials"] or "")


def test_a_restated_composition_collapses_instead_of_doubling():
    """One body states "100% cotton" twice."""
    row, flags = by_handle("harbor_and_pine", "poplin-shirt-clay")
    assert row["materials"] == "100% cotton"
    assert "composition_restated_in_body" in flags
    assert extras(row)["materials_percent_total"] == 100.0


def test_two_different_fabrics_in_one_body_both_survive():
    """One body declares shell and pocketing separately.

    100 + 100 = 200 is "two fabrics stated", not a parse error, so both
    are kept and the total is flagged rather than repaired.
    """
    row, flags = by_handle("harbor_and_pine", "yard-jacket-slub-denim")
    assert row["materials"] == "100% cotton, 100% organic cotton"
    assert "composition_total_not_100" in flags
    assert extras(row)["materials_percent_total"] == 200.0


def test_a_percent_range_is_refused_not_halved():
    """A down parka: "Down: 90-10% European duck down".

    A 90/10 down-to-feather fill must not be recorded as a garment that
    is 10% down. The shell's own "100% nylon" is unaffected.
    """
    row, flags = by_handle("harbor_and_pine", "expedition-parka-navy")
    assert row["materials"] == "100% nylon"
    assert "percent_range_refused" in flags
    refused = extras(row)["refused_percent_ranges"]
    assert any("90-10%" in span for span in refused)


def test_a_body_with_no_composition_says_so():
    row, flags = by_handle("harbor_and_pine", "apron-loafer-brown-suede")
    assert row["materials"] is None
    assert "no_composition_stated" in flags


# --- country of origin ------------------------------------------------------


@pytest.mark.parametrize(
    "slug,handle,expected_made_in",
    [
        ("harbor_and_pine", "ribbed-sock-charcoal", "Portugal"),
        ("harbor_and_pine", "long-sleeve-polo-oat", "Peru"),
        ("harbor_and_pine", "expedition-parka-navy", "Japan"),
        ("harbor_and_pine", "camp-shirt-pink-rayon", "India"),
        ("harbor_and_pine", "apron-loafer-brown-suede", "England"),
        ("harbor_and_pine", "pleated-twill-trouser", "Portugal"),
        (
            "fenwick_mill",
            "penny-loafer-chocolate",
            "Guatemala",
        ),
    ],
)
def test_made_in_is_extracted_from_body_html(slug, handle, expected_made_in):
    row, _flags = by_handle(slug, handle)
    assert extras(row)["made_in"] == expected_made_in


def test_origin_markers_beyond_plain_made_in_are_recognised():
    """"Made with care in", "Handmade in" and "handcrafted in" all count."""
    first, _ = by_handle("harbor_and_pine", "long-sleeve-polo-oat")
    assert extras(first)["made_in_claims"] == ["Made with care in Peru"]

    second, _ = by_handle("harbor_and_pine", "suede-tassel-loafer")
    assert extras(second)["made_in_claims"] == ["Handmade in Italy"]

    third, _ = by_handle(
        "fenwick_mill", "penny-loafer-chocolate"
    )
    assert extras(third)["made_in_claims"] == ["handcrafted in Guatemala"]


def test_fabric_origin_is_never_promoted_into_made_in():
    """A camp shirt: rayon woven in Japan, shirt made in India.

    Both are true, they are different facts, and folding the mill's
    country into made_in would be the same class of error as folding an
    ask into a sold price.
    """
    row, _flags = by_handle("harbor_and_pine", "camp-shirt-pink-rayon")
    payload_extras = extras(row)
    assert payload_extras["made_in"] == "India"
    assert payload_extras["fabric_origin_claims"] == ["woven in Japan"]


def test_a_city_named_before_the_country_still_resolves():
    """A body reading "Made in a family owned factory in Valdoro, Italy"."""
    row, _flags = by_handle("harbor_and_pine", "geometric-knit-charcoal")
    assert extras(row)["made_in"] == "Italy"


def test_an_origin_claim_with_no_country_is_refused_and_recorded():
    """"bench made in Calder's Westbridge factory" names no country.

    Guessing "United Kingdom" from a town name would be an invention;
    the claim is kept raw so a human can decide.
    """
    row, flags = by_handle("harbor_and_pine", "apron-loafer-brown-suede")
    unmatched = extras(row)["unmatched_origin_claims"]
    assert any("Westbridge" in claim for claim in unmatched)
    assert "origin_claim_without_known_country" in flags
    # The same body separately says "Made in England", which does resolve.
    assert extras(row)["made_in"] == "England"


def test_a_body_with_no_origin_says_so():
    row, flags = by_handle("fenwick_mill", "stripe-work-pant-brown")
    assert extras(row).get("made_in") is None
    assert "no_origin_stated" in flags


# --- marketing residue ------------------------------------------------------


def test_marketing_text_has_composition_and_origin_removed():
    row, _flags = by_handle("harbor_and_pine", "ribbed-sock-charcoal")
    marketing = extras(row)["marketing_text"]
    body = extras(row)["body_text"]
    # The claims are in the body...
    assert "82% Cotton" in body
    assert "Made in Portugal" in body
    # ...and gone from the prose the brand wrapped around them.
    assert "82%" not in marketing
    assert "Polyamide" not in marketing
    assert "Made in Portugal" not in marketing
    assert "Portugal" not in marketing
    # The actual pitch survives intact.
    assert "soft cotton-blend yarn with a marled finish" in marketing
    assert row["description"] == marketing


def test_marketing_text_is_a_residue_not_a_rewrite():
    """Cutting mid-sentence leaves seams, and that is the honest outcome.

    Size charts and shipping boilerplate are deliberately NOT stripped --
    removing them is a separate normalization decision, and doing it
    quietly here would hide it.
    """
    row, _flags = by_handle("harbor_and_pine", "pleated-twill-trouser")
    marketing = extras(row)["marketing_text"]
    assert "Virgin Wool" not in marketing.replace("Virgin wool fabric", "")
    assert "LEG OPENING" in marketing  # the size chart is still there


def test_a_body_with_no_copy_at_all_is_a_fact_not_a_failure():
    empty = parse_body_html("")
    assert empty.materials == []
    assert empty.made_in is None
    assert "body_html_empty" in empty.flags


# --- tags -------------------------------------------------------------------


def test_season_codes_are_lifted_from_tags_in_every_shape_brands_write_them():
    first, _ = by_handle("harbor_and_pine", "ribbed-sock-charcoal")
    assert extras(first)["season_codes"] == ["AW26"]
    assert extras(first)["new_arrival"] is True

    # "PF26CORE" -- a code with letters glued to its tail.
    coded, _ = by_handle("fenwick_mill", "bench-shirt-ecru")
    assert "PF26" in extras(coded)["season_codes"]

    # "plan-season-SS25" and "b_ss25_wave2" -- embedded, lowercased.
    second, _ = by_handle("harbor_and_pine", "pleated-twill-trouser")
    assert "SS25" in extras(second)["season_codes"]


def test_department_comes_from_a_product_tag_never_from_the_brand():
    """One shop tags products "MENS"; the other tags no gender at all.

    The registry's department_focus is a brand-level editorial guess and
    is exposed as such, never written into the row's department column.
    """
    tagged = rows_for("fenwick_mill")[0]
    assert tagged["department"] == "Men"

    first, _ = by_handle("harbor_and_pine", "ribbed-sock-charcoal")
    assert first["department"] is None
    assert extras(first)["brand_department_focus"] == "mens"


def test_category_comes_from_product_type():
    row, _flags = by_handle("harbor_and_pine", "ribbed-sock-charcoal")
    assert row["category"] == "Socks"
    assert extras(row)["product_type_raw"] == "Socks"


# --- timestamps -------------------------------------------------------------


def test_published_at_is_an_exact_listed_at():
    row, _flags = by_handle("harbor_and_pine", "ribbed-sock-charcoal")
    assert row["listed_at"] == row["listed_at_raw"]
    assert row["listed_at"].startswith("2026-")
    assert row["listed_at_precision"] == "exact"
    # There is no updated_at_precision column in the intake contract, so
    # the precision is stated in extras rather than invented as a key.
    assert extras(row)["updated_at_precision"] == "exact"
    assert row["updated_at"] == row["updated_at_raw"]


# --- hollow input -----------------------------------------------------------


@pytest.mark.parametrize(
    "bad,match",
    [
        ("", "empty payload"),
        ("<html><body>Just a moment...</body></html>", "did not return JSON"),
        ("[1, 2, 3]", "not an\nobject|not an object"),
        ("{}", "no products array"),
        ('{"products": []}', "no products array"),
        ('{"products": [{}]}', "hollow"),
        ('{"products": [{"handle": "x", "title": "X", "variants": []}]}', "hollow"),
        ('{"products": [{"handle": "", "title": "X", "variants": [{"price": "1"}]}]}', "hollow"),
        ('{"products": ["not-an-object"]}', "not an object"),
    ],
)
def test_hollow_payloads_raise_rather_than_emitting_empty_rows(bad, match):
    with pytest.raises(AdapterContractError, match=match):
        ShopifyStorefrontAdapter().parse_all(
            bad, "https://corridornyc.com/products.json", OBS
        )


def test_a_product_whose_variants_carry_no_price_is_refused():
    bad = json.dumps(
        {
            "products": [
                {
                    "handle": "ghost",
                    "title": "Ghost",
                    "variants": [{"id": 1, "price": None, "available": True}],
                }
            ]
        }
    )
    with pytest.raises(AdapterContractError, match="no variant carries a parseable"):
        ShopifyStorefrontAdapter().parse_all(
            bad, "https://corridornyc.com/products.json", OBS
        )


# --- parse() vs parse_all() -------------------------------------------------


def test_parse_refuses_a_catalogue_page_instead_of_dropping_rows():
    with pytest.raises(AdapterContractError, match="call parse_all"):
        ShopifyStorefrontAdapter(BRAND_FIXTURES["harbor_and_pine"]).parse(
            payload("harbor_and_pine"), endpoint("harbor_and_pine"), OBS
        )


def test_parse_handles_the_single_product_endpoint_shape():
    """/products/{handle}.json answers {"product": {...}}."""
    product = json.loads(payload("harbor_and_pine"))["products"][0]
    observation = ShopifyStorefrontAdapter(BRAND_FIXTURES["harbor_and_pine"]).parse(
        json.dumps({"product": product}),
        "https://harborandpine.example/products/ribbed-sock-charcoal.json",
        OBS,
    )
    assert observation.intake_row["brand"] == "Harbor & Pine"
    assert observation.intake_row["listing_id"] == "ribbed-sock-charcoal"
    assert set(observation.intake_row) == set(intake_columns())


# --- the registry itself ----------------------------------------------------


def test_registry_records_all_thirty_three_probed_brands_including_the_failures():
    assert len(LIVE_RETAIL_BRANDS) == 33
    live = live_brands()
    assert len(live) == 27
    dark = [b for b in LIVE_RETAIL_BRANDS if b.status is not ProbeStatus.LIVE]
    assert {b.name for b in dark} == {
        "Todd Snyder",
        "Buck Mason",
        "Satta",
        "Wythe",
        "Kardo",
        "Blluemsa",
    }


def test_every_live_brand_carries_a_measured_currency_and_a_dated_note():
    for brand in live_brands():
        assert brand.currency, f"{brand.name} has no measured currency"
        assert brand.probe_products_returned
        assert brand.median_variant_price
        assert "2026-08-05" in brand.probe_note


def test_non_responders_claim_no_currency_and_explain_themselves():
    for brand in LIVE_RETAIL_BRANDS:
        if brand.status is ProbeStatus.LIVE:
            continue
        assert brand.currency is None
        assert brand.probe_products_returned is None
        assert "2026-08-05" in brand.probe_note


def test_norse_projects_is_recorded_in_kroner():
    """The correction the registry exists for."""
    norse = next(b for b in LIVE_RETAIL_BRANDS if b.name == "Norse Projects")
    assert norse.currency == "DKK"
    assert norse.median_variant_price == 1300.0


def test_host_lookup_tolerates_the_www_prefix_and_nothing_else():
    assert brand_for_host("corridornyc.com").name == "Corridor NYC"
    assert brand_for_host("www.corridornyc.com").name == "Corridor NYC"
    assert brand_for_host("www.taylorstitch.com").name == "Taylor Stitch"
    assert brand_for_host("taylorstitch.com").name == "Taylor Stitch"
    assert brand_for_host("corridornyc.com.evil.example") is None
    assert brand_for_host("") is None


def test_products_json_url_refuses_a_limit_above_the_page_cap():
    brand = brand_for_host("corridornyc.com")
    assert products_json_url(brand, page=2) == (
        "https://corridornyc.com/products.json?limit=250&page=2"
    )
    with pytest.raises(ValueError, match="endpoint cap"):
        products_json_url(brand, limit=500)
    with pytest.raises(ValueError, match="1-based"):
        products_json_url(brand, page=0)
