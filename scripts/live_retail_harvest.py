#!/usr/bin/env python3
"""Live brand-direct retail prices, straight from each brand's own storefront.

    WHY THIS SOURCE EXISTS

A retail reference has to be live to be useful. The earlier retailer
reference was read from Internet Archive captures (a median 378 days old
when measured 2026-08-05), and there is no automated origin route for
that retailer. That archive route is retired. This is its replacement: the brands themselves,
live.

Shopify publishes a storefront product endpoint at /products.json on every
shop that has not switched it off. It is the same document the shop serves
to any visitor, it is JSON rather than HTML, and it needs no browser, no
credential and no rendering. Measured 2026-08-05: 27 of 33 probed brands
answer 200 with current data.

    WHY IT BEATS THE ARCHIVE FOR THE PRODUCT

Prices are current instead of 2-6 days stale; compare_at_price is a live
markdown signal; `available` is a live stock signal; published_at gives
new-arrival detection; and body_html carries marketing prose AND fiber
composition AND country of origin in one blob, which is the field that
lets manufacturing and marketing be inspected against each other.

    WHAT ONE ROW MEANS

One row is ONE PRODUCT observed live at fetch time, not one variant.

asking_price is the CURRENT RETAIL ASK for that product in the shop's own
currency -- the lowest price among variants that are actually purchasable,
because a price attached to a sold-out size is not a price anyone can pay.
original_price is set only when the shop itself marks the product down
(compare_at_price above the ask); when nothing is marked down it stays
NULL rather than being backfilled with the ask, so a markdown can never be
manufactured by the parser. sold_price is ALWAYS NULL here and there is no
sold_at: this source observes what a brand asks, never what anyone paid.
Retail asks, resale asks and realized sale prices are three different
quantities and this file never lets one stand in for another.

status is 'active' while any variant is purchasable and 'unavailable' when
none is. It is never 'sold'. A stock-out is an inventory fact; 'sold' in
this corpus means a transaction happened, and none is observable here.

    CURRENCY IS MEASURED, NEVER INFERRED

/meta.json on the same shop states the shop's currency, country and name
(verified 2026-08-05 on all 27 responders). It is fetched once per brand
per run and the answer is recorded on every row. This matters more than it
looks: the 2026-08-05 probe reported Norse Projects at a median variant
price of "1300" and reading that as dollars would have put a EUR190 sweater
in the corpus as a $1,300 one. Measured, Norse Projects is DKK, Wax London
GBP, Paloma Wool and Nomasei EUR. Guessing currency from a TLD is exactly
the conflation the house rule forbids, so the roster below carries no
guessed currencies -- every one was read from the shop.

    PACING

Brands are walked by a small bounded pool, but DomainRateLimiter holds one
lock per host, so a given shop is only ever touched by one request at a
time with at least --delay seconds between them (default 1.0). Retry-After
is honored. A 403 raises StopRoute and a 429 that survives the limiter's
deferrals both STOP that brand for the run: the brand is recorded as
blocked and is not fetched again in that run.

    STORAGE GOES THROUGH THE MERGE CORE, NOT AROUND IT

Documents are written to Parquet and handed to
fmi.capture.ingestion.merge_core via the LIVE_RETAIL MergeSource below.
That buys the four properties a hand-written INSERT does not: evidence in
raw_observations before anything is parsed, a snapshot written only when
(asking_price, status, sold_price) actually changed, an enrich-only
identity upsert, and a constant number of statements per window. GOAT and
the browser collectors each had a private write path before the extraction
and each inherited none of it; this source does not repeat that.

    KNOWN GAP, RECORDED NOT HIDDEN

merge_core's listing upsert writes a fixed column set that does NOT include
materials, colors, product_id, size_system, sku_style_code or country_code,
although resale_listings has all six. The intake row populates them anyway
so the day merge_core's column list widens this source needs no change. In
the meantime composition and country of origin are NOT lost: body_html is
stored verbatim in raw_observations.raw_json and also written to
resale_listings.description, so both are queryable today.

    CAPTURE METHOD

capture_method is 'http_get', which is already in
fmi.vocab.controlled_values.CaptureMethod and is honest here: a plain HTTP
GET of a public endpoint the shop serves to everyone, parsed as sent, with
no browser and no script execution. No vocabulary deviation is required;
the manifest records the endpoint anyway so the claim is checkable.

Run:
    python scripts/live_retail_harvest.py --max-pages 2
    python scripts/live_retail_harvest.py --brands corridor-nyc,wax-london
    python scripts/live_retail_harvest.py --dry-run          # fetch, no DB
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "src"))

import httpx
from dotenv import load_dotenv

from fmi.capture.adapters.base import visible_text
from fmi.capture.ingestion.merge_core import MergeSource, merge_incremental
from fmi.capture.ingestion.observations import close_capture_run, open_capture_run
from fmi.capture.rate_limit import DomainRateLimiter, StopRoute
from fmi.vocab.controlled_values import (
    AccessBasis,
    CaptureMethod,
    ListingStatus,
    ResultStatus,
)

SOURCE = "LiveRetail"
RUN_NAMESPACE = "fmi:live_retail"

# A contact string in the UA is the courtesy that makes this route
# auditable from the other side: a shop owner who wants it to stop has an
# address to write to instead of a silent robot to block. The address is the
# operator's, so it comes from the environment and a run without one refuses
# to start rather than sending an identity nobody can reach.
CONTACT_ENV = "FMI_OPERATOR_CONTACT"


def user_agent() -> str:
    """The self-identifying User-Agent, built from FMI_OPERATOR_CONTACT."""
    contact = os.environ.get(CONTACT_ENV, "").strip()
    if not contact:
        raise RuntimeError(
            f"{CONTACT_ENV} is not set. Set it to an address a shop owner can "
            "write to (an email or a URL); it is sent in the User-Agent."
        )
    return f"fmi-live-retail/1.0 (+research; contact {contact})"

# The endpoint's own page cap. Asking for more silently returns 250, so the
# walk pages with ?page=N and stops on the first short page.
PAGE_LIMIT = 250

DEFAULT_RAW_DIR = _REPO_ROOT / "data" / "raw" / "live_retail"


# ---------------------------------------------------------------------------
# brand roster
# ---------------------------------------------------------------------------
#
# Measured 2026-08-05 against /meta.json and /products.json on every host
# below. `currency` and `country` are what the shop states about itself, not
# what the domain suffix suggests. Hosts with no route are kept in the roster
# with their measured failure so a later run can tell "we never tried" from
# "we tried and it does not answer" -- the distinction the SSENSE origin
# probe existed to make.
#
# NOTE: two hostnames in the original 2026-08-05 probe order were wrong and
# are corrected here from measurement. Left Field NYC answers on
# leftfieldnyc.com (www. is a ConnectError, so the probe's 202-product
# reading came from the apex host). Satta returns a RemoteProtocolError on
# satta.cc rather than the recorded 404.

BRAND_ROSTER: tuple[dict[str, Any], ...] = (
    {"slug": "aime-leon-dore", "name": "Aimé Leon Dore", "host": "aimeleondore.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "noah", "name": "Noah NYC", "host": "noahny.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "corridor-nyc", "name": "Corridor", "host": "corridornyc.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "wax-london", "name": "Wax London", "host": "waxlondon.com", "currency": "GBP", "country": "GB", "live": True},
    {"slug": "stussy", "name": "Stüssy", "host": "www.stussy.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "story-mfg", "name": "Story mfg.", "host": "storymfg.com", "currency": "GBP", "country": "GB", "live": True},
    {"slug": "bode", "name": "BODE", "host": "bode.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "drakes", "name": "Drake's", "host": "www.drakes.com", "currency": "GBP", "country": "GB", "live": True},
    {"slug": "18-east", "name": "18 East", "host": "18east.co", "currency": "USD", "country": "US", "live": True},
    {"slug": "taylor-stitch", "name": "Taylor Stitch", "host": "www.taylorstitch.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "rowing-blazers", "name": "Rowing Blazers", "host": "rowingblazers.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "percival", "name": "Percival", "host": "percivalclo.com", "currency": "GBP", "country": "GB", "live": True},
    {"slug": "universal-works", "name": "Universal Works", "host": "universalworks.co.uk", "currency": "GBP", "country": "GB", "live": True},
    {"slug": "oliver-spencer", "name": "Oliver Spencer", "host": "oliverspencer.co.uk", "currency": "GBP", "country": "GB", "live": True},
    {"slug": "folk", "name": "Folk", "host": "www.folkclothing.com", "currency": "GBP", "country": "GB", "live": True},
    {"slug": "ymc", "name": "You Must Create", "host": "youmustcreate.com", "currency": "GBP", "country": "GB", "live": True},
    {"slug": "norse-projects", "name": "Norse Projects", "host": "norseprojects.com", "currency": "DKK", "country": "DK", "live": True},
    {"slug": "dehen-1920", "name": "Dehen 1920", "host": "dehen1920.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "3sixteen", "name": "3sixteen", "host": "www.3sixteen.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "iron-heart", "name": "Iron Heart", "host": "www.ironheart.co.uk", "currency": "GBP", "country": "GB", "live": True},
    {"slug": "freenote-cloth", "name": "Freenote Cloth", "host": "freenotecloth.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "paloma-wool", "name": "Paloma Wool", "host": "palomawool.com", "currency": "EUR", "country": "ES", "live": True},
    {"slug": "alex-mill", "name": "Alex Mill", "host": "www.alexmill.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "lisa-says-gah", "name": "Lisa Says Gah", "host": "lisasaysgah.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "left-field-nyc", "name": "Left Field NYC", "host": "leftfieldnyc.com", "currency": "USD", "country": "US", "live": True},
    {"slug": "nomasei", "name": "Nomasei", "host": "nomasei.com", "currency": "EUR", "country": "FR", "live": True},
    {"slug": "ginew", "name": "Ginew", "host": "www.ginewusa.com", "currency": "USD", "country": "US", "live": True},
    # Not live. Recorded with the measured reason; not collected.
    {"slug": "todd-snyder", "name": "Todd Snyder", "host": "www.toddsnyder.com", "currency": None, "country": "US", "live": False, "reason": "403: no storefront JSON route (measured 2026-08-05)"},
    {"slug": "buck-mason", "name": "Buck Mason", "host": "www.buckmason.com", "currency": None, "country": "US", "live": False, "reason": "404: endpoint disabled (measured 2026-08-05)"},
    {"slug": "satta", "name": "Satta", "host": "satta.cc", "currency": None, "country": "GB", "live": False, "reason": "RemoteProtocolError (measured 2026-08-05)"},
    {"slug": "wythe", "name": "Wythe", "host": "wytheny.com", "currency": None, "country": "US", "live": False, "reason": "ConnectTimeout (measured 2026-08-05)"},
    {"slug": "kardo", "name": "Kardo", "host": "kardostudio.com", "currency": None, "country": "IN", "live": False, "reason": "ConnectError: host does not resolve (measured 2026-08-05)"},
    {"slug": "blluemsa", "name": "Blluemsa", "host": "blluemsa.com", "currency": None, "country": "KR", "live": False, "reason": "ConnectError: host does not resolve (measured 2026-08-05)"},
)


def _slugify(name: str) -> str:
    """Registry name -> Hive partition key. Stable, readable, filesystem-safe."""
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or "unknown"


def _resolve_registry() -> tuple[list[dict], str]:
    """Prefer the shared registry module; fall back to the roster above.

    fmi.capture.brands.live_retail is the registry's permanent home and is
    the authority on hosts and currencies. Its entries are frozen
    LiveRetailBrand dataclasses, flattened here into the dict shape the
    fetch loop uses, with the partition slug derived from the registry NAME
    rather than the host -- a shop that moves hosts must not silently start
    writing into a second partition for the same brand.

    Whichever source supplied the roster is recorded in the capture-run
    manifest under `bindings`, so no run is ambiguous about where it came
    from.
    """
    try:
        from fmi.capture.brands import live_retail as registry  # type: ignore
    except ImportError:
        return list(BRAND_ROSTER), "inline:scripts/live_retail_harvest.py:BRAND_ROSTER"

    factory = getattr(registry, "live_brands", None)
    entries = factory() if callable(factory) else None
    if not entries:
        print(
            "NOTE: fmi.capture.brands.live_retail imported but live_brands() "
            "returned nothing; using the inline roster and recording the "
            "deviation in the manifest.",
            file=sys.stderr,
        )
        return list(BRAND_ROSTER), "inline:registry_present_but_empty"

    url_builder = getattr(registry, "products_json_url", None)
    roster: list[dict] = []
    for entry in entries:
        roster.append({
            "slug": _slugify(entry.name),
            "name": entry.name,
            "host": entry.host,
            "currency": entry.currency,
            "country": None,
            "live": True,
            # Bound per brand so the registry stays the single authority on
            # how its own URLs are shaped.
            "url_for": (
                (lambda page, _e=entry: url_builder(_e, page=page, limit=PAGE_LIMIT))
                if callable(url_builder) else None
            ),
        })
    return roster, "fmi.capture.brands.live_retail"


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

# Fiber composition as shops actually write it: "82% Cotton", "100 % Wool",
# "60% Organic Cotton". A bare percentage with no fiber word after it is not
# a composition (it is a discount), hence the required alphabetic run.
RX_COMPOSITION = re.compile(r"\b(\d{1,3})\s*%\s*([A-Za-z][A-Za-z'\-]{2,}(?:\s+[A-Za-z][A-Za-z'\-]{2,}){0,2})")

# Deliberately narrow: ONLY "Made in X" is read as country of manufacture.
# Norse Projects, for one, writes "Designed in Denmark, and meticulously
# assembled in Europe" (measured 2026-08-05) -- a design origin and a
# continent, neither of which is a country of manufacture. Widening this
# pattern to catch such phrasing would put marketing geography into a
# manufacturing field, which is precisely the conflation this source exists
# to let an analyst detect rather than commit. A brand that does not state
# "Made in" simply scores 0 for made-in coverage, and that zero is the
# finding.
RX_MADE_IN = re.compile(r"\bMade\s+in\s+(?:the\s+)?([A-Z][A-Za-z\.\-]*(?:\s+[A-Z][A-Za-z\.\-]*){0,3})")


def _dec(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def extract_composition(body_text: str) -> list[str]:
    """Fiber percentages as the shop stated them, deduped, order preserved."""
    seen: list[str] = []
    for percent, fiber in RX_COMPOSITION.findall(body_text):
        entry = f"{percent}% {fiber.strip()}"
        if entry not in seen:
            seen.append(entry)
    return seen


def extract_made_in(body_text: str) -> str | None:
    match = RX_MADE_IN.search(body_text)
    return match.group(1).strip(" .") if match else None


def normalize_product(envelope: dict, _path: Path | None = None) -> dict | None:
    """One /products.json product -> one intake row. See module docstring.

    The envelope is what the writer stored: the product verbatim under
    "product", with the brand facts this document does not carry about
    itself (host, currency read from /meta.json) under underscore keys.
    Returns None for a product with no purchasable identity, because a row
    that asserts nothing is worse than no row.
    """
    product = envelope.get("product") or {}
    brand = envelope.get("_brand") or {}
    product_id = product.get("id")
    handle = product.get("handle")
    if not product_id or not handle:
        return None

    host = brand.get("host") or ""
    variants = [v for v in (product.get("variants") or []) if isinstance(v, dict)]
    available = [v for v in variants if v.get("available")]

    # The ask is the cheapest price a visitor can actually pay right now.
    # Falling back to the full variant set when nothing is purchasable keeps
    # a price reference on a sold-out product without pretending it is
    # buyable -- status carries that fact instead.
    priced = [p for p in (_dec(v.get("price")) for v in (available or variants)) if p is not None]
    asking_price = min(priced) if priced else None

    # A zero price is not a retail price reference, and this endpoint serves
    # more than garments. Measured 2026-08-05: 174 of 10,860 products across
    # the roster price at 0.00, almost all of them Left Field NYC store
    # utilities -- "Shipping", "Vegan Patch", "darn jeans" (a repair
    # service), "ecxchange". Storing those as a $0 ask would put a price
    # nobody charges into a table the collection prices against. Skipped and
    # counted, following the SSENSE harvest's parsed_no_retail_price rule.
    if asking_price is None or asking_price <= 0:
        return None

    # A markdown only exists when the shop says so. compare_at_price is null
    # on full-price goods, and a compare_at at or below the ask is stale shop
    # data, not a markdown -- both stay NULL rather than inventing an MSRP.
    compares = [c for c in (_dec(v.get("compare_at_price")) for v in (available or variants)) if c is not None]
    original_price = max(compares) if compares else None
    if original_price is not None and asking_price is not None and original_price <= asking_price:
        original_price = None

    body_html = product.get("body_html") or ""
    body_text = visible_text(body_html) if body_html else ""
    composition = extract_composition(body_text)
    made_in = extract_made_in(body_text)

    colors: list[str] = []
    for option in product.get("options") or []:
        if str(option.get("name", "")).strip().lower() in {"color", "colour"}:
            colors = [str(v) for v in (option.get("values") or [])]

    # `brand` is the REGISTRY name, never the payload's `vendor`. On these
    # shops vendor names the mill or maker, not the label: measured
    # 2026-08-05, Corridor NYC's 250 products carry 20 distinct vendors
    # ("Real" 42, "Original Madras Trading Co. (OMTC)" 36, "Siena" 34,
    # "Alpafina" 25) and only 25 of them say "Corridor". Keying brand on
    # vendor would shatter one catalogue into twenty brands that do not
    # exist and make every brand-level aggregate wrong. Vendor is kept in
    # brand_raw, where it is a genuinely useful manufacturing signal --
    # which mill made which garment -- rather than a broken identity.
    vendor = (product.get("vendor") or "").strip()
    return {
        # Namespaced on the host so two shops can never collide on a
        # Shopify product id, which is only unique within a shop.
        "listing_id": f"{host}:{product_id}",
        "product_id": str(product_id),
        "item_name": (product.get("title") or "").strip() or None,
        "brand": brand.get("name"),
        "brand_name": vendor or None,  # -> resale_listings.brand_raw
        "description": body_html or None,
        "category": (product.get("product_type") or "").strip() or None,
        "colors": colors or None,
        "materials": composition or None,
        "country_code": made_in,
        "sku_style_code": (available or variants)[0].get("sku") if (available or variants) else None,
        "canonical_url": f"https://{host}/products/{handle}",
        "status": ListingStatus.ACTIVE.value if available else ListingStatus.UNAVAILABLE.value,
        "asking_price": asking_price,
        "original_price": original_price,
        # Never set. This source observes an ask, never a transaction.
        "sold_price": None,
        "currency": brand.get("currency"),
        "listed_at": _dt(product.get("published_at")),
        "updated_at": _dt(product.get("updated_at")),
        "image_urls": [str(i.get("src")) for i in (product.get("images") or []) if i.get("src")] or None,
        # Deliberately absent: observed_at comes from the Parquet column, not
        # from the document (write_parquet explains why it cannot live here).
        # merge_core falls back to that column when the row omits it.
    }


def _resolve_parser():
    """Prefer Task A's adapter; otherwise use normalize_product above.

    One named entry point only: ShopifyStorefrontAdapter.parse_product.
    """
    try:
        from fmi.capture.adapters.shopify_storefront import (  # type: ignore
            ShopifyStorefrontAdapter,
        )
    except ImportError:
        return normalize_product, "inline:scripts/live_retail_harvest.py:normalize_product"
    adapter = ShopifyStorefrontAdapter()
    entry = getattr(adapter, "parse_product", None)
    if not callable(entry):
        print(
            "NOTE: ShopifyStorefrontAdapter has no parse_product(); using the "
            "inline normalizer and recording the deviation in the manifest.",
            file=sys.stderr,
        )
        return normalize_product, "inline:adapter_present_without_parse_product"

    def _delegate(envelope: dict, path: Path | None = None) -> dict | None:
        return entry(envelope.get("product") or {}, brand=envelope.get("_brand") or {},
                     observed_at=_dt(envelope.get("_observed_at")))

    return _delegate, "fmi.capture.adapters.shopify_storefront"


# Resolved once at import so the flow and the CLI agree, and so the merge
# config below binds the same callable the fetch phase measured with.
_PARSER, PARSER_BINDING = _resolve_parser()


def _fallback_canonical_url(row: dict) -> str:
    # merge_core requires this; every row this source produces already
    # carries a canonical_url, so reaching here means the parser changed
    # under us and the URL must still be reconstructible from identity.
    listing_id = str(row["listing_id"])
    host, _, product_id = listing_id.partition(":")
    return f"https://{host}/products/{product_id}"


LIVE_RETAIL = MergeSource(
    source=SOURCE,
    capture_method=CaptureMethod.HTTP_GET.value,
    run_namespace=RUN_NAMESPACE,
    normalize=lambda envelope, path: _PARSER(envelope, path),
    fallback_canonical_url=_fallback_canonical_url,
    # Set, unlike Grailed's None: this source has no stored observation ids
    # to preserve, and namespacing means a LiveRetail document can never
    # collide with another source that happens to share a listing_id and
    # byte-identical content.
    observation_namespace=SOURCE,
    access_basis=AccessBasis.PUBLIC_PAGE_PERMITTED.value,
)


# ---------------------------------------------------------------------------
# fetching
# ---------------------------------------------------------------------------


class BrandBlocked(RuntimeError):
    """A 403 or a surviving 429. The brand stops for this run, full stop."""


def _fetch_meta(client: httpx.Client, limiter: DomainRateLimiter, host: str) -> dict:
    """The shop's own statement of its currency and country.

    Fetched live every run rather than trusted from the roster, because a
    shop that re-bases its prices into another currency would otherwise
    keep publishing into the corpus under the old one.
    """
    url = f"https://{host}/meta.json"
    response = limiter.fetch(url, lambda u: client.get(u))
    if response.status_code == 429:
        raise BrandBlocked(f"429 on {url} after honoring Retry-After")
    if response.status_code != 200:
        return {}
    try:
        return response.json()
    except ValueError:
        return {}


def fetch_brand(
    brand: dict,
    client: httpx.Client,
    limiter: DomainRateLimiter,
    max_pages: int,
) -> dict:
    """Walk one shop's product pages. Returns a per-brand result record."""
    host = brand["host"]
    result: dict[str, Any] = {
        "slug": brand["slug"], "host": host, "pages": 0, "products": 0,
        "status": "ok", "reason": None, "currency": brand.get("currency"),
        "envelopes": [],
    }
    try:
        meta = _fetch_meta(client, limiter, host)
        stated = meta.get("currency")
        if stated:
            if brand.get("currency") and stated != brand["currency"]:
                result["currency_drift"] = {"roster": brand["currency"], "live": stated}
            result["currency"] = stated

        # The registry builds its own URLs when it can, so the shape of a
        # catalogue request stays defined in one place.
        url_for = brand.get("url_for")
        for page in range(1, max_pages + 1):
            url = (
                url_for(page) if callable(url_for)
                else f"https://{host}/products.json?limit={PAGE_LIMIT}&page={page}"
            )
            response = limiter.fetch(url, lambda u: client.get(u))
            if response.status_code == 429:
                raise BrandBlocked(f"429 on {url} after honoring Retry-After")
            if response.status_code != 200:
                result["status"] = "http_error"
                result["reason"] = f"HTTP {response.status_code} on page {page}"
                break
            try:
                products = (response.json() or {}).get("products") or []
            except ValueError as exc:
                result["status"] = "decode_error"
                result["reason"] = f"page {page}: {exc}"
                break

            observed_at = datetime.now(timezone.utc)
            for product in products:
                result["envelopes"].append({
                    "_shape": "shopify_storefront_products_json_v1",
                    "_brand": {
                        "slug": brand["slug"], "name": brand.get("name"),
                        "host": host, "currency": result["currency"],
                        "country": meta.get("country") or brand.get("country"),
                        "shop_name": meta.get("name"),
                        "myshopify_domain": meta.get("myshopify_domain"),
                    },
                    # Page-agnostic on purpose: see write_parquet. The page a
                    # product happened to land on is a fact about today's
                    # catalogue ordering, not about the product.
                    "_endpoint": f"https://{host}/products.json",
                    "_observed_at": observed_at.isoformat(),
                    "product": product,
                })
            result["pages"] = page
            result["products"] += len(products)
            # A short page is the end of the catalog. Trusting nbPages-style
            # metadata is not an option: this endpoint publishes none.
            if len(products) < PAGE_LIMIT:
                break
    except StopRoute as exc:
        result["status"] = "blocked"
        result["reason"] = f"403 stop condition: {exc}"
    except BrandBlocked as exc:
        result["status"] = "blocked"
        result["reason"] = str(exc)
    except Exception as exc:  # noqa: BLE001 - one shop is not the run
        result["status"] = "error"
        result["reason"] = f"{type(exc).__name__}: {exc}"
    return result


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------


