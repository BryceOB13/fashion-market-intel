"""The RealReal product page adapter (Source Mappings sheet, The RealReal rows).

Turns one rendered public The RealReal item page (active, sold or
waitlist) into the flat Data Intake row. Decisions taken directly from
the workbook:

- The stable inventory "Item #" is the listing identity (Source
  Mappings, listing_id row).
- The designer house and the item title are split into brand and
  item_name (Source Mappings, brand/item_name row).
- Current / Was / Est. Retail labeled amounts map to the corresponding
  canonical price fields with every raw label retained in raw_json
  (Source Mappings, price row): Current is the labeled ask and feeds
  asking_price; Est. Retail (falling back to Was) feeds original_price.
  A sold observation never converts the labeled ask into sold_price,
  and the exact sold timestamp is not exposed (Source Overview,
  The RealReal limitations), so sold_at stays NULL with precision
  "unknown".
- The condition rubric grade and the free-text details are both
  preserved (Source Mappings, condition row).
- Collection attribution is kept verbatim in collection_claim_raw as a
  high-value cross-check for collection-year mapping (Source Mappings,
  collection row).
- The explicit action state (Add to Bag / SOLD / Add to Waitlist) sets
  the status, with the raw state retained (Source Mappings, status row).
- Estimated measurements keep their source units in raw_json (Source
  Mappings, measurements row).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import ClassVar

from fmi.capture.adapters.base import (
    ParsedObservation,
    SourceAdapter,
    class_fragment,
    class_fragment_html,
    infer_size_system,
    labeled_value,
    set_extras,
    set_money,
    strip_tags,
    visible_text,
)
from fmi.vocab.controlled_values import ListingStatus, TimestampPrecision


class TheRealRealAdapter(SourceAdapter):
    """The RealReal public item pages, active and sold/waitlist state grains."""

    SOURCE: ClassVar[str] = "The RealReal"
    ADAPTER_VERSION: ClassVar[str] = "2026.07.1"

    # Versioned selector constants (LLM and Exa sheet, step 17 change control).
    RX_ITEM_NUMBER: ClassVar[re.Pattern[str]] = re.compile(
        r"^Item\s*#\s*:?\s*([A-Za-z0-9-]+)", re.MULTILINE
    )
    RX_MEASUREMENT_BLOCK: ClassVar[re.Pattern[str]] = re.compile(
        r"<(?:p|li|div)[^>]*>(.*?)</(?:p|li|div)>", re.S
    )
    CLASS_DESIGNER: ClassVar[str] = "product-designer"
    CLASS_TITLE: ClassVar[str] = "product-title"
    CLASS_PRICE_CURRENT: ClassVar[str] = "price-current"
    CLASS_PRICE_WAS: ClassVar[str] = "price-was"
    CLASS_PRICE_RETAIL: ClassVar[str] = "price-retail"
    CLASS_ACTION_STATE: ClassVar[str] = "action-state"
    CLASS_CONDITION_DETAILS: ClassVar[str] = "condition-details"
    CLASS_DESCRIPTION: ClassVar[str] = "product-description"
    CLASS_MEASUREMENTS: ClassVar[str] = "measurements"
    LABEL_COLLECTION: ClassVar[str] = "Collection"
    LABEL_CONDITION: ClassVar[str] = "Condition"
    LABEL_COLOR: ClassVar[str] = "Color"
    LABEL_FABRIC: ClassVar[str] = "Fabric"
    LABEL_SIZE: ClassVar[str] = "Size"
    STATE_SOLD: ClassVar[str] = "SOLD"
    STATE_WAITLIST: ClassVar[str] = "Add to Waitlist"
    STATE_ACTIVE: ClassVar[str] = "Add to Bag"

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []
        text = visible_text(html)

        item_match = self.RX_ITEM_NUMBER.search(text)
        if item_match:
            row["listing_id"] = item_match.group(1)

        # Designer house split from the item title.
        designer = class_fragment(html, self.CLASS_DESIGNER)
        if designer:
            row["brand_raw"] = designer
            row["brand"] = designer
        row["item_name"] = class_fragment(html, self.CLASS_TITLE)

        # Explicit action state sets the status; the raw state is retained.
        state_raw = class_fragment(html, self.CLASS_ACTION_STATE)
        set_extras(row, action_state_raw=state_raw)
        is_sold = bool(state_raw) and self.STATE_SOLD.lower() in state_raw.lower()
        is_waitlist = bool(state_raw) and self.STATE_WAITLIST.lower() in state_raw.lower()
        if is_sold:
            row["status"] = ListingStatus.SOLD.value
            # The page shows the labeled ask, never a sale price or time.
            row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
            qa_flags.append("sold_page_shows_ask_only")
        elif is_waitlist:
            row["status"] = ListingStatus.UNAVAILABLE.value
        elif state_raw:
            row["status"] = ListingStatus.ACTIVE.value
        else:
            row["status"] = ListingStatus.UNKNOWN.value

        # Current / Was / Est. Retail: each labeled amount to its canonical
        # field, all raw labels retained. Current is a labeled ask even on a
        # sold page; it is never copied into sold_price (hard rule).
        current = class_fragment(html, self.CLASS_PRICE_CURRENT)
        was = class_fragment(html, self.CLASS_PRICE_WAS)
        retail = class_fragment(html, self.CLASS_PRICE_RETAIL)
        set_money(row, "asking_price", current, qa_flags)
        set_money(row, "original_price", retail or was, qa_flags)
        price_labels = {
            label: value
            for label, value in (("Current", current), ("Was", was), ("Est. Retail", retail))
            if value
        }
        if price_labels:
            set_extras(row, price_labels=price_labels)

        # Condition rubric grade plus free-text details, both preserved.
        row["condition_raw"] = labeled_value(text, self.LABEL_CONDITION)
        row["condition_details"] = class_fragment(html, self.CLASS_CONDITION_DETAILS)

        collection = labeled_value(text, self.LABEL_COLLECTION)
        if collection:
            row["collection_claim_raw"] = collection

        color = labeled_value(text, self.LABEL_COLOR)
        if color:
            row["colors"] = color
        fabric = labeled_value(text, self.LABEL_FABRIC)
        if fabric:
            row["materials"] = fabric
        size = labeled_value(text, self.LABEL_SIZE)
        if size:
            row["size_label"] = size
            row["size_system"] = infer_size_system(size)
        row["description"] = class_fragment(html, self.CLASS_DESCRIPTION)

        measurements = self._measurements(html)
        if measurements:
            set_extras(row, measurements=measurements)

        return self.finalize(row, qa_flags)

    def _measurements(self, html: str) -> dict[str, str]:
        """Estimated measurements as a label -> source-unit text map."""
        inner = class_fragment_html(html, self.CLASS_MEASUREMENTS)
        if not inner:
            return {}
        measurements: dict[str, str] = {}
        for fragment in self.RX_MEASUREMENT_BLOCK.findall(inner):
            line = strip_tags(fragment)
            label, separator, value = line.partition(":")
            if separator and label.strip() and value.strip():
                measurements[label.strip()] = value.strip()
        return measurements
