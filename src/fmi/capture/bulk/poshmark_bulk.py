"""Poshmark brand-hub bulk harvester: 48 fully detailed listings per GET.

This is the primary high-volume ingestion path. The per-listing adapter
(fmi.capture.adapters.poshmark) turns ONE rendered listing page into one
row. This module turns ONE plain HTTP GET of a public brand hub into 48
rows that already carry the fields the trend metrics need: price, original
price, brand, department, category, size with its size system, condition,
colors, platform style tags, exact publish timestamp, engagement counts,
seller handle and cover image. It uses a standard, transparent HTTP request.

Calibrated live on 2026-07-26 against https://poshmark.com/brand/Levi's
(HTTP 200, 1.75 MB, plain httpx GET). Verified structure:

    <script>window.__INITIAL_STATE__={...}</script>
      $_brand.brandData.brand                the hub's brand display name
      $_brand.gridData.data                  array of exactly 48 listings
      $_brand.gridData.more.next_max_id      cursor for the next page
      $_brand.gridData.more.total            matched total, capped at 5000
      $_brand.gridData.facets                color/catalog/size facets

Pagination is a cursor: /brand/<slug>?max_id=<next_max_id>. Verified live:
page 2 returned 48 different listing ids and a fresh cursor. Poshmark caps
`more.total` at 5000, so the total is a floor-with-a-cap, never a census.

Access and compliance
---------------------
- poshmark.com/robots.txt (read 2026-07-26) allows /brand/*. It disallows
  /search, /listings, /api, /mapp, /listing/*/like|comment|buy and similar
  action paths. This module only ever requests /brand/<slug>.
- A 403 or a challenge body stops the route via StopRoute and is recorded
  as a failed observation. A challenge page is never parsed as content.
- The User-Agent is a fixed, declared research-client string.
- The embedded state document is the same plaintext the site sends to every
  visitor inside the HTML it serves for that URL. It is not a private API:
  no key is scraped, no /api path is requested.

Hard data rules enforced here
-----------------------------
- The displayed price is interpreted through the EXPLICIT status observed
  at the same moment (Source Mappings, Poshmark asking_or_sold_price row).
  A sold listing's price becomes sold_price; anything else is an ask. Never
  both, never a sale inferred from a delisting, an expiry or an ask.
- Verified live 2026-07-26 and load bearing: on a SOLD Poshmark listing the
  top level `status` field still reads "published" and `active_item` is
  still true. The only explicit sold signal in the payload is
  `inventory.status == "sold_out"` (the value Poshmark's own availability
  filter labels "Sold Items"). Reading `status` alone would silently label
  every sold listing active, so inventory state decides availability.
- Poshmark publishes no public sale TIME. `inventory.status_changed_at`
  exists and moves when a listing sells, but it is a status-change stamp
  that also moves on other transitions, so it is kept verbatim in raw_json
  and NEVER written to sold_at. sold_at stays NULL with sold_at_precision
  "unknown" on every sold row.
- created_at / first_published_at are real ISO 8601 timestamps with a UTC
  offset, so listed_at is exact. When a value fails to parse, only the raw
  text is kept and the precision says so. No timestamp is ever invented,
  and observation time is never used as listed_at.
- original_price_amount carries val "0.0" when the seller entered no
  original price (36 of 48 rows in the calibration capture). Zero is a
  sentinel, not a price, so original_price stays NULL and the raw object is
  retained in raw_json.
- Platform style_tags fill hashtags_style_tags; term_phrases stays NULL for
  the NLP extraction stage (Source Mappings, style_tags row).
- Missing fields stay NULL. Source language is kept beside every
  normalized value, and every row carries its own evidence lineage.

Capture method caveat
---------------------
The Collection Standard's capture_method vocabulary has five values and
none of them describes a plain HTTP document fetch: playwright_page means
"rendered page captured with the mandatory deterministic protocol", which
this is not. Rather than invent a controlled value or fabricate a browser
build, rows keep the source's public-page method value (inherited from
PoshmarkAdapter, so bulk rows and item-page rows share one vocabulary) and
every row records transport="http_get" with rendered=false in raw_json,
while each PageOutcome puts the same facts in the capture run's
query_manifest. The deviation is therefore recorded, not hidden. Adding an
http_page controlled value is a workbook change, not an adapter change.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlencode

from fmi.capture.adapters.base import (
    add_note,
    detect_currency,
    dig,
    infer_size_system,
    parse_price,
    set_extras,
)
from fmi.capture.adapters.poshmark import PoshmarkAdapter
from fmi.capture.rate_limit import DomainRateLimiter, StopRoute
from fmi.vocab.controlled_values import (
    AccessBasis,
    CaptureMethod,
    ListingStatus,
    ResultStatus,
    SizeSystem,
    TimestampPrecision,
)

__all__ = [
    "AVAILABILITY_VALUES",
    "BASE_URL",
    "BULK_PARSER_VERSION",
    "CONDITION_CODE_LABELS",
    "DEFAULT_MAX_PAGES",
    "PAGE_SIZE",
    "RESULT_TOTAL_CAP",
    "SOURCE",
    "USER_AGENT",
    "BrandPageResult",
    "FetchedPage",
    "PageOutcome",
    "PoshmarkBulkHarvester",
    "brand_page_url",
    "extract_initial_state",
    "parse_brand_page",
]

# Versioned parser constant (Collection Standard step 17, change control).
BULK_PARSER_VERSION = "2026.07.1"

SOURCE = "Poshmark"
BASE_URL = "https://poshmark.com"
BRAND_PATH = "/brand/"

# One plain, honest User-Agent. It names the client and states that it is
# not a browser. It is never rotated and never impersonates a browser
# build to defeat detection (Collection Standard step 12).
USER_AGENT = "fashion-market-intel/2026.07 (automated research client; not a browser)"

# Verified live 2026-07-26: one brand hub request returns exactly 48
# listings, and more.total saturates at 5000 for a large brand.
PAGE_SIZE = 48
RESULT_TOTAL_CAP = 5000

# Conservative page budget per brand per run. Breadth across many brand
# hubs beats depth on one, and the server caps the matched total anyway.
DEFAULT_MAX_PAGES = 10

# The hub's own availability filter values, read from the radio group the
# page renders (name="availability"). "available" is the site default and
# is therefore expressed by omitting the parameter. "sold_out" is the
# route that yields listings with an EXPLICIT platform sold status.
AVAILABILITY_VALUES: tuple[str, ...] = (
    "all",
    "available",
    "coming_soon_and_available",
    "coming_soon",
    "sold_out",
    "not_for_sale",
)

# Poshmark's own condition code labels, as published by the page itself at
# common.featureSettings.featureSettingsV3.web_resell_v2_guest.conditions
# (read 2026-07-26). The live map is preferred at parse time; this frozen
# copy is the fallback so a payload without it still decodes. Codes are
# always kept verbatim in condition_raw.
CONDITION_CODE_LABELS: dict[str, str] = {
    "nwt": "New With Tags (NWT)",
    "uln": "Like New",
    "ug": "Good",
    "uf": "Fair",
}

_CONDITION_MAP_PATH = (
    "common",
    "featureSettings",
    "featureSettingsV3",
    "web_resell_v2_guest",
)

# Inventory state is the explicit availability statement in the payload.
_STATUS_BY_INVENTORY: dict[str, ListingStatus] = {
    "available": ListingStatus.ACTIVE,
    "sold_out": ListingStatus.SOLD,
    "reserved": ListingStatus.RESERVED,
    "not_for_sale": ListingStatus.UNAVAILABLE,
}

# Post state describes the post's lifecycle, not whether it sold.
_STATUS_BY_POST: dict[str, ListingStatus] = {
    "published": ListingStatus.ACTIVE,
    "sold": ListingStatus.SOLD,
    "reserved": ListingStatus.RESERVED,
    "removed": ListingStatus.DELETED,
    "deleted": ListingStatus.DELETED,
    "expired": ListingStatus.EXPIRED,
    "not_for_sale": ListingStatus.UNAVAILABLE,
    "draft": ListingStatus.UNAVAILABLE,
    "inactive": ListingStatus.UNAVAILABLE,
}

# An inventory state that overrides the post lifecycle, because it is the
# platform's explicit statement about whether the item can still be bought.
_DECISIVE_INVENTORY = (
    ListingStatus.SOLD,
    ListingStatus.RESERVED,
    ListingStatus.UNAVAILABLE,
)

# Statuses whose displayed price is an ask. SOLD takes sold_price; UNKNOWN
# and UNAVAILABLE take neither column and keep the price raw only, matching
# PoshmarkAdapter's handling of a not-for-sale page.
_ASK_STATUSES = (
    ListingStatus.ACTIVE,
    ListingStatus.RESERVED,
    ListingStatus.EXPIRED,
    ListingStatus.DELETED,
)

_SIZE_SYSTEM_BY_CODE: dict[str, SizeSystem] = {
    "us": SizeSystem.US,
    "uk": SizeSystem.UK,
    "eu": SizeSystem.EU,
    "fr": SizeSystem.EU,
    "it": SizeSystem.EU,
    "de": SizeSystem.EU,
    "jp": SizeSystem.JP,
}

_ONE_SIZE_LABELS = frozenset({"os", "o/s", "one size", "onesize", "one size fits all"})

_STATE_MARKER = "__INITIAL_STATE__"

# Characters that can change brace depth or start a string, scanned in C by
# the regex engine so a 1.75 MB document is not walked one char at a time.
_RX_STRUCTURAL = re.compile(r'[{}"]')
_RX_IN_STRING = re.compile(r'["\\]')

# Distance from the marker to the assignment's opening brace.
_MAX_ASSIGN_GAP = 200

# Occurrences of the marker to try before giving up.
_MAX_MARKER_ATTEMPTS = 5

_RX_LISTING_HREF = re.compile(r'href="(/listing/[^"?#]*?-([0-9a-fA-F]{24}))"')

# A count element on the hub, should the page ever render one. Deliberately
# scoped to a class or testid so that "365 listings" text inside a script
# payload can never be mistaken for a supply census.
_RX_LISTINGS_COUNT_ELEMENT = re.compile(
    r'(?:class="[^"]*listing[s]?[-_]?count[^"]*"|data-testid="ListingsCount")'
    r'[^>]*>([^<]{1,80})<',
    re.IGNORECASE,
)

_RX_COUNT_NUMBER = re.compile(r"([\d,.]+)\s*([km])?", re.IGNORECASE)





# ---------------------------------------------------------------------------
# state extraction
# ---------------------------------------------------------------------------


def _object_end(text: str, start: int) -> int | None:
    """Index just past the JSON object that starts at text[start] == '{'.

    String aware, so a brace inside a string literal or an escaped quote
    cannot end the object early. A naive scan to the last brace in the
    document is wrong (the page carries more scripts after the state) and a
    greedy regex is pathological on a 1.75 MB document, so this walks only
    the structural characters, letting the regex engine skip the rest.
    """
    if start >= len(text) or text[start] != "{":
        return None
    depth = 0
    index = start
    length = len(text)
    while index < length:
        match = _RX_STRUCTURAL.search(text, index)
        if match is None:
            return None
        char = match.group(0)
        index = match.end()
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
        else:
            # Inside a string literal: only a quote closes it, and a
            # backslash escapes the next character.
            while index < length:
                inner = _RX_IN_STRING.search(text, index)
                if inner is None:
                    return None
                index = inner.end()
                if inner.group(0) == '"':
                    break
                index += 1
    return None


def extract_initial_state(html: str) -> dict | None:
    """Parse window.__INITIAL_STATE__ from a Poshmark page, or None.

    Returns None on any failure (marker absent, unbalanced braces, invalid
    JSON, a non-object payload) and never raises, so a challenge page, a
    truncated response or a redesign degrades into a failed observation
    instead of an exception in an unattended run.
    """
    if not html or _STATE_MARKER not in html:
        return None
    position = 0
    for _ in range(_MAX_MARKER_ATTEMPTS):
        marker = html.find(_STATE_MARKER, position)
        if marker < 0:
            return None
        position = marker + len(_STATE_MARKER)
        brace = html.find("{", marker, marker + _MAX_ASSIGN_GAP)
        if brace < 0:
            continue
        end = _object_end(html, brace)
        if end is None:
            continue
        try:
            doc = json.loads(html[brace:end])
        except ValueError:
            continue
        if isinstance(doc, dict):
            return doc
    return None


# ---------------------------------------------------------------------------
# small value helpers
# ---------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    """A non-empty trimmed string, or None. Never coerces other types."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _count(value: Any) -> int | None:
    """A non-negative integer count, or None when absent or unusable."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _money(obj: Any) -> tuple[str | None, str | None]:
    """(canonical decimal string, ISO currency) from a Poshmark money object.

    Poshmark money objects look like
    {"val": "25.0", "currency_code": "USD", "currency_symbol": "$"}. The
    explicit currency_code wins; the symbol is only a fallback.
    """
    if not isinstance(obj, dict):
        return (None, None)
    amount, _ = parse_price(obj.get("val"))
    currency = _text(obj.get("currency_code"))
    if currency is None:
        currency = detect_currency(_text(obj.get("currency_symbol")))
    return (amount, currency)


def _set_money(
    row: dict[str, Any], column: str, obj: Any, qa_flags: list[str]
) -> str | None:
    """Write one money object into a price column plus the row currency."""
    amount, currency = _money(obj)
    if amount is None:
        return None
    row[column] = amount
    if currency:
        if row.get("currency") is None:
            row["currency"] = currency
        elif row["currency"] != currency and "currency_conflict" not in qa_flags:
            qa_flags.append("currency_conflict")
    return amount


def _is_zero(amount: str | None) -> bool:
    """True when a parsed decimal string is exactly zero."""
    if amount is None:
        return False
    try:
        return float(amount) == 0.0
    except ValueError:  # pragma: no cover
        return False


def _parse_timestamp(raw: Any) -> tuple[datetime | None, str | None]:
    """(parsed datetime, precision) for a source timestamp string.

    Poshmark emits full ISO 8601 with a UTC offset, which is precision
    "exact" (verified across every row of the calibration capture). A
    date-only value is precision "date". Anything that does not parse
    returns (None, "unknown") so only the raw text survives; no timestamp
    is ever invented and observation time is never substituted.
    """
    text = _text(raw)
    if text is None:
        return (None, None)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return (None, TimestampPrecision.UNKNOWN.value)
    if len(text) == 10:
        return (parsed, TimestampPrecision.DATE.value)
    return (parsed, TimestampPrecision.EXACT.value)


def _condition_labels(state: dict | None) -> tuple[dict[str, str], str]:
    """The page's own condition code to label map, plus its provenance.

    Poshmark publishes the map inside the page it serves. Using the live
    copy means the decode follows the site instead of a frozen guess; the
    module constant is the fallback when a payload omits it.
    """
    block = dig(state or {}, *_CONDITION_MAP_PATH)
    conditions = (block or {}).get("conditions") if isinstance(block, dict) else None
    if isinstance(conditions, list):
        live = {
            code: label
            for code, label in (
                (_text(entry.get("type")), _text(entry.get("label")))
                for entry in conditions
                if isinstance(entry, dict)
            )
            if code and label
        }
        if live:
            return (live, "page_published_map")
    return (dict(CONDITION_CODE_LABELS), "calibrated_constant_2026_07_26")


def _listing_urls(html: str, base_url: str) -> dict[str, str]:
    """Map listing id to the canonical listing URL the page itself links to.

    The state payload carries no listing path, and the site's slug rules
    are its own business, so the hrefs it renders are read rather than
    reconstructed. In the calibration capture all 48 state ids resolved.
    """
    prefix = base_url.rstrip("/")
    urls: dict[str, str] = {}
    for match in _RX_LISTING_HREF.finditer(html):
        urls.setdefault(match.group(2), prefix + match.group(1))
    return urls


def _resolve_status(
    post_status: Any, inventory_status: Any
) -> tuple[ListingStatus, list[str]]:
    """Resolve the controlled listing status from the two source states.

    Verified live 2026-07-26: a sold Poshmark listing still reports
    status="published" and active_item=true, and says so only through
    inventory.status="sold_out". An explicit inventory statement about
    availability therefore outranks the post lifecycle.
    """
    flags: list[str] = []
    post_raw = (_text(post_status) or "").lower()
    inventory_raw = (_text(inventory_status) or "").lower()
    inventory = _STATUS_BY_INVENTORY.get(inventory_raw)
    post = _STATUS_BY_POST.get(post_raw)

    if inventory in _DECISIVE_INVENTORY:
        resolved = inventory
    elif post is not None:
        resolved = post
    elif inventory is not None:
        resolved = inventory
    else:
        resolved = ListingStatus.UNKNOWN
        flags.append(f"unmapped_status:post={post_raw or 'none'},inv={inventory_raw or 'none'}")
    if inventory is not None and post is not None and inventory is not post:
        flags.append("status_source_disagreement")
    return (resolved, flags)


def _size_system(size_obj: Any, size_label: str | None) -> tuple[str | None, list[str]]:
    """Controlled size system from the source's own declaration."""
    flags: list[str] = []
    code = None
    if isinstance(size_obj, dict):
        code = _text(size_obj.get("size_system"))
    if code:
        mapped = _SIZE_SYSTEM_BY_CODE.get(code.lower())
        if mapped is not None:
            return (mapped.value, flags)
        flags.append(f"size_system_unmapped:{code}")
        return (SizeSystem.UNKNOWN.value, flags)
    if size_label and size_label.strip().lower() in _ONE_SIZE_LABELS:
        return (SizeSystem.ONE_SIZE.value, flags)
    return (infer_size_system(size_label), flags)


