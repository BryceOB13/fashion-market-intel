"""Pure Grailed Algolia hit normalization."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def _first(hit: dict, *keys: str) -> Any:
    for key in keys:
        if key in hit and hit[key] is not None:
            return hit[key]
    return None


def _designer_name(hit: dict) -> str | None:
    designers = hit.get("designers")
    if isinstance(designers, list) and designers:
        first = designers[0]
        if isinstance(first, dict):
            value = _first(first, "name", "designerName", "label")
            return str(value) if value is not None else None
        if first is not None:
            return str(first)
    raw = _first(hit, "designerNames", "designer_names", "brand")
    if isinstance(raw, list):
        return str(raw[0]) if raw else None
    if raw is not None:
        return str(raw).split(",", 1)[0].strip()
    return None


def _seller_object(hit: dict) -> dict | None:
    """The nested seller record, whichever key this source used for it.

    The Algolia hit nests it under "user"; the rendered-page fallback uses
    "seller". Looking only for "seller" left seller_id NULL on 1,299,180 of
    1,299,202 backfilled listings while the id sat in raw_json all along.
    """
    for key in ("user", "seller"):
        value = hit.get(key)
        if isinstance(value, dict):
            return value
    return None


def _seller_id(hit: dict) -> str | None:
    seller = _seller_object(hit)
    if seller is not None:
        # id before username: the numeric account id is stable, whereas a
        # username can be changed by its owner, which would silently split one
        # seller's history into two identities.
        value = _first(seller, "id", "sellerID", "username")
        return str(value) if value is not None else None
    value = _first(hit, "seller_id", "sellerID", "sellerUsername")
    return str(value) if value is not None else None


def _seller_username(hit: dict) -> str | None:
    seller = _seller_object(hit)
    if seller is not None:
        value = _first(seller, "username", "name")
        return str(value) if value is not None else None
    return _first(hit, "sellerUsername", "seller_username")


def _seller_location(hit: dict) -> str | None:
    seller = _seller_object(hit)
    if seller is not None:
        value = _first(seller, "location", "locationText")
        return str(value) if value is not None else None
    value = _first(hit, "seller_location", "sellerLocation")
    return str(value) if value is not None else None


def _as_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc)
    if isinstance(value, (int, float)):
        magnitude = float(value)
        if magnitude > 10_000_000_000:
            magnitude /= 1000.0
        return datetime.fromtimestamp(magnitude, tz=timezone.utc)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if stripped.isdigit():
            return _as_timestamp(int(stripped))
        try:
            parsed = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc)
    return None


def _price_drops(hit: dict) -> list[float] | None:
    """The listing's ask trajectory, first ask to final ask.

    Verified live 2026-08-01 on Listing_sold_production: ``price_drops`` is
    ordered first->last and its final element equals ``price``. Example:
    price_drops=[75, 67, 60, 55, 44, 39, 35, 31, 30] with price=30 and
    sold_price=30 -- the complete markdown path of one sale.
    """
    raw = hit.get("price_drops")
    if not isinstance(raw, list) or not raw:
        return None
    try:
        return [float(item) for item in raw]
    except (TypeError, ValueError):
        return None


def _image_urls(hit: dict) -> list[str] | None:
    raw = _first(hit, "image_urls", "imageUrls", "images")
    if isinstance(raw, list):
        urls = [
            str(item.get("url") if isinstance(item, dict) else item)
            for item in raw
            if item and (not isinstance(item, dict) or item.get("url"))
        ]
        return urls or None
    single = _first(hit, "image_url", "imageUrl", "coverPhoto")
    if isinstance(single, dict):
        single = _first(single, "url", "large", "medium")
    return [str(single)] if single else None


def normalize_hit(hit: dict, index: str) -> dict:
    """Map a raw search hit to the canonical Grailed listing/snapshot shape."""
    listing_id_raw = _first(hit, "listingID", "listing_id", "id", "objectID")
    listing_id = str(listing_id_raw) if listing_id_raw is not None else None
    sold_index = index in {"listings_sold", "sold"} or "sold" in index.lower()
    is_sold = sold_index or bool(_first(hit, "sold", "isSold"))
    price_updated = _as_timestamp(
        _first(hit, "price_updated_at", "priceUpdatedAt", "updated_at", "updatedAt")
    )
    sold_at = _as_timestamp(_first(hit, "sold_at", "soldAt"))
    observed_at = sold_at if is_sold else price_updated
    canonical_url = _first(hit, "canonical_url", "canonicalUrl", "url", "href")
    if canonical_url and str(canonical_url).startswith("/"):
        canonical_url = "https://www.grailed.com" + str(canonical_url)
    if not canonical_url and listing_id:
        canonical_url = f"https://www.grailed.com/listings/{listing_id}"

    brand_name = _designer_name(hit)
    return {
        "listing_id": listing_id,
        "item_name": _first(hit, "title", "name"),
        "brand_name": brand_name,
        "brand": brand_name,
        "designer_names": [brand_name] if brand_name else None,
        "description": _first(hit, "description"),
        "department": _first(hit, "department"),
        "category": _first(hit, "category"),
        "subcategory": _first(hit, "subcategory"),
        "size_label": _first(hit, "prettySize", "size", "size_label"),
        "condition_raw": _first(hit, "condition", "condition_raw"),
        "seller_id": _seller_id(hit),
        "seller_location_text": _seller_location(hit),
        "canonical_url": str(canonical_url) if canonical_url else None,
        "status": "sold" if is_sold else "active",
        "listed_at": _as_timestamp(_first(hit, "created_at", "createdAt", "listed_at")),
        "updated_at": price_updated,
        "sold_at": sold_at,
        "observed_at": observed_at,
        # Sold hits carry the FINAL ASK in "price" alongside sold_price
        # (verified live 2026-08-01: price=75/sold_price=50 on the same hit).
        # Discarding it threw away the ask-vs-sold gap for 1.26M sales, so the
        # ask is kept for both statuses; status alone says whether it is a
        # live ask or the ask the item sold against.
        "asking_price": _first(hit, "price"),
        "sold_price": _first(hit, "soldPrice", "sold_price") if is_sold else None,
        # The INITIAL ask: first element of the drop trajectory when the
        # seller ever dropped price, otherwise the retailer originalPrice
        # fallback (rarely present on Grailed hits).
        "original_price": (
            (drops[0] if (drops := _price_drops(hit)) else None)
            or _first(hit, "originalPrice", "original_price")
        ),
        "shipping_price": _first(hit, "sold_shipping_price", "shippingPrice") if is_sold else _first(hit, "shippingPrice"),
        "currency": _first(hit, "currency"),
        "likes_count": _first(hit, "likesCount", "likes_count", "likes"),
        "comments_count": _first(hit, "commentsCount", "comments_count", "comments"),
        "image_urls": _image_urls(hit),
    }


__all__ = ["normalize_hit"]
