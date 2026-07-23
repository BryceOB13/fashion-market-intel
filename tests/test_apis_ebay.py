"""Tests for the eBay Browse API client (Source Mappings sheet, eBay rows).

All HTTP goes through httpx.MockTransport; nothing touches the network.
Covers the canonical intake mapping (itemId, title, price.value/currency,
categoryId + categoryPath, condition + conditionId, coarse itemLocation),
the lifecycle rule that itemEndDate is never a sale, and the explicit
guard against platform-wide sold events from Browse responses.
"""

from __future__ import annotations

import json

import httpx
import pytest

from fmi.capture.apis import (
    AccessBlockedError,
    MissingCredentialsError,
    RateLimitedError,
)
from fmi.capture.apis.ebay import (
    SOLD_EVENTS_GUARD,
    EbayBrowseClient,
    map_item_to_intake_row,
)
from fmi.spec import intake_columns

FULL_SUMMARY = {
    "itemId": "v1|110586772948|410108460416",
    "title": "Raf Simons Riot Riot Riot Bomber AW01",
    "shortDescription": "Archive bomber, replica patch removed.",
    "price": {"value": "3500.00", "currency": "USD"},
    "categories": [
        {"categoryId": "57988", "categoryName": "Coats & Jackets"},
        {"categoryId": "1059", "categoryName": "Men's Clothing"},
    ],
    "condition": "Pre-owned",
    "conditionId": "3000",
    "seller": {
        "username": "archive_dealer",
        "sellerAccountType": "INDIVIDUAL",
        "feedbackScore": 812,
    },
    "itemLocation": {
        "city": "Portland",
        "postalCode": "97201",
        "stateOrProvince": "Oregon",
        "country": "US",
    },
    "itemWebUrl": "https://www.ebay.com/itm/110586772948",
    "image": {"imageUrl": "https://i.ebayimg.com/00/main.jpg"},
    "additionalImages": [{"imageUrl": "https://i.ebayimg.com/00/alt1.jpg"}],
    "itemCreationDate": "2026-07-01T10:00:00.000Z",
    "itemEndDate": "2026-08-01T00:00:00.000Z",
}

MINIMAL_SUMMARY = {"itemId": "v1|22|0", "title": "Mystery jacket"}

SEARCH_PAYLOAD = {
    "href": "https://api.ebay.com/buy/browse/v1/item_summary/search?q=raf",
    "total": 2,
    "itemSummaries": [FULL_SUMMARY, MINIMAL_SUMMARY],
}


def _client(handler) -> EbayBrowseClient:
    return EbayBrowseClient(
        "test-token", transport=httpx.MockTransport(handler)
    )


def _json_client(payload) -> EbayBrowseClient:
    return _client(lambda request: httpx.Response(200, json=payload))


def test_search_intake_rows_map_official_fields():
    rows = _json_client(SEARCH_PAYLOAD).search_intake_rows(
        "raf simons riot", observed_at="2026-07-20T12:00:00+00:00"
    )
    assert len(rows) == 2
    row = rows[0]
    assert row["source"] == "eBay"
    assert row["capture_method"] == "official_api"
    assert row["source_record_type"] == "listing"
    assert row["observed_at"] == "2026-07-20T12:00:00+00:00"
    assert row["listing_id"] == "v1|110586772948|410108460416"
    assert row["item_name"] == "Raf Simons Riot Riot Riot Bomber AW01"
    assert row["asking_price"] == "3500.00"
    assert row["currency"] == "USD"
    assert row["final_url"] == "https://www.ebay.com/itm/110586772948"


def test_category_keeps_both_id_and_label_path():
    # Source Mappings, eBay category row: keep both ID and label path.
    row = map_item_to_intake_row(FULL_SUMMARY)
    assert row["category"] == "Coats & Jackets > Men's Clothing"
    assert row["evidence_notes"] == "categoryId=57988"


def test_item_category_path_preferred_over_summary_names():
    item = dict(MINIMAL_SUMMARY)
    item["categoryPath"] = "Clothing, Shoes & Accessories|Men|Men's Clothing"
    item["categories"] = [{"categoryId": "57988", "categoryName": "Coats & Jackets"}]
    row = map_item_to_intake_row(item)
    assert row["category"] == "Clothing, Shoes & Accessories|Men|Men's Clothing"
    assert row["evidence_notes"] == "categoryId=57988"


def test_condition_preserves_both_text_and_id():
    row = map_item_to_intake_row(FULL_SUMMARY)
    assert row["condition_raw"] == "Pre-owned"
    assert row["condition_details"] == "conditionId=3000"


