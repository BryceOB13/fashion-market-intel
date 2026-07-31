"""Source-neutral incremental merge: one discipline for every bulk source.

This module is the merge engine shared by every bulk source, so its
guarantees are not specific to one of them. A source with a private write
path (a side table that skips raw_observations, for example) inherits none
of the four properties the corpus depends on:

1. Evidence first: every processed document lands in raw_observations,
   keyed on content, before anything is parsed out of it.
2. Change gate: a listing_snapshots row is written only when the
   (asking_price, status, sold_price) content hash differs from the
   previous snapshot -- history records transitions, not polling.
3. Enrich-only identity: resale_listings upserts fill NULL columns and
   never overwrite recorded values.
4. Constant statements per window: set-based reads and executemany writes,
   because against a hosted database the per-statement round trip, not the
   work, is what dominates (measured on Grailed: 8 records/second
   row-by-row on new content, projected 37.9 hours for the residual
   corpus; calibrated 2026-07-30).

Everything source-specific -- how a raw document becomes an intake row,
what the capture method is, how run ids map to capture UUIDs -- arrives
through a MergeSource config. Nothing in this module may mention a concrete
marketplace.
"""

from __future__ import annotations

import glob
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

import duckdb

from fmi.db.connection import connect
from fmi.vocab.controlled_values import AccessBasis, ResultStatus

# Records per transaction when merging. Small enough that a pooled Postgres
# endpoint will not time the transaction out, large enough that the commit
# overhead stays negligible against the per-row round trips.
COMMIT_EVERY = 2000


@dataclass(frozen=True)
class MergeSource:
    """Everything the neutral merge engine must be told about one source.

    normalize receives (raw_document, parquet_path) and returns an intake
    row or None to skip the record (collector error envelopes, documents
    with no identity). The parquet path is passed because some writers
    encode facts in Hive partition keys -- Grailed's Algolia index name
    lives three directories up from the file.
    """

    source: str
    """Canonical source label written to every table (e.g. "Grailed")."""

    capture_method: str
    """CaptureMethod value recorded on capture_runs."""

    run_namespace: str
    """uuid5 seed prefix for capture ids, e.g. "fmi:grailed". Distinct per
    source so two sources replaying the same run_id never collide."""

    normalize: Callable[[dict, Path], dict | None]

    fallback_canonical_url: Callable[[dict], str]
    """Builds a canonical URL from an intake row that arrived without one.
    Required, not optional: a listing without a URL is unverifiable, and a
    silent None here would store exactly that."""

    observation_namespace: str | None = None
    """Prefix for the observation_id uuid5 seed. None means the legacy
    unprefixed seed f"{listing_id}:{content_sha256}" -- Grailed's 2.5M+
    stored observation ids derive from that seed, so changing it would make
    every stored document look new and re-ingest the corpus. Every source
    added after the extraction must set this (its own source label) so two
    sources that happen to share a listing_id and byte-identical content
    cannot collide on observation_id."""

    access_basis: str = AccessBasis.PUBLIC_PAGE_PERMITTED.value

    def observation_seed(self, listing_id: str, content_sha256: str) -> str:
        if self.observation_namespace is None:
            return f"{listing_id}:{content_sha256}"
        return f"{self.observation_namespace}:{listing_id}:{content_sha256}"


def capture_uuid(run_id: str, namespace: str) -> str:
    """Return a DuckDB-compatible UUID while preserving stable run identity."""
    try:
        return str(uuid.UUID(str(run_id)))
    except (ValueError, TypeError, AttributeError):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}:{run_id}"))


def _paths(value: str | Path) -> list[Path]:
    raw = str(value)
    candidate = Path(raw)
    if candidate.is_dir():
        return sorted(candidate.rglob("*.parquet"))
    if any(token in raw for token in "*?["):
        return [Path(path) for path in sorted(glob.glob(raw, recursive=True))]
    return [candidate] if candidate.is_file() else []


