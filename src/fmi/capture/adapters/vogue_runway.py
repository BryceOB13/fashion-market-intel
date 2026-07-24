"""Vogue Runway collection review adapter (Source Mappings sheet, Vogue Runway rows).

Turns one rendered public Vogue Runway collection review page into the
flat Data Intake row shaped as a CULTURAL DOCUMENT (source_record_type
"collection_review"). Decisions taken directly from the workbook:

- collection_id is a stable URL-derived identifier from the canonical
  collection URL (Source Mappings, collection_id row); it fills
  collection_id_candidate for the linking stage.
- The fashion house and the credited designer are separated: house
  feeds brand, the byline designer credit feeds designer_names (Source
  Mappings, brand/designer row).
- The season label is kept exactly as displayed in collection_claim_raw
  and normalized season/year live in raw_json (Source Mappings,
  season/year row: normalize but retain the exact label).
- The review publication date is the contemporaneous evidence time
  (Source Mappings, published_at row); it is stored in listed_at with
  precision "date" plus the raw date text, and mirrored in raw_json as
  published_at.
- The reviewer byline is retained in raw_json (Source Mappings, author
  row).
- The review body is stored as a local evidence copy in description
  (Source Mappings, evidence_text row); term/relationship extraction is
  a separate NLP stage with evidence spans, so term_phrases and friends
  stay NULL here.
- Numbered looks are parsed into a raw_json list; look images require a
  separate rights review and are not collected (Source Mappings, looks
  row).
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
    parse_date_text,
    set_extras,
)
from fmi.vocab.controlled_values import (
    ListingStatus,
    SeasonType,
    SourceRecordType,
    TimestampPrecision,
)

# Season word in the displayed label -> controlled season_type value.
SEASON_TYPE_BY_WORD: dict[str, str] = {
    "SPRING": SeasonType.SPRING_SUMMER.value,
    "FALL": SeasonType.FALL_WINTER.value,
    "AUTUMN": SeasonType.FALL_WINTER.value,
    "WINTER": SeasonType.FALL_WINTER.value,
    "RESORT": SeasonType.RESORT.value,
    "PRE-FALL": SeasonType.PRE_FALL.value,
    "COUTURE": SeasonType.COUTURE.value,
    "MENSWEAR": SeasonType.MENSWEAR.value,
}


class VogueRunwayAdapter(SourceAdapter):
    """Vogue Runway collection review pages at collection grain."""

    SOURCE: ClassVar[str] = "Vogue Runway"
    ADAPTER_VERSION: ClassVar[str] = "2026.07.1"
    SOURCE_RECORD_TYPE: ClassVar[str] = SourceRecordType.COLLECTION_REVIEW.value

    # Versioned selector constants (LLM and Exa sheet, step 17 change control).
    RX_URL_COLLECTION: ClassVar[re.Pattern[str]] = re.compile(
        r"/fashion-shows/([^/?#]+)/([^/?#]+)"
    )
    RX_TIME_DATETIME: ClassVar[re.Pattern[str]] = re.compile(
        r"<time[^>]*datetime=\"([^\"]+)\"[^>]*>(.*?)</time>", re.S | re.IGNORECASE
    )
    RX_SEASON_YEAR: ClassVar[re.Pattern[str]] = re.compile(r"\b((?:19|20)\d{2})\b")
    RX_LOOK: ClassVar[re.Pattern[str]] = re.compile(r"Look\s+(\d+)\s*:?\s*(.*)")
    RX_BYLINE_PREFIX: ClassVar[re.Pattern[str]] = re.compile(r"^by\s+", re.IGNORECASE)
    RX_CREDIT_PREFIX: ClassVar[re.Pattern[str]] = re.compile(
        r"^designer\s*:?\s*", re.IGNORECASE
    )
    CLASS_HOUSE: ClassVar[str] = "collection-house"
    CLASS_SEASON: ClassVar[str] = "collection-season"
    CLASS_DESIGNER_CREDIT: ClassVar[str] = "designer-credit"
    CLASS_BYLINE: ClassVar[str] = "byline"
    CLASS_REVIEW: ClassVar[str] = "review-text"
    CLASS_LOOK: ClassVar[str] = "look"

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []

        # A review page is a document, not a purchasable listing.
        row["status"] = ListingStatus.UNKNOWN.value

        url_match = self.RX_URL_COLLECTION.search(url)
        if url_match:
            season_slug, house_slug = url_match.groups()
            row["collection_id_candidate"] = f"{house_slug}:{season_slug}"
            set_extras(row, collection_url_slug=f"{season_slug}/{house_slug}")

        # House and credited designer are separate facts.
        house = class_fragment(html, self.CLASS_HOUSE)
        if house:
            row["brand_raw"] = house
            row["brand"] = house
        credit = class_fragment(html, self.CLASS_DESIGNER_CREDIT)
        if credit:
            designer = self.RX_CREDIT_PREFIX.sub("", credit).strip()
            if designer:
                row["designer_names"] = designer
                set_extras(row, designer_credit_raw=credit)

        # Season label raw plus normalized season/year.
        season_label = class_fragment(html, self.CLASS_SEASON)
        if season_label:
            row["collection_claim_raw"] = season_label
            year_match = self.RX_SEASON_YEAR.search(season_label)
            season_type = next(
                (
                    value
                    for word, value in SEASON_TYPE_BY_WORD.items()
                    if word in season_label.upper()
                ),
                None,
            )
            set_extras(
                row,
                season_label_raw=season_label,
                season_year=int(year_match.group(1)) if year_match else None,
                season_type=season_type,
            )

        # Publication date is the contemporaneous evidence time.
        time_match = self.RX_TIME_DATETIME.search(html)
        if time_match:
            datetime_attr, display = time_match.groups()
            published = parse_date_text(datetime_attr) or parse_date_text(display)
            row["listed_at_raw"] = display.strip() or datetime_attr
            if published:
                row["listed_at"] = published
                row["listed_at_precision"] = TimestampPrecision.DATE.value
                set_extras(row, published_at=published)
                add_note(row, "listed_at carries the review publication date")
            else:
                row["listed_at_precision"] = TimestampPrecision.UNKNOWN.value
                qa_flags.append("published_at_unparsed")

        byline = class_fragment(html, self.CLASS_BYLINE)
        if byline:
            author = self.RX_BYLINE_PREFIX.sub("", byline).strip()
            set_extras(row, author=author, byline_raw=byline)

        # Local evidence copy of the review body; NLP extraction is a
        # separate stage, so term_phrases and friends stay NULL here.
        row["description"] = class_fragment(html, self.CLASS_REVIEW)

        looks = []
        for fragment in class_fragments(html, self.CLASS_LOOK):
            look_match = self.RX_LOOK.match(fragment)
            if look_match:
                looks.append(
                    {"number": int(look_match.group(1)), "text": look_match.group(2).strip()}
                )
            else:
                looks.append({"number": None, "text": fragment})
        if looks:
            set_extras(row, looks=looks)

        return self.finalize(row, qa_flags)
