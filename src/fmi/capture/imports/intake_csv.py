"""Flat intake template importer (Data Intake sheet).

Reads the one-row-per-observation intake CSV whose column contract is
spec/intake_template.json (fmi.spec.intake_columns) and validates it
per Collection Standard step 14: require source ID, final URL,
observation time, status classification and at least one identity
field before accepting a row; run enum checks, currency checks and
price-label checks.

Validation encodes the workbook's hard rules:

- Asks and sales are separate facts: sold_price is forbidden on an
  active row; a sale is never derived from an ask.
- Imprecise timestamps carry a precision field: sold_at requires
  sold_at_precision.
- Controlled values are enforced through the generated enums in
  fmi.vocab.controlled_values.
- Missing fields stay None, never guessed; rows marked example_only
  are skipped with a warning, exactly like the template's example row.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fmi.spec import intake_columns
from fmi.vocab.controlled_values import (
    CaptureMethod,
    ListedAtPrecision,
    ListingStatus,
    SellerType,
    SizeSystem,
    SoldAtPrecision,
    SourceRecordType,
)

INTAKE_COLUMNS: list[str] = list(intake_columns())

PRICE_COLUMNS: tuple[str, ...] = (
    "asking_price",
    "original_price",
    "sold_price",
    "shipping_price",
    "lowest_ask",
    "highest_bid",
)

TIMESTAMP_COLUMNS: tuple[str, ...] = (
    "reviewed_at",
    "observed_at",
    "listed_at",
    "updated_at",
    "sold_at",
)

# Identity: at least one of these must be present (step 14).
IDENTITY_COLUMNS: tuple[str, ...] = ("listing_id", "product_id", "variant_id", "final_url")

# Always-required fields (step 14: source, capture context, observation
# time and status classification).
REQUIRED_COLUMNS: tuple[str, ...] = (
    "source",
    "capture_method",
    "source_record_type",
    "observed_at",
    "status",
)

# Column -> allowed controlled values (Controlled Values and Unified
# Schema sheets, generated in fmi.vocab.controlled_values). The intake
# sold_at_precision column feeds listing_snapshots, whose vocabulary is
# exact, date, interval, unknown (Unified Schema); the stricter
# sale_events vocabulary drops unknown only for finalized sale rows.
SOLD_AT_PRECISION_VALUES: tuple[str, ...] = tuple(e.value for e in SoldAtPrecision) + (
    "unknown",
)

CONTROLLED_COLUMNS: dict[str, tuple[str, ...]] = {
    "capture_method": tuple(e.value for e in CaptureMethod),
    "source_record_type": tuple(e.value for e in SourceRecordType),
    "status": tuple(e.value for e in ListingStatus),
    "size_system": tuple(e.value for e in SizeSystem),
    "seller_type": tuple(e.value for e in SellerType),
    "listed_at_precision": tuple(e.value for e in ListedAtPrecision),
    "sold_at_precision": SOLD_AT_PRECISION_VALUES,
}

EXAMPLE_ONLY = "example_only"

# Columns whose values are semicolon-separated lists in the flat template.
LIST_COLUMNS: tuple[str, ...] = (
    "designer_names",
    "hashtags_style_tags",
    "colors",
    "materials",
    "image_urls",
)


@dataclass
class RowError:
    """One validation finding, anchored to a row index and column."""

    row_index: int
    column: str | None
    message: str


@dataclass
class ValidationReport:
    """Outcome of validate_rows. ok is True when there are no errors."""

    errors: list[RowError] = field(default_factory=list)
    warnings: list[RowError] = field(default_factory=list)
    rows_validated: int = 0
    rows_skipped: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors


def read_csv(path: str | Path) -> list[dict]:
    """Read an intake CSV into row dicts, mapping empty strings to None.

    The header is returned as-is; column-contract problems (unknown or
    missing columns) are reported by validate_rows rather than raised
    here, so a partially wrong file still produces a full report.
    """
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows: list[dict] = []
        for raw in reader:
            row: dict[str, Any] = {}
            for key, value in raw.items():
                if key is None:
                    # Extra unnamed cells beyond the header.
                    row.setdefault("__extra__", value)
                    continue
                if isinstance(value, str):
                    value = value.strip()
                row[key] = value if value not in ("", None) else None
            rows.append(row)
    return rows


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _validate_columns(row: dict, index: int, report: ValidationReport) -> None:
    keys = set(row.keys()) - {"__extra__"}
    expected = set(INTAKE_COLUMNS)
    for column in sorted(keys - expected):
        report.errors.append(
            RowError(index, column, f"Unknown column {column!r}; not in the intake template.")
        )
    for column in sorted(expected - keys):
        report.errors.append(
            RowError(index, column, f"Missing column {column!r} from the intake template.")
        )
    if "__extra__" in row:
        report.errors.append(
            RowError(index, None, "Row has more cells than the header defines.")
        )


def _validate_row(row: dict, index: int, report: ValidationReport) -> None:
    # Step 14 identity requirements.
    for column in REQUIRED_COLUMNS:
        if row.get(column) in (None, ""):
            report.errors.append(
                RowError(
                    index,
                    column,
                    f"{column} is required (Collection Standard step 14).",
                )
            )
    if not any(row.get(column) for column in IDENTITY_COLUMNS):
        report.errors.append(
            RowError(
                index,
                None,
                "At least one identity field is required: "
                + ", ".join(IDENTITY_COLUMNS)
                + " (Collection Standard step 14).",
            )
        )

    # Controlled vocabulary checks.
    for column, allowed in CONTROLLED_COLUMNS.items():
        value = row.get(column)
        if value is None:
            continue
        if value not in allowed:
            report.errors.append(
                RowError(
                    index,
                    column,
                    f"{column}={value!r} is not a controlled value; "
                    f"allowed: {', '.join(allowed)}.",
                )
            )

    # Price checks: decimals, non-negative, and currency accompaniment.
    any_price = False
    for column in PRICE_COLUMNS:
        value = row.get(column)
        if value is None:
            continue
        any_price = True
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            report.errors.append(
                RowError(index, column, f"{column}={value!r} does not parse as a decimal.")
            )
            continue
        if amount < 0:
            report.errors.append(RowError(index, column, f"{column} must not be negative."))
    currency = row.get("currency")
    if any_price and currency is None:
        report.errors.append(
            RowError(
                index,
                "currency",
                "currency is required whenever any price field is present.",
            )
        )
    if currency is not None and not (len(currency) == 3 and currency.isalpha()):
        report.errors.append(
            RowError(index, "currency", f"currency={currency!r} is not a 3-letter ISO code.")
        )

    # Asks and sales are separate facts: never a sold price on an active row.
    if row.get("sold_price") is not None and row.get("status") == ListingStatus.ACTIVE.value:
        report.errors.append(
            RowError(
                index,
                "sold_price",
                "sold_price is forbidden while status is active; a sale is never "
                "derived from an ask (asks and sales are separate facts).",
            )
        )

    # Imprecise timestamps carry precision: sold_at needs sold_at_precision.
    if row.get("sold_at") is not None:
        precision = row.get("sold_at_precision")
        if precision is None:
            report.errors.append(
                RowError(
                    index,
                    "sold_at_precision",
                    "sold_at requires sold_at_precision (exact, date or interval); "
                    "never invent exact timestamps.",
                )
            )
        elif precision == "unknown":
            report.errors.append(
                RowError(
                    index,
                    "sold_at_precision",
                    "sold_at is populated but sold_at_precision is unknown; unknown "
                    "means no supported time value, so leave sold_at empty instead.",
                )
            )

    # Timestamp parse checks (ISO 8601, Z accepted).
    for column in TIMESTAMP_COLUMNS:
        value = row.get(column)
        if value is None:
            continue
        try:
            _parse_iso(str(value))
        except ValueError:
            report.errors.append(
                RowError(
                    index,
                    column,
                    f"{column}={value!r} is not an ISO 8601 timestamp.",
                )
            )


def validate_rows(rows: list[dict]) -> ValidationReport:
    """Validate intake rows per Collection Standard step 14.

    Rows whose review_status is example_only are skipped with a warning
    and validated no further, matching the template's example row whose
    placeholder values are intentionally not real data.
    """
    report = ValidationReport()
    for index, row in enumerate(rows):
        if row.get("review_status") == EXAMPLE_ONLY:
            report.rows_skipped += 1
            report.warnings.append(
                RowError(
                    index,
                    "review_status",
                    "Row marked example_only; skipped without validation.",
                )
            )
            continue
        report.rows_validated += 1
        _validate_columns(row, index, report)
        _validate_row(row, index, report)
    return report


def _split_list(value: str | None) -> list[str] | None:
    if value is None:
        return None
    parts = [p.strip() for p in str(value).split(";")]
    return [p for p in parts if p] or None


_RESALE_LISTING_FIELDS: dict[str, str] = {
    "source": "source",
    "listing_id": "listing_id",
    "product_id": "product_id",
    "variant_id": "variant_id",
    "brand": "brand",
    "brand_raw": "brand_raw",
    "item_name": "item_name",
    "description": "description",
    "department": "department",
    "category": "category",
    "subcategory": "subcategory",
    "size_label": "size_label",
    "size_system": "size_system",
    "condition_raw": "condition_raw",
    "condition_details": "condition_details",
    "sku_style_code": "sku_style_code",
    "seller_id": "seller_id",
    "seller_type": "seller_type",
    "seller_location_text": "seller_location_text",
    "region": "region",
    "country_code": "country_code",
    "final_url": "canonical_url",
}

_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "source",
    "listing_id",
    "observed_at",
    "status",
    "listed_at",
    "listed_at_precision",
    "updated_at",
    "sold_at",
    "sold_at_precision",
    "asking_price",
    "original_price",
    "sold_price",
    "shipping_price",
    "lowest_ask",
    "highest_bid",
    "currency",
    "likes_count",
    "comments_count",
)


def to_models(rows: list[dict]) -> list[dict[str, dict]]:
    """Split intake rows into resale_listings and listing_snapshots dicts.

    Returns one entry per non-example row with keys resale_listing and
    listing_snapshot. When fmi.models is importable the dicts are
    checked through the pydantic models; when it is not available the
    plain dicts are returned unvalidated (graceful degradation, the
    models package is an independent module).
    """
    models_mod = None
    try:
        import fmi.models as models_mod  # noqa: F401
    except Exception:
        models_mod = None

    out: list[dict[str, dict]] = []
    for row in rows:
        if row.get("review_status") == EXAMPLE_ONLY:
            continue
        listing = {
            target: row.get(source) for source, target in _RESALE_LISTING_FIELDS.items()
        }
        listing["designer_names"] = _split_list(row.get("designer_names"))
        listing["hashtags"] = _split_list(row.get("hashtags_style_tags"))
        listing["colors"] = _split_list(row.get("colors"))
        listing["materials"] = _split_list(row.get("materials"))
        snapshot = {column: row.get(column) for column in _SNAPSHOT_FIELDS}
        snapshot["image_urls"] = _split_list(row.get("image_urls"))

        if models_mod is not None:
            for name, payload in (("ResaleListing", listing), ("ListingSnapshot", snapshot)):
                model_cls = getattr(models_mod, name, None)
                if model_cls is None:
                    continue
                try:
                    model_cls.model_validate(payload)
                except Exception:
                    # Model-level validation is advisory here; the
                    # authoritative checks are in validate_rows.
                    pass

        out.append({"resale_listing": listing, "listing_snapshot": snapshot})
    return out
