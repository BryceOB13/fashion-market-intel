"""Capture envelope models: capture_runs and raw_observations.

Implements the Unified Schema and Table Model sheets for the ingestion
layer. A capture run is the audit and reproducibility envelope for one
API, export, manual or Playwright capture execution; a raw observation is
one immutable source record at one observation time, landed append-only
with hashes and raw artifact paths.
"""

from __future__ import annotations

import uuid

from pydantic import AwareDatetime, model_validator

from fmi.models._base import JsonData, TableModel
from fmi.vocab.controlled_values import (
    AccessBasis,
    CaptureMethod,
    ResultStatus,
    SourceRecordType,
)

_PLAYWRIGHT_MANDATORY = (
    "playwright_version",
    "browser_engine",
    "browser_version",
    "locale",
    "timezone_id",
    "viewport_width",
    "viewport_height",
)


class CaptureRun(TableModel):
    """One ingestion or capture execution (capture_runs table)."""

    capture_id: uuid.UUID
    source: str
    capture_method: CaptureMethod
    started_at: AwareDatetime
    completed_at: AwareDatetime | None = None
    playwright_version: str | None = None
    browser_engine: str | None = None
    browser_version: str | None = None
    locale: str | None = None
    timezone_id: str | None = None
    viewport_width: int | None = None
    viewport_height: int | None = None
    query_manifest_json: JsonData | None = None
    access_basis: AccessBasis
    result_status: ResultStatus

    @model_validator(mode="after")
    def _playwright_environment_is_mandatory(self) -> "CaptureRun":
        """Enforce the deterministic page-capture protocol.

        Unified Schema (capture_runs) and the Collection Standard sheet:
        the pinned Playwright version, browser engine and version, locale,
        timezone id and viewport dimensions are mandatory whenever
        capture_method is playwright_page.
        """
        if self.capture_method is CaptureMethod.PLAYWRIGHT_PAGE:
            missing = [name for name in _PLAYWRIGHT_MANDATORY if getattr(self, name) is None]
            if missing:
                raise ValueError(
                    "Unified Schema (capture_runs): Playwright environment metadata "
                    "(playwright_version, browser_engine, browser_version, locale, "
                    "timezone_id, viewport_width, viewport_height) is mandatory when "
                    f"capture_method is playwright_page; missing: {', '.join(missing)}."
                )
        return self


class RawObservation(TableModel):
    """One immutable source record at one observation time (raw_observations table)."""

    observation_id: uuid.UUID
    capture_id: uuid.UUID
    source_record_id: str
    source_record_type: SourceRecordType
    requested_url: str | None = None
    final_url: str | None = None
    canonical_url: str | None = None
    observed_at: AwareDatetime
    http_status: int | None = None
    content_sha256: str
    raw_json: JsonData | None = None
    raw_html_path: str | None = None
    visible_text_path: str | None = None
    screenshot_path: str | None = None
