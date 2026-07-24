"""Vinted product page adapter (Source Mappings sheet, Vinted rows).

Turns one rendered public Vinted product page into the flat Data Intake
row at LISTING grain. Vinted is a European-focused peer-to-peer fashion
marketplace, and its womenswear depth is the reason it is wired at all.

    CALIBRATED, NOT ASSUMED

Measured 2026-08-05 against a live product page (plain httpx GET, no
proxy, no browser): HTTP 200, 1.89 MB. The page carries exactly one
JSON-LD `Product` block and it holds everything this row needs:

    name, description, image, brand.name, category, color,
    offers.price, offers.priceCurrency, offers.availability,
    offers.itemCondition

The first version of this adapter read `new-item-box__price`,
`new-item-box__title`, `new-item-box__brand` and friends. Those are the
SEARCH GRID card classes. They do not appear on a product page at all,
so against a real 1.89 MB page it filled 10 of 64 fields, every
substantive one None -- and emitted NO qa_flag, so the empty row was
indistinguishable from a successful parse. That is the failure mode this
module is now shaped to prevent: JSON-LD is the primary source, the
class path is a labelled fallback, and a page that yields neither says
so out loud.

    STATUS, AND THE BUG THAT MADE IT DANGEROUS

The previous rule was `if sold_marker or "sold" in text.lower()`. On a
page whose visible text runs to tens of thousands of characters, the
bare word "sold" appears in navigation, in related items and in footer
copy, so live listings were being written as SOLD. Status now comes from
`offers.availability`, which is a controlled schema.org value:

    InStock                  -> active
    SoldOut                  -> sold
    OutOfStock / Discontinued-> unavailable, NOT sold

`OutOfStock` is deliberately not read as a sale. On a one-of-one P2P
listing it usually means the item went, but "usually means" is not
"establishes", and an unavailable listing and a sold one are different
facts.

    THE SOLD PRICE IS NOT WRITTEN

On a sold listing the displayed amount is what the seller ASKED. Vinted
supports offers, so the page does not establish what the item actually
transacted for, and it publishes no sale time. `sold_price` and
`sold_at` therefore stay NULL and the amount is preserved raw. Same rule
the Depop adapter applies, for the same reason.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, ClassVar

from fmi.capture.adapters.base import (
    find_json_ld,
    ParsedObservation,
    SourceAdapter,
    class_fragment,
    class_fragments,
    infer_size_system,
    labeled_line,
    labeled_value,
    parse_breadcrumbs,
    parse_count,
    set_extras,
    set_money,
    visible_text,
)
from fmi.vocab.controlled_values import ListingStatus, TimestampPrecision


class VintedAdapter(SourceAdapter):
    """Vinted public product pages."""

    SOURCE: ClassVar[str] = "Vinted"
    ADAPTER_VERSION: ClassVar[str] = "2026.08.1"

    # Versioned selector constants
    RX_URL_LISTING_ID: ClassVar[re.Pattern[str]] = re.compile(r"/items/([^/?#]+)")
    CLASS_PRICE: ClassVar[str] = "new-item-box__price"
    CLASS_TITLE: ClassVar[str] = "new-item-box__title"
    CLASS_DESCRIPTION: ClassVar[str] = "text-body"
    CLASS_SELLER: ClassVar[str] = "member-information__username"
    CLASS_CONDITION: ClassVar[str] = "new-item-box__condition"
    CLASS_SIZE: ClassVar[str] = "new-item-box__size"
    CLASS_BRAND: ClassVar[str] = "new-item-box__brand"
    CLASS_LOCATION: ClassVar[str] = "new-item-box__location"
    CLASS_LIKES: ClassVar[str] = "new-item-box__likes"
    CLASS_VIEWS: ClassVar[str] = "new-item-box__views"
    CLASS_SOLD_MARKER: ClassVar[str] = "status-label--sold"
    LABEL_CATEGORY: ClassVar[str] = "Category"
    LABEL_COLOR: ClassVar[str] = "Color"

    QA_NO_STRUCTURED_DATA: ClassVar[str] = "vinted_json_ld_product_absent"
    QA_STATUS_UNDETERMINED: ClassVar[str] = "status_undetermined"
    QA_SOLD_PRICE_UNMAPPED: ClassVar[str] = "sold_page_price_unmapped"

    # schema.org availability -> our controlled listing status. Absent
    # from this map means "we were not told", which is not "active".
    AVAILABILITY: ClassVar[dict[str, str]] = {
        "instock": ListingStatus.ACTIVE.value,
        "backorder": ListingStatus.ACTIVE.value,
        "preorder": ListingStatus.ACTIVE.value,
        "soldout": ListingStatus.SOLD.value,
        "outofstock": ListingStatus.UNAVAILABLE.value,
        "discontinued": ListingStatus.UNAVAILABLE.value,
    }

    @staticmethod
    def _bare(value: Any) -> str:
        """'https://schema.org/InStock' -> 'instock'."""
        return str(value or "").rsplit("/", 1)[-1].strip().lower()

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []
        text = visible_text(html)

        url_match = self.RX_URL_LISTING_ID.search(url)
        if url_match:
            # The slug carries the numeric id plus a title tail; the id is
            # the stable part and the tail changes when a seller edits the
            # title, so keying on the whole slug would fork one listing
            # into many rows over time.
            row["listing_id"] = url_match.group(1).split("-", 1)[0]

        product = find_json_ld(html, "Product") or {}
        if product:
            self._parse_from_json_ld(row, product, qa_flags)
        else:
            qa_flags.append(self.QA_NO_STRUCTURED_DATA)

        title = row.get("item_name") or class_fragment(html, self.CLASS_TITLE)
        row["item_name"] = title

        if not row.get("brand"):
            brand = class_fragment(html, self.CLASS_BRAND)
            if brand:
                row["brand_raw"] = brand
                row["brand"] = brand

        # THE FALLBACK MUST NEVER OVERWRITE THE CALIBRATED PATH.
        #
        # Every assignment below is guarded, because `class_fragment`
        # returns None on a real product page (those are grid classes).
        # An unguarded `row["description"] = class_fragment(...)` does not
        # merely fail to help -- it erases the description JSON-LD just
        # supplied, and the row still looks parsed.
        crumbs = parse_breadcrumbs(html)
        if crumbs:
            if len(crumbs) >= 1 and not row.get("department"):
                row["department"] = crumbs[0]
            if len(crumbs) >= 2 and not row.get("category"):
                row["category"] = crumbs[1]
            if len(crumbs) >= 3 and not row.get("subcategory"):
                row["subcategory"] = crumbs[2]
            set_extras(row, breadcrumb_path=" > ".join(crumbs))

        description = class_fragment(html, self.CLASS_DESCRIPTION)
        if description and not row.get("description"):
            row["description"] = description

        size = class_fragment(html, self.CLASS_SIZE)
        if size:
            row["size_label"] = size
            row["size_system"] = infer_size_system(size)

        condition = class_fragment(html, self.CLASS_CONDITION)
        if condition:
            row["condition_raw"] = condition

        color = labeled_value(text, self.LABEL_COLOR)
        if color:
            row["colors"] = color

        location = class_fragment(html, self.CLASS_LOCATION)
        if location:
            set_extras(row, item_location=location)

        seller = class_fragment(html, self.CLASS_SELLER)
        if seller:
            row["seller_id"] = seller
            set_extras(row, seller_display=seller)

        likes_count = parse_count(class_fragment(html, self.CLASS_LIKES))
        if likes_count is not None:
            row["likes_count"] = likes_count

        views_count = parse_count(class_fragment(html, self.CLASS_VIEWS))
        if views_count is not None:
            row["views_count"] = views_count

        # Status is settled in _parse_from_json_ld when the page carried a
        # Product block. Only when it did not do we fall back, and then we
        # say so rather than guessing from the presence of a word.
        if not row.get("status"):
            price_fragment = class_fragment(html, self.CLASS_PRICE)
            if class_fragment(html, self.CLASS_SOLD_MARKER):
                row["status"] = ListingStatus.SOLD.value
                row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
                qa_flags.append(self.QA_SOLD_PRICE_UNMAPPED)
                if price_fragment:
                    set_extras(row, displayed_price_raw=price_fragment)
            elif price_fragment:
                row["status"] = ListingStatus.ACTIVE.value
                set_money(row, "asking_price", price_fragment, qa_flags)
                set_extras(row, asking_price_raw=price_fragment)
            else:
                # Neither structured data nor a price fragment. The old
                # code called this ACTIVE, which invented a fact about a
                # page it had failed to read.
                row["status"] = ListingStatus.UNKNOWN.value
                qa_flags.append(self.QA_STATUS_UNDETERMINED)

        # finalize(), not a bare ParsedObservation: it validates the row
        # against the intake contract and enforces the shared sold-status
        # rule, which is exactly the check that caught source_category_path
        # being written as a column when it is an extras key.
        return self.finalize(row, qa_flags)

    # ---- structured data ------------------------------------------------

    def _parse_from_json_ld(self, row: dict[str, Any], product: dict[str, Any],
                            qa_flags: list[str]) -> None:
        """The calibrated path: one schema.org Product block per page."""
        row["item_name"] = product.get("name") or row.get("item_name")
        if product.get("description"):
            row["description"] = product["description"]

        brand = product.get("brand")
        brand_name = brand.get("name") if isinstance(brand, dict) else brand
        if brand_name:
            row["brand"] = str(brand_name)
            row["brand_raw"] = str(brand_name)

        # Vinted's category reads "Women T-shirts": department first, then
        # the category. Split only on a department word we recognise --
        # blind splitting would turn "Men" out of "Menswear accessories".
        category = product.get("category")
        if isinstance(category, str) and category.strip():
            set_extras(row, source_category_path=category)
            head, _, tail = category.strip().partition(" ")
            if head in ("Women", "Men", "Kids", "Unisex") and tail:
                row["department"] = head
                row["category"] = tail
            else:
                row["category"] = category.strip()

        if product.get("color"):
            row["colors"] = str(product["color"])

        image = product.get("image")
        if image:
            row["image_urls"] = image if isinstance(image, str) else ", ".join(image)

        offers = product.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if not isinstance(offers, dict):
            return

        condition = self._bare(offers.get("itemCondition"))
        if condition:
            row["condition_raw"] = condition

        currency = offers.get("priceCurrency")
        price = offers.get("price")
        availability = self._bare(offers.get("availability"))
        status = self.AVAILABILITY.get(availability)
        if status is None:
            row["status"] = ListingStatus.UNKNOWN.value
            qa_flags.append(self.QA_STATUS_UNDETERMINED)
        else:
            row["status"] = status

        if price in (None, ""):
            return
        if currency:
            row["currency"] = str(currency)

        if row.get("status") == ListingStatus.SOLD.value:
            # The amount on a sold page is the ASK, not the realised
            # price: Vinted supports offers and publishes no sale time.
            row["sold_at_precision"] = TimestampPrecision.UNKNOWN.value
            set_extras(row, displayed_price_raw=str(price))
            qa_flags.append(self.QA_SOLD_PRICE_UNMAPPED)
        else:
            set_money(row, "asking_price", str(price), qa_flags)
            set_extras(row, asking_price_raw=str(price))