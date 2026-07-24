"""Depop product page adapter (Source Mappings sheet, Depop rows).

Turns one rendered public Depop product page into the flat Data Intake
row, covering only the fields the workbook maps to the public page
grain. Decisions taken directly from the workbook:

- Sold events come exclusively from the authorized seller sales CSV
  (Source Mappings, sold_at/sold_price rows, availability E), handled
  by fmi.capture.imports.depop_sales_csv. This page adapter therefore
  NEVER emits sold_at and never emits sold_price: a sold-marked public
  page yields status "sold" with the displayed amount kept raw only,
  because the public page does not establish transaction price/time
  semantics.
- The description is seller-authored and preserved verbatim; hashtags
  found in it fill hashtags_style_tags while NLP term extraction stays
  a separate stage (Source Mappings, description/tags row).
- Seller review/sold counts are snapshot metrics, kept raw in raw_json
  (Source Mappings, seller_metrics row).
- Prices are parsed locale-aware (Source Mappings, price/currency row).
- Buyer identity is never touched here; it exists only in the CSV
  import path with its own exclusion/hash rule.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, ClassVar

from fmi.capture.adapters.base import (
    AdapterContractError,
    ParsedObservation,
    SourceAdapter,
    class_fragment,
    class_fragments,
    infer_size_system,
    labeled_value,
    set_extras,
    set_money,
    visible_text,
)
from fmi.vocab.controlled_values import ListingStatus, TimestampPrecision


class DepopAdapter(SourceAdapter):
    """Depop public product pages; sold facts stay with the CSV import."""

    SOURCE: ClassVar[str] = "Depop"
    ADAPTER_VERSION: ClassVar[str] = "2026.08.1"

    # Versioned selector constants (LLM and Exa sheet, step 17 change control).
    RX_URL_LISTING_ID: ClassVar[re.Pattern[str]] = re.compile(r"/products/([^/?#]+)")
    RX_HASHTAG: ClassVar[re.Pattern[str]] = re.compile(r"#\w[\w-]*")
    CLASS_PRICE: ClassVar[str] = "product-price"
    CLASS_DESCRIPTION: ClassVar[str] = "product-description"
    CLASS_SELLER: ClassVar[str] = "shop-username"
    CLASS_SELLER_METRIC: ClassVar[str] = "seller-metric"
    CLASS_SOLD_MARKER: ClassVar[str] = "sold-marker"
    LABEL_SIZE: ClassVar[str] = "Size"
    LABEL_CONDITION: ClassVar[str] = "Condition"
    LABELS_COLOR: ClassVar[tuple[str, ...]] = ("Colour", "Color")
    LABEL_CATEGORY: ClassVar[str] = "Category"

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []
        text = visible_text(html)

        url_match = self.RX_URL_LISTING_ID.search(url)
        if url_match:
            row["listing_id"] = url_match.group(1)

        description = class_fragment(html, self.CLASS_DESCRIPTION)
        row["description"] = description
        hashtags = self.RX_HASHTAG.findall(description) if description else []
        if hashtags:
            row["hashtags_style_tags"] = "; ".join(hashtags)
            set_extras(row, body_hashtags=hashtags)

        seller = class_fragment(html, self.CLASS_SELLER)
        if seller:
            row["seller_id"] = seller.lstrip("@")
            set_extras(row, seller_display=seller)

        seller_metrics = class_fragments(html, self.CLASS_SELLER_METRIC)
        if seller_metrics:
            set_extras(row, seller_metrics_raw=seller_metrics)

        size = labeled_value(text, self.LABEL_SIZE)
        if size:
            row["size_label"] = size
            row["size_system"] = infer_size_system(size)
        row["condition_raw"] = labeled_value(text, self.LABEL_CONDITION)
        for label in self.LABELS_COLOR:
            color = labeled_value(text, label)
            if color:
                row["colors"] = color
                break
        row["category"] = labeled_value(text, self.LABEL_CATEGORY)

        # Never-rule: the public page yields no sale facts. The displayed
        # amount on a sold-marked page is kept raw only; sold_price and
        # sold_at belong to the authorized sales CSV import.
        price_fragment = class_fragment(html, self.CLASS_PRICE)
        if class_fragment(html, self.CLASS_SOLD_MARKER):
            row["status"] = ListingStatus.SOLD.value
            row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
            qa_flags.append("sold_page_price_unmapped")
            if price_fragment:
                set_extras(row, displayed_price_raw=price_fragment)
        else:
            row["status"] = ListingStatus.ACTIVE.value
            set_money(row, "asking_price", price_fragment, qa_flags)
            if price_fragment:
                set_extras(row, asking_price_raw=price_fragment)

        return self.finalize(row, qa_flags)

    def finalize(self, row: dict[str, Any], qa_flags: list[str]) -> ParsedObservation:
        """Enforce that public Depop pages never establish sale facts."""
        if row.get("sold_price") is not None or row.get("sold_at") is not None:
            raise AdapterContractError(
                "Depop: public pages never emit sold_price or sold_at; "
                "Depop transaction facts come only from an authorized seller CSV"
            )
        return super().finalize(row, qa_flags)
