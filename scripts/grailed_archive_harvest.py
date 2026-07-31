"""Grailed at scale, from the Internet Archive, with vocabulary mining.

This is the harvest loop the pieces were built for but never run together.
Verified inputs, measured 2026-07-24 and 2026-07-27:

- The CDX index holds roughly 243,000 distinct archived
  grailed.com/listings URLs, served by web.archive.org's public CDX and
  replay APIs.
- An archived snapshot fetched in raw ("id_") mode still carries Grailed's
  full __NEXT_DATA__ payload, so the live-calibrated adapter parses it
  into a complete intake row: brand, price, size, condition, department,
  category, seller, and an exact listing timestamp.
- Nothing here touches grailed.com. Every request goes to
  web.archive.org, which publishes these APIs for research use.

WHAT IT WRITES

1. Canonical rows: capture_runs, raw_observations, resale_listings and
   listing_snapshots, so archived listings land in the same tables as live
   captures and every existing metric can read them.
2. Seller-register vocabulary: each listing's title and description go
   through fmi.vocab.discovery, which mines attribute phrases (oversized,
   hand painted, sun faded, blown out) rather than matching a fixed list.
   Discovered terms accumulate in archive_vocabulary with their facet,
   frequency, distinctiveness and first and last seen dates.

PACING

archive.org is a nonprofit. The default delay is conservative, the run is
bounded by an explicit snapshot budget, and progress is checkpointed after
every batch so the job can be stopped and resumed without refetching.

Run:
    python scripts/grailed_archive_harvest.py --max 500
    python scripts/grailed_archive_harvest.py --max 5000 --delay 1.5
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fmi.capture.bulk.wayback_bulk import WaybackClient, harvest_archived_listings
from fmi.config import settings
from fmi.db.connection import connect
from fmi.vocab.discovery import discover_terms

VOCAB_DDL = """
CREATE TABLE IF NOT EXISTS archive_vocabulary (
    term_normalized VARCHAR PRIMARY KEY,
    facet VARCHAR,
    register VARCHAR,
    near_garment BIGINT,
    corpus_total BIGINT,
    distinctiveness DOUBLE PRECISION,
    first_seen VARCHAR,
    last_seen VARCHAR,
    example VARCHAR,
    updated_at TIMESTAMPTZ
)
"""

PROGRESS_DDL = """
CREATE TABLE IF NOT EXISTS archive_harvest_progress (
    url VARCHAR PRIMARY KEY,
    harvested_at TIMESTAMPTZ,
    outcome VARCHAR
)
"""


def content_hash_for(row: dict) -> str | None:
    """Stable SHA-256 over the row's substantive fields, or None.

    A per-observation UUID must never stand in for a content hash: it is
    unique by construction, so every re-capture of an unchanged listing
    would read as new content and write a duplicate snapshot. Returning
    None instead leaves the row correctly marked "content unknown", which
    the dedup guard treats as always-new rather than as a false match.
    """
    existing = row.get("content_sha256")
    if existing:
        return str(existing)
    fields = (
        "listing_id", "brand", "item_name", "description", "department",
        "category", "subcategory", "size_label", "condition_raw",
        "asking_price", "sold_price", "currency", "status",
    )
    payload = {key: row.get(key) for key in fields}
    if all(value in (None, "") for value in payload.values()):
        return None
    canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def persist_rows(conn, rows: list[dict]) -> int:
    """Land parsed intake rows in the canonical tables. Returns rows written."""
    written = 0
    capture_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    conn.execute(
        "INSERT INTO capture_runs (capture_id, source, capture_method, started_at, "
        "completed_at, access_basis, result_status, query_manifest_json) "
        "VALUES (?, 'Grailed', 'official_api', ?, ?, 'archive', 'success', ?)",
        [capture_id, now, now,
         json.dumps({"via": "web.archive.org CDX + id_ replay",
                     "note": "archive route; the origin site is never contacted"})],
    )
    for row in rows:
        listing_id = row.get("listing_id")
        if not listing_id:
            continue
        observation_id = str(uuid.uuid4())
        observed_at = row.get("observed_at")
        conn.execute(
            "INSERT INTO raw_observations (observation_id, capture_id, source_record_id, "
            "source_record_type, requested_url, final_url, observed_at, content_sha256) "
            "VALUES (?, ?, ?, 'listing', ?, ?, ?, ?)",
            [observation_id, capture_id, str(listing_id), row.get("requested_url"),
             row.get("final_url"), observed_at, content_hash_for(row)],
        )
        conn.execute(
            "INSERT INTO resale_listings (source, listing_id, brand, brand_raw, item_name, "
            "description, department, category, subcategory, size_label, condition_raw, "
            "seller_id, seller_location_text, canonical_url) "
            "VALUES ('Grailed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            [str(listing_id), row.get("brand"), row.get("brand_raw"), row.get("item_name"),
             row.get("description"), row.get("department"), row.get("category"),
             row.get("subcategory"), row.get("size_label"), row.get("condition_raw"),
             row.get("seller_id"), row.get("seller_location_text"),
             row.get("requested_url")],
        )
        conn.execute(
            "INSERT INTO listing_snapshots (source, listing_id, observed_at, status, "
            "listed_at, listed_at_precision, sold_at, sold_at_precision, asking_price, "
            "sold_price, currency) VALUES ('Grailed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [str(listing_id), observed_at, row.get("status") or "unknown",
             row.get("listed_at"), row.get("listed_at_precision"), row.get("sold_at"),
             row.get("sold_at_precision"), row.get("asking_price"), row.get("sold_price"),
             row.get("currency")],
        )
        conn.execute(
            "INSERT INTO archive_harvest_progress VALUES (?, ?, 'success') "
            "ON CONFLICT DO NOTHING",
            [row.get("requested_url"), now],
        )
        written += 1
    return written


def mine_vocabulary(conn, rows: list[dict], period: str) -> int:
    """Mine seller-register attribute vocabulary from titles and descriptions."""
    docs = []
    for row in rows:
        for key in ("item_name", "description"):
            text = row.get(key)
            if text:
                docs.append((str(text), "seller", period))
    if not docs:
        return 0
    terms, _report = discover_terms(docs, min_frequency=3, min_distinctiveness=0.10)
    now = datetime.now(timezone.utc)
    for term in terms:
        payload = term.as_row()
        # Accumulate across batches rather than overwriting: a term seen in
        # an earlier batch keeps its earliest first_seen and grows its counts.
        conn.execute(
            """
            INSERT INTO archive_vocabulary AS v VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (term_normalized) DO UPDATE SET
                near_garment = v.near_garment + excluded.near_garment,
                corpus_total = v.corpus_total + excluded.corpus_total,
                distinctiveness = (v.near_garment + excluded.near_garment)::DOUBLE PRECISION
                                  / nullif(v.corpus_total + excluded.corpus_total, 0),
                first_seen = least(v.first_seen, excluded.first_seen),
                last_seen  = greatest(v.last_seen, excluded.last_seen),
                facet = coalesce(v.facet, excluded.facet),
                updated_at = excluded.updated_at
            """,
            [payload["term_normalized"], payload["facet"], "seller",
             payload["near_garment"], payload["corpus_total"],
             payload["distinctiveness"], payload["first_seen"], payload["last_seen"],
             payload["example"], now],
        )
    return len(terms)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=500, help="snapshot budget for this run")
    ap.add_argument("--delay", type=float, default=2.0, help="seconds between archive requests")
    ap.add_argument("--from-date", dest="from_date", default="2025",
                    help="CDX from bound; 2025 and 2026 are the heavy crawl years")
    ap.add_argument("--to-date", dest="to_date", default="2026")
    ap.add_argument("--batch", type=int, default=25, help="rows per persist/mine checkpoint")
    ap.add_argument("--offset", type=int, default=None,
                    help="CDX offset; advances the window past exhausted pages on resume")
    args = ap.parse_args()

    conn = connect(settings.duckdb_path, apply_schema=True)
    conn.execute(VOCAB_DDL)
    conn.execute(PROGRESS_DDL)
    done = {r[0] for r in conn.execute(
        "SELECT url FROM archive_harvest_progress WHERE outcome='success'").fetchall()}
    print(f"already harvested: {len(done):,} urls (these are skipped)")

    client = WaybackClient(delay_seconds=args.delay)
    total_rows = total_terms = 0
    period = datetime.now(timezone.utc).strftime("%Y-%m")

    rows, report = harvest_archived_listings(
        url_pattern="grailed.com/listings*",
        source="Grailed",
        max_snapshots=args.max,
        from_date=args.from_date,
        to_date=args.to_date,
        client=client,
        skip_urls=done,
        offset=args.offset,
    )

    # skip_urls already dropped finished work before it cost a fetch; this
    # second pass only catches URLs completed by a concurrent run.
    fresh = [r for r in rows if r.get("requested_url") not in done]
    print(f"parsed rows: {len(rows):,} ({len(fresh):,} new, "
          f"{report.get('skipped_already_harvested', 0):,} skipped before fetch)")
    for i in range(0, len(fresh), args.batch):
        batch = fresh[i : i + args.batch]
        total_rows += persist_rows(conn, batch)
        total_terms = mine_vocabulary(conn, batch, period) or total_terms
        print(f"  checkpoint {i + len(batch):>5}/{len(fresh)}  listings={total_rows}")

    print(f"\nlistings persisted : {total_rows:,}")
    print(f"report             : { {k: v for k, v in report.items() if k != 'notes'} }")
    vocab = conn.execute("SELECT count(*) FROM archive_vocabulary").fetchone()[0]
    print(f"vocabulary terms   : {vocab:,}")
    for r in conn.execute(
        "SELECT term_normalized, facet, near_garment, round(distinctiveness::numeric,2) "
        "FROM archive_vocabulary ORDER BY near_garment DESC LIMIT 15").fetchall():
        print(f"    {str(r[0])[:30]:32s} {str(r[1] or '-'):13s} n={r[2]:>5} d={r[3]}")


if __name__ == "__main__":
    main()
