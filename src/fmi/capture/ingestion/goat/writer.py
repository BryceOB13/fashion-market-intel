"""Atomic raw Parquet writer for GOAT browser collector output."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import duckdb


def goat_product_id(data: dict) -> str | None:
    """GOAT identity for one collector document, or None when it has none.

    Identity precedence mirrors what the collector can actually know:
    the product template id when the page rendered, the collector's own
    metadata, and finally the URL slug -- which is also the public
    product_id grain the GOAT page adapter uses.
    """
    product_template = data.get("product_template")
    if isinstance(product_template, dict):
        product_id = product_template.get("id")
        if product_id:
            return str(product_id)

    metadata = data.get("metadata", {})
    if isinstance(metadata, dict):
        product_id = metadata.get("product_id")
        if product_id:
            return str(product_id)

    url = data.get("url", "")
    if "goat.com/sneakers/" in url:
        parts = url.split("/sneakers/")[1].split("/")
        if parts and parts[0]:
            return parts[0]

    return None


def _sql_literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def write_goat_data(
    run_id: str,
    data: dict,
    base_dir: str | Path = "data/raw/goat",
) -> Path:
    """Write GOAT browser collector data to Parquet and atomically publish."""
    observed_at = datetime.now(timezone.utc)
    product_id = goat_product_id(data)

    date_str = observed_at.date().isoformat()
    destination_dir = (
        Path(base_dir)
        / f"scrape_date={date_str}"
        / f"run_id={run_id}"
    )
    destination_dir.mkdir(parents=True, exist_ok=True)

    if product_id:
        filename = f"product-{product_id}.parquet"
    else:
        filename = f"product-{uuid.uuid4().hex}.parquet"

    destination = destination_dir / filename
    temporary = destination_dir / f".{destination.name}.{uuid.uuid4().hex}.tmp"

    row = (
        product_id or "",
        json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        observed_at,
        run_id,
    )

    conn = duckdb.connect(":memory:")
    try:
        conn.execute(
            """
            CREATE TEMP TABLE raw_goat_data (
                product_id VARCHAR,
                raw_json JSON,
                observed_at TIMESTAMPTZ,
                run_id VARCHAR
            )
            """
        )
        conn.execute("INSERT INTO raw_goat_data VALUES (?, ?, ?, ?)", row)
        conn.execute(
            f"COPY raw_goat_data TO {_sql_literal(temporary)} "
            "(FORMAT PARQUET, COMPRESSION SNAPPY)"
        )
        os.replace(temporary, destination)
    finally:
        conn.close()
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass

    return destination


def write_goat_batch(
    run_id: str,
    data_list: list[dict],
    base_dir: str | Path = "data/raw/goat",
) -> list[Path]:
    """Write batch of GOAT data to Parquet files."""
    paths = []
    for data in data_list:
        path = write_goat_data(run_id, data, base_dir)
        paths.append(path)
    return paths


def load_goat_to_postgres(
    run_id: str,
    parquet_path: str | Path,
    db_path: str | Path = ":memory:",
) -> dict[str, int]:
    """Merge GOAT Parquet into the canonical tables through merge_core.

    GOAT data takes the same road as every other source: raw_observations
    evidence rows, the enrich-only resale_listings upsert, and the
    change-gated listing_snapshots history. A source-specific side table
    would be invisible to readers, deduplication and validation.

    The database target follows connect(): PostgreSQL when DATABASE_URL is
    configured, otherwise the DuckDB file at db_path.
    """
    from fmi.capture.ingestion.goat.merger import merge_incremental

    return merge_incremental(run_id, parquet_path, db_path)


__all__ = ["goat_product_id", "write_goat_data", "write_goat_batch", "load_goat_to_postgres"]
