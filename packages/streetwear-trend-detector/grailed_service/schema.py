"""Snapshot schema: the canonical resale contract plus an observation extension.

A Snapshot **is** a canonical resale listing row (every field from
`resale/schema.py`'s `CANONICAL_COLUMNS`, built via `empty_row()`) plus a
snapshot extension that adds observation identity, timing, canonical listing
state, provenance, and the structured multi-brand / measurement collections.

Design rules (from the grailed-market-data-service design doc, Data Models):
  - The canonical block is imported verbatim from `resale/schema.py` and is
    never re-declared here. `union_by_name` reads stay stable because every
    Snapshot emits the full canonical column set in canonical order first,
    then the extension columns.
  - `raw_json` (canonical) remains the byte-for-byte immutable provenance
    anchor; `source_status` (canonical) holds the native status verbatim while
    `listing_state` holds the canonical mapping.
  - `Listing_State` is a fixed, case-sensitive set of six lowercase tokens.
    This extends `resale/schema.py`'s `STATUSES` with `unavailable`/`removed`
    and drops `expired`.
  - Parquet needs a fixed column schema, so the nested collections
    (`flag_reasons`, `credited_brands`, `collaborating_parties`,
    `measurements`) are stored as DuckDB `LIST`/`STRUCT` columns. A typed
    projection (`snapshot_column_ddl_select`) mirrors `resale/store.py` so an
    all-null nested column still lands with a stable type.
"""

# Reuse the canonical contract verbatim; do NOT re-declare the canonical block.
from resale.schema import (  # noqa: F401  (re-exported for downstream convenience)
    CANONICAL_COLUMNS,
    CANONICAL_FIELDS,
    duckdb_column_ddl,
    empty_row,
)

# DuckDB type expressions for the nested collections. Kept as named constants so
# the DDL and the typed projection cannot drift apart.
_BRAND_STRUCT = "STRUCT(display VARCHAR, normalized VARCHAR)"
_MEASUREMENT_STRUCT = "STRUCT(label VARCHAR, raw VARCHAR, value DOUBLE, unit VARCHAR)"

# Snapshot extension columns, in extension order. These are appended *after* the
# full canonical block, never interleaved with it.
SNAPSHOT_EXTENSION_COLUMNS = [
    ("snapshot_id", "VARCHAR"),            # unique (uuid4); ultimate tie-breaker
    ("batch_id", "VARCHAR"),               # the one Batch this Snapshot belongs to
    ("observed_at", "TIMESTAMP"),          # observation time, absolute UTC
    ("snapshot_seq", "BIGINT"),            # monotonic per-listing ingest sequence
    ("final_observed_url", "VARCHAR"),     # final URL post-redirect; distinct from url
    ("listing_state", "VARCHAR"),          # canonical Listing_State (one of LISTING_STATES)
    ("review_status", "VARCHAR"),          # review-status marker (see REVIEW_STATUSES)
    ("flag_reasons", "VARCHAR[]"),         # ordered rule ids; empty when not flagged
    ("credited_brands", f"{_BRAND_STRUCT}[]"),        # ordered, <=20; {display, normalized}
    ("collaborating_parties", f"{_BRAND_STRUCT}[]"),  # ordered, <=20; {display, normalized}
    ("measurements", f"{_MEASUREMENT_STRUCT}[]"),     # {label, raw, value, unit}
]

SNAPSHOT_EXTENSION_FIELDS = [name for name, _ in SNAPSHOT_EXTENSION_COLUMNS]

# Full Snapshot column contract: canonical block first, then the extension.
SNAPSHOT_COLUMNS = list(CANONICAL_COLUMNS) + SNAPSHOT_EXTENSION_COLUMNS
SNAPSHOT_FIELDS = [name for name, _ in SNAPSHOT_COLUMNS]

# Canonical listing states: exactly six lowercase, case-sensitive tokens.
# Extends resale STATUSES ({active, sold, deleted, expired, unknown}) by adding
# `unavailable`/`removed` and dropping `expired`. Kept as an ordered tuple so the
# status-summary always presents them in a stable, defined order.
LISTING_STATES = ("active", "sold", "unavailable", "deleted", "removed", "unknown")

# Review-status markers a Snapshot's `review_status` may carry.
REVIEW_STATUSES = (
    "not_flagged",
    "pending human review",
    "accepted",
    "rejected",
    "unresolved",
)

# Partitioning for the immutable snapshot lake. Hive-style so DuckDB prunes by
# predicate pushdown. `ym` is the event month (sold_at, else listed_at, else
# ingested_at), mirroring resale's RAW_PARTITION_KEYS but keyed on listing_state.
SNAPSHOT_PARTITION_KEYS = ("source", "listing_state", "ym")


def snapshot_duckdb_column_ddl():
    """Column list for a CREATE TABLE / typed SELECT of the full Snapshot schema."""
    return ", ".join(f'"{name}" {dtype}' for name, dtype in SNAPSHOT_COLUMNS)


def snapshot_column_ddl_select():
    """Typed projection so every batch parquet has identical column types.

    Mirrors `resale/store.py`'s `duckdb_column_ddl_select()`: each column is an
    explicit `CAST(... AS <type>) AS <name>`. This is what keeps an all-null
    nested column (e.g. no measurements in a whole batch) from being written as
    an untyped/NULL column by pandas — the CAST pins it to its LIST/STRUCT type
    so `union_by_name` reads stay stable across batches.
    """
    return ", ".join(
        f'CAST("{name}" AS {dtype}) AS "{name}"' for name, dtype in SNAPSHOT_COLUMNS
    )


def empty_snapshot():
    """A full Snapshot row with every field present and None, ready to fill.

    Starts from the canonical `empty_row()` (guaranteeing every canonical field
    is present in canonical order) and adds every extension field, null where
    unset. Using this everywhere guarantees each Snapshot emits the complete
    column set in the same order, which keeps `union_by_name` reads stable
    across sources and schema revisions.
    """
    row = empty_row()
    for name in SNAPSHOT_EXTENSION_FIELDS:
        row[name] = None
    return row
