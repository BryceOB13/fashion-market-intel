"""Official brand and retailer page adapter (Source Overview sheet, "Official
brand / retailer pages").

A generic first-party page adapter for collection, campaign, product or
press pages. It captures the marketed language as a cultural document
(source_record_type "article"), not as a resale listing, because retail
copy reflects marketing intent rather than independent reception (Source
Overview, brand/retailer research value and limitations).

Decisions taken directly from the workbook:

- First-party copy is preserved as exact source language in description
  and raw_json; term and inspiration extraction is a separate NLP stage,
  so term_phrases and friends stay NULL here.
- A labeled release date is stored in listed_at with precision "date" and
  the raw date text beside it; an unlabeled or unparsed date leaves
  listed_at NULL rather than guessing (never invent a timestamp).
- The page is timestamped by observed_at and its canonical URL is
  retained, because retail pages change and must be re-derivable.

This source has no Source Mappings rows of its own, so the adapter maps a
small, stable set of first-party fields and keeps everything else in
raw_json.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import ClassVar

from fmi.capture.adapters.base import (
    ParsedObservation,
    SourceAdapter,
    add_note,
    class_fragment,
    class_fragments,
    find_json_ld,
    parse_date_text,
    set_extras,
    strip_tags,
)
from fmi.vocab.controlled_values import CaptureMethod, ListingStatus, SourceRecordType


class BrandPageAdapter(SourceAdapter):
    """First-party brand or retailer pages at document grain."""

    SOURCE: ClassVar[str] = "Official brand / retailer pages"
    ADAPTER_VERSION: ClassVar[str] = "2026.07.1"
    CAPTURE_METHOD: ClassVar[str] = CaptureMethod.PLAYWRIGHT_PAGE.value
    SOURCE_RECORD_TYPE: ClassVar[str] = SourceRecordType.ARTICLE.value

    # Versioned selector constants (LLM and Exa sheet, step 17 change control).
    RX_OG_TITLE: ClassVar[re.Pattern[str]] = re.compile(
        r"<meta[^>]+property=\"og:title\"[^>]+content=\"([^\"]+)\"", re.IGNORECASE
    )
    RX_OG_SITE: ClassVar[re.Pattern[str]] = re.compile(
        r"<meta[^>]+property=\"og:site_name\"[^>]+content=\"([^\"]+)\"", re.IGNORECASE
    )
    RX_CANONICAL: ClassVar[re.Pattern[str]] = re.compile(
        r"<link[^>]+rel=\"canonical\"[^>]+href=\"([^\"]+)\"", re.IGNORECASE
    )
    RX_TITLE_TAG: ClassVar[re.Pattern[str]] = re.compile(
        r"<title[^>]*>(.*?)</title>", re.S | re.IGNORECASE
    )
    CLASS_CAMPAIGN_COPY: ClassVar[str] = "campaign-copy"
    CLASS_PRODUCT_COPY: ClassVar[str] = "product-copy"
    LABEL_RELEASE: ClassVar[str] = "Release date"

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []

        # Retail copy is marketing intent, not a purchasable listing state.
        row["status"] = ListingStatus.UNKNOWN.value

        canonical = self.RX_CANONICAL.search(html)
        if canonical:
            row["final_url"] = canonical.group(1)

        # Title: og:title, then the <title> tag.
        og_title = self.RX_OG_TITLE.search(html)
        title = og_title.group(1).strip() if og_title else None
        if title is None:
            title_tag = self.RX_TITLE_TAG.search(html)
            title = strip_tags(title_tag.group(1)) if title_tag else None
        row["item_name"] = title

        # Brand: og:site_name, then any JSON-LD Organization/Brand name.
        og_site = self.RX_OG_SITE.search(html)
        if og_site:
            row["brand"] = og_site.group(1).strip()
            row["brand_raw"] = og_site.group(1).strip()
        else:
            org = find_json_ld(html, "Organization") or find_json_ld(html, "Brand")
            if isinstance(org, dict) and org.get("name"):
                row["brand"] = org["name"]
                row["brand_raw"] = org["name"]

        # Campaign and product copy blocks, exact source language preserved.
        copy_blocks = class_fragments(html, self.CLASS_CAMPAIGN_COPY) + class_fragments(
            html, self.CLASS_PRODUCT_COPY
        )
        if copy_blocks:
            row["description"] = "\n\n".join(copy_blocks)
            set_extras(row, copy_blocks=copy_blocks)

        # A labeled release date only; never guess an unlabeled one.
        release_raw = class_fragment(html, "release-date") or _labeled(
            html, self.LABEL_RELEASE
        )
        if release_raw:
            row["listed_at_raw"] = release_raw
            parsed = parse_date_text(release_raw)
            if parsed:
                row["listed_at"] = parsed
                row["listed_at_precision"] = "date"
                set_extras(row, release_date=parsed)
                add_note(row, "listed_at carries the labeled release date")
            else:
                row["listed_at_precision"] = "unknown"
                qa_flags.append("release_date_unparsed")

        return self.finalize(row, qa_flags)


def _labeled(html: str, label: str) -> str | None:
    """First value following a "Label: value" pattern in the raw HTML."""
    match = re.search(
        rf"{re.escape(label)}\s*:?\s*(?:</?[^>]*>\s*)*([^<]{{1,60}})",
        html,
        re.IGNORECASE,
    )
    return match.group(1).strip() if match else None
