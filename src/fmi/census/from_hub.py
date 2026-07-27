"""Turning a captured hub page into a census.

This is the connector that makes the lifecycle metrics reachable for a
curated marketplace. Measured 2026-07-24, none of the curated resale
sources offers an automated route to enumerate its hub pages: listing
and search pages are either not served to automated clients or are
disallowed by robots.txt.

So the census has to come from a route that is allowed: a page the
operator loaded themselves, handed over through fmi.capture.hitl, or a
capture taken under an access grant from the source. This module does not
fetch anything. It takes hub HTML that already exists and records the
census claim from it.

One hub page load is a whole cohort: the grid renders tens of listings
with their asks, so a daily panel costs one page per panel per day rather
than one page per listing. That is what makes a daily cadence realistic
by hand for a focused panel of brands, and it is the same shape a
sanctioned bulk feed would take later.

COMPLETENESS IS THE CRUX. derive_exits may only reason over censuses that
enumerated the whole panel, because a listing missing from page one of a
paginated hub was never shown to be gone. A Grailed hub renders at most
40 cards per load while its own header reports the true total, so this
module compares the two and marks the census incomplete whenever the
panel is larger than the page. That single check is what stops a
40-card sample of a 9,600-listing brand from manufacturing thousands of
fake exits, and it is why panel_key should usually be a narrow slice
(brand plus category plus a filter) small enough to fit one page.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fmi.census.panel import CensusMember, CensusResult, record_census

__all__ = ["census_from_hub_html", "panel_key_for_hub"]


def panel_key_for_hub(hub_url: str, base_url: str = "https://www.grailed.com") -> str:
    """Stable panel identity for a hub URL.

    The path plus any meaningful query string, with the scheme and host
    stripped, so the same panel is comparable across captures while a
    different filter is a different panel. Tracking parameters would make
    two captures of one panel look like two panels, so a small set of
    known-noise keys is dropped.
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit

    noise = {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "irgwc", "irclickid", "g_aidx", "g_aqid", "gclid", "fbclid",
    }
    parts = urlsplit(hub_url)
    path = (parts.path or "/").rstrip("/") or "/"
    kept = [(k, v) for k, v in parse_qsl(parts.query) if k.lower() not in noise]
    kept.sort()
    query = urlencode(kept)
    return f"{path}?{query}" if query else path


def census_from_hub_html(
    conn: Any,
    html: str,
    hub_url: str,
    observed_at: datetime,
    *,
    source: str = "Grailed",
    panel_state: str = "active",
    panel_key: str | None = None,
    capture_id: str | None = None,
    max_cards_per_page: int = 40,
) -> tuple[CensusResult, dict[str, Any]]:
    """Parse a captured hub page and record the census it represents.

    Returns (census_result, detail). detail carries the hub's own reported
    total, the number of cards actually parsed, and the completeness
    reasoning, so a caller can see why a census was or was not usable for
    exit derivation.

    Completeness rule: the census is complete only when the hub's own
    reported total is known AND is at most the number of cards parsed. An
    unknown total is treated as incomplete, because assuming a page held
    everything is exactly the assumption that invents exits.
    """
    from fmi.capture.adapters.base import dig, extract_next_data
    from fmi.capture.adapters.grailed_grid import parse_hub_grid

    if source != "Grailed":
        raise ValueError(
            "census_from_hub_html currently parses Grailed hub grids only; "
            f"got source={source!r}. Add a grid parser for that source first "
            "rather than feeding it the wrong one."
        )

    # An ITEM page is not a panel, and it is dangerously easy to mistake for
    # one. A Grailed listing page renders "Similar Listings" and "More from
    # this Seller" strips, so a grid parser happily finds dozens of cards on
    # it. Recording those as a census of a brand panel would be nonsense: the
    # membership is a recommendation set, so listings would appear and vanish
    # with the recommender rather than with the market, and every derived exit
    # would be an artifact. Detect the item-page payload and refuse.
    payload = extract_next_data(html)
    if dig(payload, "props", "pageProps", "listing") is not None:
        raise ValueError(
            "this page is an individual listing page, not a hub: its listing "
            "cards come from recommendation strips ('Similar Listings', 'More "
            "from this Seller'), which are not a panel. Recording them as a "
            "census would produce exits driven by the recommender rather than "
            "by the market. Capture a designer, category or search page instead."
        )

    result = parse_hub_grid(html, hub_url, observed_at)
    key = panel_key or panel_key_for_hub(hub_url)

    members: list[CensusMember] = []
    for position, row in enumerate(result.rows):
        intake = row.intake_row
        listing_id = intake.get("listing_id")
        if not listing_id:
            continue
        members.append(
            CensusMember(
                listing_id=str(listing_id),
                asking_price=intake.get("asking_price"),
                currency=intake.get("currency"),
                status=intake.get("status"),
                position=position,
            )
        )

    parsed_count = len(members)
    reported_total = result.listings_count
    notes: list[str] = []

    if reported_total is None:
        complete = False
        truncated_reason = (
            "the hub did not report its own total listing count, so this page "
            "cannot be shown to hold the whole panel"
        )
    elif reported_total > parsed_count:
        complete = False
        truncated_reason = (
            f"the panel reports {reported_total} listings but this page rendered "
            f"{parsed_count}; it is a sample, not a census"
        )
        if reported_total > max_cards_per_page:
            notes.append(
                f"panel is larger than one page ({reported_total} > "
                f"{max_cards_per_page}); narrow panel_key with a category or "
                "filter so a single load can enumerate it"
            )
    else:
        complete = True
        truncated_reason = None
        notes.append(
            f"panel total {reported_total} fits the {parsed_count} cards parsed, "
            "so absence from a later census of this panel is meaningful"
        )

    if result.qa_flags:
        notes.append("grid qa_flags: " + ", ".join(sorted(set(result.qa_flags))))

    census = record_census(
        conn,
        source,
        key,
        members,
        captured_at=observed_at,
        panel_state=panel_state,
        complete=complete,
        truncated_reason=truncated_reason,
        capture_id=capture_id,
        notes=notes,
    )

    detail = {
        "hub_url": hub_url,
        "panel_key": key,
        "reported_total": reported_total,
        "reported_total_raw": result.listings_count_raw,
        "cards_parsed": parsed_count,
        "complete": complete,
        "truncated_reason": truncated_reason,
        "usable_for_exits": complete,
        "notes": notes,
    }
    return census, detail
