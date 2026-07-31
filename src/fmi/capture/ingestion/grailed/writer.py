"""Atomic raw Parquet writer for Grailed Algolia partitions."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import duckdb


def _listing_id(hit: dict) -> str | None:
    for key in ("listingID", "listing_id", "id", "objectID"):
        value = hit.get(key)
        if value is not None:
            return str(value)
    return None


def _sql_literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def write_partition(
    run_id: str,
    index: str,
    partition_id: str,
    hits: list[dict],
    base_dir: str | Path = "data/raw/grailed",
) -> Path:
    """Write one immutable partition and atomically publish the file."""
    observed_at = datetime.now(timezone.utc)
    destination_dir = (
        Path(base_dir)
        / f"index={index}"
        / f"scrape_date={observed_at.date().isoformat()}"
        / f"run_id={run_id}"
    )
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / f"partition-{partition_id}.parquet"
    temporary = destination_dir / f".{destination.name}.{uuid.uuid4().hex}.tmp"

    rows = [
        (
            listing_id,
            json.dumps(hit, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            observed_at,
        )
        for hit in hits
        if (listing_id := _listing_id(hit)) is not None
    ]

    conn = duckdb.connect(":memory:")
    try:
        conn.execute(
            """
            CREATE TEMP TABLE raw_partition (
                listing_id VARCHAR,
                raw_json JSON,
                observed_at TIMESTAMPTZ
            )
            """
        )
        if rows:
            conn.executemany("INSERT INTO raw_partition VALUES (?, ?, ?)", rows)
        conn.execute(
            f"COPY raw_partition TO {_sql_literal(temporary)} "
            "(FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        os.replace(temporary, destination)
    finally:
        conn.close()
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return destination


__all__ = ["write_partition"]
