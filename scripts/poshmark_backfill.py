#!/usr/bin/env python3
"""Poshmark brand-hub backfill: parsed rows straight into Neon.

    WHY THIS EXISTS

`fmi.capture.bulk.poshmark_bulk` turns one polite GET of a public brand
hub into 48 fully detailed rows. Nothing routed those rows anywhere. This
is the writer, and it is deliberately thin: it maps the parser's own
output onto the unified schema and inserts it. It computes nothing, and
it invents nothing.

    THE RULES IT INHERITS, NOT THE ONES IT INVENTS

Every data decision here was already made and calibrated in the parser
module and is only carried across:

  - Availability is decided by `inventory.status`, never by the top-level
    `status` field, which still reads "published" on a sold listing.
  - A sold row's displayed amount is `sold_price`; anything else is
    `asking_price`. Never both.
  - `sold_at` stays NULL with precision "unknown" on EVERY sold row.
    Poshmark publishes no public sale time. `status_changed_at` exists
    and moves when a listing sells, but it also moves on other
    transitions, so it stays in raw_json and never becomes a timestamp.
  - `original_price` "0.0" is a seller-left-it-blank sentinel, not a
    price, so it is already NULL by the time it reaches here.

    IDEMPOTENCE

`resale_listings` is keyed (source, listing_id) and upserts. A snapshot
is keyed (source, listing_id, observed_at) and is a point-in-time fact,
so re-running appends a new observation rather than overwriting one --
which is the whole reason the snapshot table is separate. Re-running this
script is therefore safe and is how a price series accumulates.

    WHAT IT DOES NOT DO

No proxy, no user-agent rotation, no challenge solving, no disallowed
path. A 403 or a challenge body raises StopRoute inside the harvester,
is recorded as a blocked outcome, and ends that brand's route.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import psycopg
from dotenv import load_dotenv

from fmi.capture.bulk.poshmark_bulk import (
    PoshmarkBulkHarvester,
    StopRoute,
)
from fmi.capture.ingestion.observations import (
    close_capture_run,
    open_capture_run,
    record_observation,
)
from fmi.capture.scope_gate import classify_url
from fmi.vocab.controlled_values import CaptureMethod

SOURCE = "Poshmark"

# The brand hubs to sweep. Weighted toward womenswear on purpose: the
# corpus is 2.56M Grailed rows of which womenswear is 2.8% of everything
# seen sold, and that is a sampling artefact, not a market fact. These
# are the slugs as Poshmark spells them in /brand/<slug>.
DEFAULT_BRANDS: tuple[str, ...] = (
    "Levi's", "Zara", "Free People", "Anthropologie", "Madewell",
    "Reformation", "Aritzia", "Lululemon", "Nike", "Adidas",
    "Urban Outfitters", "J. Crew", "Banana Republic", "Everlane",
    "Abercrombie & Fitch", "American Eagle", "Brandy Melville",
    "Princess Polly", "Realisation Par", "For Love & Lemons",
    "Ganni", "Staud", "Cult Gaia", "Farm Rio", "Sezane",
    "Doen", "Christy Dawn", "Faithfull the Brand", "Rouje",
    "Skims", "Alo Yoga", "Vuori", "Outdoor Voices", "Set Active",
    "Coach", "Kate Spade", "Marc Jacobs", "Tory Burch",
    "Patagonia", "The North Face", "Carhartt", "Dickies",
)

# Both sides of the book. "available" is the ask side; "sold_out" is the
# only availability filter that yields realised prices, and it is the
# value Poshmark's own UI labels "Sold Items".
AVAILABILITIES: tuple[str, ...] = ("available", "sold_out")


def _dec(value) -> Decimal | None:
    if value in (None, "", "0.0"):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _ts(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _arr(value) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [value] if value else None
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value] or None
    return None


def _jsonb(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, default=str)


LISTING_SQL = """
INSERT INTO resale_listings (
    source, listing_id, product_id, variant_id, brand, brand_raw,
    item_name, description, hashtags, department, category, subcategory,
    size_label, size_system, condition_raw, condition_details, colors,
    seller_id, seller_location_text, canonical_url
) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (source, listing_id) DO UPDATE SET
    condition_details = COALESCE(EXCLUDED.condition_details,
                                 resale_listings.condition_details),
    colors = COALESCE(EXCLUDED.colors, resale_listings.colors),
    brand = COALESCE(EXCLUDED.brand, resale_listings.brand),
    item_name = EXCLUDED.item_name,
    description = COALESCE(EXCLUDED.description, resale_listings.description),
    department = COALESCE(EXCLUDED.department, resale_listings.department),
    category = COALESCE(EXCLUDED.category, resale_listings.category),
    subcategory = COALESCE(EXCLUDED.subcategory, resale_listings.subcategory),
    size_label = COALESCE(EXCLUDED.size_label, resale_listings.size_label),
    size_system = COALESCE(EXCLUDED.size_system, resale_listings.size_system),
    canonical_url = EXCLUDED.canonical_url
