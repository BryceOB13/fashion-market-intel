"""eBay Browse API client (Source Mappings sheet, eBay rows).

Implements the official Browse API route with availability code O:
itemId, title, price.value/price.currency, categoryId + categoryPath,
condition + conditionId, the seller struct as returned, itemLocation
normalized coarsely, and lifecycle fields.

Sold events guard (Source Mappings, eBay sold_event row): platform-wide
sold events come only from the restricted Marketplace Insights API or
from seller-owned data. The Browse API returns active listings, so this
client NEVER emits sold_at, sold_price or a sold status. itemEndDate is
a lifecycle field, not a completed sale, and is preserved only inside
raw_json. Asks and sales are separate facts; a sale_event requires an
explicit source-supported transaction with evidence lineage.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import httpx

from fmi.config import settings
from fmi.spec import intake_columns
from fmi.vocab.controlled_values import CaptureMethod, ListingStatus, SellerType, SourceRecordType

BROWSE_BASE_URL = "https://api.ebay.com/buy/browse/v1"

SOLD_EVENTS_GUARD = (
    "The eBay Browse API exposes active listings only. Platform-wide sold events "
    "require the restricted Marketplace Insights API or seller-owned data "
    "(availability E). Do not infer sold events from Browse responses, and never "
    "treat itemEndDate as a completed sale (Source Mappings, eBay lifecycle and "
    "sold_event rows)."
)

# Browse seller.sellerAccountType values mapped to the controlled seller_type
# vocabulary. Anything else stays None so the field is never guessed.
_SELLER_ACCOUNT_TYPE_MAP = {
    "BUSINESS": SellerType.PROFESSIONAL.value,
    "INDIVIDUAL": SellerType.INDIVIDUAL.value,
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class EbayBrowseClient:
    """Thin httpx wrapper for the eBay Browse API.

    The OAuth bearer token comes from settings.ebay_oauth_token
    (EBAY_OAUTH_TOKEN) unless passed explicitly. A transport can be
    injected for offline tests (httpx.MockTransport).
    """

    def __init__(
        self,
        oauth_token: str | None = None,
        *,
        base_url: str = BROWSE_BASE_URL,
        marketplace_id: str = "EBAY_US",
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._token = oauth_token if oauth_token is not None else settings.ebay_oauth_token
        if self._token is None:
            # No pre-minted token: fall back to the client credentials
            # grant when App ID and Cert ID are configured. Application
            # tokens expire in about two hours, so minting is what makes
            # an unattended daily harvest possible.
            from fmi.capture.apis.ebay_oauth import EbayTokenProvider

            provider = EbayTokenProvider(transport=transport)
            if provider.can_mint:
                self._token = provider.token()
        self._base_url = base_url.rstrip("/")
        self._marketplace_id = marketplace_id
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.Client | None = None

    def _http(self) -> httpx.Client:
        if self._token is None:
            from fmi.capture.apis import MissingCredentialsError

            raise MissingCredentialsError(
                "EBAY_OAUTH_TOKEN is not configured; the Browse API requires an "
                "application OAuth bearer token."
            )
        if self._client is None:
            self._client = httpx.Client(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "X-EBAY-C-MARKETPLACE-ID": self._marketplace_id,
                    "Accept": "application/json",
                },
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        response = self._http().get(path, params=params)
        from fmi.capture.apis import raise_for_access

        raise_for_access(response)
        return response.json()

    def search(
        self,
        q: str,
        filters: dict[str, str] | str | None = None,
        *,
        category_ids: str | None = None,
        limit: int = 50,
        offset: int = 0,
        sort: str | None = None,
    ) -> dict:
        """GET /item_summary/search. Returns the raw response JSON.

        filters may be a preformatted Browse filter string or a dict
        that is joined as key:value pairs, for example
        {"price": "[10..500]", "conditionIds": "{3000}"}.
        """
        params: dict[str, Any] = {"q": q, "limit": limit, "offset": offset}
        if filters:
            if isinstance(filters, dict):
                params["filter"] = ",".join(f"{k}:{v}" for k, v in filters.items())
            else:
                params["filter"] = filters
        if category_ids:
            params["category_ids"] = category_ids
        if sort:
            params["sort"] = sort
        return self._get("/item_summary/search", params=params)

    def get_item(self, item_id: str) -> dict:
        """GET /item/{item_id}. Returns the raw Item JSON."""
        return self._get(f"/item/{item_id}")

    def search_intake_rows(
        self,
        q: str,
        filters: dict[str, str] | str | None = None,
        *,
        observed_at: str | None = None,
        **kwargs: Any,
    ) -> list[dict]:
        """Search and map every item summary to a canonical intake row."""
        payload = self.search(q, filters, **kwargs)
        observed = observed_at or _utc_now_iso()
        return [
            map_item_to_intake_row(item, observed_at=observed)
            for item in payload.get("itemSummaries", []) or []
        ]

    def sold_events(self, *args: Any, **kwargs: Any) -> None:
        """Guard: Browse cannot produce platform-wide sold events."""
        raise NotImplementedError(SOLD_EVENTS_GUARD)


def _category_path(item: dict) -> str | None:
    """Prefer the Item categoryPath; fall back to summary category names."""
    path = item.get("categoryPath")
    if path:
        return str(path)
    categories = item.get("categories") or []
    names = [c.get("categoryName") for c in categories if c.get("categoryName")]
    return " > ".join(names) if names else None


def _category_id(item: dict) -> str | None:
    cid = item.get("categoryId")
    if cid:
        return str(cid)
    categories = item.get("categories") or []
    for c in categories:
        if c.get("categoryId"):
            return str(c["categoryId"])
    return None


def map_item_to_intake_row(
    item: dict,
    *,
    observed_at: str | None = None,
    requested_url: str | None = None,
) -> dict:
    """Map a Browse Item or item summary to a flat intake row.

    Field mapping follows the Source Mappings sheet eBay rows:

    - listing_id from itemId (official Browse identifier).
    - item_name from title.
    - asking_price/currency from price.value and price.currency.
    - category keeps the label path; the categoryId is preserved both in
      evidence_notes and in raw_json (keep both ID and label path).
    - condition_raw from condition; conditionId is kept in
      condition_details (preserve both text and ID).
    - seller struct as returned stays inside raw_json; only fields the
      authorized API returns are used (seller_id from seller.username).
    - itemLocation is normalized coarsely: country and state/province
      only. City and postal code are never copied into normalized
      columns (minimize exact location).
    - itemEndDate is lifecycle, not a sale: sold_at, sold_price and
      sold_at_precision stay None and status stays active. See
      SOLD_EVENTS_GUARD.

    The exact source payload is preserved in raw_json beside the
    normalized fields. Missing fields stay None, never guessed.
    """
    row: dict[str, Any] = {column: None for column in intake_columns()}

    row["source"] = "eBay"
    row["capture_method"] = CaptureMethod.OFFICIAL_API.value
    row["source_record_type"] = SourceRecordType.LISTING.value
    row["observed_at"] = observed_at or _utc_now_iso()

    row["listing_id"] = str(item["itemId"]) if item.get("itemId") else None
    row["item_name"] = item.get("title")
    row["description"] = item.get("shortDescription")

    price = item.get("price") or {}
    if price.get("value") is not None:
        row["asking_price"] = str(price["value"])
        row["currency"] = price.get("currency")

    row["category"] = _category_path(item)
    category_id = _category_id(item)
    if category_id:
        row["evidence_notes"] = f"categoryId={category_id}"

    row["condition_raw"] = item.get("condition")
    if item.get("conditionId") is not None:
        row["condition_details"] = f"conditionId={item['conditionId']}"

    seller = item.get("seller") or {}
    row["seller_id"] = seller.get("username")
    account_type = (seller.get("sellerAccountType") or "").upper()
    row["seller_type"] = _SELLER_ACCOUNT_TYPE_MAP.get(account_type)

    location = item.get("itemLocation") or {}
    row["country_code"] = location.get("country")
    row["region"] = location.get("stateOrProvince")
    coarse = [p for p in (location.get("stateOrProvince"), location.get("country")) if p]
    row["seller_location_text"] = ", ".join(coarse) if coarse else None

    creation = item.get("itemCreationDate")
    if creation:
        row["listed_at_raw"] = str(creation)
        row["listed_at"] = str(creation)
        row["listed_at_precision"] = "exact"

    image = (item.get("image") or {}).get("imageUrl")
    additional = [
        i.get("imageUrl") for i in (item.get("additionalImages") or []) if i.get("imageUrl")
    ]
    urls = ([image] if image else []) + additional
    row["image_urls"] = ";".join(urls) if urls else None

    row["requested_url"] = requested_url
    row["final_url"] = item.get("itemWebUrl")

    # Browse returns active supply. itemEndDate and availability fields are
    # lifecycle metadata preserved in raw_json only; they are never a sale.
    row["status"] = ListingStatus.ACTIVE.value
    row["sold_at"] = None
    row["sold_at_precision"] = None
    row["sold_price"] = None

    row["raw_json"] = json.dumps(item, ensure_ascii=False, sort_keys=True)
    return row
