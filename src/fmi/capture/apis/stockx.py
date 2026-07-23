"""StockX public API client (Source Mappings sheet, StockX rows).

Implements the availability code O route: catalog product and variant
lookup plus variant-level market-data snapshots (lowestAskAmount,
highestBidAmount, currency). Market quotes are aggregate variant-level
measures, so they map to the listing_snapshots market-quote columns
lowest_ask and highest_bid, never to asking_price or sold_price. Asks
and bids are quotes, not transactions; a sale_event requires an
explicit source-supported transaction with evidence lineage.

Seller-owned listings and order history (availability E) require StockX
developer program approval and an authorized seller account. Those
methods are deliberate stubs that raise NotImplementedError until that
approval and authorization exist.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import httpx

from fmi.config import settings
from fmi.spec import intake_columns
from fmi.vocab.controlled_values import CaptureMethod, ListingStatus, SourceRecordType

STOCKX_BASE_URL = "https://api.stockx.com/v2"

SELLER_DATA_GUARD = (
    "Seller-owned StockX data (own listings and order history, availability E) "
    "requires StockX developer program approval and an authorized seller account. "
    "This client implements only the public catalog and market-data endpoints "
    "(availability O). Platform-wide sale history is not available through either "
    "route and must never be inferred from asks or bids (Source Mappings, StockX "
    "asking_price and sale/order rows)."
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class StockXClient:
    """Thin httpx wrapper for the StockX public API.

    Credentials come from settings unless passed explicitly: the
    x-api-key header from STOCKX_API_KEY and the OAuth bearer from
    STOCKX_OAUTH_TOKEN. A transport can be injected for offline tests.
    """

    def __init__(
        self,
        api_key: str | None = None,
        oauth_token: str | None = None,
        *,
        base_url: str = STOCKX_BASE_URL,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key if api_key is not None else settings.stockx_api_key
        self._token = oauth_token if oauth_token is not None else settings.stockx_oauth_token
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.Client | None = None

    def _http(self) -> httpx.Client:
        if self._api_key is None or self._token is None:
            from fmi.capture.apis import MissingCredentialsError

            raise MissingCredentialsError(
                "STOCKX_API_KEY and STOCKX_OAUTH_TOKEN must both be configured for "
                "the StockX public API."
            )
        if self._client is None:
            self._client = httpx.Client(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
                headers={
                    "x-api-key": self._api_key,
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/json",
                },
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self._http().get(path, params=params)
        from fmi.capture.apis import raise_for_access

        raise_for_access(response)
        return response.json()

    def search_catalog(self, query: str, *, page_number: int = 1, page_size: int = 20) -> dict:
        """GET /catalog/search. Returns the raw response JSON."""
        return self._get(
            "/catalog/search",
            params={"query": query, "pageNumber": page_number, "pageSize": page_size},
        )

    def get_product(self, product_id: str) -> dict:
        """GET /catalog/products/{productId}. Catalog-level record."""
        return self._get(f"/catalog/products/{product_id}")

    def get_variants(self, product_id: str) -> list[dict]:
        """GET /catalog/products/{productId}/variants. Size/color variants."""
        return self._get(f"/catalog/products/{product_id}/variants")

    def get_product_market_data(self, product_id: str, *, currency_code: str = "USD") -> list[dict]:
        """GET /catalog/products/{productId}/market-data.

        Returns one market snapshot per variant.
        """
        return self._get(
            f"/catalog/products/{product_id}/market-data",
            params={"currencyCode": currency_code},
        )

    def get_variant_market_data(
        self, product_id: str, variant_id: str, *, currency_code: str = "USD"
    ) -> dict:
        """GET /catalog/products/{productId}/variants/{variantId}/market-data."""
        return self._get(
            f"/catalog/products/{product_id}/variants/{variant_id}/market-data",
            params={"currencyCode": currency_code},
        )

    def market_snapshot_rows(
        self, product_id: str, *, currency_code: str = "USD", observed_at: str | None = None
    ) -> list[dict]:
        """Fetch product market data and map each variant to an intake row."""
        payload = self.get_product_market_data(product_id, currency_code=currency_code)
        observed = observed_at or _utc_now_iso()
        return [
            map_market_data_to_intake_row(entry, product_id=product_id, observed_at=observed)
            for entry in payload
        ]

    # Availability E stubs. See SELLER_DATA_GUARD.

    def list_my_listings(self, *args: Any, **kwargs: Any) -> None:
        """Seller-owned active listings (availability E). Not implemented."""
        raise NotImplementedError(SELLER_DATA_GUARD)

    def list_my_orders(self, *args: Any, **kwargs: Any) -> None:
        """Seller-owned order history (availability E). Not implemented.

        This is the only StockX route that could ever feed sale_events,
        and only for the authorized seller's own sales.
        """
        raise NotImplementedError(SELLER_DATA_GUARD)


def map_market_data_to_intake_row(
    market: dict,
    *,
    product_id: str | None = None,
    observed_at: str | None = None,
) -> dict:
    """Map a StockX market-data payload to a flat intake row.

    Shaped for the listing_snapshots market-quote columns per the Source
    Mappings sheet StockX rows: lowest_ask from lowestAskAmount,
    highest_bid from highestBidAmount, currency from the ISO currency
    field, keyed by product_id and variant_id. These are aggregate
    variant-level quotes (availability A/O), so asking_price, sold_price
    and sold_at remain None. The exact payload is preserved in raw_json.
    """
    row: dict[str, Any] = {column: None for column in intake_columns()}

    row["source"] = "StockX"
    row["capture_method"] = CaptureMethod.OFFICIAL_API.value
    row["source_record_type"] = SourceRecordType.VARIANT_MARKET.value
    row["observed_at"] = observed_at or _utc_now_iso()
    # A market quote describes currently available supply and demand.
    row["status"] = ListingStatus.ACTIVE.value

    row["product_id"] = str(market.get("productId") or product_id or "") or None
    row["variant_id"] = str(market["variantId"]) if market.get("variantId") else None

    if market.get("lowestAskAmount") is not None:
        row["lowest_ask"] = str(market["lowestAskAmount"])
    if market.get("highestBidAmount") is not None:
        row["highest_bid"] = str(market["highestBidAmount"])
    if row["lowest_ask"] is not None or row["highest_bid"] is not None:
        row["currency"] = market.get("currencyCode") or market.get("currency")

    # Quotes are never transactions: sold fields stay None by contract.
    row["sold_at"] = None
    row["sold_at_precision"] = None
    row["sold_price"] = None
    row["asking_price"] = None

    row["raw_json"] = json.dumps(market, ensure_ascii=False, sort_keys=True)
    return row
