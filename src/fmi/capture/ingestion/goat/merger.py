"""GOAT incremental merge through the source-neutral core.

This replaces a hand-rolled mirror of the Grailed merger with the shared
core: a normalize function plus a MergeSource config, with every table
write owned by merge_core.

Price semantics, taken from the GOAT page adapter's calibration (2026-07-23
against the live site) and preserved here because collector output carries
the same fields:

- The ONLY authoritative ask is the variant-grain buy_bar_data response:
  lowestPriceCents.amount per size/condition. The lowest positive amount
  across captured variants becomes asking_price and the listing is active.
- productTemplate summary fields (lowestPriceCents, newLowestPriceCents,
  usedLowestPriceCents) are legacy and routinely 0; specialDisplayPriceCents
  is GOAT's retail comparison benchmark. NONE of them may become an ask --
  the earlier scaffold mapped the retail benchmark to asking_price, which
  fabricates a $190 "ask" for a product trading at $285. Without variant
  data the status is unknown and asking_price stays NULL; the full document
  still lands in raw_observations, so a later variant capture loses nothing.
- No sold_price and no sold_at, ever: GOAT product pages state no verified
  sale events (Source Mappings, sale_event row).
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from fmi.capture.ingestion.goat.writer import goat_product_id
from fmi.capture.ingestion.merge_core import (
    MergeSource,
    capture_uuid as _capture_uuid,
    merge_incremental as _merge_incremental,
)
from fmi.vocab.controlled_values import CaptureMethod, ListingStatus

SOURCE = "GOAT"

_RUN_NAMESPACE = "fmi:goat"


def _lowest_variant_ask(raw: dict) -> tuple[Decimal | None, str | None]:
    """Lowest positive variant ask in dollars, with its currency.

    Zero amounts are absence, not free sneakers: GOAT emits 0 for sizes with
    no inventory, and treating that as an ask would flood the corpus with
    $0.00 records.
    """
    lowest: int | None = None
    currency: str | None = None
    for variant in raw.get("variant_responses") or []:
        if not isinstance(variant, dict):
            continue
        price = variant.get("lowestPriceCents")
        if not isinstance(price, dict):
            continue
        amount = price.get("amount")
        if not isinstance(amount, (int, float)) or amount <= 0:
            continue
        if lowest is None or amount < lowest:
            lowest = int(amount)
            currency = price.get("currencyCode") or currency
    if lowest is None:
        return None, None
    return Decimal(lowest) / 100, currency or "USD"


def normalize_record(raw: dict, path: Path) -> dict | None:
    """Turn one collector document into an intake row, or None to skip it.

    Collector error envelopes are skipped rather than stored as listings: a
    403 page is a fact about the capture run, not about the product.
    """
    if "_error" in raw:
        return None
    template = raw.get("product_template")
    if not isinstance(template, dict):
        template = {}
    listing_id = goat_product_id(raw)

    row: dict = {
        "listing_id": listing_id,
        "item_name": template.get("name"),
        # Live __NEXT_DATA__ uses brandName; older collector captures stored
        # plain "brand". Accept both rather than dropping identity.
        "brand": template.get("brandName") or template.get("brand"),
        "brand_name": template.get("brandName") or template.get("brand"),
        "category": template.get("productCategory"),
        "canonical_url": raw.get("url") or None,
        "status": ListingStatus.UNKNOWN.value,
    }

    asking_price, currency = _lowest_variant_ask(raw)
    if asking_price is not None:
        row["asking_price"] = asking_price
        row["currency"] = currency
        row["status"] = ListingStatus.ACTIVE.value
    return row


def _fallback_canonical_url(row: dict) -> str:
    return f"https://www.goat.com/sneakers/{row['listing_id']}"


CONFIG = MergeSource(
    source=SOURCE,
    capture_method=CaptureMethod.PLAYWRIGHT_PAGE.value,
    run_namespace=_RUN_NAMESPACE,
    normalize=normalize_record,
    fallback_canonical_url=_fallback_canonical_url,
    # Unlike Grailed (whose stored ids predate the namespace), GOAT gets a
    # prefixed observation seed so no cross-source collision is possible.
    observation_namespace=SOURCE,
)


def capture_uuid(run_id: str) -> str:
    """Return a DuckDB-compatible UUID while preserving stable run identity."""
    return _capture_uuid(run_id, _RUN_NAMESPACE)


def merge_incremental(run_id: str, parquet_path: str | Path, db_path: str | Path) -> dict[str, int]:
    """Merge GOAT collector Parquet into the master database."""
    return _merge_incremental(run_id, parquet_path, db_path, config=CONFIG)


__all__ = [
    "CONFIG",
    "SOURCE",
    "capture_uuid",
    "merge_incremental",
    "normalize_record",
]