# ---------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------


@dataclass
class BrandPageResult:
    """Everything one captured brand hub page yields.

    rows are flat intake rows keyed exactly by fmi.spec.intake_columns(),
    so they flow through the same validation and ingest path as item-page
    captures. row_flags carries each row's own QA flags keyed by
    listing_id; the same flags are mirrored into that row's raw_json so
    they survive a CSV round trip.

    listings_count is the hub's own matched total. It is NOT a census: the
    site caps the number at 5000, which is recorded in listings_count_basis
    and flagged, so a capped figure can never be read as real supply.
    """

    rows: list[dict[str, Any]] = field(default_factory=list)
    row_flags: dict[str, list[str]] = field(default_factory=dict)
    listings_count: int | None = None
    listings_count_raw: str | None = None
    listings_count_basis: str | None = None
    next_cursor: str | None = None
    brand_display: str | None = None
    page_url: str | None = None
    state_present: bool = False
    qa_flags: list[str] = field(default_factory=list)

    @property
    def listings_parsed(self) -> int:
        return len(self.rows)

    def flags_for(self, listing_id: str) -> list[str]:
        return list(self.row_flags.get(listing_id, ()))


@dataclass
class FetchedPage:
    """One raw brand hub response, before parsing."""

    url: str
    cursor: str | None
    http_status: int | None
    html: str


