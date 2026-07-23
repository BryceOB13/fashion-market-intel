"""Capture run envelope persisted to capture_runs.

Implements Collection Standard steps 1 and 2. Step 1 (Scope gate)
requires that every run records an allowed access basis before any
navigation begins. Step 2 (Pinned runtime) requires that every
Playwright page-capture run records playwright_version, browser_engine
and the exact browser build, plus the deterministic context settings.

CaptureRunRecord mirrors the capture_runs fields from the Unified
Schema sheet one to one, in sheet order. The field list and the set of
fields that are mandatory for playwright_page are read from the spec
through fmi.spec rather than hardcoded.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from fmi import spec
from fmi.vocab.controlled_values import AccessBasis, CaptureMethod, ResultStatus

__all__ = [
    "CaptureRunRecord",
    "EnvelopeError",
    "capture_run_fields",
    "new_run",
    "playwright_required_fields",
]


class EnvelopeError(ValueError):
    """Raised when a capture run envelope violates the Collection Standard."""


@lru_cache(maxsize=1)
def capture_run_fields() -> tuple[str, ...]:
    """The capture_runs field names in Unified Schema sheet order."""
    return tuple(row["field"] for row in spec.unified_schema() if row["table"] == "capture_runs")


@lru_cache(maxsize=1)
def playwright_required_fields() -> tuple[str, ...]:
    """Fields mandatory when capture_method is playwright_page (step 2).

    These are the capture_runs rows the Unified Schema marks as
    conditionally required for page capture: the pinned runtime
    (playwright_version, browser_engine, browser_version) and the
    deterministic context (locale, timezone_id, viewport dimensions).
    """
    return tuple(
        row["field"]
        for row in spec.unified_schema()
        if row["table"] == "capture_runs" and row["required"] == "conditional"
    )


@dataclass
class CaptureRunRecord:
    """One capture run, mirroring the capture_runs table exactly.

    Collection Standard step 1: no capture starts without an allowed
    access_basis recorded here. Step 2: playwright_page runs must carry
    the pinned runtime and deterministic context fields.
    """

    capture_id: str
    source: str
    capture_method: str
    started_at: datetime
    completed_at: datetime | None = None
    playwright_version: str | None = None
    browser_engine: str | None = None
    browser_version: str | None = None
    locale: str | None = None
    timezone_id: str | None = None
    viewport_width: int | None = None
    viewport_height: int | None = None
    query_manifest_json: dict | list | str | None = None
    access_basis: str | None = None
    result_status: str | None = None

    def validate(self) -> None:
        """Check controlled values and step 2 conditional requirements."""
        try:
            CaptureMethod(self.capture_method)
        except ValueError as exc:
            raise EnvelopeError(
                f"capture_method {self.capture_method!r} is not a controlled value; "
                f"allowed: {[m.value for m in CaptureMethod]}"
            ) from exc
        if self.access_basis is None:
            raise EnvelopeError(
                "access_basis is required before any capture starts (Collection Standard step 1)."
            )
        try:
            AccessBasis(self.access_basis)
        except ValueError as exc:
            raise EnvelopeError(
                f"access_basis {self.access_basis!r} is not a controlled value; "
                f"allowed: {[b.value for b in AccessBasis]}"
            ) from exc
        if self.result_status is not None:
            try:
                ResultStatus(self.result_status)
            except ValueError as exc:
                raise EnvelopeError(
                    f"result_status {self.result_status!r} is not a controlled value; "
                    f"allowed: {[s.value for s in ResultStatus]}"
                ) from exc
        if self.started_at.tzinfo is None:
            raise EnvelopeError("started_at must be timezone aware (UTC).")
        if CaptureMethod(self.capture_method) is CaptureMethod.PLAYWRIGHT_PAGE:
            missing = [
                name for name in playwright_required_fields() if getattr(self, name) is None
            ]
            if missing:
                raise EnvelopeError(
                    "playwright_page runs must record the pinned runtime and "
                    "deterministic context (Collection Standard step 2); "
                    f"missing: {missing}"
                )

    def complete(self, result_status: "ResultStatus | str") -> "CaptureRunRecord":
        """Mark the run finished with a controlled result_status.

        Sets completed_at to UTC now (Unified Schema: run completion in
        UTC, null while incomplete).
        """
        self.result_status = ResultStatus(result_status).value
        self.completed_at = datetime.now(timezone.utc)
        return self

    def persist(self, conn: Any) -> str:
        """Insert this run into capture_runs and return capture_id.

        Collection Standard step 1 acceptance: the allowed access basis
        is recorded in capture_runs. The run must be completed first
        because result_status is a required column.
        """
        self.validate()
        if self.result_status is None:
            raise EnvelopeError(
                "result_status is required; call complete(result_status) before persist()."
            )
        columns = capture_run_fields()
        values: list[Any] = []
        for name in columns:
            value = getattr(self, name)
            if name == "query_manifest_json" and isinstance(value, (dict, list)):
                value = json.dumps(value, sort_keys=True)
            values.append(value)
        placeholders = ", ".join("?" for _ in columns)
        conn.execute(
            f"INSERT INTO capture_runs ({', '.join(columns)}) VALUES ({placeholders})",
            values,
        )
        return self.capture_id


# The dataclass must stay a 1:1 mirror of the sheet; guard it at import.
_dataclass_fields = tuple(f.name for f in fields(CaptureRunRecord))
if _dataclass_fields != capture_run_fields():  # pragma: no cover
    raise RuntimeError(
        "CaptureRunRecord fields drifted from the Unified Schema capture_runs "
        f"contract: {_dataclass_fields} != {capture_run_fields()}"
    )


def new_run(
    source: str,
    capture_method: "CaptureMethod | str",
    access_basis: "AccessBasis | str",
    *,
    playwright_version: str | None = None,
    browser_engine: str | None = None,
    browser_version: str | None = None,
    locale: str | None = None,
    timezone_id: str | None = None,
    viewport_width: int | None = None,
    viewport_height: int | None = None,
    query_manifest: dict | list | None = None,
) -> CaptureRunRecord:
    """Create a validated capture run envelope (steps 1 and 2).

    Generates capture_id with uuid4 and stamps started_at with UTC now.
    Raises EnvelopeError when the access basis or capture method is not
    a controlled value, or when a playwright_page run omits any of the
    mandatory pinned-runtime and deterministic-context fields.
    """
    method_value = capture_method.value if isinstance(capture_method, CaptureMethod) else str(capture_method)
    basis_value = access_basis.value if isinstance(access_basis, AccessBasis) else str(access_basis)
    record = CaptureRunRecord(
        capture_id=str(uuid.uuid4()),
        source=source,
        capture_method=method_value,
        started_at=datetime.now(timezone.utc),
        playwright_version=playwright_version,
        browser_engine=browser_engine,
        browser_version=browser_version,
        locale=locale,
        timezone_id=timezone_id,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        query_manifest_json=query_manifest,
        access_basis=basis_value,
    )
    record.validate()
    return record
