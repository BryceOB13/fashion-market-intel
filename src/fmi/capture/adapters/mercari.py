"""Mercari product page adapter (Source Mappings sheet, Mercari rows).

    UNVERIFIED — NO CALIBRATION LINE

This adapter has never been run against a live Mercari product page. As of
2026-08-05 no enumerable public route was found: the search pages that were
read contained zero `/item/` links, no `__NEXT_DATA__` and no JSON-LD, with
or without browser rendering.

The limit is enumeration, not parsing: nothing has produced a single real
Mercari item URL to test against.

The classes in this file (`item-detail-price`, `item-detail-title`, etc.)
are assumed from Mercari's visible design pattern, not measured. Until a
real item page is captured, this adapter raises `AdapterContractError` on
parse to prevent silent empty rows.

**Status:** no enumerable public route; adapter unverified and retired. Not collected.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import ClassVar

from fmi.capture.adapters.base import (
    AdapterContractError,
    ParsedObservation,
    SourceAdapter,
)


class MercariAdapter(SourceAdapter):
    """Mercari public product pages."""

    SOURCE: ClassVar[str] = "Mercari"
    ADAPTER_VERSION: ClassVar[str] = "2026.08.1"

    # Versioned selector constants
    RX_URL_LISTING_ID: ClassVar[re.Pattern[str]] = re.compile(r"/items/([^/?#]+)")
    CLASS_PRICE: ClassVar[str] = "item-detail-price"
    CLASS_TITLE: ClassVar[str] = "item-detail-title"
    CLASS_DESCRIPTION: ClassVar[str] = "item-detail-description"
    CLASS_SELLER: ClassVar[str] = "seller-profile-name"
    CLASS_CONDITION: ClassVar[str] = "item-detail-condition"
    CLASS_SIZE: ClassVar[str] = "item-detail-size"
    CLASS_BRAND: ClassVar[str] = "item-detail-brand"
    CLASS_CATEGORY: ClassVar[str] = "item-detail-category"
    CLASS_LOCATION: ClassVar[str] = "item-detail-location"
    CLASS_LIKES: ClassVar[str] = "item-detail-likes"
    CLASS_SOLD_MARKER: ClassVar[str] = "item-detail-status-sold"
    CLASS_SHIPPING: ClassVar[str] = "item-detail-shipping"
    LABEL_COLOR: ClassVar[str] = "Color"
    LABEL_MATERIAL: ClassVar[str] = "Material"

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        raise AdapterContractError(
            "Mercari: adapter is unverified and retired. No enumerable "
            "public route; no real item page has been captured, so the "
            "assumed classes are not parsed. Not collected."
        )