@dataclass
class PageOutcome:
    """One page attempt, shaped for capture_runs.

    Every attempt produces one of these, including refusals and stops, so
    a blocked route is recorded rather than silently absent. The exact
    mechanism (plain HTTP GET, no rendering) is carried in the query
    manifest rather than implied by capture_method.
    """

    source: str
    url: str
    cursor: str | None
    http_status: int | None
    result_status: str
    listings_parsed: int
    access_basis: str
    capture_method: str
    user_agent: str
    attempted_at: datetime
    note: str = ""
    qa_flags: list[str] = field(default_factory=list)

    def query_manifest(self) -> dict[str, Any]:
        """The run's query manifest, including the honest transport facts."""
        return {
            "url": self.url,
            "max_id": self.cursor,
            "http_status": self.http_status,
            "listings_parsed": self.listings_parsed,
            "transport": "http_get",
            "rendered": False,
            "user_agent": self.user_agent,
            "parser": f"poshmark_bulk:{BULK_PARSER_VERSION}",
            "note": self.note or None,
            "qa_flags": list(self.qa_flags) or None,
        }

    def capture_run_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for fmi.capture.envelope.new_run."""
        return {
            "source": self.source,
            "capture_method": self.capture_method,
            "access_basis": self.access_basis,
            "query_manifest": self.query_manifest(),
        }

    def to_capture_run(self, **runtime: Any) -> Any:
        """Build a completed CaptureRunRecord for this attempt.

        runtime forwards the pinned runtime and deterministic context to
        fmi.capture.envelope.new_run. Collection Standard step 2 makes
        those mandatory when capture_method is playwright_page, and this
        module never fabricates them, so the caller supplies whatever its
        own vetted capture context actually was.
        """
        from fmi.capture import envelope

        record = envelope.new_run(**self.capture_run_kwargs(), **runtime)
        return record.complete(self.result_status)


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------


def _listings_count(html: str, grid: dict) -> tuple[int | None, str | None, str | None]:
    """(count, raw text, basis) for the hub's own listing total.

    A rendered count element wins when the page has one. As of 2026-07-26
    the brand hub renders none, so the number comes from
    gridData.more.total, which the site saturates at 5000. The basis and a
    QA flag travel with the number so a capped value is never mistaken for
    a supply census.
    """
    match = _RX_LISTINGS_COUNT_ELEMENT.search(html)
    if match:
        raw = " ".join(match.group(1).split())
        number = _RX_COUNT_NUMBER.search(raw)
        if number:
            try:
                value = float(number.group(1).replace(",", ""))
            except ValueError:  # pragma: no cover
                return (None, raw, "page_element_unparsed")
            suffix = (number.group(2) or "").lower()
            if suffix == "k":
                value *= 1_000
            elif suffix == "m":
                value *= 1_000_000
            return (int(value), raw, "page_element")
        return (None, raw, "page_element_unparsed")

    more = grid.get("more") if isinstance(grid, dict) else None
    total = (more or {}).get("total") if isinstance(more, dict) else None
    if isinstance(total, bool) or not isinstance(total, int):
        return (None, None, None)
    return (total, str(total), "grid_more_total")


def _next_cursor(grid: dict) -> tuple[str | None, list[str]]:
    """The max_id needed for the next page, plus any QA flags."""
    flags: list[str] = []
    more = grid.get("more") if isinstance(grid, dict) else None
    if not isinstance(more, dict):
        return (None, flags)
    cursor = _text(more.get("next_max_id"))
    present = more.get("is_next_max_id_present")
    if present is False:
        return (None, flags)
    if present is None and cursor:
        flags.append("next_cursor_presence_unstated")
    return (cursor, flags)


def _parse_listing(
    listing: dict,
    hub_url: str,
    listing_urls: dict[str, str],
    observed_at: datetime,
    adapter: PoshmarkAdapter,
    condition_labels: tuple[dict[str, str], str],
) -> tuple[dict[str, Any], list[str]] | None:
    """Map one state listing object to a flat intake row plus QA flags."""
    listing_id = _text(listing.get("id"))
    if listing_id is None:
        return None

    qa_flags: list[str] = ["brand_hub_bulk_row"]
    canonical = listing_urls.get(listing_id)
    if canonical is None:
        # The row is still identified by listing_id, so it stays valid; the
        # fetched document's URL is recorded instead of a guessed slug.
        canonical = hub_url
        qa_flags.append("listing_url_not_rendered_on_page")

    row = adapter.blank_intake_row(canonical, observed_at)
    row["listing_id"] = listing_id

    # --- status first: the price cannot be interpreted without it --------
    inventory = listing.get("inventory") if isinstance(listing.get("inventory"), dict) else {}
    status, status_flags = _resolve_status(listing.get("status"), inventory.get("status"))
    qa_flags.extend(status_flags)
    row["status"] = status.value

    price_amount = listing.get("price_amount")
    if status is ListingStatus.SOLD:
        # Explicit platform sold state: the displayed price is the sale
        # price. Poshmark publishes no sale time, so sold_at stays NULL.
        _set_money(row, "sold_price", price_amount, qa_flags)
        row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
        set_extras(
            row,
            sold_at_note=(
                "Poshmark publishes no public sale time; inventory.status_changed_at "
                "is a status-change stamp and is never mapped to sold_at"
            ),
            inventory_status_changed_at_raw=_text(inventory.get("status_changed_at")),
        )
    elif status in _ASK_STATUSES:
        _set_money(row, "asking_price", price_amount, qa_flags)
    else:
        # Unavailable or unmapped: the price is not classifiable as either
        # fact, so it is kept raw only (never guessed into a column).
        set_extras(row, unlabeled_price_raw=price_amount)

    original_amount, original_currency = _money(listing.get("original_price_amount"))
    if original_amount is not None and not _is_zero(original_amount):
        row["original_price"] = original_amount
        if original_currency and row.get("currency") is None:
            row["currency"] = original_currency
        ask = row.get("asking_price") or row.get("sold_price")
        if ask is not None and float(original_amount) < float(ask):
            qa_flags.append("original_price_below_displayed_price")
    elif original_amount is not None:
        # "0.0" is Poshmark's sentinel for "seller entered no original
        # price" (36 of 48 rows in the calibration capture), not a price.
        qa_flags.append("original_price_zero_sentinel")

    # --- identity, brand and taxonomy -----------------------------------
    brand_raw = _text(listing.get("brand"))
    brand_obj = listing.get("brand_obj") if isinstance(listing.get("brand_obj"), dict) else {}
    row["brand_raw"] = brand_raw
    row["brand"] = _text(brand_obj.get("canonical_name")) or brand_raw

    title = _text(listing.get("title"))
    row["item_name"] = title
    if title and adapter.RX_ISO_TRADE_TITLE.search(title):
        qa_flags.append("iso_or_trade_title")
    row["description"] = _text(listing.get("description"))

    department = listing.get("department") if isinstance(listing.get("department"), dict) else {}
    category_v2 = (
        listing.get("category_v2") if isinstance(listing.get("category_v2"), dict) else {}
    )
    features = [
        _text(entry.get("display"))
        for entry in listing.get("category_features") or []
        if isinstance(entry, dict)
    ]
    features = [f for f in features if f]
    row["department"] = _text(department.get("display"))
    row["category"] = _text(category_v2.get("display"))
    if features:
        row["subcategory"] = features[0]
    crumbs = [c for c in (row["department"], row["category"], row["subcategory"]) if c]

    # --- size, condition, colors ----------------------------------------
    size_obj = listing.get("size_obj") if isinstance(listing.get("size_obj"), dict) else {}
    size_label = _text(size_obj.get("display")) or _text(listing.get("size"))
    row["size_label"] = size_label
    size_system, size_flags = _size_system(size_obj, size_label)
    row["size_system"] = size_system
    qa_flags.extend(size_flags)

    size_quantities = inventory.get("size_quantities")
    if isinstance(size_quantities, list) and len(size_quantities) > 1:
        qa_flags.append("multi_size_inventory")

    labels, label_basis = condition_labels
    condition_code = _text(listing.get("condition"))
    condition_label = labels.get(condition_code.lower()) if condition_code else None
    if condition_code:
        row["condition_raw"] = condition_code
        row["condition_details"] = condition_label
        if condition_label is None:
            qa_flags.append(f"condition_code_unmapped:{condition_code}")

    colors = [
        _text(entry.get("name"))
        for entry in listing.get("colors") or []
        if isinstance(entry, dict)
    ]
    colors = [c for c in colors if c]
    if colors:
        row["colors"] = "; ".join(colors)

    # --- platform tags stay separate from NLP terms ---------------------
    style_tags = [t for t in (_text(t) for t in listing.get("style_tags") or []) if t]
    description = row["description"] or ""
    body_hashtags = adapter.RX_HASHTAG.findall(description) if description else []
    tags = style_tags + [t for t in body_hashtags if t not in style_tags]
    if tags:
        row["hashtags_style_tags"] = "; ".join(tags)

    # --- timestamps ------------------------------------------------------
    listed_source = None
    for candidate in ("first_published_at", "first_available_at", "created_at"):
        if _text(listing.get(candidate)):
            listed_source = candidate
            break
    if listed_source is not None:
        listed_raw = _text(listing.get(listed_source))
        row["listed_at_raw"] = listed_raw
        parsed, precision = _parse_timestamp(listed_raw)
        row["listed_at_precision"] = precision
        if parsed is not None:
            row["listed_at"] = parsed.isoformat()
        else:
            qa_flags.append("listed_at_unparsed")

    updated_raw = _text(listing.get("updated_at"))
    if updated_raw:
        row["updated_at_raw"] = updated_raw
        updated, updated_precision = _parse_timestamp(updated_raw)
        if updated is not None:
            row["updated_at"] = updated.isoformat()
        # The Data Intake sheet has no updated_at_precision column, so the
        # precision is recorded in raw_json rather than invented as one.
        set_extras(row, updated_at_precision=updated_precision)

    # --- engagement and seller ------------------------------------------
    aggregates = (
        listing.get("aggregates") if isinstance(listing.get("aggregates"), dict) else {}
    )
    row["likes_count"] = _count(listing.get("like_count"))
    if row["likes_count"] is None:
        row["likes_count"] = _count(aggregates.get("likes"))
    row["comments_count"] = _count(listing.get("comment_count"))
    if row["comments_count"] is None:
        row["comments_count"] = _count(aggregates.get("comments"))

    # The public seller handle only. Display names and profile pictures are
    # personal data that no metric in the workbook needs, so they are not
    # collected here even though the payload carries them.
    row["seller_id"] = _text(listing.get("creator_username"))

    # --- images ----------------------------------------------------------
    cover = listing.get("cover_shot") if isinstance(listing.get("cover_shot"), dict) else {}
    images: list[str] = []
    for key in ("url_large", "url"):
        url_value = _text(cover.get(key))
        if url_value and url_value not in images:
            images.append(url_value)
            break
    picture_url = _text(listing.get("picture_url"))
    if picture_url and picture_url not in images:
        images.append(picture_url)
    if images:
        row["image_urls"] = "; ".join(images)

    # --- source-native extras and lineage -------------------------------
    pictures = listing.get("pictures")
    set_extras(
        row,
        bulk_parser=BULK_PARSER_VERSION,
        state_path="$_brand.gridData.data[]",
        hub_url=hub_url,
        transport="http_get",
        rendered=False,
        status_raw=_text(listing.get("status")),
        inventory_status_raw=_text(inventory.get("status")),
        status_changed_at_raw=_text(listing.get("status_changed_at")),
        active_item=listing.get("active_item"),
        brand_id=_text(brand_obj.get("id")) or _text(listing.get("brand_id")),
        brand_slug=_text(brand_obj.get("slug")),
        category_legacy_raw=_text(listing.get("category")),
        department_id=_text(department.get("id")),
        category_v2_id=_text(category_v2.get("id")),
        category_features=features or None,
        breadcrumb_path=" > ".join(crumbs) if crumbs else None,
        size_obj=size_obj or None,
        size_system_raw=_text(size_obj.get("size_system")),
        condition_code=condition_code,
        condition_label=condition_label,
        condition_label_basis=label_basis if condition_code else None,
        price_amount_raw=price_amount,
        original_price_amount_raw=listing.get("original_price_amount"),
        first_user_price_amount_raw=listing.get("first_user_price_amount"),
        deal_info=listing.get("deal_info") or None,
        price_drop=listing.get("price_drop") or None,
        aggregates=aggregates or None,
        share_count=_count(listing.get("share_count")),
        creator_id=_text(listing.get("creator_id")),
        creator_username=_text(listing.get("creator_username")),
        picture_count=len(pictures) if isinstance(pictures, list) else None,
        created_at_raw=_text(listing.get("created_at")),
        first_published_at_raw=_text(listing.get("first_published_at")),
        first_available_at_raw=_text(listing.get("first_available_at")),
        listed_at_source=listed_source,
        style_tags=style_tags or None,
        body_hashtags=body_hashtags or None,
        origin_domain=_text(listing.get("origin_domain")),
        destination_domains=listing.get("destination_domains") or None,
    )
    add_note(row, f"bulk_parser=poshmark_brand_hub:{BULK_PARSER_VERSION}; hub={hub_url}")
    set_extras(row, qa_flags=qa_flags)

    parsed = adapter.finalize(row, qa_flags)
    return (parsed.intake_row, list(parsed.qa_flags))


def parse_brand_page(
    html: str,
    url: str,
    observed_at: datetime,
    base_url: str = BASE_URL,
) -> BrandPageResult:
    """Parse every listing in one captured Poshmark brand hub page.

    url is the hub page's own URL, including any max_id cursor, and is
    recorded on every row as raw_json.hub_url so the fetched document
    stays traceable while requested_url/final_url point at the individual
    listing the row describes.

    A page whose state cannot be read yields zero rows and an
    initial_state_missing flag. It never raises and never invents rows.
    """
    state = extract_initial_state(html)
    if state is None:
        return BrandPageResult(page_url=url, qa_flags=["initial_state_missing"])

    brand_state = state.get("$_brand")
    if not isinstance(brand_state, dict):
        return BrandPageResult(
            page_url=url, state_present=True, qa_flags=["brand_state_missing"]
        )

    grid = brand_state.get("gridData")
    grid = grid if isinstance(grid, dict) else {}
    brand_data = brand_state.get("brandData")
    brand_data = brand_data if isinstance(brand_data, dict) else {}

    qa_flags: list[str] = []
    listings = grid.get("data")
    if not isinstance(listings, list):
        listings = []
        qa_flags.append("grid_data_missing")

    adapter = PoshmarkAdapter()
    listing_urls = _listing_urls(html, base_url)
    condition_labels = _condition_labels(state)

    rows: list[dict[str, Any]] = []
    row_flags: dict[str, list[str]] = {}
    skipped = 0
    duplicates = 0
    for entry in listings:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        parsed = _parse_listing(
            entry, url, listing_urls, observed_at, adapter, condition_labels
        )
        if parsed is None:
            skipped += 1
            continue
        row, flags = parsed
        listing_id = row["listing_id"]
        if listing_id in row_flags:
            # One hub page can render the same listing twice (a feature
            # strip plus the grid). Keep the first observation only.
            duplicates += 1
            continue
        rows.append(row)
        row_flags[listing_id] = flags

    if skipped:
        qa_flags.append(f"unusable_listing_objects_{skipped}")
    if duplicates:
        qa_flags.append(f"deduplicated_{duplicates}_repeat_listings")
    if not rows and not qa_flags:
        qa_flags.append("no_listings_on_page")

    count, count_raw, basis = _listings_count(html, grid)
    if basis == "grid_more_total" and count == RESULT_TOTAL_CAP:
        qa_flags.append("listings_count_at_result_cap")

    cursor, cursor_flags = _next_cursor(grid)
    qa_flags.extend(cursor_flags)
    if rows and cursor is None:
        qa_flags.append("no_next_cursor")

    return BrandPageResult(
        rows=rows,
        row_flags=row_flags,
        listings_count=count,
        listings_count_raw=count_raw,
        listings_count_basis=basis,
        next_cursor=cursor,
        brand_display=_text(brand_data.get("brand")) or _text(brand_data.get("display")),
        page_url=url,
        state_present=True,
        qa_flags=qa_flags,
    )


# ---------------------------------------------------------------------------
# harvester
# ---------------------------------------------------------------------------


def brand_page_url(
    brand_slug: str,
    cursor: str | None = None,
    availability: str | None = None,
    base_url: str = BASE_URL,
) -> str:
    """Build one brand hub URL, the only path this module ever requests.

    availability omits the parameter for the site's own default
    ("available") and must otherwise be one of AVAILABILITY_VALUES.
    """
    slug = _text(brand_slug)
    if slug is None:
        raise ValueError("brand_slug is required")
    if availability is not None and availability not in AVAILABILITY_VALUES:
        raise ValueError(
            f"availability {availability!r} is not one of the hub's own filter values: "
            f"{AVAILABILITY_VALUES}"
        )
    # Keep the path identical to the hrefs the site renders (apostrophes
    # and underscores are literal in Poshmark brand slugs).
    url = base_url.rstrip("/") + BRAND_PATH + quote(slug, safe="_-.'&()+")
    params: list[tuple[str, str]] = []
    if availability is not None and availability != "available":
        params.append(("availability", availability))
    if cursor:
        params.append(("max_id", cursor))
    if params:
        url += "?" + urlencode(params)
    return url


class PoshmarkBulkHarvester:
    """Unattended brand hub harvester: many rows per polite request.

    Every dependency is injected so tests never touch the network:

    - client_factory() returns an httpx.Client (tests pass one wired to an
      httpx.MockTransport). The client is created on first use and reused
      for connection pooling; close() or a with block releases it.
    - rate_limiter serializes and paces requests per domain, honors
      Retry-After, retries only transient failures, and raises StopRoute
      on 403.

    Nothing here rotates identity, spoofs a user agent, uses a proxy,
    solves a challenge or requests a disallowed path. A refusal or a
    challenge ends the route and is recorded as a blocked observation.
    """

    def __init__(
        self,
        client_factory: Callable[[], Any] | None = None,
        rate_limiter: DomainRateLimiter | None = None,
        *,
        user_agent: str = USER_AGENT,
        base_url: str = BASE_URL,
        source: str = SOURCE,
        availability: str | None = None,
        access_basis: AccessBasis | str = AccessBasis.PUBLIC_PAGE_PERMITTED,
        capture_method: CaptureMethod | str = PoshmarkAdapter.CAPTURE_METHOD,
        timeout: float = 30.0,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if availability is not None and availability not in AVAILABILITY_VALUES:
            raise ValueError(
                f"availability {availability!r} is not one of the hub's own filter "
                f"values: {AVAILABILITY_VALUES}"
            )
        self.client_factory = client_factory or self._default_client_factory
        self.rate_limiter = rate_limiter or DomainRateLimiter()
        self.user_agent = user_agent
        self.base_url = base_url
        self.source = source
        self.availability = availability
        self.access_basis = (
            access_basis.value if isinstance(access_basis, AccessBasis) else str(access_basis)
        )
        self.capture_method = (
            capture_method.value
            if isinstance(capture_method, CaptureMethod)
            else str(capture_method)
        )
        self.timeout = float(timeout)
        self._clock = clock
        self._client: Any | None = None
        self.outcomes: list[PageOutcome] = []

    # ---- plumbing --------------------------------------------------

    def _default_client_factory(self) -> Any:
        """A plain httpx client with the honest research User-Agent."""
        import httpx

        return httpx.Client(
            headers={"User-Agent": self.user_agent},
            timeout=self.timeout,
            follow_redirects=True,
        )

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self.client_factory()
        return self._client

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None and hasattr(client, "close"):
            client.close()

    def __enter__(self) -> "PoshmarkBulkHarvester":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _send(self, url: str) -> Any:
        return self.client.get(url, headers={"User-Agent": self.user_agent})

    def _record(
        self,
        url: str,
        cursor: str | None,
        http_status: int | None,
        result_status: ResultStatus | str,
        listings_parsed: int = 0,
        note: str = "",
        qa_flags: list[str] | None = None,
    ) -> PageOutcome:
        outcome = PageOutcome(
            source=self.source,
            url=url,
            cursor=cursor,
            http_status=http_status,
            result_status=ResultStatus(result_status).value,
            listings_parsed=listings_parsed,
            access_basis=self.access_basis,
            capture_method=self.capture_method,
            user_agent=self.user_agent,
            attempted_at=self._clock(),
            note=note,
            qa_flags=list(qa_flags or ()),
        )
        self.outcomes.append(outcome)
        return outcome

    # ---- fetching --------------------------------------------------

    def fetch_brand_page(
        self, brand_slug: str, cursor: str | None = None
    ) -> FetchedPage:
        """Fetch one brand hub page, or refuse and stop the route.

        A 403 raises StopRoute from the rate limiter (no retry), and a
        challenge body raises StopRoute too, so an interstitial is never
        parsed as content.
        """
        url = brand_page_url(
            brand_slug, cursor=cursor, availability=self.availability, base_url=self.base_url
        )
        response = self.rate_limiter.fetch(url, self._send)
        status = getattr(response, "status_code", None)
        body = getattr(response, "text", "") or ""

        from fmi.capture.browser import PageClass, classify_page

        if classify_page(status, body) is PageClass.CHALLENGE:
            self._record(
                url,
                cursor,
                status,
                ResultStatus.BLOCKED,
                note="challenge or interstitial page; never retried as content",
                qa_flags=["challenge_page"],
            )
            raise StopRoute(
                f"{url!r} returned a challenge or interstitial page (status {status}); "
                "this is a stop condition for the route, never content to parse."
            )
        return FetchedPage(url=url, cursor=cursor, http_status=status, html=body)

    def harvest_brand(
        self,
        brand_slug: str,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_listings: int | None = None,
        observed_at: datetime | None = None,
    ) -> Iterator[BrandPageResult]:
        """Yield brand hub pages, following the max_id cursor.

        Stops on: a repeated or absent cursor, an empty page, a non-200
        response, max_pages, or max_listings. Stops the route entirely on a
        403 or a challenge, which propagate as StopRoute after the blocked
        outcome has been recorded.

        Every page yields one outcome in self.outcomes, recorded before the
        page is handed to the caller so an abandoned iteration still leaves
        the attempt on the record.
        """
        cursor: str | None = None
        requested: set[str] = set()
        seen_ids: set[str] = set()
        harvested = 0

        for _ in range(max(1, int(max_pages))):
            fetched = self.fetch_brand_page(brand_slug, cursor)
            moment = observed_at or self._clock()
            result = parse_brand_page(
                fetched.html, fetched.url, moment, base_url=self.base_url
            )

            repeats = sum(1 for row in result.rows if row["listing_id"] in seen_ids)
            if repeats:
                result.qa_flags.append(f"listing_ids_repeated_across_pages_{repeats}")
            seen_ids.update(row["listing_id"] for row in result.rows)

            self._record(
                fetched.url,
                cursor,
                fetched.http_status,
                self._result_status_for(fetched.http_status, result),
                listings_parsed=result.listings_parsed,
                qa_flags=result.qa_flags,
            )
            yield result

            if not result.rows:
                break
            harvested += result.listings_parsed
            if max_listings is not None and harvested >= max_listings:
                break
            if fetched.http_status != 200:
                break
            nxt = result.next_cursor
            if not nxt or nxt == cursor or nxt in requested:
                break
            requested.add(nxt)
            cursor = nxt

    @staticmethod
    def _result_status_for(
        http_status: int | None, result: BrandPageResult
    ) -> ResultStatus:
        """Controlled result status for one page attempt."""
        if http_status is None or http_status >= 400:
            return ResultStatus.SKIPPED
        if not result.state_present:
            return ResultStatus.VALIDATION_FAILED
        if not result.rows:
            return ResultStatus.PARTIAL
        if result.listings_parsed < PAGE_SIZE:
            return ResultStatus.PARTIAL
        return ResultStatus.SUCCESS