def write_parquet(envelopes: Iterable[dict], destination: Path) -> int:
    """Write envelopes in the two columns merge_core reads: raw_json, observed_at."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    rows = list(envelopes)
    if not rows:
        return 0
    destination.parent.mkdir(parents=True, exist_ok=True)

    # _observed_at rides the envelope in memory but is STRIPPED from the
    # stored document and written to its own column instead.
    #
    # This is load-bearing, not tidiness. merge_core derives observation_id
    # from listing_id + sha256(raw_json), and that hash exists to answer one
    # question: did the SOURCE change? A fetch timestamp we generated
    # ourselves changes on every run by construction, so leaving it inside
    # the hashed document would make all ~11k products look new every single
    # day -- re-inserting the whole catalogue into raw_observations daily and
    # destroying the change gate that makes this source cheap to run. With it
    # stripped, an unchanged product hashes identically tomorrow and is
    # correctly recognised as already stored.
    observed = [_dt(e.get("_observed_at")) for e in rows]
    documents = [{k: v for k, v in e.items() if k != "_observed_at"} for e in rows]
    table = pa.table({
        "raw_json": [
            json.dumps(d, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            for d in documents
        ],
        "observed_at": observed,
    })
    # Write then rename, so a reader globbing the directory can never pick up
    # a half-written file -- the merge takes a directory, not a file list.
    temporary = destination.with_suffix(f".{uuid.uuid4().hex}.tmp")
    pq.write_table(table, str(temporary), compression="snappy")
    temporary.rename(destination)
    return len(rows)


def coverage(envelopes: Iterable[dict]) -> dict[str, Any]:
    """Composition and made-in coverage over the fetched products.

    This is the metric that justifies the source: body_html is the only
    field in the corpus that states fiber content and country of origin
    next to the marketing copy that sells them.
    """
    total = composed = made = storable = marked_down = 0
    for envelope in envelopes:
        product = envelope.get("product") or {}
        total += 1
        text = visible_text(product.get("body_html") or "")
        if extract_composition(text):
            composed += 1
        if extract_made_in(text):
            made += 1
        # The real parser, not a stand-in, so this measures what is actually
        # stored rather than what a second implementation would have stored.
        row = _PARSER(envelope, None)
        if row:
            storable += 1
            if row.get("original_price") is not None:
                marked_down += 1
    pct = lambda n: round(n / total * 100, 1) if total else 0.0  # noqa: E731
    return {
        "products": total,
        # composition_pct counts products stating fiber PERCENTAGES. Fiber
        # named without a percentage ("Merino wool yarn", YMC; "Portuguese
        # wool and cotton") is deliberately not counted: it is a different,
        # weaker claim, and folding it in would quietly redefine the metric.
        "with_composition": composed, "composition_pct": pct(composed),
        "with_made_in": made, "made_in_pct": pct(made),
        "storable": storable, "storable_pct": pct(storable),
        "skipped_no_price": total - storable,
        "marked_down": marked_down, "marked_down_pct": pct(marked_down),
    }


def _connect():
    import psycopg

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError(
            "DATABASE_URL is not set. Refusing to run: connect() would fall "
            "back to DuckDB, which is not the corpus."
        )
    return psycopg.connect(dsn)


# ---------------------------------------------------------------------------
# harvest
# ---------------------------------------------------------------------------


def harvest(
    *,
    max_pages: int = 4,
    delay: float = 1.0,
    workers: int = 4,
    slugs: list[str] | None = None,
    raw_dir: Path = DEFAULT_RAW_DIR,
    db_path: str | Path = ":memory:",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Fetch every live brand and merge the result. Returns a report dict.

    Importable so the Prefect flow calls exactly what the CLI calls; there
    is no second code path that only production ever exercises.
    """
    if delay < 1.0:
        raise ValueError("refusing delay < 1.0s: the pacing rule is >=1s per host")
    agent = user_agent()

    roster, registry_binding = _resolve_registry()
    brands = [b for b in roster if b.get("live")]
    if slugs:
        wanted = {s.strip() for s in slugs if s.strip()}
        brands = [b for b in brands if b["slug"] in wanted]
    if not brands:
        raise RuntimeError("no live brands selected; refusing to open an empty run")

    run_started = datetime.now(timezone.utc)
    bindings = {"registry": registry_binding, "parser": PARSER_BINDING}
    if registry_binding.startswith("inline") or PARSER_BINDING.startswith("inline"):
        print(f"BINDINGS: {json.dumps(bindings)}", file=sys.stderr)

    # The capture run is opened BEFORE any fetching, so documents collected
    # by a run that dies mid-walk still have a parent to point at. The
    # connection is then CLOSED for the duration of the walk: holding a
    # connection across a multi-minute HTTP crawl risks a dropped socket
    # and an orphaned open run row.
    capture_id: str | None = None
    if not dry_run:
        conn = _connect()
        try:
            capture_id = open_capture_run(
                conn,
                source=SOURCE,
                capture_method=CaptureMethod.HTTP_GET.value,
                access_basis=AccessBasis.PUBLIC_PAGE_PERMITTED.value,
                manifest={
                    "endpoint": "https://<host>/products.json?limit=250&page=N",
                    "currency_endpoint": "https://<host>/meta.json",
                    "bindings": bindings,
                    "brands_planned": [b["slug"] for b in brands],
                    "delay_seconds": delay,
                    "max_pages": max_pages,
                    "workers": workers,
                    "capture_method_note": (
                        "http_get is already in CaptureMethod; no vocabulary "
                        "deviation. Plain GET of the shop's public storefront "
                        "product endpoint, parsed as sent, no browser."
                    ),
                    "user_agent": agent,
                },
            )
        finally:
            conn.close()

    # run_id IS the capture_id: capture_uuid() returns a value that already
    # parses as a UUID unchanged, so merge_core finds this run row already
    # open and updates it instead of inserting a second one for the same run.
    run_id = capture_id or str(uuid.uuid4())

    limiter = DomainRateLimiter(delay_seconds=delay, max_retries=2)
    results: list[dict] = []
    with httpx.Client(
        timeout=httpx.Timeout(30.0, connect=15.0),
        follow_redirects=True,
        headers={"User-Agent": agent, "Accept": "application/json"},
    ) as client:
        # Bounded pool over BRANDS. Different brands are different hosts, and
        # the limiter holds one lock per host, so no shop ever sees two
        # concurrent requests even if the roster were to list one twice.
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [
                pool.submit(fetch_brand, brand, client, limiter, max_pages)
                for brand in brands
            ]
            for future in futures:
                result = future.result()
                results.append(result)
                print(
                    f"  {result['slug']:<16} {result['status']:<12} "
                    f"pages={result['pages']} products={result['products']} "
                    f"{result['currency'] or '?'}"
                    + (f"  [{result['reason']}]" if result["reason"] else ""),
                    flush=True,
                )

    scrape_date = run_started.date().isoformat()
    written = 0
    # --dry-run means "touch nothing", and that includes the filesystem. An
    # earlier revision wrote the Parquet before checking the flag, so a
    # measurement run left a run_id directory behind that no capture_runs row
    # accounted for -- an orphan on disk is the same defect as an orphan run.
    if not dry_run:
        for result in results:
            if not result["envelopes"]:
                continue
            destination = (
                Path(raw_dir) / f"brand={result['slug']}"
                / f"scrape_date={scrape_date}" / f"run_id={run_id}"
                / f"{result['slug']}-{result['pages']}p.parquet"
            )
            written += write_parquet(result["envelopes"], destination)

    all_envelopes = [e for r in results for e in r["envelopes"]]
    per_brand_coverage = {
        r["slug"]: coverage(r["envelopes"]) for r in results if r["envelopes"]
    }
    report: dict[str, Any] = {
        "run_id": run_id,
        "source": SOURCE,
        "bindings": bindings,
        "brands_planned": len(brands),
        "brands_ok": sum(1 for r in results if r["status"] == "ok"),
        "brands_blocked": [r["slug"] for r in results if r["status"] == "blocked"],
        "brands_failed": [
            {"slug": r["slug"], "status": r["status"], "reason": r["reason"]}
            for r in results if r["status"] not in ("ok", "blocked")
        ],
        "currency_drift": {
            r["slug"]: r["currency_drift"] for r in results if r.get("currency_drift")
        },
        "products_fetched": len(all_envelopes),
        "documents_written": written,  # 0 under --dry-run, by construction
        "coverage_overall": coverage(all_envelopes),
        "coverage_per_brand": per_brand_coverage,
        "raw_dir": str(Path(raw_dir)),
        "delay_seconds": delay,
        "max_pages": max_pages,
        "merge_counts": {},
    }

    if dry_run:
        report["result_status"] = "skipped"
        report["note"] = "--dry-run: fetched and measured, nothing stored"
        return report

    # A run where every brand was blocked is BLOCKED, not partial: the
    # distinction is what tells a stop condition apart from a bad day.
    if report["brands_ok"] == 0 and report["brands_blocked"]:
        run_status = ResultStatus.BLOCKED.value
    elif report["brands_ok"] == len(brands):
        run_status = ResultStatus.SUCCESS.value
    else:
        run_status = ResultStatus.PARTIAL.value

    merge_error: str | None = None
    if written:
        try:
            report["merge_counts"] = merge_incremental(
                run_id,
                Path(raw_dir) / f"brand=*/scrape_date={scrape_date}/run_id={run_id}/*.parquet",
                db_path,
                config=LIVE_RETAIL,
            )
        except Exception as exc:  # noqa: BLE001 - the run row must still close
            merge_error = f"{type(exc).__name__}: {exc}"
            run_status = ResultStatus.VALIDATION_FAILED.value
            report["merge_error"] = merge_error
            print(f"merge failed: {merge_error}", file=sys.stderr)

    # Close the run on a FRESH connection. The one that opened it is long
    # gone, and the merge's connection may itself have been dropped -- the
    # close must not ride on either.
    if capture_id:
        conn = _connect()
        try:
            close_capture_run(
                conn, capture_id, result_status=run_status,
                manifest={
                    **{k: v for k, v in report.items() if k != "coverage_per_brand"},
                    "coverage_per_brand": per_brand_coverage,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        finally:
            conn.close()

    report["result_status"] = run_status
    return report


def main() -> int:
    # Run time, not import time: importing a script must not publish .env
    # into os.environ (tests import scripts/; see tests/conftest.py).
    load_dotenv(_REPO_ROOT / ".env")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--max-pages", type=int, default=4,
                    help="pages of 250 products per brand before stopping")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="minimum seconds between requests to the SAME host (>=1.0)")
    ap.add_argument("--workers", type=int, default=4,
                    help="brands fetched concurrently; one host is never shared")
    ap.add_argument("--brands", default="",
                    help="comma-separated slugs; default is every live brand")
    ap.add_argument("--raw-dir", default=str(DEFAULT_RAW_DIR))
    ap.add_argument("--db-path", default=":memory:",
                    help="DuckDB path; ignored when DATABASE_URL selects Neon")
    ap.add_argument("--dry-run", action="store_true",
                    help="fetch and measure coverage, write nothing")
    args = ap.parse_args()

    try:
        report = harvest(
            max_pages=args.max_pages,
            delay=args.delay,
            workers=args.workers,
            slugs=args.brands.split(",") if args.brands else None,
            raw_dir=Path(args.raw_dir),
            db_path=args.db_path,
            dry_run=args.dry_run,
        )
    except (RuntimeError, ValueError) as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2

    print("\nREPORT " + json.dumps(report, default=str))
    return 0 if report.get("result_status") in (
        ResultStatus.SUCCESS.value, ResultStatus.PARTIAL.value, "skipped"
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