"""

SNAPSHOT_SQL = """
INSERT INTO listing_snapshots (
    source, listing_id, observed_at, status, listed_at, listed_at_precision,
    updated_at, sold_at, sold_at_precision, asking_price, original_price,
    sold_price, shipping_price, lowest_ask, highest_bid, currency,
    likes_count, comments_count, image_urls
) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (source, listing_id, observed_at) DO NOTHING
"""

RUN_SQL = """
INSERT INTO capture_runs (
    capture_id, source, capture_method, started_at, completed_at,
    query_manifest_json, access_basis, result_status
) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
"""


def listing_params(row: dict) -> tuple:
    return (
        SOURCE,
        row["listing_id"],
        row.get("product_id"),
        row.get("variant_id"),
        row.get("brand"),
        row.get("brand_raw") or row.get("brand"),
        row.get("item_name") or "(untitled)",
        row.get("description"),
        _arr(row.get("hashtags_style_tags")),
        row.get("department"),
        row.get("category"),
        row.get("subcategory"),
        row.get("size_label"),
        row.get("size_system"),
        row.get("condition_raw") or row.get("condition"),
        # Both of these were being dropped while their columns sat empty:
        # condition_details carried "Like New", colors carried "Blue".
        row.get("condition_details"),
        _arr(row.get("colors")),
        row.get("seller_id"),
        row.get("seller_location_text"),
        row.get("final_url") or row.get("requested_url") or "",
    )


def snapshot_params(row: dict) -> tuple:
    return (
        SOURCE,
        row["listing_id"],
        _ts(row.get("observed_at")) or datetime.now(timezone.utc),
        row.get("status") or "unknown",
        _ts(row.get("listed_at")),
        row.get("listed_at_precision"),
        _ts(row.get("updated_at")),
        _ts(row.get("sold_at")),          # always NULL on Poshmark
        row.get("sold_at_precision"),     # "unknown" on every sold row
        _dec(row.get("asking_price")),
        _dec(row.get("original_price")),
        _dec(row.get("sold_price")),
        _dec(row.get("shipping_price")),
        _dec(row.get("lowest_ask")),
        _dec(row.get("highest_bid")),
        row.get("currency"),
        row.get("likes_count"),
        row.get("comments_count"),
        _arr(row.get("image_urls")),
    )


def harvest(conn, brand: str, availability: str, max_pages: int) -> dict:
    listings = snapshots = pages = 0
    status = "success"
    note = ""

    # Opened BEFORE collecting, so every document has a parent to point at.
    capture_id = open_capture_run(
        conn, source=SOURCE, capture_method=CaptureMethod.HTTP_GET.value,
        manifest={"brand": brand, "availability": availability,
                  "max_pages": max_pages})

    harvester = PoshmarkBulkHarvester(availability=availability)
    try:
        for result in harvester.harvest_brand(brand, max_pages=max_pages):
            pages += 1
            if not result.rows:
                continue
            with conn.cursor() as cur:
                cur.executemany(LISTING_SQL, [listing_params(r) for r in result.rows])
                listings += cur.rowcount if cur.rowcount and cur.rowcount > 0 else len(result.rows)
                cur.executemany(SNAPSHOT_SQL, [snapshot_params(r) for r in result.rows])
                snapshots += len(result.rows)
            # THE DOCUMENT, NOT OUR READING OF IT. row["raw_json"] is
            # Poshmark's own object for this listing -- 36 keys including
            # first_user_price_amount_raw, which nothing downstream can
            # currently compute because it was being thrown away here.
            for r in result.rows:
                if r.get("raw_json"):
                    record_observation(
                        conn, capture_id,
                        source_record_id=r["listing_id"],
                        document=r["raw_json"],
                        requested_url=r.get("requested_url"),
                        final_url=r.get("final_url"),
                        observed_at=_ts(r.get("observed_at")),
                        http_status=200)
            conn.commit()
    except StopRoute as exc:
        status, note = "blocked", str(exc)[:400]
        conn.rollback()
    except Exception as exc:                                   # noqa: BLE001
        status, note = "error", f"{type(exc).__name__}: {exc}"[:400]
        conn.rollback()
    finally:
        harvester.close()

    close_capture_run(conn, capture_id, result_status=status,
                      manifest={"brand": brand, "availability": availability,
                                "max_pages": max_pages, "pages_fetched": pages,
                                "rows": snapshots, "note": note})
    return {"brand": brand, "availability": availability, "pages": pages,
            "listings": listings, "snapshots": snapshots, "status": status,
            "note": note}


def main() -> int:
    # Run time, not import time: importing a script must not publish .env
    # into os.environ (tests import scripts/; see tests/conftest.py).
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    ap = argparse.ArgumentParser()
    ap.add_argument("--brands", nargs="*", default=list(DEFAULT_BRANDS))
    ap.add_argument("--max-pages", type=int, default=10)
    ap.add_argument("--availability", nargs="*", default=list(AVAILABILITIES))
    args = ap.parse_args()

    # Step 1, scope gate: refuse to start if the host is not registered.
    basis = classify_url("https://poshmark.com/brand/Levi's")
    print(f"scope gate: poshmark.com -> {basis.value}")

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL not set", file=sys.stderr)
        return 2

    total_rows = 0
    blocked = 0
    with psycopg.connect(url) as conn:
        for brand in args.brands:
            for availability in args.availability:
                out = harvest(conn, brand, availability, args.max_pages)
                total_rows += out["snapshots"]
                if out["status"] != "success":
                    blocked += 1
                flag = "" if out["status"] == "success" else f"  [{out['status']}] {out['note'][:80]}"
                print(f"{brand:26s} {availability:10s} pages={out['pages']:3d} "
                      f"rows={out['snapshots']:5d}  total={total_rows:7d}{flag}",
                      flush=True)

    print(f"\nDONE  rows={total_rows}  non-success routes={blocked}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
