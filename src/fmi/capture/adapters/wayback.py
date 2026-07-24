"""Internet Archive / Wayback snapshot adapter (Source Mappings sheet, Wayback rows).

Turns one Wayback replay page into a flat Data Intake row shaped as an
archive snapshot (source_record_type "archive_snapshot"). Decisions taken
directly from the workbook:

- The snapshot timestamp is ARCHIVE time, not publication or transaction
  time (Source Mappings, capture_time row; Source Overview, Wayback
  limitations). It is stored raw in raw_json as capture_time with a QA
  flag, and never written to listed_at, updated_at or sold_at.
- The original URL is retained and joined to the canonical source URL
  (Source Mappings, original_url row): it fills requested_url and lives in
  raw_json as original_url.
- The replay URL is retained with capture status (Source Mappings,
  archived_url row): it fills final_url and lives in raw_json as
  archived_url.

The adapter reads the Wayback URL structure
(web.archive.org/web/<14-digit-timestamp>/<original-url>) and, when
present, the id_ replay banner. It never treats the archived page as an
exact transaction time.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import ClassVar

from fmi.capture.adapters.base import (
    ParsedObservation,
    SourceAdapter,
    add_note,
    set_extras,
    visible_text,
)
from fmi.vocab.controlled_values import CaptureMethod, ListingStatus, SourceRecordType


class WaybackAdapter(SourceAdapter):
    """Internet Archive Wayback replay snapshots at archive grain."""

    SOURCE: ClassVar[str] = "Wayback"
    ADAPTER_VERSION: ClassVar[str] = "2026.07.1"
    CAPTURE_METHOD: ClassVar[str] = CaptureMethod.PLAYWRIGHT_PAGE.value
    SOURCE_RECORD_TYPE: ClassVar[str] = SourceRecordType.ARCHIVE_SNAPSHOT.value

    # Versioned selector constants (LLM and Exa sheet, step 17 change control).
    RX_WAYBACK_URL: ClassVar[re.Pattern[str]] = re.compile(
        r"web\.archive\.org/web/(\d{4,14})(?:id_|if_)?/(.*)$", re.IGNORECASE
    )
    RX_ORIGINAL_LINK: ClassVar[re.Pattern[str]] = re.compile(
        r"<link[^>]+rel=\"canonical\"[^>]+href=\"([^\"]+)\"", re.IGNORECASE
    )

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = []

        # An archive snapshot is not a purchasable listing.
        row["status"] = ListingStatus.UNKNOWN.value

        match = self.RX_WAYBACK_URL.search(url)
        capture_time = None
        original_url = None
        if match:
            stamp, original_url = match.groups()
            capture_time = self._parse_stamp(stamp)
            row["requested_url"] = original_url
            row["final_url"] = url
        else:
            qa_flags.append("wayback_url_unrecognized")

        if original_url is None:
            canonical = self.RX_ORIGINAL_LINK.search(html)
            if canonical:
                original_url = canonical.group(1)
                row["requested_url"] = original_url

        set_extras(
            row,
            capture_time=capture_time,
            original_url=original_url,
            archived_url=url,
            capture_status="replayed" if match else "unknown",
        )
        if capture_time is not None:
            add_note(
                row,
                "capture_time is Wayback archive time, not publication or "
                "transaction time",
            )
            qa_flags.append("archive_time_not_publication_time")

        # A short evidence excerpt of the replayed page, for provenance.
        text = visible_text(html)
        if text:
            row["description"] = text[:2000]

        return self.finalize(row, qa_flags)

    @staticmethod
    def _parse_stamp(stamp: str) -> str | None:
        """Parse a Wayback timestamp (YYYY[MMDDhhmmss]) to an ISO string."""
        padded = stamp + "00000000000000"[len(stamp):] if len(stamp) < 14 else stamp
        try:
            parsed = datetime.strptime(padded[:14], "%Y%m%d%H%M%S")
        except ValueError:
            return None
        return parsed.replace(tzinfo=timezone.utc).isoformat()
