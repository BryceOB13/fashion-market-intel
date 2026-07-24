"""Grailed hub-grid parser: many listings from one captured page.

This is the throughput layer. The per-listing adapter
(fmi.capture.adapters.grailed) turns ONE item page into one rich row.
This module turns ONE captured hub page (a designer, category or search
results page) into 40 or more listing rows at once, which is what makes a
daily refresh cadence arithmetically possible: a hub page carries, per
card, the fields the trend metrics actually need (brand, size, title,
current ask, original ask, discount, and a relative posted/bumped time).

Calibrated 2026-07-24 against the live rendered grid of
https://www.grailed.com/designers/palace. Verified structure per card:

    div class="UserItem_root__*"
      a   class="UserItem_link__*"      href="/listings/<id>-<slug>?..."
      p   class="Timestamp_date__*"     "about 1 hour ago"
      span class="Timestamp_bumped__*"  "21 days"          (optional)
      p   class="UserItem_designer__*"  "Palace" or "Adidas x Palace"
      p   class="UserItem_size__*"      "m" / "os" / "34"
      span class="UserItem_title__*"    listing title
      span data-testid="Current"        "$64"
      span data-testid="Original"       "$120"             (optional)
      span data-testid="PercentOff"     "27% off"          (optional)
      button id="fr<listing_id>"

Class names are build-hashed, so every selector here matches on the
STABLE PREFIX before the hash, and prices are read from data-testid
attributes, which are the most stable hooks on the page.

The page also carries data-testid="ListingsCount" ("9.6k Listings"),
the total active listing count for that hub. That single number is a
cohort-grain active-supply census obtained from one page load, with no
pagination at all.

Compliance notes, all inherited from the Collection Standard:
- Grid cards are ASKS on active listings. status is 'active' and the
  price maps to asking_price. A sale is never inferred from a grid card.
  A card whose badge explicitly reads sold maps to sold_price with
  status 'sold' and NO sold_at, because the grid exposes no sale time.
- Posted and bumped times in the grid are RELATIVE text. They are stored
  raw with precision 'relative'; no absolute timestamp is invented.
- Fields the grid does not carry (condition, seller, location, exact
  timestamps, description, materials) stay None. They are never guessed.
  Item-page capture enriches those later for listings worth the cost.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from fmi.capture.adapters.base import (
    infer_size_system,
    parse_price,
    set_extras,
    strip_tags,
)
from fmi.capture.adapters.grailed import GrailedAdapter
from fmi.vocab.controlled_values import ListingStatus, TimestampPrecision

__all__ = [
    "GridRow",
    "HubGridResult",
    "hub_urls",
    "parse_hub_grid",
    "parse_listings_count",
]

# Versioned selector constants (Collection Standard step 17, change control).
GRID_PARSER_VERSION = "2026.07.1"

_RX_CARD_SPLIT = re.compile(r'class="[^"]*UserItem_root[^"]*"')
_RX_HREF = re.compile(r'href="(/listings/(\d+)-[^"?#]*)')
_RX_HEART_ID = re.compile(r'id="fr(\d+)"')
_RX_DESIGNER = re.compile(
    r'class="[^"]*UserItem_designer[^"]*"[^>]*>(.*?)</p>', re.S
)
_RX_SIZE = re.compile(r'class="[^"]*UserItem_size[^"]*"[^>]*>(.*?)</p>', re.S)
_RX_TITLE = re.compile(r'class="[^"]*UserItem_title[^"]*"[^>]*>(.*?)</span>', re.S)
_RX_TIMESTAMP = re.compile(
    r'class="[^"]*Timestamp_date[^"]*"[^>]*>(.*?)</p>', re.S
)
_RX_BUMPED = re.compile(
    r'class="[^"]*Timestamp_bumped[^"]*"[^>]*>(.*?)</span>', re.S
)
_RX_BADGE = re.compile(r'class="[^"]*UserItem_badge[^"]*"[^>]*>(.*?)</div>', re.S)
_RX_LISTINGS_COUNT = re.compile(
    r'data-testid="ListingsCount"[^>]*>(.*?)</', re.S
)
_RX_SOLD = re.compile(r"\bsold\b", re.IGNORECASE)

# Collaboration separator used in the grid designer line ("Adidas x Palace").
_RX_COLLAB_SPLIT = re.compile(r"\s*(?:×|\bx\b)\s*", re.IGNORECASE)


def _testid_value(chunk: str, testid: str) -> str | None:
    """Text of the span carrying a given data-testid inside one card."""
    match = re.search(
        rf'data-testid="{re.escape(testid)}"[^>]*>(.*?)</span>', chunk, re.S
    )
    return strip_tags(match.group(1)) if match else None


def _first(rx: re.Pattern[str], chunk: str) -> str | None:
    match = rx.search(chunk)
    return strip_tags(match.group(1)) if match else None


# Brand tokens that must not be title-cased when normalizing an all-caps
# grid label. Extend as evidence demands; this list is intentionally small
# and does not privilege any particular designer or aesthetic.
_BRAND_CASE_EXCEPTIONS: dict[str, str] = {
    "drkshdw": "DRKSHDW",
    "cdg": "CDG",
    "a.p.c.": "A.P.C.",
    "wtaps": "WTAPS",
    "visvim": "visvim",
    "sacai": "sacai",
}


def _normalize_brand_case(label: str) -> str:
    """Normalize an all-caps grid brand label to comparable casing.

    The grid renders "PALACE" and "RICK OWENS" while item pages render
    "Palace" and "Rick Owens". Without this, the same brand becomes two
    entities. Only labels that are entirely upper case are re-cased, so a
    correctly cased label is never damaged.
    """
    collapsed = " ".join(label.split())
    if not collapsed or not collapsed.isupper():
        return collapsed
    words = []
    for word in collapsed.split(" "):
        exception = _BRAND_CASE_EXCEPTIONS.get(word.lower())
        words.append(exception if exception else word.capitalize())
    return " ".join(words)


@dataclass
class GridRow:
    """One parsed grid card: an intake row plus its own QA flags."""

    intake_row: dict[str, Any]
    qa_flags: list[str] = field(default_factory=list)


@dataclass
class HubGridResult:
    """Everything one captured hub page yields.

    listings_count is the hub's own total active listing count, a
    cohort-grain supply census from a single page load. rows are the
    individual cards rendered on that page, which is a sample of the
    total, never the whole population.
    """

    rows: list[GridRow]
    listings_count: int | None = None
    listings_count_raw: str | None = None
    hub_url: str | None = None
    qa_flags: list[str] = field(default_factory=list)

    @property
    def intake_rows(self) -> list[dict[str, Any]]:
        return [r.intake_row for r in self.rows]


def hub_urls(
    designers: list[str] | None = None,
    categories: list[str] | None = None,
    base_url: str = "https://www.grailed.com",
) -> list[dict[str, str]]:
    """Build the hub-URL catalog that gives coverage through BREADTH.

    Verified live 2026-07-24: a Grailed hub page renders a hard maximum of
    40 cards. URL pagination (?page=2) returns identical content, scrolling
    loads nothing further, and the visible "Show More" control does not
    extend the grid. Coverage therefore comes from visiting MANY narrow
    hub URLs rather than paginating one broad hub.

    Returns dicts of {url, url_kind, entity_hint} ready for the fetch
    queue. Each URL yields up to 40 listing rows plus that hub's own
    total active listing count, which is a cohort-grain supply census
    from a single page load.
    """
    out: list[dict[str, str]] = []
    for slug in designers or []:
        out.append(
            {
                "url": f"{base_url}/designers/{slug}",
                "url_kind": "hub",
                "entity_hint": slug,
            }
        )
    for slug in categories or []:
        out.append(
            {
                "url": f"{base_url}/categories/{slug}",
                "url_kind": "hub",
                "entity_hint": slug,
            }
        )
    # Designer x category narrows the cohort, which both sharpens the
    # price distribution and multiplies available coverage.
    for designer in designers or []:
        for category in categories or []:
            out.append(
                {
                    "url": f"{base_url}/designers/{designer}/{category}",
                    "url_kind": "hub",
                    "entity_hint": f"{designer}/{category}",
                }
            )
    return out


def parse_listings_count(html: str) -> tuple[int | None, str | None]:
    """Parse data-testid="ListingsCount" ("9.6k Listings") to an int.

    Returns (value, raw_text). The displayed value is rounded by the site
    (9.6k, 1.2m), so the parsed integer is approximate at that precision
    and the raw string is always retained beside it.
    """
    match = _RX_LISTINGS_COUNT.search(html)
    if not match:
        return (None, None)
    raw = strip_tags(match.group(1))
    number = re.search(r"([\d,.]+)\s*([km])?", raw, re.IGNORECASE)
    if not number:
        return (None, raw)
    try:
        value = float(number.group(1).replace(",", ""))
    except ValueError:
        return (None, raw)
    suffix = (number.group(2) or "").lower()
    if suffix == "k":
        value *= 1_000
    elif suffix == "m":
        value *= 1_000_000
    return (int(value), raw)


def _split_cards(html: str) -> list[str]:
    """Slice the document into per-card HTML chunks.

    Cards are siblings in the grid, so slicing between successive
    UserItem_root markers yields one self-contained chunk per card.
    """
    starts = [m.start() for m in _RX_CARD_SPLIT.finditer(html)]
    if not starts:
        return []
    bounds = starts + [len(html)]
    return [html[bounds[i] : bounds[i + 1]] for i in range(len(starts))]


def _parse_card(
    chunk: str, base_url: str, observed_at: datetime, adapter: GrailedAdapter
) -> GridRow | None:
    """Parse one card chunk into an intake row, or None when unusable."""
    href_match = _RX_HREF.search(chunk)
    if not href_match:
        return None
    path, listing_id = href_match.group(1), href_match.group(2)
    canonical = base_url.rstrip("/") + path if path.startswith("/") else path

    row = adapter.blank_intake_row(canonical, observed_at)
    qa_flags: list[str] = ["hub_grid_row"]

    row["listing_id"] = listing_id
    heart = _RX_HEART_ID.search(chunk)
    if heart and heart.group(1) != listing_id:
        qa_flags.append("listing_id_mismatch")
    set_extras(row, listing_id_from_href=listing_id, grid_parser=GRID_PARSER_VERSION)

    designer = _first(_RX_DESIGNER, chunk)
    if designer:
        row["brand_raw"] = designer
        parts = [p for p in _RX_COLLAB_SPLIT.split(designer) if p]
        primary = parts[0].strip() if parts else designer
        # The grid renders brands in all caps ("PALACE") while item pages
        # render them properly cased ("Palace"). Normalizing casing here
        # keeps one entity per brand instead of splitting it in two, and
        # brand_raw retains the verbatim display value (Source Mappings,
        # brand row: normalize casing while retaining the display value).
        row["brand"] = _normalize_brand_case(primary)
        if len(parts) > 1:
            set_extras(
                row,
                collaborators=[_normalize_brand_case(p.strip()) for p in parts],
                collaborators_raw=[p.strip() for p in parts],
            )

    row["item_name"] = _first(_RX_TITLE, chunk)

    size = _first(_RX_SIZE, chunk)
    if size:
        row["size_label"] = size
        row["size_system"] = infer_size_system(size)

    # Relative times only: stored raw with precision 'relative', never
    # converted into an invented absolute timestamp.
    posted = _first(_RX_TIMESTAMP, chunk)
    if posted:
        row["listed_at_raw"] = posted
        row["listed_at_precision"] = TimestampPrecision.RELATIVE.value
    # The Data Intake sheet carries updated_at_raw and updated_at but no
    # updated_at_precision column, so the bumped text is kept raw only and
    # the precision is noted in raw_json rather than invented as a column.
    bumped = _first(_RX_BUMPED, chunk)
    if bumped:
        row["updated_at_raw"] = bumped
        set_extras(row, updated_at_precision=TimestampPrecision.RELATIVE.value)

    badge = _first(_RX_BADGE, chunk) or ""
    is_sold = bool(_RX_SOLD.search(badge))

    current = _testid_value(chunk, "Current")
    original = _testid_value(chunk, "Original")
    percent_off = _testid_value(chunk, "PercentOff")

    if is_sold:
        # The grid exposes no sale time, so sold_at stays NULL.
        row["status"] = ListingStatus.SOLD.value
        row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
        amount, currency = parse_price(current)
        if amount is not None:
            row["sold_price"] = amount
            row["currency"] = currency
    else:
        row["status"] = ListingStatus.ACTIVE.value
        amount, currency = parse_price(current)
        if amount is not None:
            row["asking_price"] = amount
            row["currency"] = currency

    if original:
        original_amount, _ = parse_price(original)
        if original_amount is not None:
            row["original_price"] = original_amount
    if percent_off:
        set_extras(row, percent_off_raw=percent_off)

    if row["item_name"] is None or row.get("brand") is None:
        qa_flags.append("grid_card_incomplete")

    return GridRow(intake_row=row, qa_flags=qa_flags)


def parse_hub_grid(
    html: str,
    url: str,
    observed_at: datetime,
    base_url: str = "https://www.grailed.com",
) -> HubGridResult:
    """Parse every listing card on one captured Grailed hub page.

    url is the hub page's own URL (a designer, category or search page).
    Each returned intake row is keyed by the Data Intake column contract
    and carries canonical_url pointing at the individual listing, so rows
    flow through the same validation and ingest path as item-page
    captures.
    """
    adapter = GrailedAdapter()
    rows: list[GridRow] = []
    for chunk in _split_cards(html):
        parsed = _parse_card(chunk, base_url, observed_at, adapter)
        if parsed is not None:
            rows.append(parsed)

    # Deduplicate by listing_id, keeping the first occurrence: a hub page
    # can render the same listing in both a feature strip and the grid.
    seen: set[str] = set()
    unique: list[GridRow] = []
    duplicates = 0
    for row in rows:
        listing_id = row.intake_row.get("listing_id")
        if listing_id in seen:
            duplicates += 1
            continue
        seen.add(listing_id)
        unique.append(row)

    count, count_raw = parse_listings_count(html)
    result_flags: list[str] = []
    if duplicates:
        result_flags.append(f"deduplicated_{duplicates}_repeat_cards")
    if not unique:
        result_flags.append("no_grid_cards_found")
    return HubGridResult(
        rows=unique,
        listings_count=count,
        listings_count_raw=count_raw,
        hub_url=url,
        qa_flags=result_flags,
    )
