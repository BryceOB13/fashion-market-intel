"""Tests for the authorized Depop sales export importer (Source Mappings, Depop rows).

Covers the buyer privacy rule (excluded by default, irreversible hash on
opt-in), sold_at precision handling (exact only when the export supplies
a time of day), currency and price validation, and the mandatory
evidence_observation_id lineage on every produced row.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from fmi.capture.imports.depop_sales_csv import (
    hash_buyer_username,
    import_sales_csv,
    map_export_rows,
)

FIXTURES = Path(__file__).parent / "fixtures" / "imports"


def _fixture_report(**kwargs):
    return import_sales_csv(FIXTURES / "depop_sales.csv", **kwargs)


def test_fixture_maps_rows_and_reports_bad_row():
    report = _fixture_report()
    assert len(report.rows) == 2
    assert not report.ok
    assert report.errors == ["row 2: row has no sold price"]


def test_sale_event_shape_and_values():
    row = _fixture_report().rows[0]
    assert row["source"] == "Depop"
    assert row["listing_id"] == "987001"
    assert row["sold_price"] == Decimal("120.00")
    assert row["currency"] == "USD"
    assert row["quantity"] == 1
    assert row["product_id"] is None
    assert row["variant_id"] is None
    uuid.UUID(row["sale_event_id"])


def test_sold_at_precision_exact_only_with_time_of_day():
    rows = _fixture_report().rows
    # Row 0 has date and time columns: precision exact.
    assert rows[0]["sold_at"] == datetime(2026, 5, 4, 14, 32, tzinfo=timezone.utc)
    assert rows[0]["sold_at_precision"] == "exact"
    # Row 1 has a date but no time: never invent an exact timestamp.
    assert rows[1]["sold_at"] == datetime(2026, 5, 6, 0, 0, tzinfo=timezone.utc)
    assert rows[1]["sold_at_precision"] == "date"


def test_thousands_separator_and_default_quantity():
    row = _fixture_report().rows[1]
    assert row["sold_price"] == Decimal("1045.50")
    assert row["currency"] == "GBP"
    assert row["quantity"] == 1


def test_buyer_identity_excluded_by_default():
    report = _fixture_report()
    for row in report.rows:
        assert all("buyer" not in key for key in row)
        assert "coolbuyer99" not in {str(v) for v in row.values()}


def test_buyer_hash_opt_in_is_irreversible_digest():
    report = _fixture_report(include_buyer_hash=True)
    row = report.rows[0]
    expected = hashlib.sha256(b"coolbuyer99").hexdigest()
    assert row["buyer_username_hash"] == expected
    assert len(row["buyer_username_hash"]) == 64
    # The raw username still never appears in the output.
    assert "coolbuyer99" not in {str(v) for v in row.values()}
    assert hash_buyer_username(" coolbuyer99 ") == expected


def test_evidence_observation_id_lineage_on_every_row():
    report = _fixture_report()
    ids = {row["evidence_observation_id"] for row in report.rows}
    assert len(ids) == 1
    uuid.UUID(ids.pop())

    explicit = _fixture_report(evidence_observation_id="obs-42")
    assert {row["evidence_observation_id"] for row in explicit.rows} == {"obs-42"}


def test_combined_datetime_header_yields_exact_precision():
    report = map_export_rows(
        [
            {
                "Date and time of sale": "2026-05-04T14:32:00",
                "Item price": "45",
                "Currency": "usd",
                "Listing ID": "555",
            }
        ]
    )
    assert report.ok
    row = report.rows[0]
    assert row["sold_at"] == datetime(2026, 5, 4, 14, 32, tzinfo=timezone.utc)
    assert row["sold_at_precision"] == "exact"
    assert row["currency"] == "USD"


def test_combined_date_only_yields_date_precision():
    report = map_export_rows(
        [
            {
                "Date and time of sale": "2026-05-06",
                "Item price": "45",
                "Currency": "USD",
            }
        ]
    )
    assert report.rows[0]["sold_at_precision"] == "date"


def test_export_timezone_applied_to_naive_timestamps():
    tz = timezone(timedelta(hours=-4))
    report = map_export_rows(
        [
            {
                "Date of sale": "2026-05-04",
                "Time of sale": "14:32",
                "Item price": "45",
                "Currency": "USD",
            }
        ],
        export_timezone=tz,
    )
    sold_at = report.rows[0]["sold_at"]
    assert sold_at.utcoffset() == timedelta(hours=-4)
    assert sold_at.timetz() == time(14, 32, tzinfo=tz)


def test_currency_required_without_column_or_default():
    report = map_export_rows(
        [{"Date of sale": "2026-05-04", "Item price": "45"}]
    )
    assert report.rows == []
    assert "currency is required" in report.errors[0]


def test_default_currency_used_and_normalized():
    report = map_export_rows(
        [{"Date of sale": "2026-05-04", "Item price": "45"}],
        default_currency="usd",
    )
    assert report.rows[0]["currency"] == "USD"


def test_invalid_currency_and_negative_price_rejected():
    report = map_export_rows(
        [
            {"Date of sale": "2026-05-04", "Item price": "45", "Currency": "US$"},
            {"Date of sale": "2026-05-04", "Item price": "-45", "Currency": "USD"},
        ]
    )
    assert report.rows == []
    assert "not a 3-letter ISO code" in report.errors[0]
    assert "negative" in report.errors[1]


def test_row_without_any_date_is_an_error():
    report = map_export_rows([{"Item price": "45", "Currency": "USD"}])
    assert report.rows == []
    assert "no sale date" in report.errors[0]
