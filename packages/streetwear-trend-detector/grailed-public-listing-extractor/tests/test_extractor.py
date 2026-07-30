from __future__ import annotations

from pathlib import Path

from grailed_extractor import extract_listing

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_extracts_active_listing_and_preserves_order() -> None:
    result = extract_listing(
        fixture("active.html"),
        input_mode="saved_html",
        extracted_at="2026-07-22T00:00:00+00:00",
    )

    data = result["data"]
    assert data["listing_id"] == "100000001"
    assert data["status"] == "active"
    assert data["brands"] == ["Northfield Supply"]
    assert data["title"] == "Northfield Marled Knit Navy"
    assert data["pricing"]["asking_price"] | {
        "amount": "249.00",
        "currency": "USD",
    } == data["pricing"]["asking_price"]
    assert data["pricing"]["original_price"]["amount"] == "300"
    assert data["pricing"]["discount_percent"] == 17
    assert data["shipping"]["price"]["amount"] == "15"
    assert [image["position"] for image in data["images"]] == [1, 2]
    assert [image["alt"] for image in data["images"]] == [
        "Northfield Marled Knit Navy front",
        "Northfield Marled Knit Navy back",
    ]
    assert data["breadcrumbs"] == ["Menswear", "Tops", "Sweaters"]


def test_places_offer_price_in_sold_price() -> None:
    result = extract_listing(
        fixture("sold.html"),
        input_mode="saved_html",
        extracted_at="2026-07-22T00:00:00+00:00",
    )

    data = result["data"]
    assert data["listing_id"] == "100000002"
    assert data["status"] == "sold"
    assert data["pricing"]["asking_price"] is None
    assert data["pricing"]["sold_price"]["amount"] == "800"
    assert data["pricing"]["sold_price"]["currency"] == "USD"
    assert data["condition"] == "Used"


def test_does_not_invent_unverified_optional_fields() -> None:
    result = extract_listing(
        "<html><body><h1>Minimal</h1></body></html>",
        input_mode="saved_html",
        extracted_at="2026-07-22T00:00:00+00:00",
    )

    data = result["data"]
    assert data["status"] == "unknown"
    assert data["seller_region"] is None
    assert data["shipping"]["destinations"] == []
    assert (
        "No schema.org Product JSON-LD was found; extraction relied on "
        "visible DOM and metadata fallbacks."
    ) in result["warnings"]
