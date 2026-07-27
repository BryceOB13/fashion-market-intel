"""Tests for turning a captured hub page into a census.

Two traps drive most of these tests, and both were found by running the
connector against a real stored capture rather than a fixture:

1. An individual listing page renders "Similar Listings" and "More from
   this Seller" strips, so a grid parser finds dozens of cards on it. A
   real stored Grailed item capture yielded 60. Recording those as a
   panel census would produce exits driven by the recommender rather than
   the market, so an item page must be refused outright.
2. A hub page renders at most one page of cards while reporting a much
   larger true total. Treating that sample as a complete census would let
   a 40-card page of a 9,600-listing brand manufacture thousands of fake
   exits, so completeness requires the reported total to fit the cards
   parsed.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from fmi.census import derive_exits
from fmi.census.from_hub import census_from_hub_html, panel_key_for_hub
from fmi.db.connection import connect

HUB_URL = "https://www.grailed.com/designers/palace"
OBS = datetime(2026, 7, 24, 12, 0, 0, tzinfo=timezone.utc)


def _conn():
    return connect(":memory:", apply_schema=True)


def _card(listing_id: str, brand: str, price: str, size: str = "M") -> str:
    """One grid card using the real class and testid markers.

    The parser splits cards on UserItem_root and reads UserItem_designer,
    UserItem_size and data-testid="Current", so a fixture has to use those
    exact markers or it silently parses to zero cards.
    """
    return (
        f'<div class="UserItem_root__abc">'
        f'<a href="/listings/{listing_id}-{brand.lower()}-thing">'
        f'<p class="UserItem_designer__x">{brand}</p>'
        f'<p class="UserItem_size__y">{size}</p>'
        f'<span data-testid="Current">${price}</span>'
        f"</a></div>"
    )


def _hub_html(cards: list[str], reported_total: int | None) -> str:
    total_markup = ""
    if reported_total is not None:
        total_markup = f'<div data-testid="ListingsCount">{reported_total} listings</div>'
    return f"<html><body>{total_markup}{''.join(cards)}</body></html>"


def _item_page_html() -> str:
    """An item page: has the listing payload plus recommendation cards."""
    payload = {"props": {"pageProps": {"listing": {"id": 1, "title": "A thing"}}}}
    cards = "".join(_card(str(900 + i), "Palace", "100") for i in range(6))
    return (
        '<html><body><script id="__NEXT_DATA__">'
        + json.dumps(payload)
        + f"</script>{cards}</body></html>"
    )


# --- trap 1: an item page is not a panel ---------------------------------


def test_an_item_page_is_refused_even_though_it_has_listing_cards():
    conn = _conn()
    with pytest.raises(ValueError, match="not a hub"):
        census_from_hub_html(conn, _item_page_html(), HUB_URL, OBS)


def test_refusing_an_item_page_records_no_census():
    conn = _conn()
    with pytest.raises(ValueError):
        census_from_hub_html(conn, _item_page_html(), HUB_URL, OBS)
    # Nothing was written, so a later exit derivation cannot see phantom
    # membership from a recommendation strip.
    from fmi.census.panel import ensure_census_tables

    ensure_census_tables(conn)
    assert conn.execute("SELECT count(*) FROM census_runs").fetchone()[0] == 0


# --- trap 2: a page sample is not a complete census ----------------------


def test_a_page_smaller_than_the_panel_is_incomplete():
    conn = _conn()
    cards = [_card(str(100 + i), "Palace", "200") for i in range(3)]
    _census, detail = census_from_hub_html(
        conn, _hub_html(cards, reported_total=9600), HUB_URL, OBS
    )
    assert detail["cards_parsed"] == 3
    assert detail["reported_total"] == 9600
    assert detail["complete"] is False
    assert detail["usable_for_exits"] is False
    assert "sample, not a census" in detail["truncated_reason"]
    assert any("narrow panel_key" in n for n in detail["notes"])


def test_an_unknown_total_is_treated_as_incomplete():
    """Assuming a page held everything is the assumption that invents exits."""
    conn = _conn()
    cards = [_card(str(200 + i), "Palace", "150") for i in range(3)]
    _census, detail = census_from_hub_html(
        conn, _hub_html(cards, reported_total=None), HUB_URL, OBS
    )
    assert detail["complete"] is False
    assert "did not report its own total" in detail["truncated_reason"]


def test_a_panel_that_fits_one_page_is_complete_and_usable():
    conn = _conn()
    cards = [_card(str(300 + i), "Palace", "175") for i in range(4)]
    census, detail = census_from_hub_html(
        conn, _hub_html(cards, reported_total=4), HUB_URL, OBS
    )
    assert detail["cards_parsed"] == 4
    assert detail["complete"] is True
    assert detail["usable_for_exits"] is True
    assert census.member_count == 4
    assert any("absence from a later census" in n for n in detail["notes"])


# --- the payoff: complete censuses yield real exits ----------------------


def test_two_complete_hub_censuses_produce_a_real_exit():
    conn = _conn()
    day1 = [_card("501", "Palace", "300"), _card("502", "Palace", "400")]
    day2 = [_card("501", "Palace", "280")]

    _c1, d1 = census_from_hub_html(
        conn, _hub_html(day1, reported_total=2), HUB_URL, OBS
    )
    _c2, d2 = census_from_hub_html(
        conn,
        _hub_html(day2, reported_total=1),
        HUB_URL,
        OBS.replace(day=25),
    )
    assert d1["complete"] and d2["complete"]

    exits = derive_exits(conn, "Grailed", panel_key_for_hub(HUB_URL), as_of=OBS.replace(day=26))
    assert [e.listing_id for e in exits] == ["502"]
    # Still not a sale: nothing corroborated it.
    assert exits[0].confirmed_sold is False
    assert exits[0].exit_reason == "unknown_exit"


def test_incomplete_censuses_yield_no_exits_even_when_listings_vanish():
    conn = _conn()
    day1 = [_card("601", "Palace", "300"), _card("602", "Palace", "400")]
    day2 = [_card("601", "Palace", "300")]
    # Both pages are samples of a much larger panel.
    census_from_hub_html(conn, _hub_html(day1, reported_total=9600), HUB_URL, OBS)
    census_from_hub_html(
        conn, _hub_html(day2, reported_total=9600), HUB_URL, OBS.replace(day=25)
    )
    assert derive_exits(conn, "Grailed", panel_key_for_hub(HUB_URL), as_of=OBS.replace(day=26)) == []


# --- panel identity -------------------------------------------------------


def test_tracking_parameters_do_not_split_one_panel_into_many():
    noisy = (
        "https://www.grailed.com/designers/palace"
        "?g_aidx=Listing_production&g_aqid=abc123&utm_source=impact"
    )
    assert panel_key_for_hub(noisy) == panel_key_for_hub(HUB_URL)


def test_a_real_filter_is_a_different_panel():
    filtered = "https://www.grailed.com/designers/palace?sold=true"
    assert panel_key_for_hub(filtered) != panel_key_for_hub(HUB_URL)


def test_trailing_slash_is_the_same_panel():
    assert panel_key_for_hub(HUB_URL + "/") == panel_key_for_hub(HUB_URL)


def test_a_non_grailed_source_is_refused_rather_than_mis_parsed():
    conn = _conn()
    with pytest.raises(ValueError, match="Grailed hub grids only"):
        census_from_hub_html(
            conn, _hub_html([], reported_total=0), HUB_URL, OBS, source="Poshmark"
        )
