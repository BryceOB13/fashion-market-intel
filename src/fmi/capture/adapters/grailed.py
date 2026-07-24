"""Grailed listing page adapter (Source Mappings sheet, Grailed rows).

Turns one rendered public Grailed listing page (active or sold) into the
flat Data Intake row. Calibrated 2026-07-23 against the live site: Grailed
is a Next.js application and every listing page embeds the full listing
record as a __NEXT_DATA__ hydration payload (props.pageProps.listing).
That payload is verified, live-observed to be far richer than the
Source Overview sheet's documented limitation suggested:

- The workbook's Source Overview says "Public sold pages generally do not
  expose an exact sold timestamp." Live inspection of the cited sold
  example (https://www.grailed.com/listings/57328985-dior-dior-mirror-jeans)
  shows the __NEXT_DATA__ payload DOES carry an exact soldAt ISO
  timestamp (verified: "2024-03-09T11:27:42.320Z"). This is not an
  inferred or guessed value; it is the same JSON Grailed's own server
  sends to every visitor's browser for React hydration, the same trust
  level as the JSON-LD block the original design already relied on. The
  never-sold_at rule is therefore relaxed specifically for Grailed, only
  when the payload supplies soldAt directly; a page without a resolvable
  __NEXT_DATA__ payload still leaves sold_at NULL rather than guessing.
- createdAt and priceUpdatedAt are likewise exact ISO timestamps in the
  payload (not the relative "Posted 3 months ago" text the workbook
  anticipated), so listed_at and updated_at are stored with precision
  "exact" when the payload supplies them.
- The displayed listing ID can differ from the payload's own id when a
  listing has been reposted (repostId): both are retained, the payload
  id wins for listing_id, and a mismatch raises listing_id_mismatch,
  same intent as the original URL-vs-displayed-ID check.
- Brand, size, condition, department, category, subcategory, seller
  identity and location all come directly from typed payload fields
  rather than guessed CSS class lookups, which live inspection showed do
  not exist on the production DOM (Grailed's classes are build-hashed).
- An ask is still never copied into sold_price, and asking_price is only
  populated on an active (sold == false) listing; SourceAdapter.finalize
  continues to enforce that sold_price requires an explicit sold status.

When __NEXT_DATA__ is absent (a future redesign, or a page fetched
without JS execution), the adapter falls back to JSON-LD for name, brand
and price, and otherwise leaves fields None rather than guessing.

Collection uses the publicly exposed Grailed Algolia search endpoint.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, ClassVar

from fmi.capture.adapters.base import (
    ParsedObservation,
    SourceAdapter,
    add_note,
    dig,
    extract_next_data,
    find_json_ld,
    infer_size_system,
    set_extras,
    set_money,
)
from fmi.vocab.controlled_values import ListingStatus, TimestampPrecision


class GrailedAdapter(SourceAdapter):
    """Grailed public listing pages, active and sold state grains."""

    SOURCE: ClassVar[str] = "Grailed"
    ADAPTER_VERSION: ClassVar[str] = "2026.07.2"
    # Live-verified 2026-07-23: the __NEXT_DATA__ payload can carry an
    # exact soldAt timestamp (see module docstring). The JSON-LD fallback
    # path never sets sold_at, so this is an occasional field, not a
    # guarantee; finalize() still forbids sold_price without status=sold.
    EMITS_SOLD_AT: ClassVar[bool] = True

    # Versioned selector constants (LLM and Exa sheet, step 17 change control).
    RX_URL_LISTING_ID: ClassVar[re.Pattern[str]] = re.compile(r"/listings/(\d+)")

    @staticmethod
    def discover_listing_urls(html: str, base_url: str = "https://www.grailed.com") -> list[str]:
        """Listing URLs appearing on a rendered designer/search/browse page.

        This helper remains useful for browser captures: it reads the
        listing anchors present in already-rendered HTML and performs no
        requests of its own.
        """
        hrefs = re.findall(r'href="(/listings/[^"]+)"', html)
        seen: dict[str, None] = {}
        for href in hrefs:
            path = href.split("?", 1)[0]
            seen.setdefault(base_url.rstrip("/") + path, None)
        return list(seen)

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []

        next_data = extract_next_data(html)
        listing = dig(next_data, "props", "pageProps", "listing")
        if isinstance(listing, dict):
            self._parse_from_next_data(row, qa_flags, listing, url)
        else:
            self._parse_from_json_ld_fallback(row, qa_flags, html, url)
            qa_flags.append("next_data_unavailable")

        return self.finalize(row, qa_flags)

    def _parse_from_next_data(
        self, row: dict[str, Any], qa_flags: list[str], listing: dict, url: str
    ) -> None:
        payload_id = listing.get("id")
        url_match = self.RX_URL_LISTING_ID.search(url)
        url_id = url_match.group(1) if url_match else None
        row["listing_id"] = str(payload_id) if payload_id is not None else url_id
        set_extras(row, listing_id_payload=payload_id, listing_id_from_url=url_id)
        if payload_id is not None and url_id and str(payload_id) != url_id:
            qa_flags.append("listing_id_mismatch")
            add_note(row, "listing appears reposted; payload id differs from URL id")

        row["item_name"] = listing.get("title")

        designer_names = listing.get("designerNames")
        if designer_names:
            row["brand_raw"] = designer_names
            row["brand"] = designer_names.split(",")[0].strip()
            set_extras(row, designers=listing.get("designers"))

        row["department"] = listing.get("department")
        row["category"] = listing.get("category")
        row["subcategory"] = listing.get("subcategory")
        set_extras(row, category_path=listing.get("categoryPath"))

        size_label = listing.get("prettySize") or listing.get("size")
        if size_label:
            row["size_label"] = size_label
            row["size_system"] = infer_size_system(size_label)
        set_extras(row, exact_size=listing.get("exactSize"))

        row["condition_raw"] = listing.get("condition")

        # Exact payload timestamps, not the relative text the source
        # mappings anticipated: precision "exact" when present.
        self._set_exact_time(row, "listed_at", listing.get("createdAt"))
        self._set_exact_time(row, "updated_at", listing.get("priceUpdatedAt"))

        is_sold = bool(listing.get("sold"))
        if is_sold:
            row["status"] = ListingStatus.SOLD.value
            sold_price = listing.get("soldPrice")
            if sold_price:
                row["sold_price"] = str(sold_price)
                row["currency"] = row["currency"] or "USD"
            # Live-verified: the payload carries an exact sold timestamp
            # (see module docstring); use it only when actually present.
            sold_at_raw = listing.get("soldAt")
            if self._set_exact_time(row, "sold_at", sold_at_raw):
                add_note(row, "sold_at from __NEXT_DATA__ payload, live-verified exact")
            else:
                row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
        else:
            row["status"] = ListingStatus.ACTIVE.value
            price = listing.get("price")
            if price:
                set_money(row, "asking_price", str(price), qa_flags)
                row["currency"] = row["currency"] or "USD"

        seller = listing.get("seller")
        if isinstance(seller, dict):
            row["seller_id"] = seller.get("username") or (
                str(seller.get("id")) if seller.get("id") is not None else None
            )
            row["seller_location_text"] = seller.get("location")

        if listing.get("hidden") or listing.get("deleted"):
            qa_flags.append("listing_hidden_or_deleted")

    @staticmethod
    def _set_exact_time(row: dict[str, Any], column_prefix: str, raw_iso: Any) -> bool:
        """Store a payload ISO timestamp as exact; returns True when set."""
        if not raw_iso or not isinstance(raw_iso, str):
            return False
        row[f"{column_prefix}_raw"] = raw_iso
        row[column_prefix] = raw_iso
        precision_column = f"{column_prefix}_precision"
        if precision_column in row:
            row[precision_column] = TimestampPrecision.EXACT.value
        return True

    def _parse_from_json_ld_fallback(
        self, row: dict[str, Any], qa_flags: list[str], html: str, url: str
    ) -> None:
        """Degraded path when __NEXT_DATA__ cannot be parsed.

        Uses only the JSON-LD Product block, which the live site also
        confirmed carries name, brand and an offer price. Never emits
        sold_at on this path: without the payload there is no source
        support for an exact sale time.
        """
        url_match = self.RX_URL_LISTING_ID.search(url)
        if url_match:
            row["listing_id"] = url_match.group(1)

        product = find_json_ld(html, "Product")
        if not isinstance(product, dict):
            return
        row["item_name"] = product.get("name")
        brand = product.get("brand")
        if isinstance(brand, dict):
            brand = brand.get("name")
        if brand:
            row["brand_raw"] = str(brand)
            row["brand"] = str(brand)

        offers = product.get("offers")
        if isinstance(offers, list):
            offers = offers[0] if offers else None
        if isinstance(offers, dict) and offers.get("price") is not None:
            row["status"] = ListingStatus.ACTIVE.value
            currency = offers.get("priceCurrency")
            set_money(
                row,
                "asking_price",
                f"{offers['price']} {currency}" if currency else str(offers["price"]),
                qa_flags,
            )
        else:
            row["status"] = ListingStatus.UNKNOWN.value
        row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
