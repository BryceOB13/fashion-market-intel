"""GOAT product page adapter (Source Mappings sheet, GOAT rows).

Turns one rendered public GOAT product page into the flat Data Intake
row at PRODUCT grain, the public grain of this source (Source Overview,
GOAT row). Calibrated 2026-07-23 against the live site
(https://www.goat.com/sneakers/air-jordan-1-mid-bg-speckle-554725-049):
GOAT is also a Next.js application and embeds product identity, taxonomy,
reference-price, offer-bound, and inventory-summary metadata in
``props.pageProps.productTemplate``. Those product-template price fields
are not the live buy bar. This structured payload is preferred over guessed
CSS class lookups, which live inspection showed do not exist on the
production DOM.

Decisions taken directly from the workbook, preserved from the original
design:

- source_record_type is "product" and identity is the URL product slug
  (Source Mappings, product_id row); no listing_id is emitted.
- Brand and model/title are normalized separately; SKU is the strong
  cross-market matching key.
- The product template is identity and reference metadata, not the live buy
  bar. GOAT's deployed client separately requests
  `/web-api/v1/product_variants/buy_bar_data` and computes each size and
  condition's Best Price from `lowestPriceCents.amount`. Summary fields on
  `productTemplate` are retained raw but never mapped to asks.
- `specialDisplayPriceCents` is a retail/reference benchmark: GOAT's checkout
  code compares a listing price against it to derive `underRetail`. It is not
  a lowest ask and remains source metadata rather than transaction truth.
- Sale events are never fabricated: no sold_price or sold_at is ever
  emitted from this source (Source Mappings, sale_event row: do not
  create transaction rows from an activity label without verified
  price/time semantics).

When __NEXT_DATA__ is absent, the adapter falls back to JSON-LD for name
and brand and otherwise leaves fields None rather than guessing.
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
    set_extras,
)
from fmi.vocab.controlled_values import ListingStatus, SourceRecordType


class GoatAdapter(SourceAdapter):
    """GOAT public product pages at product/SKU grain."""

    SOURCE: ClassVar[str] = "GOAT"
    # The rendered product template does not contain authoritative live asks.
    # GOAT's deployed client fetches those separately at variant grain.
    QA_VARIANT_PRICES_REQUIRED: ClassVar[str] = "variant_price_endpoint_required"
    QA_LEGACY_PRICE_FIELDS: ClassVar[str] = "legacy_summary_price_unverified"
    QA_REFERENCE_PRICE: ClassVar[str] = "reference_retail_price_observed"
    ADAPTER_VERSION: ClassVar[str] = "2026.08.1"
    SOURCE_RECORD_TYPE: ClassVar[str] = SourceRecordType.PRODUCT.value

    # Versioned selector constants (LLM and Exa sheet, step 17 change control).
    RX_URL_PRODUCT_SLUG: ClassVar[re.Pattern[str]] = re.compile(
        r"/([a-z0-9][a-z0-9-]*)/?(?:[?#].*)?$"
    )

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []

        slug_match = self.RX_URL_PRODUCT_SLUG.search(url)
        if slug_match:
            row["product_id"] = slug_match.group(1)

        next_data = extract_next_data(html)
        product = dig(next_data, "props", "pageProps", "productTemplate")
        if isinstance(product, dict):
            self._parse_from_next_data(row, qa_flags, product)
        else:
            self._parse_from_json_ld_fallback(row, html)
            qa_flags.append("next_data_unavailable")

        return self.finalize(row, qa_flags)

    def _parse_from_next_data(
        self, row: dict[str, Any], qa_flags: list[str], product: dict
    ) -> None:
        row["item_name"] = product.get("name")
        brand = product.get("brandName")
        if brand:
            row["brand_raw"] = brand
            row["brand"] = brand
        row["sku_style_code"] = product.get("sku")
        row["category"] = product.get("productCategory")

        designer = product.get("designer")
        if designer:
            row["designer_names"] = designer
        color = product.get("color")
        if color:
            row["colors"] = color
        upper_material = product.get("upperMaterial")
        if upper_material:
            row["materials"] = upper_material

        set_extras(
            row,
            nickname=product.get("nickname"),
            slug=product.get("slug"),
            silhouette=product.get("silhouette"),
            gender=product.get("gender"),
            season=product.get("season"),
        )

        price_metadata = {
            key: product.get(key)
            for key in (
                "lowestPriceCents",
                "newLowestPriceCents",
                "usedLowestPriceCents",
                "specialDisplayPriceCents",
                "localizedSpecialDisplayPriceCents",
                "specialType",
                "minimumOfferCents",
                "maximumOfferCents",
                "isOfferable",
                "sellingCount",
                "usedForSaleCount",
                "withDefectForSaleCount",
            )
            if product.get(key) is not None
        }
        set_extras(row, goat_price_metadata=price_metadata)

        # GOAT's own deployed client does not use productTemplate's summary
        # fields to build its buy bar. It requests variant-level inventory from
        # /web-api/v1/product_variants/buy_bar_data and chooses each size and
        # condition's Best Price from lowestPriceCents.amount. This page adapter
        # has no such response, so it must never turn these legacy summaries or
        # the retail comparison benchmark into an ask.
        row["status"] = ListingStatus.UNKNOWN.value
        qa_flags.append(self.QA_VARIANT_PRICES_REQUIRED)
        add_note(
            row,
            "live asks require GOAT buy_bar_data at variant grain; "
            "productTemplate price fields are metadata only",
        )

        legacy_prices = (
            product.get("lowestPriceCents"),
            product.get("newLowestPriceCents"),
            product.get("usedLowestPriceCents"),
        )
        if any(value not in (None, 0) for value in legacy_prices):
            qa_flags.append(self.QA_LEGACY_PRICE_FIELDS)

        localized_reference = product.get("localizedSpecialDisplayPriceCents")
        if product.get("specialDisplayPriceCents") is not None or isinstance(
            localized_reference, dict
        ):
            qa_flags.append(self.QA_REFERENCE_PRICE)
            add_note(
                row,
                "specialDisplayPriceCents is GOAT's retail/reference comparison "
                "benchmark, not a lowest ask",
            )

    def _parse_from_json_ld_fallback(self, row: dict[str, Any], html: str) -> None:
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
        row["status"] = ListingStatus.UNKNOWN.value
