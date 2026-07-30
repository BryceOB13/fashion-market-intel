"""Google Trends caches from the embedded detector are first-class inputs."""

from __future__ import annotations

from datetime import datetime, timezone

import duckdb

from fmi.capture.imports.google_trends_local import GoogleTrendsLocalCache


def _cache(tmp_path):
    global_dir = tmp_path / "gtrends"
    regional_dir = tmp_path / "gtrends_regions"
    global_dir.mkdir()
    regional_dir.mkdir()
    conn = duckdb.connect()
    conn.execute(
        f"""
        COPY (
            SELECT * FROM (VALUES
                (TIMESTAMP '2026-01-01 00:00:00', 10, 'baggy jeans'),
                (TIMESTAMP '2026-02-01 00:00:00', 25, 'baggy jeans'),
                (TIMESTAMP '2026-02-01 00:00:00', 7, 'boat shoes')
            ) AS t(date, search_interest, entity)
        ) TO '{global_dir / "series.parquet"}' (FORMAT PARQUET)
        """
    )
    conn.execute(
        f"""
        COPY (
            SELECT * FROM (VALUES
                (TIMESTAMP '2026-02-01 00:00:00', 30, 'baggy jeans', 'US'),
                (TIMESTAMP '2026-02-01 00:00:00', 18, 'baggy jeans', 'GB')
            ) AS t(date, search_interest, entity, geo)
        ) TO '{regional_dir / "baggy_jeans__geo_series.parquet"}' (FORMAT PARQUET)
        """
    )
    # This snapshot has a different schema and must not enter monthly series.
    conn.execute(
        f"""
        COPY (
            SELECT 'baggy jeans' AS entity, 'US' AS country, 30 AS interest
        ) TO '{regional_dir / "baggy_jeans__country.parquet"}' (FORMAT PARQUET)
        """
    )
    conn.close()
    return global_dir, regional_dir


def test_global_series_is_typed_ordered_and_time_bounded(tmp_path):
    global_dir, regional_dir = _cache(tmp_path)
    cache = GoogleTrendsLocalCache(global_dir, regional_dir)
    rows = cache.global_series(
        "BAGGY JEANS",
        start=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )

    assert rows == [
        {
            "source": "Google Trends",
            "source_record_type": "search_interest",
            "observed_at": datetime(2026, 2, 1, tzinfo=timezone.utc),
            "entity": "baggy jeans",
            "geo": "global",
            "search_interest": 25,
        }
    ]


def test_regional_series_filters_geo_and_ignores_country_snapshots(tmp_path):
    global_dir, regional_dir = _cache(tmp_path)
    cache = GoogleTrendsLocalCache(global_dir, regional_dir)

    assert [row["geo"] for row in cache.regional_series("baggy jeans")] == [
        "GB",
        "US",
    ]
    us = cache.regional_series("baggy jeans", geo="us")
    assert len(us) == 1
    assert us[0]["geo"] == "US"
    assert us[0]["search_interest"] == 30


def test_missing_cache_degrades_gracefully(tmp_path):
    cache = GoogleTrendsLocalCache(tmp_path / "missing", tmp_path / "also-missing")
    assert cache.available is False
    assert cache.global_series() == []
    assert cache.regional_series() == []
