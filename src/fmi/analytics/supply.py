"""Read-only point-in-time supply and listing price histories."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from fmi.analytics.market_metrics import (
    _as_of,
    _decimal,
    _identity_expressions,
    _latest_cte,
)


@dataclass(frozen=True)
class ActiveListing:
    listing_id: str
    brand: str
    seller_id: str | None
    asking_price: Decimal | None
    observed_at: datetime
    category_path: str | None


@dataclass(frozen=True)
class PriceMovementPoint:
    listing_id: str
    observed_at: datetime
    status: str | None
    asking_price: Decimal | None
    sold_price: Decimal | None


def _timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def active_supply(
    conn: Any,
    brand: str,
    as_of: date | datetime | str,
) -> list[ActiveListing]:
    """Listings whose newest Grailed snapshot at or before ``as_of`` is active."""
    brand_expr, _condition_expr, category_expr = _identity_expressions(conn)
    rows = conn.execute(
        _latest_cte(brand_expr)
        + f"""
        SELECT latest.listing_id, {brand_expr} AS brand, l.seller_id,
               latest.asking_price, CAST(latest.observed_at AS VARCHAR),
               {category_expr} AS category_path
        FROM latest
        JOIN resale_listings AS l
          ON lower(l.source) = lower(latest.source)
         AND l.listing_id = latest.listing_id
        WHERE lower(latest.status) = 'active'
          AND lower({brand_expr}) = lower(?)
        ORDER BY latest.listing_id
        """,
        [_as_of(as_of), brand, brand],
    ).fetchall()
    return [
        ActiveListing(
            listing_id=str(listing_id),
            brand=str(row_brand),
            seller_id=None if seller_id is None else str(seller_id),
            asking_price=_decimal(asking_price),
            observed_at=_timestamp(observed_at),
            category_path=None if category is None else str(category),
        )
        for listing_id, row_brand, seller_id, asking_price, observed_at, category in rows
    ]


def price_movement(conn: Any, listing_id: str) -> list[PriceMovementPoint]:
    """Ordered Grailed snapshot series; asks and explicit snapshot sold prices stay separate."""
    rows = conn.execute(
        """
        SELECT listing_id, CAST(observed_at AS VARCHAR), status, asking_price, sold_price
        FROM listing_snapshots
        WHERE lower(source) = 'grailed' AND listing_id = ?
        ORDER BY observed_at, listing_id
        """,
        [listing_id],
    ).fetchall()
    return [
        PriceMovementPoint(
            listing_id=str(row_listing_id),
            observed_at=_timestamp(observed_at),
            status=None if status is None else str(status),
            asking_price=_decimal(asking_price),
            sold_price=_decimal(sold_price),
        )
        for row_listing_id, observed_at, status, asking_price, sold_price in rows
    ]


__all__ = ["ActiveListing", "PriceMovementPoint", "active_supply", "price_movement"]
