"""Analytical mart builders (Data Profile: mart_collection_daily,
mart_cross_channel_lag).

These derive reusable rollups from the point-in-time signals_daily feature
store. They never introduce lookahead: mart_collection_daily reads only
the feature rows for the requested day, and mart_cross_channel_lag runs
the Lead/lag template, which is bounded at its as-of cutoff. Both use
rolling or expanding windows only.

The marts are materialized as plain DuckDB tables so downstream reads are
cheap; each builder replaces the slice it computes rather than appending
duplicates.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any

from fmi.db import qmark
from fmi.metrics.definitions import REGISTRY, default_params

_COLLECTION_MART_DDL = """
CREATE TABLE IF NOT EXISTS mart_collection_daily (
    collection_id UUID,
    region_id VARCHAR,
    date DATE,
    active_supply BIGINT,
    sold_volume DOUBLE,
    sell_through DOUBLE,
    median_sold_price DECIMAL(18,2),
    price_velocity DOUBLE,
    ask_sale_spread DOUBLE,
    volatility DOUBLE,
    term_momentum DOUBLE,
    chatter_momentum DOUBLE,
    breakout_score DOUBLE,
    resurgence_score DOUBLE,
    feature_version VARCHAR
);
"""

_LAG_MART_DDL = """
CREATE TABLE IF NOT EXISTS mart_cross_channel_lag (
    entity_id UUID,
    region_id VARCHAR,
    as_of_date DATE,
    signal_a VARCHAR,
    signal_b VARCHAR,
    lag_days INTEGER,
    cross_correlation DOUBLE,
    sample_count BIGINT
);
"""


def _as_of_timestamp(day: date) -> datetime:
    return datetime.combine(day, time(23, 59, 59), tzinfo=timezone.utc)


def build_mart_collection_daily(
    conn: Any, day: date, region_id: str | None = None
) -> int:
    """Materialize the collection trend surface for one day.

    One row per collection and region drawn from the grain='collection'
    signals rows for that day. Returns the row count written. Replaces any
    existing rows for the same day (and region when given).
    """
    if isinstance(day, datetime):
        day = day.date()
    conn.execute(_COLLECTION_MART_DDL)
    if region_id is None:
        conn.execute("DELETE FROM mart_collection_daily WHERE date = ?", [day])
        region_filter = ""
        params: list[Any] = [day]
    else:
        conn.execute(
            "DELETE FROM mart_collection_daily WHERE date = ? AND region_id = ?",
            [day, region_id],
        )
        region_filter = " AND region_id = ?"
        params = [day, region_id]
    result = conn.execute(
        f"""
        INSERT INTO mart_collection_daily
        SELECT
            entity_id AS collection_id,
            region_id,
            signal_date AS date,
            active_supply,
            sold_volume,
            sell_through,
            median_sold_price,
            price_velocity,
            ask_sale_spread,
            volatility,
            term_momentum,
            chatter_momentum,
            breakout_score,
            resurgence_score,
            feature_version
        FROM signals_daily
        WHERE grain = 'collection' AND signal_date = ?{region_filter}
        """,
        params,
    )
    # DuckDB reports affected rows via rowcount on the cursor.
    count = conn.execute(
        f"SELECT count(*) FROM mart_collection_daily WHERE date = ?{region_filter}",
        params,
    ).fetchone()[0]
    _ = result
    return int(count)


def build_mart_cross_channel_lag(
    conn: Any,
    as_of: date,
    signal_pairs: list[tuple[str, str]],
    horizons: list[int] | None = None,
    region_id: str = "global",
) -> int:
    """Materialize best-lag cross-correlations for the given signal pairs.

    For each (signal_a, signal_b) pair and each max-lag horizon, runs the
    Lead/lag template as of as_of and stores the best-lag row per entity.
    Rolling or expanding windows only; the template is point-in-time
    bounded. Returns the number of rows written.
    """
    if isinstance(as_of, datetime):
        as_of = as_of.date()
    horizons = horizons or [7]
    conn.execute(_LAG_MART_DDL)
    conn.execute(
        "DELETE FROM mart_cross_channel_lag WHERE as_of_date = ? AND region_id = ?",
        [as_of, region_id],
    )
    metric = REGISTRY["Lead/lag"]
    as_of_iso = _as_of_timestamp(as_of).isoformat()
    # Rows accumulate across every pair/horizon and land in ONE
    # executemany: per-row execute is a network round trip against
    # Postgres, and the adapter pipelines the batch.
    batch: list[list[Any]] = []
    for signal_a, signal_b in signal_pairs:
        for horizon in horizons:
            binds = default_params(
                metric,
                as_of=as_of_iso,
                region=region_id,
                signal_a=signal_a,
                signal_b=signal_b,
                max_lag_days=horizon,
            )
            rows = qmark.fetch_rows(conn, metric.sql_template, binds)
            for row in rows:
                batch.append(
                    [
                        str(row["entity_id"]),
                        row.get("region_id", region_id),
                        as_of,
                        signal_a,
                        signal_b,
                        row.get("lag_days"),
                        row.get("cross_correlation"),
                        row.get("sample_count"),
                    ]
                )
    if batch:
        conn.executemany(
            "INSERT INTO mart_cross_channel_lag VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
    return len(batch)
