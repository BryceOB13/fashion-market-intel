"""raw_observations: keep the document, not just what we understood of it.

    WHY THIS EXISTS

`raw_observations` held 2,646,233 rows on 2026-08-05, every one of them
Grailed. Poshmark, GOAT and Vinted had written none, because their
backfill scripts inserted parsed rows into `resale_listings` and
`listing_snapshots` and dropped the source document on the floor.

The cost is not theoretical. One Poshmark listing:

    parser emits         32 non-null fields
    writer stored        23
    raw_json discarded   1,652 bytes across 36 top-level keys

Among the discarded keys: `first_user_price_amount_raw` (the seller's
ORIGINAL asking price, which is a markdown signal the corpus currently
cannot compute at all), `condition_code`, `condition_label_basis`,
`inventory_status_raw`, `first_published_at_raw`, `brand_id`,
`department_id`, `category_v2_id`, and the seller aggregates.

Every one of those is a fact the platform stated plainly and we chose not
to keep. The only way to recover them later is to re-fetch the entire
corpus, and by then the listings will have changed or gone.

    THE RULE

A parser decides what a document MEANS. It must never decide what the
document IS. Store the record as served; parse a copy. Then a better
parser next year can be run over this year's documents, which is the
difference between a corpus and a cache.

    WHAT content_sha256 HASHES

The platform's own serialized record for that listing, byte for byte as
observed -- Poshmark's embedded state object, GOAT's buy_bar_data
variant, Vinted's JSON-LD Product block. NOT our parsed intake row.

That distinction is the whole point of the column. If the hash were
taken over the parsed dict, changing a parser would silently change the
identity of an unchanged document, and the field would no longer answer
the only question it exists to answer: did the source change?
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

OBSERVATION_SQL = """
INSERT INTO raw_observations (
    observation_id, capture_id, source_record_id, source_record_type,
    requested_url, final_url, canonical_url, observed_at, http_status,
    content_sha256, raw_json
) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (observation_id) DO NOTHING
"""


def canonical_bytes(document: Any) -> bytes:
    """The bytes we hash and store.

    A str is already a serialization and is hashed as-is: re-encoding it
    through json would reorder keys and change the hash of a document
    that never changed. A dict is serialized with sorted keys so that two
    observations of the same record hash equal regardless of the order
    the platform happened to emit.
    """
    if isinstance(document, bytes):
        return document
    if isinstance(document, str):
        return document.encode("utf-8")
    return json.dumps(document, sort_keys=True, default=str).encode("utf-8")


def content_sha256(document: Any) -> str:
    return hashlib.sha256(canonical_bytes(document)).hexdigest()


def record_observation(
    conn,
    capture_id: str,
    *,
    source_record_id: str,
    document: Any,
    source_record_type: str = "listing",
    requested_url: str | None = None,
    final_url: str | None = None,
    canonical_url: str | None = None,
    observed_at: datetime | None = None,
    http_status: int | None = None,
) -> str:
    """Store one source document and return its observation_id.

    `document` is the platform's own record -- the object it served, not
    the row we made of it. Passing a parsed intake row here would defeat
    the module.
    """
    observation_id = str(uuid.uuid4())
    raw = document if isinstance(document, str) else json.dumps(
        document, sort_keys=True, default=str)
    with conn.cursor() as cur:
        cur.execute(OBSERVATION_SQL, (
            observation_id,
            capture_id,
            str(source_record_id),
            source_record_type,
            requested_url,
            final_url,
            canonical_url or final_url or requested_url,
            observed_at or datetime.now(timezone.utc),
            http_status,
            content_sha256(document),
            raw,
        ))
    return observation_id


def open_capture_run(
    conn,
    *,
    source: str,
    capture_method: str,
    access_basis: str = "public_page_permitted",
    manifest: dict | None = None,
) -> str:
    """Open a capture run BEFORE collecting, and return its id.

    The three backfill scripts previously inserted their capture_runs row
    at the END. That is too late to be a lineage anchor: every
    observation collected during the run needs a capture_id to point at,
    so a run that dies mid-way leaves its documents parentless -- or,
    worse, leaves nothing on the record at all, which is exactly the
    shape of a failed run that later reads as "we never tried".
    """
    capture_id = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO capture_runs (capture_id, source, capture_method,"
            " started_at, query_manifest_json, access_basis, result_status)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (capture_id, source, capture_method,
             datetime.now(timezone.utc),
             json.dumps(manifest or {}, default=str),
             access_basis, "partial"))
    conn.commit()
    return capture_id


def close_capture_run(conn, capture_id: str, *, result_status: str,
                      manifest: dict | None = None) -> None:
    with conn.cursor() as cur:
        if manifest is None:
            cur.execute(
                "UPDATE capture_runs SET completed_at = %s, result_status = %s"
                " WHERE capture_id = %s",
                (datetime.now(timezone.utc), result_status, capture_id))
        else:
            cur.execute(
                "UPDATE capture_runs SET completed_at = %s, result_status = %s,"
                " query_manifest_json = %s WHERE capture_id = %s",
                (datetime.now(timezone.utc), result_status,
                 json.dumps(manifest, default=str), capture_id))
    conn.commit()


__all__ = ["canonical_bytes", "content_sha256", "record_observation",
           "open_capture_run", "close_capture_run"]
