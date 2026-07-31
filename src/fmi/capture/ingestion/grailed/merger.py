"""Incremental Grailed merge with identity upsert and snapshot deduplication.

The merge mechanics -- content-hash change gate, enrich-only ON CONFLICT
upsert, raw_observations evidence rows, set-based windows -- live in
fmi.capture.ingestion.merge_core, extracted from this module on 2026-08-05
so the discipline serves every bulk source. This module is the Grailed
binding: it says what a Grailed document is (an Algolia hit whose index
name is a Hive partition key three directories above the parquet file) and
pins the two identity seeds that 2.5M+ stored rows already depend on.
"""

from __future__ import annotations

from pathlib import Path

from fmi.capture.ingestion.grailed.normalize import normalize_hit
from fmi.capture.ingestion.merge_core import (
    COMMIT_EVERY,
    MergeSource,
    capture_uuid as _capture_uuid,
    merge_incremental as _merge_incremental,
)
from fmi.vocab.controlled_values import CaptureMethod

SOURCE = "Grailed"

_RUN_NAMESPACE = "fmi:grailed"


def _normalize(raw_hit: dict, path: Path) -> dict:
    # The Algolia index name rides in the writer's Hive layout:
    # index=<name>/scrape_date=.../run_id=.../partition-<id>.parquet
    index = path.parent.parent.parent.name.removeprefix("index=")
    return normalize_hit(raw_hit, index)


def _fallback_canonical_url(row: dict) -> str:
    return f"https://www.grailed.com/listings/{row['listing_id']}"


CONFIG = MergeSource(
    source=SOURCE,
    capture_method=CaptureMethod.ALGOLIA_DIRECT.value,
    run_namespace=_RUN_NAMESPACE,
    normalize=_normalize,
    fallback_canonical_url=_fallback_canonical_url,
    # None is load-bearing, not an omission: Grailed's stored observation
    # ids derive from the legacy unprefixed uuid5 seed, and prefixing it now
    # would make every already-stored document look new and re-ingest the
    # corpus. Sources added after the extraction set their own namespace.
    observation_namespace=None,
)


def capture_uuid(run_id: str) -> str:
    """Return a DuckDB-compatible UUID while preserving stable run identity."""
    return _capture_uuid(run_id, _RUN_NAMESPACE)


def merge_incremental(run_id: str, parquet_path: str | Path, db_path: str | Path) -> dict[str, int]:
    """Merge raw Parquet hits into the master database."""
    return _merge_incremental(run_id, parquet_path, db_path, config=CONFIG)


__all__ = ["CONFIG", "COMMIT_EVERY", "SOURCE", "capture_uuid", "merge_incremental"]
