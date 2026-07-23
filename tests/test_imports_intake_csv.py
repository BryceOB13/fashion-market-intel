"""Tests for the flat intake template importer (Collection Standard step 14)."""

from pathlib import Path

from fmi.spec import intake_columns
from fmi.capture.imports.intake_csv import (
    INTAKE_COLUMNS,
    read_csv,
    validate_rows,
)

FIXTURES = Path(__file__).parent / "fixtures" / "imports"


def _valid_row(**overrides) -> dict:
    row = {column: None for column in INTAKE_COLUMNS}
    row.update(
        {
            "source": "Grailed",
            "capture_method": "playwright_page",
            "source_record_type": "listing",
            "listing_id": "57328985",
            "final_url": "https://www.grailed.com/listings/57328985",
            "observed_at": "2026-07-01T12:00:00Z",
            "status": "active",
            "asking_price": "1200.00",
            "currency": "USD",
        }
    )
    row.update(overrides)
    return row


def _errors_for(report, column):
    return [e for e in report.errors if e.column == column]


def test_intake_columns_come_from_spec():
    assert INTAKE_COLUMNS == list(intake_columns())
    assert len(INTAKE_COLUMNS) == 64


def test_valid_fixture_passes():
    rows = read_csv(FIXTURES / "intake_valid.csv")
    report = validate_rows(rows)
    assert report.ok, [
        (e.row_index, e.column, e.message) for e in report.errors
    ]
    # The example_only row is skipped with a warning, not validated.
    assert report.rows_skipped == 1
    assert report.rows_validated == 2
    assert any(w.message.startswith("Row marked example_only") for w in report.warnings)


def test_read_csv_maps_empty_strings_to_none():
    rows = read_csv(FIXTURES / "intake_valid.csv")
    assert rows[0]["description"] is None
    assert rows[0]["asking_price"] == "1200.00"


def test_unknown_and_missing_columns_reported():
    rows = read_csv(FIXTURES / "intake_bad_columns.csv")
    report = validate_rows(rows)
    assert not report.ok
    assert _errors_for(report, "bogus_column")
    assert _errors_for(report, "evidence_notes")


def test_required_fields_reported_per_column():
    row = _valid_row(source=None, observed_at=None, status=None)
    report = validate_rows([row])
    for column in ("source", "observed_at", "status"):
        assert _errors_for(report, column), column


def test_at_least_one_identity_field_required():
    row = _valid_row(listing_id=None, product_id=None, variant_id=None, final_url=None)
    report = validate_rows([row])
    assert any("identity field" in e.message for e in report.errors)


def test_identity_satisfied_by_product_id_alone():
    row = _valid_row(listing_id=None, final_url=None, product_id="p-1")
    report = validate_rows([row])
    assert not any("identity field" in e.message for e in report.errors)


def test_controlled_value_violations_reported():
    row = _valid_row(
        capture_method="curl_scrape",
        source_record_type="tweet",
        status="gone",
        seller_type="bot",
        size_system="martian",
        listed_at_precision="vague",
    )
    report = validate_rows([row])
    for column in (
        "capture_method",
        "source_record_type",
        "status",
        "seller_type",
        "size_system",
        "listed_at_precision",
    ):
        assert _errors_for(report, column), column


def test_price_must_parse_as_decimal():
    row = _valid_row(asking_price="about 1200")
    report = validate_rows([row])
    assert _errors_for(report, "asking_price")


def test_negative_price_rejected():
    row = _valid_row(shipping_price="-5")
    report = validate_rows([row])
    assert _errors_for(report, "shipping_price")


def test_currency_required_when_any_price_present():
    row = _valid_row(currency=None)
    report = validate_rows([row])
    assert _errors_for(report, "currency")


def test_currency_not_required_without_prices():
    row = _valid_row(asking_price=None, currency=None)
    report = validate_rows([row])
    assert report.ok


def test_currency_must_be_three_letter_code():
    row = _valid_row(currency="US$")
    report = validate_rows([row])
    assert _errors_for(report, "currency")


def test_sold_price_forbidden_while_active():
    # Asks and sales are separate facts; a sale is never derived from an ask.
    row = _valid_row(sold_price="900.00")
    report = validate_rows([row])
    assert _errors_for(report, "sold_price")


def test_sold_price_allowed_on_sold_row_with_precision():
    row = _valid_row(
        status="sold",
        asking_price=None,
        sold_price="900.00",
        sold_at="2026-06-28T00:00:00Z",
        sold_at_precision="date",
    )
    report = validate_rows([row])
    assert report.ok


def test_sold_at_requires_precision():
    row = _valid_row(status="sold", sold_at="2026-06-28T00:00:00Z", asking_price=None)
    report = validate_rows([row])
    assert _errors_for(report, "sold_at_precision")


def test_sold_at_with_unknown_precision_is_contradictory():
    row = _valid_row(
        status="sold",
        asking_price=None,
        sold_at="2026-06-28T00:00:00Z",
        sold_at_precision="unknown",
    )
    report = validate_rows([row])
    assert _errors_for(report, "sold_at_precision")


def test_unknown_precision_allowed_when_sold_at_absent():
    # listing_snapshots.sold_at_precision allows unknown for sold rows
    # whose sale time has no supported value (Unified Schema).
    row = _valid_row(status="sold", asking_price=None, sold_at_precision="unknown")
    report = validate_rows([row])
    assert report.ok


def test_timestamps_must_be_iso():
    row = _valid_row(observed_at="July 1st 2026")
    report = validate_rows([row])
    assert _errors_for(report, "observed_at")


def test_example_only_rows_skipped_with_warning():
    row = _valid_row(review_status="example_only", status="not_a_status")
    report = validate_rows([row])
    assert report.ok
    assert report.rows_skipped == 1
    assert report.warnings


def test_row_index_reported():
    rows = [_valid_row(), _valid_row(currency=None)]
    report = validate_rows(rows)
    assert {e.row_index for e in report.errors} == {1}
