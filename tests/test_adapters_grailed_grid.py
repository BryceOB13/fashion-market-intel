"""Grailed hub-grid parser tests (throughput layer).

The fixtures below are hand-written synthetic cards that mirror the
structure of the rendered hub grid: the same element nesting, the same
class-name prefixes the parser keys on, and the same ``data-testid``
hooks. Listing ids, titles and prices are invented.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from fmi.capture.adapters.grailed_grid import (
    GRID_PARSER_VERSION,
    parse_hub_grid,
    parse_listings_count,
)
from fmi.spec import intake_columns

OBS = datetime(2026, 7, 24, 3, 0, 0, tzinfo=timezone.utc)
HUB_URL = "https://www.grailed.com/designers/palace"

# Synthetic card, no discount, single price span.
CARD_PLAIN = (
    '<div class="UserItem_root__syn UserItemForFeed_feedItem__syn">'
    '<a href="/listings/990000101-palace-example-logo-tee-grey-medium'
    '?g_aidx=Listing_by_listing_quality_production&amp;g_aqid=0000abcd" '
    'target="_blank" rel="noreferrer" class="UserItem_link__syn">'
    '<div class="UserItem_badge__syn"></div>'
    '<div class="UserItem_listingCoverPhoto__syn">'
    '<img alt="Palace EXAMPLE LOGO TEE GREY - MEDIUM" '
    'class="CoverPhoto_root__syn" src="IMG"></div>'
    '<div class="Timestamp_root__syn UserItem_timestamp__syn">'
    '<p class="Text Timestamp_timestamp__jW_bR Timestamp_date__syn">'
    "about 1 hour ago</p></div>"
    '<div class="UserItem_details__syn">'
    '<div class="UserItem_designerAndSize__syn">'
    '<p class="Text SmallTitle_smallTitle__syn UserItem_designer__syn">'
    "Palace</p>"
    '<p class="Text SmallTitle_smallTitle__syn UserItem_size__syn">m</p>'
    "</div>"
    '<span class="Text Footnote_footnote__syn UserItem_title__syn">'
    "EXAMPLE LOGO TEE GREY - MEDIUM</span></div></a>"
    '<div class="UserItem_priceAndHeart__syn">'
    '<div class="Price_root__syn Price_small__syn">'
    '<span class="Money_root__syn" data-testid="Current">$60</span></div>'
    '<button type="button" class="HeartButton_heartFollow__syn" '
    'id="fr990000101" title="Add to Favorites"><svg></svg></button>'
    "</div></div>"
)

# Synthetic card: collaboration brand, discounted price, bumped time.
CARD_DISCOUNTED = (
    '<div class="UserItem_root__syn UserItemForFeed_feedItem__syn">'
    '<a href="/listings/990000202-adidas-x-palace-example-court-cap-navy'
    '?g_aidx=Listing_by_listing_quality_production" '
    'target="_blank" rel="noreferrer" class="UserItem_link__syn">'
    '<div class="UserItem_badge__syn"></div>'
    '<div class="UserItem_listingCoverPhoto__syn">'
    '<img alt="Example court cap" class="CoverPhoto_root__syn" '
    'src="IMG"></div>'
    '<div class="Timestamp_root__syn UserItem_timestamp__syn">'
    '<p class="Text Timestamp_timestamp__jW_bR Timestamp_date__syn">'
    "about 7 hours ago</p>"
    '<p class="Text Timestamp_timestamp__jW_bR Timestamp_date__syn">'
    '(<span class="Timestamp_bumped__syn">21 days</span>)</p></div>'
    '<div class="UserItem_details__syn">'
    '<div class="UserItem_designerAndSize__syn">'
    '<p class="Text SmallTitle_smallTitle__syn UserItem_designer__syn">'
    "Adidas × Palace</p>"
    '<p class="Text SmallTitle_smallTitle__syn UserItem_size__syn">os</p>'
    "</div>"
    '<span class="Text Footnote_footnote__syn UserItem_title__syn">'
    "Example court cap navy</span></div></a>"
    '<div class="UserItem_priceAndHeart__syn">'
    '<div class="Price_root__syn Price_small__syn">'
    '<span class="Money_root__syn Price_onSale__syn" data-testid="Current">'
    "$90</span>"
    '<span class="Money_root__syn Price_original__syn" data-testid="Original">'
    "$120</span>"
    '<span class="Price_percentOff__syn" data-testid="PercentOff">25% off</span>'
    "</div>"
    '<button type="button" class="HeartButton_heartFollow__syn" '
    'id="fr990000202" title="Add to Favorites"><svg></svg></button>'
    "</div></div>"
)

LISTINGS_COUNT_HTML = (
    '<p class="Text" data-testid="ListingsCount">8.4k Listings</p>'
)


def _page(*cards: str, extra: str = "") -> str:
    return f"<html><body>{extra}{''.join(cards)}</body></html>"


def _by_id(result, listing_id: str):
    for row in result.rows:
        if row.intake_row["listing_id"] == listing_id:
            return row
    raise AssertionError(f"listing {listing_id} not in parsed rows")


def raw(row: dict) -> dict:
    return json.loads(row["raw_json"]) if row.get("raw_json") else {}


# --- throughput: many rows from one page ------------------------------------


def test_one_page_yields_every_card():
    result = parse_hub_grid(_page(CARD_PLAIN, CARD_DISCOUNTED), HUB_URL, OBS)
    assert len(result.rows) == 2
    assert {r.intake_row["listing_id"] for r in result.rows} == {
        "990000101",
        "990000202",
    }


def test_forty_cards_parse_to_forty_rows():
    """A hub page renders 40 cards per load; the parser must scale."""
    cards = []
    for i in range(40):
        cards.append(
            CARD_PLAIN.replace("990000101", str(990000101 + i)).replace(
                "example-logo", f"item-{i}"
            )
        )
    result = parse_hub_grid(_page(*cards), HUB_URL, OBS)
    assert len(result.rows) == 40
    assert len({r.intake_row["listing_id"] for r in result.rows}) == 40


def test_rows_match_the_intake_contract():
    result = parse_hub_grid(_page(CARD_PLAIN), HUB_URL, OBS)
    row = result.rows[0].intake_row
    assert set(row) == set(intake_columns())


# --- field mapping ----------------------------------------------------------


def test_plain_card_fields():
    row = _by_id(parse_hub_grid(_page(CARD_PLAIN), HUB_URL, OBS), "990000101")
    intake = row.intake_row
    assert intake["brand"] == "Palace"
    assert intake["brand_raw"] == "Palace"
    assert intake["item_name"] == "EXAMPLE LOGO TEE GREY - MEDIUM"
    assert intake["size_label"] == "m"
    assert intake["status"] == "active"
    assert intake["asking_price"] == "60"
    assert intake["currency"] == "USD"
    assert intake["original_price"] is None
    # The row points at the individual listing, not the hub page, so it
    # ingests as a listing observation.
    assert intake["final_url"] == (
        "https://www.grailed.com/listings/"
        "990000101-palace-example-logo-tee-grey-medium"
    )
    assert "hub_grid_row" in row.qa_flags


def test_discounted_card_keeps_both_prices_and_collab_brand():
    row = _by_id(parse_hub_grid(_page(CARD_DISCOUNTED), HUB_URL, OBS), "990000202")
    intake = row.intake_row
    assert intake["asking_price"] == "90"
    assert intake["original_price"] == "120"
    # Collaboration: primary brand normalized, full display retained.
    assert intake["brand"] == "Adidas"
    assert intake["brand_raw"] == "Adidas × Palace"
    assert raw(intake)["collaborators"] == ["Adidas", "Palace"]
    assert raw(intake)["collaborators_raw"] == ["Adidas", "Palace"]
    assert raw(intake)["percent_off_raw"] == "25% off"


def test_grid_parser_version_recorded():
    row = _by_id(parse_hub_grid(_page(CARD_PLAIN), HUB_URL, OBS), "990000101")
    assert raw(row.intake_row)["grid_parser"] == GRID_PARSER_VERSION


# --- hard rules: relative time, asks are not sales --------------------------


def test_relative_times_stay_relative_and_are_never_invented():
    row = _by_id(parse_hub_grid(_page(CARD_DISCOUNTED), HUB_URL, OBS), "990000202")
    intake = row.intake_row
    assert intake["listed_at_raw"] == "about 7 hours ago"
    assert intake["listed_at_precision"] == "relative"
    # No absolute timestamp is fabricated from relative text.
    assert intake["listed_at"] is None
    assert intake["updated_at_raw"] == "21 days"
    # The intake contract has no updated_at_precision column, so the
    # precision is recorded in raw_json instead of an invented column.
    assert raw(intake)["updated_at_precision"] == "relative"
    assert intake["updated_at"] is None


def test_grid_ask_is_never_recorded_as_a_sale():
    result = parse_hub_grid(_page(CARD_PLAIN, CARD_DISCOUNTED), HUB_URL, OBS)
    for row in result.rows:
        intake = row.intake_row
        assert intake["status"] == "active"
        assert intake["sold_price"] is None
        assert intake["sold_at"] is None


def test_sold_badge_maps_to_sold_price_without_a_sale_time():
    sold_card = CARD_PLAIN.replace(
        '<div class="UserItem_badge__syn"></div>',
        '<div class="UserItem_badge__syn">Sold</div>',
    )
    row = _by_id(parse_hub_grid(_page(sold_card), HUB_URL, OBS), "990000101")
    intake = row.intake_row
    assert intake["status"] == "sold"
    assert intake["sold_price"] == "60"
    assert intake["asking_price"] is None
    # The grid exposes no sale time, so sold_at must stay NULL.
    assert intake["sold_at"] is None
    assert intake["sold_at_precision"] == "unknown"


def test_fields_absent_from_the_grid_stay_none():
    """The grid carries no condition, seller, location or description."""
    row = _by_id(parse_hub_grid(_page(CARD_PLAIN), HUB_URL, OBS), "990000101")
    intake = row.intake_row
    for column in (
        "condition_raw",
        "condition_details",
        "seller_id",
        "seller_location_text",
        "description",
        "materials",
        "colors",
    ):
        assert intake[column] is None, f"{column} must not be guessed from a grid card"


# --- hub-level supply census ------------------------------------------------


def test_listings_count_parses_rounded_display_values():
    assert parse_listings_count(LISTINGS_COUNT_HTML) == (8400, "8.4k Listings")
    assert parse_listings_count(
        '<p data-testid="ListingsCount">1.2m Listings</p>'
    ) == (1200000, "1.2m Listings")
    assert parse_listings_count(
        '<p data-testid="ListingsCount">438 Listings</p>'
    ) == (438, "438 Listings")
    assert parse_listings_count("<p>no count here</p>") == (None, None)


def test_hub_result_carries_the_supply_census():
    result = parse_hub_grid(
        _page(CARD_PLAIN, extra=LISTINGS_COUNT_HTML), HUB_URL, OBS
    )
    assert result.listings_count == 8400
    assert result.listings_count_raw == "8.4k Listings"
    assert result.hub_url == HUB_URL


# --- robustness -------------------------------------------------------------


def test_repeat_cards_are_deduplicated_and_reported():
    result = parse_hub_grid(_page(CARD_PLAIN, CARD_PLAIN), HUB_URL, OBS)
    assert len(result.rows) == 1
    assert any("deduplicated" in flag for flag in result.qa_flags)


def test_page_with_no_cards_reports_it_instead_of_raising():
    result = parse_hub_grid("<html><body><p>nothing</p></body></html>", HUB_URL, OBS)
    assert result.rows == []
    assert "no_grid_cards_found" in result.qa_flags


def test_card_without_a_listing_href_is_skipped():
    broken = CARD_PLAIN.replace(
        'href="/listings/990000101-palace-example-logo-tee-grey-medium'
        '?g_aidx=Listing_by_listing_quality_production&amp;g_aqid=0000abcd"',
        'href="/designers/palace"',
    )
    result = parse_hub_grid(_page(broken), HUB_URL, OBS)
    assert result.rows == []


# --- hub catalog: coverage through breadth ----------------------------------


def test_hub_urls_builds_designer_category_and_crossed_hubs():
    from fmi.capture.adapters.grailed_grid import hub_urls

    urls = hub_urls(designers=["palace", "rick-owens"], categories=["denim"])
    got = {u["url"] for u in urls}
    assert "https://www.grailed.com/designers/palace" in got
    assert "https://www.grailed.com/categories/denim" in got
    # Crossed hubs narrow the cohort and multiply coverage.
    assert "https://www.grailed.com/designers/palace/denim" in got
    assert all(u["url_kind"] == "hub" for u in urls)
    # 2 designers + 1 category + (2 x 1) crossed = 5
    assert len(urls) == 5


def test_hub_urls_empty_inputs_yield_nothing():
    from fmi.capture.adapters.grailed_grid import hub_urls

    assert hub_urls() == []


# --- brand casing normalization (entity resolution) -------------------------


def test_uppercase_grid_brand_is_normalized_to_match_item_pages():
    """The grid renders PALACE; item pages render Palace. One entity, not two."""
    from fmi.capture.adapters.grailed_grid import _normalize_brand_case

    assert _normalize_brand_case("PALACE") == "Palace"
    assert _normalize_brand_case("RICK OWENS") == "Rick Owens"
    # A correctly cased label must never be damaged.
    assert _normalize_brand_case("Rick Owens") == "Rick Owens"
    assert _normalize_brand_case("visvim") == "visvim"
    # Known all-caps brand tokens stay all-caps.
    assert _normalize_brand_case("DRKSHDW") == "DRKSHDW"


def test_uppercase_card_brand_lands_normalized_in_the_row():
    card = CARD_PLAIN.replace(
        ">Palace</p>", ">PALACE</p>"
    )
    row = _by_id(parse_hub_grid(_page(card), HUB_URL, OBS), "990000101")
    intake = row.intake_row
    # Normalized for joining, verbatim retained for provenance.
    assert intake["brand"] == "Palace"
    assert intake["brand_raw"] == "PALACE"
