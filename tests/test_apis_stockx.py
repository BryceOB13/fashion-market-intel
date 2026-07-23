"""Tests for the StockX public API client (Source Mappings sheet, StockX rows).

All HTTP goes through httpx.MockTransport; nothing touches the network.
Market snapshots map to the listing_snapshots market-quote columns
lowest_ask and highest_bid, never to asking_price or sold_price, and the
seller-owned endpoints (availability E) stay NotImplementedError stubs.
"""

from __future__ import annotations

import json

import httpx
import pytest

from fmi.capture.apis import AccessBlockedError, MissingCredentialsError
from fmi.capture.apis.stockx import (
    SELLER_DATA_GUARD,
    StockXClient,
    map_market_data_to_intake_row,
)
from fmi.spec import intake_columns

MARKET_PAYLOAD = [
    {
        "productId": "prod-1",
        "variantId": "var-9",
        "currencyCode": "USD",
        "lowestAskAmount": "220",
        "highestBidAmount": "180",
    },
    {
        "productId": "prod-1",
        "variantId": "var-10",
        "currencyCode": "USD",
    },
]


def _client(handler) -> StockXClient:
    return StockXClient(
        "test-key", "test-token", transport=httpx.MockTransport(handler)
    )


def test_market_snapshot_rows_map_quote_columns():
    client = _client(lambda request: httpx.Response(200, json=MARKET_PAYLOAD))
    rows = client.market_snapshot_rows("prod-1", observed_at="2026-07-20T12:00:00+00:00")
    assert len(rows) == 2
    row = rows[0]
    assert row["source"] == "StockX"
    assert row["capture_method"] == "official_api"
    assert row["source_record_type"] == "variant_market"
    assert row["observed_at"] == "2026-07-20T12:00:00+00:00"
    assert row["status"] == "active"
    assert row["product_id"] == "prod-1"
    assert row["variant_id"] == "var-9"
    assert row["lowest_ask"] == "220"
    assert row["highest_bid"] == "180"
    assert row["currency"] == "USD"


def test_quotes_never_populate_ask_or_sold_columns():
    # Hard rule: asks and bids are quotes, not transactions. A market
    # snapshot must never produce asking_price, sold_price or sold_at.
    row = map_market_data_to_intake_row(MARKET_PAYLOAD[0])
    assert row["asking_price"] is None
    assert row["sold_price"] is None
    assert row["sold_at"] is None
    assert row["sold_at_precision"] is None
    assert row["sold_at_raw"] is None


def test_missing_quotes_stay_none_and_currency_absent():
    row = map_market_data_to_intake_row(MARKET_PAYLOAD[1])
    assert row["lowest_ask"] is None
    assert row["highest_bid"] is None
    # Currency accompanies a quote; with no quote there is nothing to
    # denominate and the field stays NULL, never guessed.
    assert row["currency"] is None


def test_rows_carry_every_intake_column():
    row = map_market_data_to_intake_row(MARKET_PAYLOAD[0])
    assert set(row) == set(intake_columns())


def test_raw_json_preserves_exact_source_payload():
    row = map_market_data_to_intake_row(MARKET_PAYLOAD[0])
    assert json.loads(row["raw_json"]) == MARKET_PAYLOAD[0]


def test_product_id_falls_back_to_argument():
    row = map_market_data_to_intake_row({"variantId": "var-1"}, product_id="prod-7")
    assert row["product_id"] == "prod-7"
    assert row["variant_id"] == "var-1"
    assert map_market_data_to_intake_row({})["product_id"] is None


def test_market_data_request_shape():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json=MARKET_PAYLOAD)

    client = _client(handler)
    client.get_product_market_data("prod-1", currency_code="EUR")
    request = captured["request"]
    assert request.headers["x-api-key"] == "test-key"
    assert request.headers["Authorization"] == "Bearer test-token"
    assert request.url.path.endswith("/catalog/products/prod-1/market-data")
    assert request.url.params["currencyCode"] == "EUR"


def test_variant_market_data_path():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json=MARKET_PAYLOAD[0])

    client = _client(handler)
    client.get_variant_market_data("prod-1", "var-9")
    assert captured["request"].url.path.endswith(
        "/catalog/products/prod-1/variants/var-9/market-data"
    )


@pytest.mark.parametrize("method", ["list_my_listings", "list_my_orders"])
def test_seller_owned_endpoints_are_stubs(method):
    client = _client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(NotImplementedError) as excinfo:
        getattr(client, method)()
    assert str(excinfo.value) == SELLER_DATA_GUARD
    assert "developer program approval" in str(excinfo.value)
    assert "never be inferred from asks or bids" in str(excinfo.value)


def test_403_is_a_stop_condition():
    client = _client(lambda request: httpx.Response(403))
    with pytest.raises(AccessBlockedError, match="stop condition"):
        client.search_catalog("raf simons")


def test_missing_credentials_raise(monkeypatch):
    monkeypatch.delenv("STOCKX_API_KEY", raising=False)
    monkeypatch.delenv("STOCKX_OAUTH_TOKEN", raising=False)
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    with pytest.raises(MissingCredentialsError):
        StockXClient(transport=transport).search_catalog("x")
    # Partial credentials are still missing credentials.
    with pytest.raises(MissingCredentialsError):
        StockXClient("key-only", transport=transport).search_catalog("x")
