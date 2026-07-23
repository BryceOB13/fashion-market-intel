"""Contract tests for the canonical table models.

Verifies fmi.models against spec/unified_schema.json (Unified Schema
sheet): every table has a model, every model declares exactly the sheet's
fields in sheet order with the sheet's requiredness, and the conditional
rules from the sheet are enforced as validators.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

import fmi.spec as spec
from fmi.models import (
    MODEL_BY_TABLE,
    CaptureRun,
    EntityLink,
    EvidenceSpan,
    FashionRelationship,
    ListingSnapshot,
    SaleEvent,
    SignalDaily,
)

UTC = timezone.utc
TABLES = sorted(spec.tables())


# ---------------------------------------------------------------------------
# Schema parity: models exactly mirror the Unified Schema sheet.
# ---------------------------------------------------------------------------


def test_every_spec_table_has_a_model():
    assert set(MODEL_BY_TABLE) == set(spec.tables())


def test_model_by_table_values_are_pydantic_models():
    for model in MODEL_BY_TABLE.values():
        assert issubclass(model, BaseModel)


def test_all_sixteen_models_exported():
    import fmi.models as models

    exported = {
        "CaptureRun",
        "RawObservation",
        "ResaleListing",
        "ListingSnapshot",
        "SaleEvent",
        "Collection",
        "CulturalDocument",
        "FashionEntity",
        "FashionTerm",
        "EvidenceSpan",
        "FashionRelationship",
        "EntityLink",
        "Embedding",
        "SignalDaily",
        "QueryTrace",
        "EvaluationResult",
    }
    for name in exported:
        assert isinstance(getattr(models, name), type)
    assert exported <= set(models.__all__)


@pytest.mark.parametrize("table", TABLES)
def test_model_fields_match_spec_names_and_order(table):
    model = MODEL_BY_TABLE[table]
    spec_fields = [row["field"] for row in spec.tables()[table]]
    assert list(model.model_fields) == spec_fields


@pytest.mark.parametrize("table", TABLES)
def test_model_requiredness_matches_spec(table):
    model = MODEL_BY_TABLE[table]
    for row in spec.tables()[table]:
        field = model.model_fields[row["field"]]
        expected_required = row["required"] == "yes"
        assert field.is_required() == expected_required, (
            f"{table}.{row['field']}: spec required={row['required']!r}, "
            f"model is_required={field.is_required()}"
        )


# ---------------------------------------------------------------------------
# Factories producing minimal valid rows for the validator tests.
# ---------------------------------------------------------------------------

PLAYWRIGHT_ENV = {
    "playwright_version": "1.45.0",
    "browser_engine": "chromium",
    "browser_version": "126.0",
    "locale": "en-US",
    "timezone_id": "America/New_York",
    "viewport_width": 1280,
    "viewport_height": 800,
}


def make_capture_run(**overrides):
    base = {
        "capture_id": uuid.uuid4(),
        "source": "ebay",
        "capture_method": "official_api",
        "started_at": datetime(2026, 1, 5, 12, 0, tzinfo=UTC),
        "access_basis": "official_api",
        "result_status": "success",
    }
    base.update(overrides)
    return CaptureRun(**base)


def make_snapshot(**overrides):
    base = {
        "source": "grailed",
        "listing_id": "L-1",
        "observed_at": datetime(2026, 1, 6, 9, 30, tzinfo=UTC),
        "status": "active",
    }
    base.update(overrides)
    return ListingSnapshot(**base)


def make_sale_event(**overrides):
    base = {
        "sale_event_id": uuid.uuid4(),
        "source": "ebay",
        "sold_at": datetime(2026, 1, 4, 16, 0, tzinfo=UTC),
        "sold_at_precision": "date",
        "sold_price": Decimal("120.00"),
        "currency": "USD",
        "quantity": 1,
        "evidence_observation_id": uuid.uuid4(),
    }
    base.update(overrides)
    return SaleEvent(**base)


def make_evidence_span(**overrides):
    base = {
        "evidence_id": uuid.uuid4(),
        "observation_or_document_id": uuid.uuid4(),
        "quoted_text": "described as bondage-inspired parachute pants",
        "confidence": 0.9,
    }
    base.update(overrides)
    return EvidenceSpan(**base)


def make_relationship(**overrides):
    base = {
        "relationship_id": uuid.uuid4(),
        "subject_entity_id": uuid.uuid4(),
        "predicate": "inspired_by",
        "object_entity_id": uuid.uuid4(),
        "evidence_id": uuid.uuid4(),
        "confidence": 0.8,
    }
    base.update(overrides)
    return FashionRelationship(**base)


def make_entity_link(**overrides):
    base = {
        "link_id": uuid.uuid4(),
        "source_object_type": "listing",
        "source_object_id": "L-1",
        "entity_id": uuid.uuid4(),
        "link_method": "exact_id",
        "confidence": 0.7,
    }
    base.update(overrides)
    return EntityLink(**base)


def make_signal(**overrides):
    base = {
        "entity_id": uuid.uuid4(),
        "region_id": "US",
        "signal_date": date(2026, 1, 10),
        "as_of_at": datetime(2026, 1, 10, 23, 59, tzinfo=UTC),
        "grain": "entity",
        "features_json": {"active_supply": 3, "sample_count": 12},
        "feature_version": "v1",
    }
    base.update(overrides)
    return SignalDaily(**base)


# ---------------------------------------------------------------------------
# CaptureRun: Playwright environment metadata is mandatory for page captures.
# ---------------------------------------------------------------------------


def test_capture_run_official_api_needs_no_playwright_env():
    run = make_capture_run()
    assert run.playwright_version is None


def test_capture_run_playwright_page_with_full_env_is_valid():
    run = make_capture_run(capture_method="playwright_page", **PLAYWRIGHT_ENV)
    assert run.viewport_width == 1280


@pytest.mark.parametrize("missing", sorted(PLAYWRIGHT_ENV))
def test_capture_run_playwright_page_missing_env_field_is_invalid(missing):
    env = {**PLAYWRIGHT_ENV, missing: None}
    with pytest.raises(ValidationError, match="playwright_page"):
        make_capture_run(capture_method="playwright_page", **env)


# ---------------------------------------------------------------------------
# ListingSnapshot conditional rules.
# ---------------------------------------------------------------------------


def test_snapshot_price_without_currency_is_invalid():
    with pytest.raises(ValidationError, match="currency"):
        make_snapshot(asking_price=Decimal("250.00"))


@pytest.mark.parametrize(
    "price_field",
    ["asking_price", "original_price", "shipping_price", "lowest_ask", "highest_bid"],
)
def test_snapshot_each_price_field_requires_currency(price_field):
    with pytest.raises(ValidationError, match="currency"):
        make_snapshot(**{price_field: Decimal("10.00")})


def test_snapshot_price_with_currency_is_valid():
    snap = make_snapshot(asking_price=Decimal("250.00"), currency="USD")
    assert snap.currency == "USD"


def test_snapshot_without_prices_needs_no_currency():
    snap = make_snapshot()
    assert snap.currency is None


def test_snapshot_listed_at_without_precision_is_invalid():
    with pytest.raises(ValidationError, match="listed_at_precision"):
        make_snapshot(listed_at=datetime(2025, 12, 1, tzinfo=UTC))


def test_snapshot_listed_at_with_precision_is_valid():
    snap = make_snapshot(
        listed_at=datetime(2025, 12, 1, tzinfo=UTC), listed_at_precision="date"
    )
    assert snap.listed_at_precision.value == "date"


def test_snapshot_sold_at_without_precision_is_invalid():
    with pytest.raises(ValidationError, match="sold_at_precision"):
        make_snapshot(status="sold", sold_at=datetime(2026, 1, 3, tzinfo=UTC))


def test_snapshot_sold_at_with_precision_is_valid():
    snap = make_snapshot(
        status="sold",
        sold_at=datetime(2026, 1, 3, tzinfo=UTC),
        sold_at_precision="interval",
    )
    assert snap.sold_at_precision.value == "interval"


def test_snapshot_sold_precision_month_is_outside_sheet_domain():
    with pytest.raises(ValidationError, match="sold_at_precision"):
        make_snapshot(
            status="sold",
            sold_at=datetime(2026, 1, 3, tzinfo=UTC),
            sold_at_precision="month",
        )


def test_snapshot_active_with_sold_price_is_invalid():
    with pytest.raises(ValidationError, match="sold_price"):
        make_snapshot(status="active", sold_price=Decimal("99.00"), currency="USD")


def test_snapshot_sold_with_sold_price_is_valid():
    snap = make_snapshot(
        status="sold",
        sold_at=datetime(2026, 1, 3, tzinfo=UTC),
        sold_at_precision="date",
        sold_price=Decimal("99.00"),
        currency="USD",
    )
    assert snap.sold_price == Decimal("99.00")


def test_snapshot_rejects_naive_observed_at():
    with pytest.raises(ValidationError):
        make_snapshot(observed_at=datetime(2026, 1, 6, 9, 30))


# ---------------------------------------------------------------------------
# SaleEvent: explicit transactions only, with mandatory lineage.
# ---------------------------------------------------------------------------


def test_sale_event_valid_baseline():
    event = make_sale_event()
    assert event.quantity == 1


@pytest.mark.parametrize("precision", ["exact", "date", "interval"])
def test_sale_event_allows_exact_date_interval(precision):
    event = make_sale_event(sold_at_precision=precision)
    assert event.sold_at_precision.value == precision


@pytest.mark.parametrize("precision", ["unknown", "month", "relative"])
def test_sale_event_rejects_other_precisions(precision):
    with pytest.raises(ValidationError):
        make_sale_event(sold_at_precision=precision)


@pytest.mark.parametrize("quantity", [0, -1])
def test_sale_event_quantity_below_one_is_invalid(quantity):
    with pytest.raises(ValidationError, match="quantity"):
        make_sale_event(quantity=quantity)


def test_sale_event_requires_evidence_observation_id():
    base = {
        "sale_event_id": uuid.uuid4(),
        "source": "ebay",
        "sold_at": datetime(2026, 1, 4, 16, 0, tzinfo=UTC),
        "sold_at_precision": "date",
        "sold_price": Decimal("120.00"),
        "currency": "USD",
        "quantity": 1,
    }
    with pytest.raises(ValidationError, match="evidence_observation_id"):
        SaleEvent(**base)


def test_sale_event_evidence_observation_id_rejects_null():
    with pytest.raises(ValidationError, match="evidence_observation_id"):
        make_sale_event(evidence_observation_id=None)


# ---------------------------------------------------------------------------
# Confidence values are calibrated probabilities within [0, 1].
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("factory", [make_evidence_span, make_relationship, make_entity_link])
@pytest.mark.parametrize("confidence", [0.0, 0.5, 1.0])
def test_confidence_within_unit_interval_is_valid(factory, confidence):
    row = factory(confidence=confidence)
    assert row.confidence == confidence


@pytest.mark.parametrize("factory", [make_evidence_span, make_relationship, make_entity_link])
@pytest.mark.parametrize("confidence", [-0.01, 1.01, 5.0])
def test_confidence_outside_unit_interval_is_invalid(factory, confidence):
    with pytest.raises(ValidationError, match="confidence"):
        factory(confidence=confidence)


# ---------------------------------------------------------------------------
# EntityLink: evidence lineage required for non-exact semantic links.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["exact_id", "alias"])
def test_entity_link_exact_methods_need_no_evidence(method):
    link = make_entity_link(link_method=method)
    assert link.evidence_id is None


@pytest.mark.parametrize("method", ["rule", "embedding", "llm", "human"])
def test_entity_link_semantic_methods_require_evidence(method):
    with pytest.raises(ValidationError, match="evidence_id"):
        make_entity_link(link_method=method)


@pytest.mark.parametrize("method", ["rule", "embedding", "llm", "human"])
def test_entity_link_semantic_methods_with_evidence_are_valid(method):
    link = make_entity_link(link_method=method, evidence_id=uuid.uuid4())
    assert link.evidence_id is not None


# ---------------------------------------------------------------------------
# SignalDaily: point-in-time correctness and required feature lineage.
# ---------------------------------------------------------------------------


def test_signal_valid_when_signal_date_on_as_of_date():
    row = make_signal()
    assert row.signal_date == row.as_of_at.date()


def test_signal_valid_when_signal_date_before_as_of_date():
    row = make_signal(signal_date=date(2026, 1, 8))
    assert row.signal_date < row.as_of_at.date()


def test_signal_lookahead_is_invalid():
    with pytest.raises(ValidationError, match="point-in-time"):
        make_signal(signal_date=date(2026, 1, 11))


def test_signal_features_json_is_required():
    with pytest.raises(ValidationError, match="features_json"):
        make_signal(features_json=None)


def test_signal_feature_version_is_required():
    with pytest.raises(ValidationError, match="feature_version"):
        make_signal(feature_version=None)


# ---------------------------------------------------------------------------
# Contract hygiene: rows cannot carry fields outside the Unified Schema.
# ---------------------------------------------------------------------------


def test_models_reject_extra_fields():
    with pytest.raises(ValidationError):
        make_sale_event(not_in_schema="x")
