"""Per-source adapter tests (Source Mappings and Source Overview sheets).

Every adapter is exercised against a small synthetic HTML fixture (no
network). The tests assert field mapping, raw-language preservation and
the workbook never-rules that SourceAdapter.finalize enforces:

- Page adapters never emit sold_at from a guess (Vestiaire, GOAT and
  friends leave sold_at NULL even on sold pages). Grailed is the one
  exception, live-calibrated: its __NEXT_DATA__ payload can carry an
  exact soldAt, verified against the live site 2026-07-23, so it emits
  sold_at only when that payload field is actually present.
- An ask is never copied into sold_price; sold_price requires an explicit
  sold status.
- Missing fields stay None, and every adapter carries an ADAPTER_VERSION.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from fmi.capture.adapters import ADAPTER_CLASSES, ADAPTERS, get_adapter
from fmi.capture.adapters.grailed import GrailedAdapter
from fmi.spec import intake_columns

OBS = datetime(2026, 7, 22, 15, 0, 0, tzinfo=timezone.utc)


def raw(row: dict) -> dict:
    return json.loads(row["raw_json"]) if row.get("raw_json") else {}


# --- contract shared by all adapters ---------------------------------------


EXPECTED_SOURCES = {
    "Grailed", "GOAT", "Depop", "Poshmark", "Vestiaire", "The RealReal",
    "Vinted", "Mercari", "Vogue Runway", "Wayback",
    "Official brand / retailer pages",
}


def test_all_adapters_have_versions_and_register():
    # Named, not counted. The previous assertion was `len(ADAPTERS) == 9`,
    # which failed the moment Vinted and Mercari were registered and said
    # only "9 != 11" -- it could not say WHICH source appeared or vanished.
    # A set difference names it, so a silently dropped adapter is caught
    # rather than merely tallied.
    assert set(ADAPTERS) == EXPECTED_SOURCES
    for cls in ADAPTER_CLASSES:
        assert cls.ADAPTER_VERSION, f"{cls.__name__} needs an ADAPTER_VERSION"
        assert cls.SOURCE in ADAPTERS


# Adapters retired per the verify-or-retire rule: they raise on parse
# rather than emit rows from assumed selectors. Retirement is a valid,
# tested state -- not an exemption from the contract.
RETIRED = {"Mercari"}


@pytest.mark.parametrize("cls", ADAPTER_CLASSES, ids=lambda c: c.SOURCE)
def test_row_matches_intake_contract(cls):
    adapter = cls()
    html = "<html><body><p>minimal</p></body></html>"
    if cls.SOURCE in RETIRED:
        with pytest.raises(Exception, match="unverified|retired"):
            adapter.parse(html, "https://example.com/x", OBS)
        return
    result = adapter.parse(html, "https://example.com/x", OBS)
    assert set(result.intake_row) == set(intake_columns())
    # Page adapters must not manufacture a sale time from a bare page.
    assert result.intake_row["sold_at"] is None


# --- Grailed ---------------------------------------------------------------


def _grailed_next_data_page(listing: dict) -> str:
    """A page shaped like the real Grailed Next.js payload structure."""
    payload = json.dumps({"props": {"pageProps": {"listing": listing}}})
    return f'<html><body><script id="__NEXT_DATA__">{payload}</script></body></html>'


# Field names and shape verified live 2026-07-23 against
# https://www.grailed.com/listings/57328985-dior-dior-mirror-jeans
GRAILED_SOLD_LISTING = {
    "id": 57328985,
    "title": "Dior Mirror Jeans",
    "createdAt": "2024-02-27T02:24:56.177Z",
    "priceUpdatedAt": "2024-03-05T13:46:19.223Z",
    "sold": True,
    "soldAt": "2024-03-09T11:27:42.320Z",
    "soldPrice": 325,
    "price": 445,
    "size": "32",
    "prettySize": "US 32 / EU 48",
    "condition": "is_gently_used",
    "department": "menswear",
    "category": "bottoms",
    "subcategory": "Jeans",
    "designerNames": "Dior",
    "seller": {"id": 1, "username": "seller123", "location": "United States"},
    "repostId": None,
    "hidden": False,
    "deleted": False,
}


def test_grailed_sold_page_has_verified_exact_sold_at():
    result = get_adapter("Grailed").parse(
        _grailed_next_data_page(GRAILED_SOLD_LISTING),
        "https://grailed.com/listings/57328985-dior-dior-mirror-jeans",
        OBS,
    )
    row = result.intake_row
    assert row["status"] == "sold"
    assert row["sold_price"] == "325"
    # Live-verified exception: the __NEXT_DATA__ payload supplies an exact
    # sold timestamp, so it is trusted here (not invented).
    assert row["sold_at"] == "2024-03-09T11:27:42.320Z"
    assert row["sold_at_precision"] == "exact"
    assert row["listed_at"] == "2024-02-27T02:24:56.177Z"
    assert row["listed_at_precision"] == "exact"
    # asking_price is not filled on a sold listing.
    assert row["asking_price"] is None
    assert row["brand"] == "Dior"
    assert row["listing_id"] == "57328985"


def test_grailed_active_page_fills_ask_not_sold():
    listing = dict(GRAILED_SOLD_LISTING)
    listing.update(
        id=94381164, title="Palace Posh Knit Navy", sold=False, soldAt=None,
        soldPrice=0, price=899, designerNames="Palace",
        createdAt="2026-06-27T02:01:01.541Z",
    )
    row = get_adapter("Grailed").parse(
        _grailed_next_data_page(listing),
        "https://grailed.com/listings/94381164-palace-palace-posh-knit-navy",
        OBS,
    ).intake_row
    assert row["status"] == "active"
    assert row["asking_price"] == "899"
    # An ask is never a sale.
    assert row["sold_price"] is None
    assert row["sold_at"] is None
    assert row["listed_at"] == "2026-06-27T02:01:01.541Z"
    assert row["listed_at_precision"] == "exact"
    assert row["brand"] == "Palace"


def test_grailed_reposted_listing_flags_id_mismatch():
    listing = dict(GRAILED_SOLD_LISTING)
    listing.update(id=99528010, sold=False, soldAt=None, repostId=94381164)
    result = get_adapter("Grailed").parse(
        _grailed_next_data_page(listing),
        "https://grailed.com/listings/94381164-palace-palace-posh-knit-navy",
        OBS,
    )
    assert "listing_id_mismatch" in result.qa_flags
    assert result.intake_row["listing_id"] == "99528010"


def test_grailed_without_next_data_falls_back_to_json_ld_and_never_sold_at():
    """When the hydration payload cannot be parsed, sold_at is never guessed."""
    html = """
    <html><body>
    <script type="application/ld+json">
    {"@type": "Product", "name": "Raf Bomber",
     "brand": {"@type": "Brand", "name": "Raf Simons"},
     "offers": {"@type": "Offer", "price": "1200", "priceCurrency": "USD"}}
    </script>
    </body></html>
    """
    result = get_adapter("Grailed").parse(
        html, "https://grailed.com/listings/12345-raf", OBS
    )
    row = result.intake_row
    assert row["status"] == "active"
    assert row["asking_price"] == "1200"
    assert row["brand"] == "Raf Simons"
    assert row["sold_at"] is None
    assert row["sold_at_precision"] == "unknown"
    assert "next_data_unavailable" in result.qa_flags


def test_grailed_discover_listing_urls_from_rendered_grid():
    # Shaped like the real designer-page grid HTML (anchors with query
    # params, duplicates, and a relative href), verified live 2026-07-23
    # against https://www.grailed.com/designers/palace.
    html = """
    <html><body>
    <a href="/listings/98902996-palace-hoodie?g_aidx=Listing_by_listing_quality_production">card</a>
    <a href="/listings/100998356-palace-hat?g_aidx=Listing_by_listing_quality_production">card</a>
    <a href="/listings/98902996-palace-hoodie?g_aidx=Listing_by_listing_quality_production">dup</a>
    <a href="/other/not-a-listing">nope</a>
    </body></html>
    """
    urls = GrailedAdapter.discover_listing_urls(html)
    assert urls == [
        "https://www.grailed.com/listings/98902996-palace-hoodie",
        "https://www.grailed.com/listings/100998356-palace-hat",
    ]


# --- Vestiaire -------------------------------------------------------------


def _vestiaire_next_data_page(product: dict) -> str:
    """A page shaped like the real Vestiaire Next.js payload structure."""
    payload = json.dumps({"props": {"pageProps": {"product": product}}})
    return f'<html><body><script id="__NEXT_DATA__">{payload}</script></body></html>'


# Field names and shape verified live 2026-07-23 against
# https://us.vestiairecollective.com/.../orange-cotton-mara-hoffman-dress-47547234.shtml
VESTIAIRE_ACTIVE = {
    "id": "47547234",
    "name": "Maxi dress",
    "price": {"currency": "USD", "cents": 8800, "formatted": "$88"},
    "regularPrice": {"currency": "USD", "cents": 13200, "formatted": "$132"},
    "sold": False,
    "reserved": False,
    "creationDate": "2024-09-20T22:15:41Z",
    "soldDate": None,
    "size": {"size": "XS", "standard": "International"},
    "brand": {"name": "Mara Hoffman"},
    "material": {"name": "Cotton"},
    "color": {"name": "Orange"},
    "condition": {"description": "Very good condition"},
    "universe": {"name": "Women"},
    "category": {"name": "Dresses", "parent": {"name": "Clothing"}},
    "subcategory": {"name": "Maxi"},
    "seller": {"country": "United States", "type": "user"},
}


def test_vestiaire_active_page_has_exact_listed_at():
    row = get_adapter("Vestiaire").parse(
        _vestiaire_next_data_page(VESTIAIRE_ACTIVE),
        "https://us.vestiairecollective.com/women-clothing/dresses/mara-hoffman/"
        "orange-cotton-mara-hoffman-dress-47547234.shtml",
        OBS,
    ).intake_row
    assert row["status"] == "active"
    assert row["asking_price"] == "88"
    assert row["original_price"] == "132"
    assert row["currency"] == "USD"
    # Live-verified: creationDate is an exact timestamp, not a date-only
    # "Online since" text.
    assert row["listed_at"] == "2024-09-20T22:15:41Z"
    assert row["listed_at_precision"] == "exact"
    assert row["brand"] == "Mara Hoffman"
    assert row["size_label"] == "XS"
    assert row["colors"] == "Orange"
    assert row["sold_at"] is None


def test_vestiaire_sold_page_has_verified_exact_sold_at():
    product = dict(VESTIAIRE_ACTIVE)
    product.update(
        id="39834051", name="Wool short vest", sold=True,
        soldDate="2024-01-17T09:28:10Z",
        price={"currency": "USD", "cents": 18889, "formatted": "$188.89"},
        creationDate="2023-12-26T16:01:46Z",
    )
    row = get_adapter("Vestiaire").parse(
        _vestiaire_next_data_page(product),
        "https://us.vestiairecollective.com/women-clothing/jackets/jean-paul-gaultier/"
        "multicolour-wool-jean-paul-gaultier-jacket-39834051.shtml",
        OBS,
    ).intake_row
    assert row["status"] == "sold"
    assert row["sold_price"] == "188.89"
    # Live-verified exception: the payload supplies an exact sold date.
    assert row["sold_at"] == "2024-01-17T09:28:10Z"
    assert row["sold_at_precision"] == "exact"
    # An ask is never a sale.
    assert row["asking_price"] is None


def test_vestiaire_without_next_data_falls_back_and_never_sold_at():
    html = """
    <html><body>
    <script type="application/ld+json">
    {"@type": "Product", "name": "Test Item",
     "brand": {"@type": "Brand", "name": "Test Brand"},
     "offers": {"@type": "Offer", "price": "420", "priceCurrency": "USD"}}
    </script>
    </body></html>
    """
    result = get_adapter("Vestiaire").parse(
        html, "https://us.vestiairecollective.com/x-99999999.shtml", OBS
    )
    row = result.intake_row
    assert row["asking_price"] == "420"
    assert row["sold_at"] is None
    assert row["sold_at_precision"] == "unknown"
    assert "next_data_unavailable" in result.qa_flags


# --- Poshmark --------------------------------------------------------------


def test_poshmark_flags_iso_trade_titles():
    html = """
    <html><body>
    <div class="listing-title">ISO Vintage Moschino Jacket</div>
    <div class="brand">Moschino</div>
    <div class="price">$0</div>
    </body></html>
    """
    result = get_adapter("Poshmark").parse(
        html, "https://poshmark.com/listing/iso-abc", OBS
    )
    assert any("iso" in flag.lower() for flag in result.qa_flags)


# --- GOAT ------------------------------------------------------------------


def _goat_next_data_page(product: dict) -> str:
    """A page shaped like the real GOAT Next.js payload structure."""
    payload = json.dumps({"props": {"pageProps": {"productTemplate": product}}})
    return f'<html><body><script id="__NEXT_DATA__">{payload}</script></body></html>'


# Field names and shape verified live 2026-07-23 against
# https://www.goat.com/sneakers/air-jordan-1-mid-bg-speckle-554725-049
GOAT_PRODUCT = {
    "id": 391411,
    "name": "Air Jordan 1 Retro Mid GS 'Speckle'",
    "nickname": "Speckle",
    "sku": "554725 049",
    "slug": "air-jordan-1-mid-bg-speckle-554725-049",
    "brandName": "Air Jordan",
    "color": "Black",
    "designer": "Peter Moore",
    "silhouette": "Air Jordan 1",
    "upperMaterial": "Leather",
    "productCategory": "shoes",
    "gender": ["youth"],
    "lowestPriceCents": 18000,
    "newLowestPriceCents": 18000,
    "usedLowestPriceCents": 12000,
}


def test_goat_product_summary_prices_are_never_treated_as_live_variant_asks():
    result = get_adapter("GOAT").parse(
        _goat_next_data_page(GOAT_PRODUCT),
        "https://goat.com/sneakers/air-jordan-1-mid-bg-speckle-554725-049",
        OBS,
    )
    row = result.intake_row
    assert row["sold_price"] is None
    assert row["sold_at"] is None
    assert row["lowest_ask"] is None
    assert row["asking_price"] is None
    assert row["status"] == "unknown"
    assert "variant_price_endpoint_required" in result.qa_flags
    assert "legacy_summary_price_unverified" in result.qa_flags
    assert '"newLowestPriceCents": 18000' in row["raw_json"]
    assert '"usedLowestPriceCents": 12000' in row["raw_json"]


def test_goat_zero_summary_prices_do_not_claim_there_is_no_live_offer():
    product = dict(GOAT_PRODUCT)
    product.update(lowestPriceCents=0, newLowestPriceCents=0, usedLowestPriceCents=0)
    result = get_adapter("GOAT").parse(
        _goat_next_data_page(product),
        "https://goat.com/sneakers/air-jordan-1-mid-bg-speckle-554725-049",
        OBS,
    )
    row = result.intake_row
    assert row["lowest_ask"] is None
    assert row["status"] == "unknown"
    assert "variant_price_endpoint_required" in result.qa_flags
    assert "no_live_offer" not in result.qa_flags


# --- The RealReal ----------------------------------------------------------


def test_therealreal_keeps_price_labels_and_status():
    html = """
    <html><body>
    <div class="designer">Chanel</div>
    <div class="product-name">Tweed Jacket</div>
    <div class="item-number">T0OZQ</div>
    <div class="current-price">$4,200</div>
    <div class="original-price">$8,000</div>
    <div class="status">SOLD</div>
    </body></html>
    """
    row = get_adapter("The RealReal").parse(
        html, "https://therealreal.com/products/x-t0ozq", OBS
    ).intake_row
    # Even when SOLD, no sale time is invented on a page.
    assert row["sold_at"] is None


# --- Vogue Runway ----------------------------------------------------------


def test_vogue_runway_is_document_with_publication_date():
    html = """
    <html><body>
    <div class="collection-house">Rick Owens</div>
    <div class="collection-season">Fall 2004 Ready-to-Wear</div>
    <div class="designer-credit">Designer: Rick Owens</div>
    <span class="byline">by Sarah Mower</span>
    <time datetime="2004-02-27">27 February 2004</time>
    <div class="review-text">A dark, romantic gothic vision.</div>
    <div class="look">Look 1: draped leather</div>
    </body></html>
    """
    result = get_adapter("Vogue Runway").parse(
        html, "https://vogue.com/fashion-shows/fall-2004-ready-to-wear/rick-owens", OBS
    )
    row = result.intake_row
    assert row["source_record_type"] == "collection_review"
    assert row["brand"] == "Rick Owens"
    assert row["collection_id_candidate"] == "rick-owens:fall-2004-ready-to-wear"
    assert row["listed_at"] == "2004-02-27"
    assert row["listed_at_precision"] == "date"
    assert "gothic" in (row["description"] or "").lower()
    assert raw(row).get("looks")
    assert row["sold_at"] is None


# --- brand pages -----------------------------------------------------------


def test_brand_page_captures_copy_and_labeled_release():
    html = """
    <html><head>
    <meta property="og:title" content="FW26 Collection">
    <meta property="og:site_name" content="Maison Test">
    </head><body>
    <div class="campaign-copy">Surrealist utilitarianism in washed leather.</div>
    Release date: 12 May 2026
    </body></html>
    """
    row = get_adapter("Official brand / retailer pages").parse(
        html, "https://maisontest.com/fw26", OBS
    ).intake_row
    assert row["item_name"] == "FW26 Collection"
    assert row["brand"] == "Maison Test"
    assert "washed leather" in (row["description"] or "")
    assert row["listed_at"] == "2026-05-12"
    assert row["listed_at_precision"] == "date"
    assert row["sold_price"] is None


def test_brand_page_unlabeled_date_stays_null():
    html = """
    <html><head><meta property="og:title" content="Lookbook"></head>
    <body><div class="campaign-copy">No dates here.</div></body></html>
    """
    row = get_adapter("Official brand / retailer pages").parse(
        html, "https://maisontest.com/lookbook", OBS
    ).intake_row
    assert row["listed_at"] is None


# --- Wayback ---------------------------------------------------------------


def test_wayback_snapshot_time_is_archive_time_not_publication():
    html = "<html><body><p>Archived Rick Owens page</p></body></html>"
    result = get_adapter("Wayback").parse(
        html,
        "https://web.archive.org/web/20050115120000/http://rickowens.eu/collection",
        OBS,
    )
    row = result.intake_row
    assert row["source_record_type"] == "archive_snapshot"
    assert row["requested_url"] == "http://rickowens.eu/collection"
    assert raw(row)["capture_time"].startswith("2005-01-15")
    # Archive time is never treated as publication or transaction time.
    assert "archive_time_not_publication_time" in result.qa_flags
    assert row["listed_at"] is None
    assert row["updated_at"] is None
    assert row["sold_at"] is None


def test_wayback_unrecognized_url_flagged():
    result = get_adapter("Wayback").parse(
        "<html></html>", "https://web.archive.org/notasnapshot", OBS
    )
    assert "wayback_url_unrecognized" in result.qa_flags
