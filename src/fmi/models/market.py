"""Marketplace models: resale_listings, listing_snapshots and sale_events.

Implements the Unified Schema and Table Model sheets for the market layer.
A resale listing holds slow-changing identity attributes; a listing
snapshot preserves the status, lifecycle and price state of one listing or
market quote at one observation time; a sale event records one explicit,
source-supported sold transaction. Asks, market quotes, listing supply and
explicit sales are separate facts, and a sale is never derived from an ask.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from pydantic import AwareDatetime, field_validator, model_validator

from fmi.models._base import JsonData, TableModel
from fmi.vocab.controlled_values import (
    ConditionNorm,
    ListedAtPrecision,
    ListingStatus,
    SellerType,
    SizeSystem,
    SoldAtPrecision,
    TimestampPrecision,
)

_SNAPSHOT_PRICE_FIELDS = (
    "asking_price",
    "original_price",
    "sold_price",
    "shipping_price",
    "lowest_ask",
    "highest_bid",
)

_SNAPSHOT_SOLD_PRECISIONS = frozenset(
    {
        TimestampPrecision.EXACT,
        TimestampPrecision.DATE,
        TimestampPrecision.INTERVAL,
        TimestampPrecision.UNKNOWN,
    }
)


class ResaleListing(TableModel):
    """One marketplace listing, item or product identity (resale_listings table).

    Raw source language (brand_raw, condition_raw, source_category_path) is
    preserved beside the normalized fields, and missing values stay None.
    """

    source: str
    listing_id: str
    product_id: str | None = None
    variant_id: str | None = None
    brand: str | None = None
    brand_raw: str | None = None
    designer_names: list[str] | None = None
    item_name: str
    description: str | None = None
    hashtags: list[str] | None = None
    department: str | None = None
    category: str | None = None
    subcategory: str | None = None
    source_category_path: list[str] | None = None
    size_label: str | None = None
    size_system: SizeSystem | None = None
    size_normalized: str | None = None
    condition_raw: str | None = None
    condition_norm: ConditionNorm | None = None
    condition_details: str | None = None
    colors: list[str] | None = None
    materials: list[str] | None = None
    sku_style_code: str | None = None
    seller_id: str | None = None
    seller_type: SellerType | None = None
    seller_location_text: str | None = None
    region: str | None = None
    country_code: str | None = None
    canonical_url: str


class ListingSnapshot(TableModel):
    """One listing or market quote at observation time (listing_snapshots table)."""

    source: str
    listing_id: str
    observed_at: AwareDatetime
    status: ListingStatus
    listed_at: AwareDatetime | None = None
    listed_at_precision: ListedAtPrecision | None = None
    updated_at: AwareDatetime | None = None
    last_active_at: AwareDatetime | None = None
    first_sold_at: AwareDatetime | None = None
    sold_at: AwareDatetime | None = None
    sold_at_precision: TimestampPrecision | None = None
    asking_price: Decimal | None = None
    original_price: Decimal | None = None
    sold_price: Decimal | None = None
    shipping_price: Decimal | None = None
    lowest_ask: Decimal | None = None
    highest_bid: Decimal | None = None
    currency: str | None = None
    likes_count: int | None = None
    comments_count: int | None = None
    seller_metrics_json: JsonData | None = None
    image_urls: list[str] | None = None
    measurements_json: JsonData | None = None

    @model_validator(mode="after")
    def _currency_required_with_any_price(self) -> "ListingSnapshot":
        """Unified Schema (listing_snapshots.currency): required when any price is populated."""
        if self.currency is None:
            populated = [
                name for name in _SNAPSHOT_PRICE_FIELDS if getattr(self, name) is not None
            ]
            if populated:
                raise ValueError(
                    "Unified Schema (listing_snapshots.currency): ISO 4217 currency is "
                    "required when any price is populated; populated price fields: "
                    f"{', '.join(populated)}."
                )
        return self

    @model_validator(mode="after")
    def _listed_at_carries_precision(self) -> "ListingSnapshot":
        """Unified Schema (listing_snapshots.listed_at_precision): required when listed_at is populated or inferred."""
        if self.listed_at is not None and self.listed_at_precision is None:
            raise ValueError(
                "Unified Schema (listing_snapshots.listed_at_precision): a precision "
                "value is required whenever listed_at is populated; never invent an "
                "exact timestamp and never use observation time as listed_at."
            )
        return self

    @model_validator(mode="after")
    def _sold_at_carries_precision(self) -> "ListingSnapshot":
        """Unified Schema (listing_snapshots.sold_at_precision): required when sold_at is populated."""
        if self.sold_at is not None and self.sold_at_precision is None:
            raise ValueError(
                "Unified Schema (listing_snapshots.sold_at_precision): a precision "
                "value is required whenever sold_at is populated; use interval when "
                "the time is inferred from a state transition."
            )
        return self

    @model_validator(mode="after")
    def _sold_precision_domain(self) -> "ListingSnapshot":
        """Unified Schema (listing_snapshots.sold_at_precision): exact, date, interval or unknown."""
        if (
            self.sold_at_precision is not None
            and self.sold_at_precision not in _SNAPSHOT_SOLD_PRECISIONS
        ):
            raise ValueError(
                "Unified Schema (listing_snapshots.sold_at_precision): allowed values "
                "are exact, date, interval and unknown; got "
                f"{self.sold_at_precision.value!r}."
            )
        return self

    @model_validator(mode="after")
    def _no_sold_price_on_active(self) -> "ListingSnapshot":
        """Never derive a sale from an ask.

        Unified Schema (listing_snapshots.sold_price): never copy an ask into
        sold_price without an explicit sold label or authorized transaction,
        so an active snapshot cannot carry a sold_price.
        """
        if self.status is ListingStatus.ACTIVE and self.sold_price is not None:
            raise ValueError(
                "Unified Schema (listing_snapshots.sold_price): sold_price is "
                "forbidden while status is active; asks and sales are separate "
                "facts and a sale is never derived from an ask."
            )
        return self


class SaleEvent(TableModel):
    """One explicit sold transaction or event (sale_events table).

    Table Model (sale_events): only explicit or authorized transactions;
    never convert an ask into a sale. The sold_at_precision field is typed
    with the SoldAtPrecision enum, which limits values to exact, date and
    interval because no unknown events are allowed in finalized sale_events.
    The evidence_observation_id field is required, giving every event
    mandatory raw-observation lineage.
    """

    sale_event_id: uuid.UUID
    source: str
    listing_id: str | None = None
    product_id: str | None = None
    variant_id: str | None = None
    sold_at: AwareDatetime
    sold_at_precision: SoldAtPrecision
    sold_price: Decimal
    currency: str
    quantity: int
    evidence_observation_id: uuid.UUID

    @field_validator("quantity")
    @classmethod
    def _quantity_at_least_one(cls, value: int) -> int:
        """Unified Schema (sale_events.quantity): units in the event, at least one."""
        if value < 1:
            raise ValueError(
                "Unified Schema (sale_events.quantity): a sale event records at "
                f"least one unit; got {value!r}."
            )
        return value