def test_seller_mapping_uses_only_authorized_fields():
    row = map_item_to_intake_row(FULL_SUMMARY)
    assert row["seller_id"] == "archive_dealer"
    assert row["seller_type"] == "individual"
    business = dict(FULL_SUMMARY, seller={"username": "s", "sellerAccountType": "BUSINESS"})
    assert map_item_to_intake_row(business)["seller_type"] == "professional"
    odd = dict(FULL_SUMMARY, seller={"username": "s", "sellerAccountType": "MYSTERY"})
    # Unknown account types are never guessed into the controlled vocab.
    assert map_item_to_intake_row(odd)["seller_type"] is None


def test_item_location_normalized_coarsely():
    # Source Mappings, eBay location row: minimize exact location. City
    # and postal code never leave raw_json.
    row = map_item_to_intake_row(FULL_SUMMARY)
    assert row["country_code"] == "US"
    assert row["region"] == "Oregon"
    assert row["seller_location_text"] == "Oregon, US"
    for column, value in row.items():
        if column == "raw_json" or value is None:
            continue
        assert "Portland" not in str(value), column
        assert "97201" not in str(value), column


def test_item_end_date_is_lifecycle_not_a_sale():
    # Hard rule: asks and sales are separate facts. itemEndDate stays in
    # raw_json only; the row is an active listing with no sold fields.
    row = map_item_to_intake_row(FULL_SUMMARY)
    assert row["status"] == "active"
    assert row["sold_at"] is None
    assert row["sold_at_precision"] is None
    assert row["sold_price"] is None
    assert row["sold_at_raw"] is None
    assert json.loads(row["raw_json"])["itemEndDate"] == "2026-08-01T00:00:00.000Z"


def test_sold_events_guard_raises():
    client = _json_client(SEARCH_PAYLOAD)
    with pytest.raises(NotImplementedError) as excinfo:
        client.sold_events()
    assert str(excinfo.value) == SOLD_EVENTS_GUARD
    assert "Marketplace Insights" in str(excinfo.value)


def test_rows_carry_every_intake_column_and_missing_stay_none():
    row = map_item_to_intake_row(MINIMAL_SUMMARY)
    assert set(row) == set(intake_columns())
    assert row["asking_price"] is None
    assert row["currency"] is None
    assert row["category"] is None
    assert row["condition_raw"] is None
    assert row["seller_id"] is None
    assert row["listed_at"] is None
    assert row["listed_at_precision"] is None


def test_listed_at_from_item_creation_date_is_exact():
    row = map_item_to_intake_row(FULL_SUMMARY)
    assert row["listed_at_raw"] == "2026-07-01T10:00:00.000Z"
    assert row["listed_at"] == "2026-07-01T10:00:00.000Z"
    assert row["listed_at_precision"] == "exact"


def test_image_urls_joined():
    row = map_item_to_intake_row(FULL_SUMMARY)
    assert row["image_urls"] == (
        "https://i.ebayimg.com/00/main.jpg;https://i.ebayimg.com/00/alt1.jpg"
    )


def test_raw_json_preserves_exact_source_payload():
    row = map_item_to_intake_row(FULL_SUMMARY)
    assert json.loads(row["raw_json"]) == FULL_SUMMARY


def test_search_sends_auth_headers_and_joined_filters():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json=SEARCH_PAYLOAD)

    client = _client(handler)
    client.search(
        "raf simons",
        {"price": "[10..500]", "conditionIds": "{3000}"},
        category_ids="57988",
        limit=10,
        offset=20,
        sort="price",
    )
    request = captured["request"]
    assert request.headers["Authorization"] == "Bearer test-token"
    assert request.headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
    params = request.url.params
    assert params["q"] == "raf simons"
    assert params["filter"] == "price:[10..500],conditionIds:{3000}"
    assert params["category_ids"] == "57988"
    assert params["limit"] == "10"
    assert params["offset"] == "20"
    assert params["sort"] == "price"
    assert request.url.path.endswith("/item_summary/search")


def test_get_item_hits_item_path():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json=FULL_SUMMARY)

    client = _client(handler)
    payload = client.get_item("v1|110586772948|410108460416")
    assert payload == FULL_SUMMARY
    assert captured["request"].url.path.endswith("/item/v1|110586772948|410108460416")


def test_403_is_a_stop_condition():
    client = _client(lambda request: httpx.Response(403, json={"errors": []}))
    with pytest.raises(AccessBlockedError, match="stop condition"):
        client.search("raf")


def test_429_honors_retry_after():
    client = _client(
        lambda request: httpx.Response(429, headers={"Retry-After": "12"})
    )
    with pytest.raises(RateLimitedError) as excinfo:
        client.search("raf")
    assert excinfo.value.retry_after == 12.0


def test_missing_token_raises_missing_credentials(monkeypatch):
    monkeypatch.delenv("EBAY_OAUTH_TOKEN", raising=False)
    client = EbayBrowseClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(MissingCredentialsError, match="EBAY_OAUTH_TOKEN"):
        client.search("raf")