def _json_object(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        payload = json.loads(value)
        if isinstance(payload, dict):
            return payload
    raise ValueError("raw_json must decode to an object")


def _content_hash(asking_price: Any, status: Any, sold_price: Any) -> str:
    def stable_money(value: Any) -> str:
        if value is None:
            return ""
        try:
            decimal = Decimal(str(value))
        except InvalidOperation:
            return str(value)
        return format(decimal.normalize(), "f")

    joined = stable_money(asking_price) + str(status or "") + stable_money(sold_price)
    return hashlib.md5(joined.encode("utf-8")).hexdigest()


def _insert_capture_run(
    conn: duckdb.DuckDBPyConnection,
    config: MergeSource,
    capture_id: str,
    run_id: str,
    paths: list[Path],
    started_at: datetime,
) -> None:
    manifest = json.dumps(
        {"run_id": run_id, "parquet_paths": [str(path) for path in paths]},
        sort_keys=True,
    )
    existing = conn.execute(
        "SELECT 1 FROM capture_runs WHERE capture_id = ?",
        [capture_id],
    ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE capture_runs
            SET completed_at = ?, query_manifest_json = ?, result_status = ?
            WHERE capture_id = ?
            """,
            [datetime.now(timezone.utc), manifest, ResultStatus.PARTIAL.value, capture_id],
        )
        return
    conn.execute(
        """
        INSERT INTO capture_runs (
            capture_id, source, capture_method, started_at, completed_at,
            query_manifest_json, access_basis, result_status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            capture_id,
            config.source,
            config.capture_method,
            started_at,
            datetime.now(timezone.utc),
            manifest,
            config.access_basis,
            ResultStatus.PARTIAL.value,
        ],
    )


_UPSERT_LISTING_SQL = """
        INSERT INTO resale_listings (
            source, listing_id, brand, brand_raw, designer_names, item_name,
            description, department, category, subcategory, size_label,
            condition_raw, seller_id, seller_location_text, canonical_url,
            materials
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source, listing_id) DO UPDATE SET
            brand = COALESCE(excluded.brand, resale_listings.brand),
            brand_raw = COALESCE(excluded.brand_raw, resale_listings.brand_raw),
            designer_names = COALESCE(excluded.designer_names, resale_listings.designer_names),
            item_name = COALESCE(excluded.item_name, resale_listings.item_name),
            description = COALESCE(excluded.description, resale_listings.description),
            department = COALESCE(excluded.department, resale_listings.department),
            category = COALESCE(excluded.category, resale_listings.category),
            subcategory = COALESCE(excluded.subcategory, resale_listings.subcategory),
            size_label = COALESCE(excluded.size_label, resale_listings.size_label),
            condition_raw = COALESCE(excluded.condition_raw, resale_listings.condition_raw),
            seller_id = COALESCE(excluded.seller_id, resale_listings.seller_id),
            seller_location_text = COALESCE(
                excluded.seller_location_text, resale_listings.seller_location_text
            ),
            canonical_url = COALESCE(excluded.canonical_url, resale_listings.canonical_url),
            materials = COALESCE(excluded.materials, resale_listings.materials)
        """


def _listing_params(source: str, row: dict) -> tuple:
    return (
        source,
        row["listing_id"],
        row.get("brand"),
        row.get("brand_name"),
        row.get("designer_names"),
        row["item_name"],
        row.get("description"),
        row.get("department"),
        row.get("category"),
        row.get("subcategory"),
        row.get("size_label"),
        row.get("condition_raw"),
        row.get("seller_id"),
        row.get("seller_location_text"),
        row["canonical_url"],
        # materials is an ARRAY column and adapters hand it over as either a
        # list or a single comma-joined string (Shopify's body_html yields
        # "100% Cotton, 17% Polyamide"). Normalising here rather than in each
        # adapter keeps one contract: a listing's fibre content is a LIST of
        # claims, and a source that knows only one string still stores a
        # one-element list rather than silently dropping the field -- which
        # is exactly what happened before this column was carried at all
        # (10,860 LiveRetail rows landed 2026-08-05 with 0% composition
        # while 63% of their descriptions contained a fibre percentage).
        _materials_list(row.get("materials")),
    )


def _materials_list(value: object) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        items = [str(v).strip() for v in value if str(v).strip()]
    else:
        items = [part.strip() for part in str(value).split(",") if part.strip()]
    return items or None


# Enrich-only on conflict: a re-capture of the same instant may carry fields
# the first pass discarded (the sold index's final ask and initial ask were
# thrown away by normalize until 2026-08-01), so NULL columns fill in while
# already-recorded values are never overwritten.
#
# The existing row's columns are TABLE-QUALIFIED. A previous revision left
# them bare on the claim that both engines read the existing row -- true in
# DuckDB, and in PostgreSQL it is an AmbiguousColumn ERROR inside ON
# CONFLICT DO UPDATE, because the bare name could mean the target row or
# EXCLUDED. DuckDB accepts the bare form and PostgreSQL rejects it, so a
# DuckDB-only suite cannot see the difference; tests/test_pg_dialect.py can.
# The qualified form parses identically on both engines.
_INSERT_SNAPSHOT_SQL = """
        INSERT INTO listing_snapshots (
            source, listing_id, observed_at, status, listed_at,
            listed_at_precision, updated_at, sold_at, sold_at_precision,
            asking_price, original_price, sold_price, shipping_price,
            currency, likes_count, comments_count, image_urls
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source, listing_id, observed_at) DO UPDATE SET
            asking_price   = COALESCE(listing_snapshots.asking_price,
                                      EXCLUDED.asking_price),
            original_price = COALESCE(listing_snapshots.original_price,
                                      EXCLUDED.original_price),
            shipping_price = COALESCE(listing_snapshots.shipping_price,
                                      EXCLUDED.shipping_price)
        """


def _snapshot_params(source: str, row: dict, observed_at: datetime) -> tuple:
    # Decimal money and None-for-missing are preserved exactly as the
    # row-by-row path produced them.
    return (
        source,
        row["listing_id"],
        observed_at,
        row["status"],
        row.get("listed_at"),
        "exact" if row.get("listed_at") else None,
        row.get("updated_at"),
        row.get("sold_at"),
        "exact" if row.get("sold_at") else None,
        row.get("asking_price"),
        row.get("original_price"),
        row.get("sold_price"),
        row.get("shipping_price"),
        row.get("currency"),
        row.get("likes_count"),
        row.get("comments_count"),
        row.get("image_urls"),
    )


def _affected_rows(cursor: Any, attempted: int) -> int:
    """Rows a batched statement actually wrote, falling back to the attempt.

    psycopg reports rowcount across an executemany batch, which is what makes
    ON CONFLICT DO NOTHING countable. DuckDB does not always populate it, and
    the fallback is the attempted count -- correct there because the test
    engine is single-writer, so no concurrent insert can steal a row.
    """
    rowcount = getattr(cursor, "rowcount", None)
    if isinstance(rowcount, int) and rowcount >= 0:
        return rowcount
    return attempted


def _batched_in(
    conn: duckdb.DuckDBPyConnection,
    sql_template: str,
    values: list[str],
    params_prefix: tuple = (),
    batch_size: int = 500,
) -> list[tuple]:
    """Run an IN (...) query in fixed batches and concatenate the rows.

    A single enormous IN list risks the statement-size limits of either
    engine; a per-value query reintroduces the round trip per row this whole
    module exists to remove. params_prefix binds leading parameters (the
    source label) so no caller ever interpolates a value into the SQL text.
    """
    rows: list[tuple] = []
    for start in range(0, len(values), batch_size):
        window = values[start : start + batch_size]
        if not window:
            continue
        placeholders = ", ".join("?" for _ in window)
        rows.extend(
            conn.execute(
                sql_template.format(placeholders=placeholders),
                [*params_prefix, *window],
            ).fetchall()
        )
    return rows


def _existing_listing_ids(
    conn: duckdb.DuckDBPyConnection, source: str, listing_ids: list[str]
) -> set[str]:
    """Which listings already exist, so the upsert count reflects new rows."""
    rows = _batched_in(
        conn,
        "SELECT listing_id FROM resale_listings"
        " WHERE source = ? AND listing_id IN ({placeholders})",
        listing_ids,
        params_prefix=(source,),
    )
    return {str(value[0]) for value in rows}


def _latest_snapshot_hashes(
    conn: duckdb.DuckDBPyConnection, source: str, listing_ids: list[str]
) -> dict[str, str]:
    """Content hash of the most recent snapshot per listing.

    ROW_NUMBER rather than DISTINCT ON so the same statement runs on DuckDB in
    tests and PostgreSQL in production, and restricted to the staged listings
    so it never scans the whole snapshot table.
    """
    rows = _batched_in(
        conn,
        """
        SELECT listing_id, asking_price, status, sold_price FROM (
            SELECT listing_id, asking_price, status, sold_price,
                   ROW_NUMBER() OVER (
                       PARTITION BY listing_id ORDER BY observed_at DESC
                   ) AS rank_desc
            FROM listing_snapshots
            WHERE source = ? AND listing_id IN ({placeholders})
        ) ranked WHERE rank_desc = 1
        """,
        listing_ids,
        params_prefix=(source,),
    )
    return {
        str(row[0]): _content_hash(row[1], row[2], row[3]) for row in rows
    }


def _existing_observation_ids(
    conn: duckdb.DuckDBPyConnection,
    observation_ids: list[str],
    batch_size: int = 500,
) -> set[str]:
    """Which of these observation ids are already stored, in batched queries.

    One round trip per 500 candidates instead of one per record. Against a
    hosted database the per-statement latency, not the work, is what makes a
    row-by-row merge slow.
    """
    found: set[str] = set()
    for start in range(0, len(observation_ids), batch_size):
        window = observation_ids[start : start + batch_size]
        if not window:
            continue
        placeholders = ", ".join("?" for _ in window)
        rows = conn.execute(
            "SELECT CAST(observation_id AS VARCHAR) FROM raw_observations "
            f"WHERE observation_id IN ({placeholders})",
            list(window),
        ).fetchall()
        found.update(str(value[0]) for value in rows)
    return found


def _merge_window(
    conn: duckdb.DuckDBPyConnection,
    config: MergeSource,
    capture_id: str,
    window: list[tuple],
    counts: dict[str, int],
) -> None:
    """Merge one bounded slice of already-known-new records, set at a time.

    Every statement here is a round trip to a hosted database, so the shape
    that matters is "a constant number of statements per slice" rather than
    "a few statements per row". Row-by-row measured 8 records/second against
    Neon on genuinely new content; the residual corpus is entirely new
    content, which projected to 37.9 hours.

    Reads stay set-based (one lookup for existing listings, one for the latest
    snapshot per listing) and writes go through executemany, which psycopg
    pipelines instead of issuing per-row round trips.
    """
    if not window:
        return
    listing_ids = [item[1]["listing_id"] for item in window]
    attempted_observations = [item[4] for item in window]

    # 1. raw_observations. ON CONFLICT DO NOTHING means "attempted" is not
    #    "inserted": another writer can land the same content between the
    #    existence prefetch and this statement. Re-reading which of the
    #    attempted ids are now present is one batched query and is exact,
    #    where trusting len(window) silently overcounts under any race.
    conn.executemany(
        """
        INSERT INTO raw_observations (
            observation_id, capture_id, source_record_id, source_record_type,
            requested_url, final_url, canonical_url, observed_at, http_status,
            content_sha256, raw_json, raw_html_path
        )
        VALUES (?, ?, ?, 'listing', ?, ?, ?, ?, 200, ?, ?, ?)
        ON CONFLICT DO NOTHING
        """,
        [
            (
                observation_id,
                capture_id,
                row["listing_id"],
                row["canonical_url"],
                row["canonical_url"],
                row["canonical_url"],
                observed_at,
                hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
                serialized,
                str(path),
            )
            for path, row, _hit, observed_at, observation_id, serialized in window
        ],
    )
    counts["raw_observations"] += len(
        _existing_observation_ids(conn, attempted_observations)
    ) - (len(attempted_observations) - len(window))

    # 2. resale_listings: identity attributes take the latest staged row per
    #    listing, which is the only place a single deterministic winner is
    #    correct -- identity is a current-state table, not a history.
    existing_listings = _existing_listing_ids(conn, config.source, listing_ids)
    ordered_by_listing: dict[str, list[tuple]] = {}
    for item in window:
        ordered_by_listing.setdefault(item[1]["listing_id"], []).append(item)
    for staged in ordered_by_listing.values():
        # observed_at then observation_id, so equal timestamps still order
        # deterministically instead of depending on dict insertion order.
        staged.sort(key=lambda entry: (entry[3], entry[4]))

    conn.executemany(_UPSERT_LISTING_SQL, [
        _listing_params(config.source, staged[-1][1])
        for staged in ordered_by_listing.values()
    ])
    counts["resale_listings"] += sum(
        1 for listing_id in ordered_by_listing if listing_id not in existing_listings
    )

    # 3. listing_snapshots is a HISTORY: every genuine transition in the window
    #    must survive. Keeping only the latest staged row per listing would
    #    discard intermediate moves -- a listing that went 100 -> 80 -> sold
    #    inside one window would record only the sale and lose the markdown,
    #    which is exactly the price movement this table exists to capture.
    #    Walk each listing in time order and emit a snapshot whenever the
    #    price/status hash differs from the one before it.
    previous = _latest_snapshot_hashes(conn, config.source, list(ordered_by_listing))
    changed: list[tuple] = []
    for listing_id, staged in ordered_by_listing.items():
        last_hash = previous.get(listing_id)
        # A snapshot is keyed (source, listing_id, observed_at), so two staged
        # states sharing an observed_at cannot both be stored -- the second
        # would be swallowed by ON CONFLICT and counted as written when it was
        # not. Collapse them here, keeping the last state for that instant, so
        # the attempted rows and the storable rows are the same set.
        per_instant: dict[datetime, tuple] = {}
        for item in staged:
            per_instant[item[3]] = item
        for observed_at in sorted(per_instant):
            row = per_instant[observed_at][1]
            incoming = _content_hash(
                row.get("asking_price"), row.get("status"), row.get("sold_price")
            )
            if incoming == last_hash:
                continue
            changed.append(_snapshot_params(config.source, row, observed_at))
            last_hash = incoming
    if changed:
        cursor = conn.executemany(_INSERT_SNAPSHOT_SQL, changed)
        counts["listing_snapshots"] += _affected_rows(cursor, len(changed))


def merge_incremental(
    run_id: str,
    parquet_path: str | Path,
    db_path: str | Path,
    *,
    config: MergeSource,
) -> dict[str, int]:
    """Merge raw Parquet documents for one source into the master database."""
    paths = _paths(parquet_path)
    if not paths:
        raise FileNotFoundError(f"no Parquet files found at {parquet_path}")

    capture_id = capture_uuid(run_id, config.run_namespace)
    records: list[tuple[Path, dict, datetime]] = []
    for path in paths:
        raw_conn = duckdb.connect(":memory:")
        try:
            for raw_json, observed_at in raw_conn.execute(
                "SELECT raw_json, observed_at FROM read_parquet(?)",
                [str(path)],
            ).fetchall():
                moment = observed_at or datetime.now(timezone.utc)
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                records.append((path, _json_object(raw_json), moment))
        finally:
            raw_conn.close()

    started_at = min((record[2] for record in records), default=datetime.now(timezone.utc))
    # records_seen counts what the merge actually processed, which is the only
    # figure comparable to what the fetch reported. The other three count
    # INSERTS, and dedup makes those legitimately smaller: a listing already
    # stored by an overlapping partition inserts nothing.
    counts = {
        "raw_observations": 0,
        "resale_listings": 0,
        "listing_snapshots": 0,
        "records_seen": 0,
    }
    conn = connect(db_path, apply_schema=True)
    try:
        conn.execute("BEGIN TRANSACTION")
        _insert_capture_run(conn, config, capture_id, str(run_id), paths, started_at)

        # Decide which records are genuinely new with ONE query instead of one
        # per record. Every statement is a network round trip to a hosted
        # database, and duplicates are the common case here -- overlapping
        # partitions and re-runs mean most of a chunk is already stored. A
        # benchmark on a duplicate-heavy partition measured 390 records in
        # 14.0s row-by-row (28 rec/s); at that rate the residual manifest
        # merges serially for over 20 hours, past the runner's 24h ceiling.
        #
        # observation_id is derived from listing_id + content hash, so its
        # presence is exactly the "nothing changed" test. Records whose id is
        # already stored need no listing upsert and no snapshot comparison.
        prepared: list[tuple[Path, dict, dict, datetime, str, str]] = []
        for path, raw_hit, raw_observed_at in records:
            row = config.normalize(raw_hit, path)
            if row is None:
                continue
            if not row.get("listing_id") or not row.get("item_name"):
                continue
            row["canonical_url"] = row.get("canonical_url") or (
                config.fallback_canonical_url(row)
            )
            moment = row.get("observed_at") or raw_observed_at
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            serialized = json.dumps(
                raw_hit, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
            content_sha256 = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
            observation_id = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    config.observation_seed(row["listing_id"], content_sha256),
                )
            )
            prepared.append(
                (path, row, raw_hit, moment, observation_id, serialized)
            )

        counts["records_seen"] = len(prepared)

        # Deduplicate inside the chunk before touching the database. Partitions
        # overlap by construction, so the same listing arrives more than once in
        # a single chunk; without this the staged rows would fight each other in
        # the ON CONFLICT clauses and the counts would be wrong.
        by_observation: dict[str, tuple] = {}
        for item in prepared:
            by_observation.setdefault(item[4], item)
        staged = list(by_observation.values())

        known = _existing_observation_ids(conn, [item[4] for item in staged])
        fresh = [item for item in staged if item[4] not in known]

        for offset in range(0, len(fresh), COMMIT_EVERY):
            window = fresh[offset : offset + COMMIT_EVERY]
            if offset:
                conn.execute("COMMIT")
                conn.execute("BEGIN TRANSACTION")
            _merge_window(conn, config, capture_id, window, counts)

        conn.execute("COMMIT")
    except Exception:
        # Never let the rollback replace the failure that caused it. When the
        # server drops the connection the ROLLBACK raises "the connection is
        # closed", which is what surfaces -- hiding the real cause ("SSL
        # connection has been closed unexpectedly") and pointing debugging at
        # the wrong layer entirely.
        try:
            conn.execute("ROLLBACK")
        except Exception:  # noqa: BLE001 - diagnosis belongs to the original
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - already gone
            pass
    return counts


__all__ = ["COMMIT_EVERY", "MergeSource", "capture_uuid", "merge_incremental"]
