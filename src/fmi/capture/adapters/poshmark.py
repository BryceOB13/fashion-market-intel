"""Poshmark listing page adapter (Source Mappings sheet, Poshmark rows).

Turns one rendered public Poshmark listing page (active or sold) into
the flat Data Intake row. Decisions taken directly from the workbook:

- The displayed price is interpreted through the explicit sold status
  observed at the same time (Source Mappings, asking_or_sold_price
  row): with an explicit sold state it maps to sold_price, otherwise it
  is the ask. Title decorations alone never set the status (Source
  Mappings, status row).
- The second displayed price is usually original/retail and maps to
  original_price with its label context retained (Source Mappings,
  original_price row).
- Platform style tags and body hashtags are kept separate from
  NLP-extracted terms: they fill hashtags_style_tags while term_phrases
  stays NULL for the extraction stage (Source Mappings, style_tags row).
- ISO/trade/non-inventory titles raise the iso_or_trade_title QA flag
  (Source Mappings, item_name row; Source Overview, Poshmark
  limitations).
- Exact sale time is not observed publicly: sold pages never emit
  sold_at, and sold_at_precision is "unknown".
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import ClassVar

from fmi.capture.adapters.base import (
    ParsedObservation,
    SourceAdapter,
    class_fragment,
    class_fragments,
    labeled_line,
    parse_breadcrumbs,
    parse_count,
    set_extras,
    set_money,
    visible_text,
)
from fmi.vocab.controlled_values import ListingStatus, TimestampPrecision


class PoshmarkAdapter(SourceAdapter):
    """Poshmark public listing pages, active and sold state grains."""

    SOURCE: ClassVar[str] = "Poshmark"
    ADAPTER_VERSION: ClassVar[str] = "2026.07.1"

    # Versioned selector constants (LLM and Exa sheet, step 17 change control).
    RX_URL_LISTING_ID: ClassVar[re.Pattern[str]] = re.compile(
        r"([0-9a-f]{24})(?:[/?#].*)?$"
    )
    RX_SOLD_STATE: ClassVar[re.Pattern[str]] = re.compile(
        r"this item is sold", re.IGNORECASE
    )
    RX_NOT_FOR_SALE_STATE: ClassVar[re.Pattern[str]] = re.compile(
        r"^not for sale$", re.IGNORECASE | re.MULTILINE
    )
    RX_ISO_TRADE_TITLE: ClassVar[re.Pattern[str]] = re.compile(
        r"\biso\b|\bin search of\b|\btrade\b|\bnot for sale\b|\bnfs\b|\blooking for\b",
        re.IGNORECASE,
    )
    RX_HASHTAG: ClassVar[re.Pattern[str]] = re.compile(r"#\w[\w-]*")
    CLASS_TITLE: ClassVar[str] = "listing-title"
    CLASS_BRAND: ClassVar[str] = "listing-brand"
    CLASS_PRICE: ClassVar[str] = "listing-price"
    CLASS_ORIGINAL_PRICE: ClassVar[str] = "listing-price-original"
    CLASS_SOLD_BANNER: ClassVar[str] = "sold-banner"
    CLASS_DESCRIPTION: ClassVar[str] = "listing-description"
    CLASS_STYLE_TAG: ClassVar[str] = "style-tag"
    CLASS_LIKES: ClassVar[str] = "likes-count"
    CLASS_COMMENTS: ClassVar[str] = "comments-count"
    CLASS_SELLER_STAT: ClassVar[str] = "seller-stat"
    LABEL_UPDATED: ClassVar[str] = "Updated"

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []
        text = visible_text(html)

        # Identity is the ID embedded in the canonical URL; the full URL is
        # already retained in requested_url/final_url (mapping notes).
        url_match = self.RX_URL_LISTING_ID.search(url)
        if url_match:
            row["listing_id"] = url_match.group(1)

        title = class_fragment(html, self.CLASS_TITLE)
        row["item_name"] = title
        if title and self.RX_ISO_TRADE_TITLE.search(title):
            qa_flags.append("iso_or_trade_title")

        brand = class_fragment(html, self.CLASS_BRAND)
        if brand:
            row["brand_raw"] = brand
            row["brand"] = brand

        crumbs = parse_breadcrumbs(html)
        if crumbs:
            row["department"] = crumbs[0]
            if len(crumbs) > 1:
                row["category"] = crumbs[1]
            if len(crumbs) > 2:
                row["subcategory"] = crumbs[2]
            set_extras(row, breadcrumb_path=" > ".join(crumbs))

        # Explicit status, never title decorations alone (mapping notes).
        sold_banner = class_fragment(html, self.CLASS_SOLD_BANNER)
        is_sold = bool(sold_banner) or bool(self.RX_SOLD_STATE.search(text))
        not_for_sale = bool(self.RX_NOT_FOR_SALE_STATE.search(text))
        price_fragment = class_fragment(html, self.CLASS_PRICE)
        if is_sold:
            # Displayed price interpreted via the explicit sold status at
            # the same observation; sale time is not exposed publicly.
            row["status"] = ListingStatus.SOLD.value
            row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
            set_money(row, "sold_price", price_fragment, qa_flags)
            set_extras(row, status_state_raw=sold_banner or "This item is sold")
        elif not_for_sale:
            row["status"] = ListingStatus.UNAVAILABLE.value
            qa_flags.append("not_for_sale_state")
            if price_fragment:
                set_extras(row, unlabeled_price_raw=price_fragment)
        else:
            row["status"] = ListingStatus.ACTIVE.value
            set_money(row, "asking_price", price_fragment, qa_flags)
        original_fragment = class_fragment(html, self.CLASS_ORIGINAL_PRICE)
        set_money(row, "original_price", original_fragment, qa_flags)
        if original_fragment:
            set_extras(row, original_price_raw=original_fragment)

        # Platform tags stay separate from NLP terms: term_phrases is left
        # NULL here on purpose (Source Mappings, style_tags row).
        style_tags = class_fragments(html, self.CLASS_STYLE_TAG)
        description = class_fragment(html, self.CLASS_DESCRIPTION)
        body_hashtags = self.RX_HASHTAG.findall(description) if description else []
        tags = style_tags + [tag for tag in body_hashtags if tag not in style_tags]
        if tags:
            row["hashtags_style_tags"] = "; ".join(tags)
            set_extras(row, style_tags=style_tags or None, body_hashtags=body_hashtags or None)

        row["likes_count"] = parse_count(class_fragment(html, self.CLASS_LIKES))
        row["comments_count"] = parse_count(class_fragment(html, self.CLASS_COMMENTS))

        # Updated text may be partial/relative; keep the raw text only.
        self.set_relative_time(row, "updated_at", labeled_line(text, self.LABEL_UPDATED))

        # Seller activity metrics are snapshot measures, not transactions.
        seller_stats = class_fragments(html, self.CLASS_SELLER_STAT)
        if seller_stats:
            set_extras(row, seller_metrics_raw=seller_stats)

        return self.finalize(row, qa_flags)
