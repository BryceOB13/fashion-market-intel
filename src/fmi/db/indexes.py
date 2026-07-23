"""Secondary indexes for the measured hot query shapes.

ddl.py owns correctness (tables, keys, comments, views); this module owns
access paths. They are separate because an index is justified by a query,
not by the workbook: every statement below names the query it serves, and
an index that loses its consumer should be deleted with it rather than
kept "just in case".

The statements are CREATE INDEX IF NOT EXISTS and ride the ordinary
schema-apply path (fmi.db.connection._apply_schema -> ddl.build_ddl), so
a fresh database gets its access paths with its tables and re-applying is
a no-op. apply_indexes() exists for the one case that path cannot serve:
building an index on an already-large live PostgreSQL table, where a
plain CREATE INDEX takes a lock that blocks the capture writers. It runs
statements one at a time so Postgres CONCURRENTLY mode -- illegal inside
the implicit transaction of a multi-statement script -- becomes possible.

Shapes and sizes calibrated 2026-08-05 against the live Neon corpus:
listing_snapshots 3.1M rows, resale_listings 3.0M, raw_observations 3.2M.
"""

from __future__ import annotations

import time
from typing import Any, Literal

# name -> (target SQL, the query each index serves).
#
# The same SQL is valid for DuckDB and PostgreSQL, including the
# expression index (verified against DuckDB 2026-08-05); a dialect split
# belongs here the day that stops being true.
_INDEXES: dict[str, tuple[str, str]] = {
    # fmi/analytics/market_metrics._latest_cte scans
    #   WHERE s.source = 'Grailed' AND s.observed_at <= <as_of>
    # and the sold-corpus surfaces (fmi/mcp_server market_* tools) scan
    #   source = 'Grailed' AND status = 'sold'.
    # Column order is equality (source), equality (status), then the
    # observed_at range, so both shapes use the same index prefix.
    "idx_listing_snapshots_source_status_observed": (
        "listing_snapshots (source, status, observed_at)",
        "market_metrics latest-snapshot CTE and sold-status scans",
    ),
    # v_social_mentions (fmi/db/views.py) joins raw_observations to
    # capture_runs ON capture_id, and the ingestion mergers look up a
    # run's observations by capture_id; the table's primary key is
    # observation_id, so without this every lookup scans 3.2M rows.
    "idx_raw_observations_capture_id": (
        "raw_observations (capture_id)",
        "v_social_mentions join and per-capture-run observation lookups",
    ),
    # Brand filters compare lower(brand) = lower(?) -- see
    # market_metrics._filters and the _latest_cte brand prefilter --
    # because brand is seller-typed free text, not a controlled
    # vocabulary like source. The expression index matches that
    # predicate exactly; a plain brand index would never be used.
    "idx_resale_listings_brand_lower": (
        "resale_listings (lower(brand))",
        "case-insensitive brand filters in market_metrics",
    ),
}


def index_ddl(dialect: Literal["duckdb", "postgresql"] = "duckdb") -> list[str]:
    """CREATE INDEX IF NOT EXISTS statements, one per hot query shape.

    The dialect parameter mirrors ddl.table_ddl for call-site symmetry;
    today both dialects accept identical statements.
    """
    del dialect  # single-dialect today; parameter kept for symmetry
    return [
        f"CREATE INDEX IF NOT EXISTS {name} ON {target};"
        for name, (target, _serves) in _INDEXES.items()
    ]


def _clear_invalid_leftover(conn: Any, name: str) -> None:
    """Drop a half-built index a failed CONCURRENTLY attempt left behind.

    A concurrent build that fails (deadlock with a writer's ANALYZE, for
    one -- observed live 2026-08-05) leaves the index INVALID: it serves
    no queries yet every writer still pays to maintain it, and IF NOT
    EXISTS would silently keep it forever. Dropping such a leftover is
    the documented Postgres remediation and destroys nothing but the
    failed artifact; valid indexes are never touched.
    """
    row = conn.execute(
        "SELECT i.indisvalid FROM pg_class AS c "
        "JOIN pg_index AS i ON i.indexrelid = c.oid WHERE c.relname = ?",
        [name],
    ).fetchone()
    if row is not None and not row[0]:
        conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name};")


def apply_indexes(conn: Any, *, concurrently: bool = False) -> list[tuple[str, float]]:
    """Create each index in its own statement, returning (name, seconds).

    concurrently=True asks Postgres to build without blocking writers --
    required when creating on live multi-million-row tables while capture
    runs are appending. CONCURRENTLY cannot run inside a transaction
    block, which is exactly why this function issues one statement per
    execute instead of delegating to the script path; it relies on the
    connection being autocommit (PostgresConnectionAdapter opens with
    autocommit=True). DuckDB has no CONCURRENTLY, so callers pass it for
    PostgreSQL only. Concurrent builds are verified valid afterwards and
    an invalid result raises rather than passing as created; deadlocks
    with live writers are transient, so callers may simply re-invoke.
    """
    timings: list[tuple[str, float]] = []
    keyword = "CREATE INDEX CONCURRENTLY IF NOT EXISTS" if concurrently else (
        "CREATE INDEX IF NOT EXISTS"
    )
    for name, (target, _serves) in _INDEXES.items():
        if concurrently:
            _clear_invalid_leftover(conn, name)
        started = time.perf_counter()
        conn.execute(f"{keyword} {name} ON {target};")
        timings.append((name, time.perf_counter() - started))
        if concurrently:
            row = conn.execute(
                "SELECT i.indisvalid FROM pg_class AS c "
                "JOIN pg_index AS i ON i.indexrelid = c.oid WHERE c.relname = ?",
                [name],
            ).fetchone()
            if row is None or not row[0]:
                raise RuntimeError(
                    f"concurrent build of {name} finished INVALID; "
                    "re-run apply_indexes (the leftover is cleared on retry)"
                )
    return timings
