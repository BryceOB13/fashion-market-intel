"""Post-merge quality gates, source-neutral.

Extracted from the Grailed validator on 2026-08-05 for the same reason the
merge core was: a gate that only one source can pass through is a gate the
other sources walk around. The checks themselves never mention a concrete
marketplace -- completeness against the fetch manifest, active/sold
separation, and the run watermark -- so the source arrives the same way it
does in merge_core: through a MergeSource config.
"""

from __future__ import annotations

from pathlib import Path

from fmi.capture.apis.partition_planner import load_manifest
from fmi.capture.ingestion.merge_core import MergeSource, capture_uuid
from fmi.db.connection import connect


class ValidationError(RuntimeError):
    """Raised when a capture run fails a required quality invariant."""


def validate_run(
    run_id: str,
    manifest_path: str | Path,
    db_path: str | Path,
    *,
    config: MergeSource,
    records_seen: int | None = None,
    check_watermark: bool = True,
) -> bool:
    """Validate completeness, active/sold separation, and the run watermark.

    Completeness asks whether everything fetched was stored. Counting rows by
    capture_id cannot answer that once observations are deduplicated on
    content: a listing an overlapping partition already stored keeps its
    ORIGINAL capture_id, so this capture appears to have missed it. Measured
    live, that read a healthy chunk as "expected 14692, observed 8248" and
    discarded all 50 of its partitions.

    Pass records_seen -- what the merge actually processed -- and it is
    compared against the fetch instead, which is the like-for-like figure.
    Without it the old capture-scoped count is used, which is still correct
    for a run whose partitions do not overlap.
    """
    partitions = load_manifest(manifest_path)
    completed = [partition for partition in partitions if partition.status == "completed"]
    expected = sum(partition.expected_count for partition in completed)
    if not completed:
        raise ValidationError("manifest has no completed partitions")

    capture_id = capture_uuid(run_id, config.run_namespace)
    conn = connect(db_path, apply_schema=True)
    try:
        if records_seen is None:
            actual = conn.execute(
                """
                SELECT count(DISTINCT source_record_id)
                FROM raw_observations
                WHERE capture_id = ?
                """,
                [capture_id],
            ).fetchone()[0]
        else:
            actual = int(records_seen)
        difference_ratio = abs(actual - expected) / expected if expected else float(actual != 0)
        if difference_ratio > 0.02:
            raise ValidationError(
                f"run completeness mismatch: expected {expected}, observed {actual}, "
                "tolerance 2%"
            )

        invalid_active = conn.execute(
            """
            SELECT count(*)
            FROM listing_snapshots AS snapshots
            JOIN raw_observations AS raw
              ON raw.capture_id = ?
             AND raw.source_record_id = snapshots.listing_id
             AND raw.observed_at = snapshots.observed_at
            WHERE snapshots.source = ?
              AND snapshots.status = 'active'
              AND snapshots.sold_price IS NOT NULL
            """,
            [capture_id, config.source],
        ).fetchone()[0]
        if invalid_active:
            raise ValidationError(
                f"{invalid_active} active listing snapshots carry sold_price"
            )

        if not check_watermark:
            # A backfill sweeps partitions in MANIFEST order, not time order,
            # so one chunk's newest listing routinely predates the previous
            # chunk's. Monotonic observed_at is a real invariant for
            # incremental runs, where each run is meant to cover newer data,
            # but applying it per chunk rejected healthy backfill chunks --
            # measured live at 3 of 5, each discarding 50 partitions.
            return True

        current_watermark = conn.execute(
            "SELECT max(observed_at) FROM raw_observations WHERE capture_id = ?",
            [capture_id],
        ).fetchone()[0]
        previous = conn.execute(
            """
            SELECT previous.capture_id
            FROM capture_runs AS current
            JOIN capture_runs AS previous
              ON previous.source = current.source
             AND previous.capture_method = current.capture_method
             AND previous.result_status = 'success'
             AND previous.completed_at < current.completed_at
            WHERE current.capture_id = ?
            ORDER BY previous.completed_at DESC
            LIMIT 1
            """,
            [capture_id],
        ).fetchone()
        if previous and current_watermark is not None:
            previous_watermark = conn.execute(
                "SELECT max(observed_at) FROM raw_observations WHERE capture_id = ?",
                [previous[0]],
            ).fetchone()[0]
            if previous_watermark is not None and current_watermark < previous_watermark:
                raise ValidationError(
                    f"watermark regressed from {previous_watermark} to {current_watermark}"
                )
        conn.execute(
            "UPDATE capture_runs SET result_status = 'success' WHERE capture_id = ?",
            [capture_id],
        )
    except ValidationError:
        conn.execute(
            "UPDATE capture_runs SET result_status = 'validation_failed' WHERE capture_id = ?",
            [capture_id],
        )
        raise
    finally:
        conn.close()
    return True


__all__ = ["ValidationError", "validate_run"]
