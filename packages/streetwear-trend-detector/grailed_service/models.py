"""Core data models for the Grailed Market Data Service.

These dataclasses are the in-memory shapes that flow across the service's
boundaries, defined exactly as in the design's Data Models section:

  Observation  -- the single structure every observation conforms to at the
                  acquisition boundary, independent of source.
  Snapshot     -- a canonical resale listing row (every field from
                  `resale/schema.py`) plus the snapshot extension. Aligns
                  field-for-field with `grailed_service/schema.py`'s
                  `SNAPSHOT_FIELDS`, and can round-trip to/from the storage row
                  produced by `empty_snapshot()`.
  Batch        -- a collector-supplied ingest grouping.
  RawMeasurement / NormalizedMeasurement -- the two halves of a measurement:
                  the verbatim display string (always retained) and its parsed
                  numeric+unit form (null when it does not parse cleanly).
  IntervalCensoredSale -- a sale's transaction time as a bounded interval with
                  per-bound open/closed indicators, never a single exact
                  timestamp when the bounds differ.

Nothing here performs I/O, normalization, or validation; those live in their
own modules. UTC-awareness of timestamps is a caller contract (the Normalizer
converts to absolute UTC); the models simply hold `datetime` values.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from grailed_service.schema import (
    CANONICAL_FIELDS,
    SNAPSHOT_EXTENSION_FIELDS,
    empty_snapshot,
)


def _uuid4_str() -> str:
    """A fresh uuid4 as a string, used for batch/snapshot identifiers."""
    return str(uuid4())


def _utc_now() -> datetime:
    """Current time as an absolute UTC instant."""
    return datetime.now(timezone.utc)


@dataclass
class Batch:
    """A collector-supplied ingest grouping.

    `batch_id` is a unique uuid4. `label` is collector-supplied (validated to
    1..200 chars at the API boundary, not here). `acquisition_source_type` is
    one of `manual | csv_import | authorized_feed | fixture`. `created_at` is an
    absolute UTC instant.
    """

    label: str
    acquisition_source_type: str
    batch_id: str = field(default_factory=_uuid4_str)
    created_at: datetime = field(default_factory=_utc_now)


@dataclass
class Observation:
    """The single acquisition-boundary structure, independent of source.

    Every observation, regardless of which adapter produced it, conforms to
    this shape and is tagged with its `acquisition_source_type`. `raw_record`
    is the complete original source record (the byte-for-byte provenance
    anchor). `final_observed_url` is the final URL after any redirect.
    `source_status` is the native status display string (may be absent).
    """

    acquisition_source_type: str          # manual | csv_import | authorized_feed | fixture
    listing_id: str
    observed_at: datetime                 # UTC
    final_observed_url: str | None        # final URL after any redirect
    raw_record: dict                      # complete original source record
    source_status: str | None             # native status display string
    batch_id: str


@dataclass
class RawMeasurement:
    """The verbatim measurement display string, always retained.

    `label` is the source-supplied label (e.g. "chest", "length") when present.
    `raw` is the displayed string byte-for-byte, capped at 255 chars, preserving
    numerals, unit symbols, fractions, and separators.
    """

    raw: str                              # verbatim displayed string, <= 255 chars
    label: str | None = None              # e.g. "chest", "length" when labeled


@dataclass
class NormalizedMeasurement:
    """The parsed numeric+unit form of a measurement, null when unparseable.

    `value` is within `[0.01, 999.99]` (else None); `unit` is one of
    `inches | centimeters` (else None). Both are None when the raw string does
    not parse to exactly one number and one recognized unit, or is out of range.
    """

    value: float | None = None            # within [0.01, 999.99], else None
    unit: str | None = None               # "inches" | "centimeters", else None


@dataclass
class BrandCredit:
    """One element of a credited-brands / collaborating-parties collection.

    Matches the stored `STRUCT(display, normalized)`: `display` preserves the
    exact source display string; `normalized` is the canonicalized value (None
    when it cannot be normalized).
    """

    display: str
    normalized: str | None = None


@dataclass
class Measurement:
    """One element of the stored `measurements` collection.

    Matches the stored `STRUCT(label, raw, value, unit)`: the combined form of a
    `RawMeasurement` + `NormalizedMeasurement`. `value`/`unit` are None when the
    raw string does not parse cleanly; `raw` is always retained.
    """

    raw: str
    label: str | None = None
    value: float | None = None
    unit: str | None = None


@dataclass
class Snapshot:
    """A canonical resale listing row plus the snapshot extension.

    Every canonical field from `resale/schema.py` is present, plus every
    snapshot extension field from `grailed_service/schema.py`. Fields default to
    None so an unset value is explicitly null, matching `empty_snapshot()`.
    Use `to_row()` / `from_row()` to move between this dataclass and the storage
    row keyed by `SNAPSHOT_FIELDS`.
    """

    # --- canonical block (from resale/schema.py CANONICAL_COLUMNS) ---
    source: str | None = None
    listing_id: str | None = None
    brand: str | None = None
    item_name: str | None = None
    category: str | None = None
    subcategory: str | None = None
    size: str | None = None
    condition: str | None = None
    region: str | None = None
    listed_at: datetime | None = None
    sold_at: datetime | None = None
    price: float | None = None
    original_price: float | None = None
    sold_price: float | None = None
    currency: str | None = None
    raw_json: str | None = None
    description: str | None = None
    url: str | None = None
    status: str | None = None
    price_kind: str | None = None
    seller: str | None = None
    hashtags: str | None = None
    ingested_at: datetime | None = None
    record_version: int | None = None
    source_status: str | None = None

    # --- snapshot extension (from grailed_service/schema.py) ---
    snapshot_id: str | None = None
    batch_id: str | None = None
    observed_at: datetime | None = None
    snapshot_seq: int | None = None
    final_observed_url: str | None = None
    listing_state: str | None = None
    review_status: str | None = None
    flag_reasons: list[str] = field(default_factory=list)
    credited_brands: list[BrandCredit] = field(default_factory=list)
    collaborating_parties: list[BrandCredit] = field(default_factory=list)
    measurements: list[Measurement] = field(default_factory=list)

    def to_row(self) -> dict[str, Any]:
        """Serialize to a storage row keyed by `SNAPSHOT_FIELDS`.

        Nested struct collections are emitted as lists of plain dicts so the row
        matches the DuckDB LIST/STRUCT column shapes. Starts from
        `empty_snapshot()` to guarantee every field is present in schema order.
        """
        row = empty_snapshot()
        for name in CANONICAL_FIELDS:
            row[name] = getattr(self, name)
        for name in SNAPSHOT_EXTENSION_FIELDS:
            row[name] = getattr(self, name)
        row["flag_reasons"] = list(self.flag_reasons)
        row["credited_brands"] = [
            {"display": b.display, "normalized": b.normalized}
            for b in self.credited_brands
        ]
        row["collaborating_parties"] = [
            {"display": b.display, "normalized": b.normalized}
            for b in self.collaborating_parties
        ]
        row["measurements"] = [
            {"label": m.label, "raw": m.raw, "value": m.value, "unit": m.unit}
            for m in self.measurements
        ]
        return row

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Snapshot":
        """Build a Snapshot from a storage row keyed by `SNAPSHOT_FIELDS`.

        Inverse of `to_row()`. Plain-dict struct collections are rehydrated into
        `BrandCredit` / `Measurement` dataclasses. Missing keys default to None
        (or empty collections), so partially-populated rows round-trip safely.
        """
        scalar_names = {f.name for f in fields(cls)} - {
            "flag_reasons",
            "credited_brands",
            "collaborating_parties",
            "measurements",
        }
        kwargs: dict[str, Any] = {
            name: row.get(name) for name in scalar_names if name in row
        }
        kwargs["flag_reasons"] = list(row.get("flag_reasons") or [])
        kwargs["credited_brands"] = [
            BrandCredit(display=b.get("display"), normalized=b.get("normalized"))
            for b in (row.get("credited_brands") or [])
        ]
        kwargs["collaborating_parties"] = [
            BrandCredit(display=b.get("display"), normalized=b.get("normalized"))
            for b in (row.get("collaborating_parties") or [])
        ]
        kwargs["measurements"] = [
            Measurement(
                label=m.get("label"),
                raw=m.get("raw"),
                value=m.get("value"),
                unit=m.get("unit"),
            )
            for m in (row.get("measurements") or [])
        ]
        return cls(**kwargs)


@dataclass
class IntervalCensoredSale:
    """A sale's transaction time as a closed/open bounded interval.

    The transaction time is generally unobserved, so it is represented as an
    interval derived from observations, never a single exact timestamp when the
    bounds differ. `lower_bound` is the observation timestamp of the latest
    `active` before the first `sold` (None + `lower_bound_closed=False` when
    unobserved). `upper_bound` is the observation timestamp of the first `sold`;
    `upper_bound_closed` is always True here because a sold observation exists.
    """

    listing_id: str
    lower_bound: datetime | None          # latest `active` before first `sold`
    lower_bound_closed: bool              # True = observation-backed; False = open
    upper_bound: datetime                 # first `sold` observation timestamp
    upper_bound_closed: bool = True       # always True (sold observation exists)
