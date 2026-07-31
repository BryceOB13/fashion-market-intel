"""Post-merge quality gates for Grailed capture runs.

The gates themselves are source-neutral and live in
fmi.capture.ingestion.validation; this module binds them to the Grailed
MergeSource config and keeps the import surface that the flows and tests
already use (`from ...grailed.validator import ValidationError,
validate_run`).
"""

from __future__ import annotations

from pathlib import Path

from fmi.capture.ingestion.grailed.merger import CONFIG
from fmi.capture.ingestion.validation import ValidationError, validate_run as _validate_run


def validate_run(
    run_id: str,
    manifest_path: str | Path,
    db_path: str | Path,
    *,
    records_seen: int | None = None,
    check_watermark: bool = True,
) -> bool:
    """Validate completeness, active/sold separation, and the run watermark."""
    return _validate_run(
        run_id,
        manifest_path,
        db_path,
        config=CONFIG,
        records_seen=records_seen,
        check_watermark=check_watermark,
    )


__all__ = ["ValidationError", "validate_run"]
