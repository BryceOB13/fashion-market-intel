"""Vestiaire Collective item page adapter (Source Mappings sheet, Vestiaire rows).

Turns one rendered public Vestiaire item page (active or sold) into the
flat Data Intake row. Calibrated 2026-07-23 against the live site
(https://us.vestiairecollective.com, both the workbook's cited active and
sold examples): Vestiaire is also a Next.js application and embeds the
full product record as a __NEXT_DATA__ payload
(props.pageProps.product), verified live to carry id, name, price and
regularPrice (currency plus integer cents), sold, reserved,
creationDate, soldDate, size, brand, material, color, condition,
universe, category (with parent), subcategory and a structured seller
object.

- Live inspection of the cited sold example
  (https://us.vestiairecollective.com/.../multicolour-wool-jean-paul-gaultier-jacket-39834051.shtml)
  shows the payload carries an exact soldDate ISO timestamp (verified:
  "2024-01-17T09:28:10Z"), contradicting the Source Overview sheet's
  documented limitation ("Sold page exposes sold price but not an exact
  sold date"). The never-sold_at rule is relaxed specifically for
  Vestiaire, gated on the payload actually supplying soldDate; the
  JSON-LD fallback path still never emits sold_at.
- creationDate is likewise an exact ISO timestamp (verified:
  "2024-09-20T22:15:41Z" on the active example), stored as listed_at
  with precision "exact" rather than the "Online since" date-only text
  the workbook's Source Mappings sheet anticipated.
- Prices are integer cents in a fixed currency field, not display text
  requiring locale-aware parsing; the formatted string is retained in
  raw_json for provenance.
- The brand, material, color, condition, category and subcategory
  fields are structured objects with stable names, not CSS-class text
  extraction (live inspection showed the guessed classes do not exist
  on the production DOM, which uses build-hashed classes).
- Seller type is read from the payload's seller.type field when
  present; the account-vs-individual distinction is preserved raw.

When __NEXT_DATA__ is absent, the adapter falls back to JSON-LD for
name, brand and price and otherwise leaves fields None rather than
guessing.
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
)
from fmi.vocab.controlled_values import ListingStatus, SellerType, TimestampPrecision


class VestiaireAdapter(SourceAdapter):
    """Vestiaire Collective public item pages, active and sold state grains."""

    SOURCE: ClassVar[str] = "Vestiaire"
    ADAPTER_VERSION: ClassVar[str] = "2026.07.2"
    # Live-verified 2026-07-23: the __NEXT_DATA__ payload can carry an
    # exact soldDate timestamp (see module docstring). The JSON-LD
    # fallback path never sets sold_at.
    EMITS_SOLD_AT: ClassVar[bool] = True

    # Versioned selector constants (LLM and Exa sheet, step 17 change control).
    RX_URL_LISTING_ID: ClassVar[re.Pattern[str]] = re.compile(r"-(\d+)\.shtml")

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []

        next_data = extract_next_data(html)
        product = dig(next_data, "props", "pageProps", "product")
        if isinstance(product, dict):
            self._parse_from_next_data(row, qa_flags, product, url)
        else:
            self._parse_from_json_ld_fallback(row, qa_flags, html, url)
            qa_flags.append("next_data_unavailable")

        return self.finalize(row, qa_flags)

    def _parse_from_next_data(
        self, row: dict[str, Any], qa_flags: list[str], product: dict, url: str
    ) -> None:
        product_id = product.get("id")
        url_match = self.RX_URL_LISTING_ID.search(url)
        url_id = url_match.group(1) if url_match else None
        row["listing_id"] = str(product_id) if product_id is not None else url_id
        set_extras(row, listing_id_from_url=url_id)

        row["item_name"] = product.get("name")

        brand = dig(product, "brand")
        if isinstance(brand, dict) and brand.get("name"):
            row["brand_raw"] = brand["name"]
            row["brand"] = brand["name"]

        universe = dig(product, "universe", "name")
        category = dig(product, "category", "name")
        parent_category = dig(product, "category", "parent", "name")
        subcategory = dig(product, "subcategory", "name")
        row["department"] = universe
        row["category"] = parent_category or category
        row["subcategory"] = subcategory or category if parent_category else subcategory
        set_extras(row, category_leaf=category)

        size = dig(product, "size", "size")
        if size:
            row["size_label"] = size
            row["size_system"] = infer_size_system(size)
        set_extras(row, size_standard=dig(product, "size", "standard"))

        condition = dig(product, "condition", "description")
        if condition:
            row["condition_raw"] = condition

        color = dig(product, "color", "name")
        if color:
            row["colors"] = color
        material = dig(product, "material", "name")
        if material:
            row["materials"] = material

        self._set_exact_time(row, "listed_at", product.get("creationDate"))

        is_sold = bool(product.get("sold"))
        currency = dig(product, "price", "currency") or dig(product, "regularPrice", "currency")
        if is_sold:
            row["status"] = ListingStatus.SOLD.value
            cents = dig(product, "price", "cents")
            if cents is not None:
                row["sold_price"] = self._cents_to_amount(cents)
                row["currency"] = currency
            sold_date = product.get("soldDate")
            if self._set_exact_time(row, "sold_at", sold_date):
                add_note(row, "sold_at from __NEXT_DATA__ payload, live-verified exact")
            else:
                row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
        elif product.get("reserved"):
            row["status"] = ListingStatus.RESERVED.value
        else:
            row["status"] = ListingStatus.ACTIVE.value
            cents = dig(product, "price", "cents")
            if cents is not None:
                row["asking_price"] = self._cents_to_amount(cents)
                row["currency"] = currency

        regular_cents = dig(product, "regularPrice", "cents")
        if regular_cents is not None:
            row["original_price"] = self._cents_to_amount(regular_cents)

        seller = product.get("seller")
        if isinstance(seller, dict):
            row["seller_location_text"] = seller.get("country") or seller.get("city")
            seller_type_raw = seller.get("type")
            if seller_type_raw == "professional":
                row["seller_type"] = SellerType.PROFESSIONAL.value
            elif seller_type_raw:
                row["seller_type"] = SellerType.INDIVIDUAL.value
            set_extras(row, seller_type_raw=seller_type_raw)

    @staticmethod
    def _set_exact_time(row: dict[str, Any], column_prefix: str, raw_iso: Any) -> bool:
        if not raw_iso or not isinstance(raw_iso, str):
            return False
        row[f"{column_prefix}_raw"] = raw_iso
        row[column_prefix] = raw_iso
        precision_column = f"{column_prefix}_precision"
        if precision_column in row:
            row[precision_column] = TimestampPrecision.EXACT.value
        return True

    @staticmethod
    def _cents_to_amount(cents: int) -> str:
        text = format(cents / 100, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text

    def _parse_from_json_ld_fallback(
        self, row: dict[str, Any], qa_flags: list[str], html: str, url: str
    ) -> None:
        url_match = self.RX_URL_LISTING_ID.search(url)
        if url_match:
            row["listing_id"] = url_match.group(1)

        product = find_json_ld(html, "Product")
        if not isinstance(product, dict):
            row["status"] = ListingStatus.UNKNOWN.value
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
            row["asking_price"] = str(offers["price"])
            currency = offers.get("priceCurrency")
            if currency:
                row["currency"] = currency
        else:
            row["status"] = ListingStatus.UNKNOWN.value
        row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
