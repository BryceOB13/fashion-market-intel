"""Simple unified writer for browser collector output to Parquet/R2.

Writing Parquet is the easy half. What matters is what happens next:
loading these files into ad-hoc side tables would skip raw_observations,
the snapshot change gate, and the enrich-only listing upsert.
merge_browser_parquet is the sanctioned exit
from this module -- it hands the files to the source-neutral merge core,
and it refuses sources nobody has written a normalizer for rather than
inventing rows for them.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from fmi.capture.ingestion.merge_core import MergeSource, merge_incremental


def write_browser_data(
    source: str,
    data: dict[str, Any],
    run_id: str | None = None,
    base_dir: str | Path = "data/raw/browser",
    write_to_r2: bool = True,
) -> tuple[Path, dict[str, Any]]:
    """Write browser collector output to Parquet and optionally R2.
    
    Args:
        source: Source name (e.g., 'goat', 'depop', 'grailed')
        data: Collector output data
        run_id: Optional run ID (generated if None)
        base_dir: Base directory for Parquet files
        write_to_r2: Whether to write to Cloudflare R2
        
    Returns:
        Tuple of (local_path, metadata)
    """
    # Generate run ID if not provided
    if run_id is None:
        run_id = f"browser-{source}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    
    # Prepare metadata
    observed_at = datetime.now(timezone.utc)
    url = data.get("url", "")
    
    # Create destination directory with Hive-style partitioning
    destination_dir = (
        Path(base_dir)
        / f"source={source}"
        / f"scrape_date={observed_at.date().isoformat()}"
        / f"run_id={run_id}"
    )
    destination_dir.mkdir(parents=True, exist_ok=True)
    
    # Create filename from URL hash or UUID
    if url:
        import hashlib
        url_hash = hashlib.md5(url.encode()).hexdigest()[:16]
        filename = f"{url_hash}.parquet"
    else:
        filename = f"{uuid.uuid4().hex}.parquet"
    
    destination = destination_dir / filename
    temporary = destination_dir / f".{filename}.{uuid.uuid4().hex}.tmp"
    
    # Prepare row data
    row_data = {
        "source": source,
        "url": url,
        "raw_json": json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        "observed_at": observed_at.isoformat(),
        "run_id": run_id,
        "has_error": "_error" in data,
        "error_type": data.get("_error", {}).get("type") if "_error" in data else None,
    }
    
    # Write to Parquet
    try:
        # Create Arrow table
        table = pa.table({
            "source": [source],
            "url": [url],
            "raw_json": [row_data["raw_json"]],
            "observed_at": [observed_at],
            "run_id": [run_id],
            "has_error": [row_data["has_error"]],
            "error_type": [row_data["error_type"]],
        })
        
        # Write to temporary file
        pq.write_table(table, str(temporary), compression='snappy')
        
        # Atomic rename
        temporary.rename(destination)
        
        # Optional: Write to R2
        if write_to_r2:
            _write_to_r2(source, destination, observed_at, run_id)
            
    except Exception:
        # Clean up on error
        if temporary.exists():
            try:
                temporary.unlink()
            except Exception:
                pass
        raise
    
    metadata = {
        "source": source,
        "url": url,
        "run_id": run_id,
        "observed_at": observed_at.isoformat(),
        "local_path": str(destination),
        "has_error": row_data["has_error"],
        "file_size": destination.stat().st_size if destination.exists() else 0,
    }
    
    return destination, metadata


def _write_to_r2(source: str, local_path: Path, observed_at: datetime, run_id: str) -> None:
    """Upload Parquet file to Cloudflare R2."""
    try:
        from fmi.capture.artifacts import upload_to_r2
        
        # Create R2 key with partitioning
        r2_key = f"browser/{source}/scrape_date={observed_at.date().isoformat()}/run_id={run_id}/{local_path.name}"
        
        upload_to_r2(
            local_file=str(local_path),
            r2_key=r2_key,
            content_type="application/parquet",
        )
        
    except ImportError:
        # R2 upload not available
        pass
    except Exception as exc:
        # Log but don't fail the entire operation
        import logging
        logging.getLogger(__name__).warning(f"Failed to upload to R2: {exc}")


def write_batch(
    source: str,
    data_list: list[dict[str, Any]],
    run_id: str | None = None,
    base_dir: str | Path = "data/raw/browser",
    write_to_r2: bool = True,
) -> list[tuple[Path, dict[str, Any]]]:
    """Write a batch of browser data."""
    results = []
    for data in data_list:
        result = write_browser_data(
            source=source,
            data=data,
            run_id=run_id,
            base_dir=base_dir,
            write_to_r2=write_to_r2,
        )
        results.append(result)
    return results


def _merge_configs() -> dict[str, MergeSource]:
    """Sources with a reviewed normalizer, keyed by simple_writer source label.

    Imported lazily so writing Parquet never depends on merge bindings.
    Grailed is deliberately absent: its documents arrive as Algolia hits
    through its own writer, and a browser-rendered Grailed page is not the
    document shape normalize_hit was calibrated on.
    """
    from fmi.capture.ingestion.goat.merger import CONFIG as GOAT_CONFIG

    return {"goat": GOAT_CONFIG}


def merge_browser_parquet(
    source: str,
    run_id: str,
    parquet_path: Path | str,
    db_path: Path | str = ":memory:",
) -> dict[str, int]:
    """Merge browser-collector Parquet into the canonical tables.

    The only supported route from simple_writer files into the database.
    An unregistered source is an error, not a best effort: writing rows
    from a document nobody has mapped would put unreviewed semantics into
    resale_listings, which is precisely the failure mode the merge core
    exists to prevent.
    """
    configs = _merge_configs()
    key = source.strip().lower()
    if key not in configs:
        raise LookupError(
            f"no merge normalizer registered for source {source!r}; "
            f"registered: {sorted(configs)}. Write a normalize function, "
            "bind it in a MergeSource config, and register it in "
            "fmi.capture.ingestion.simple_writer._merge_configs -- do not "
            "load this source through a side table."
        )
    return merge_incremental(run_id, parquet_path, db_path, config=configs[key])


def load_to_duckdb(parquet_path: Path | str, table_name: str = "browser_data") -> None:
    """Load Parquet file into DuckDB for querying."""
    import duckdb
    
    conn = duckdb.connect()
    parquet_path_str = str(parquet_path)
    
    # Create or replace table
    conn.execute(f"""
        CREATE OR REPLACE TABLE {table_name} AS
        SELECT * FROM read_parquet('{parquet_path_str}')
    """)
    
    # Add JSON parsing functions
    conn.execute(f"""
        CREATE OR REPLACE VIEW {table_name}_parsed AS
        SELECT 
            *,
            json_extract(raw_json, '$.url') as parsed_url,
            json_extract(raw_json, '$._error.type') as error_type,
            json_extract(raw_json, '$.metadata') as metadata
        FROM {table_name}
    """)
    
    return conn


def query_browser_data(source: str | None = None, date: str | None = None) -> list[dict]:
    """Query browser data from Parquet files."""
    import duckdb
    
    conn = duckdb.connect()
    
    # Build query path pattern
    base_pattern = "data/raw/browser"
    if source:
        base_pattern += f"/source={source}"
    if date:
        base_pattern += f"/scrape_date={date}"
    
    base_pattern += "/**/*.parquet"
    
    query = f"""
        SELECT 
            source,
            url,
            observed_at,
            run_id,
            has_error,
            error_type,
            raw_json
        FROM read_parquet('{base_pattern}')
        ORDER BY observed_at DESC
        LIMIT 1000
    """
    
    result = conn.execute(query).fetchall()
    columns = ["source", "url", "observed_at", "run_id", "has_error", "error_type", "raw_json"]
    
    return [dict(zip(columns, row)) for row in result]


__all__ = [
    "write_browser_data",
    "write_batch",
    "merge_browser_parquet",
    "load_to_duckdb",
    "query_browser_data",
]