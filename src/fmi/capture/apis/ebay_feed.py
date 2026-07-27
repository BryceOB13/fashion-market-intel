"""eBay Buy Feed API client (Sources sheet, "eBay Feed API" row).

The SOURCES sheet cites
https://developer.ebay.com/api-docs/buy/api-feed_beta.html as the
official route to "active fixed-price feeds", and the Source Overview
eBay row records the ingestion route as "official Browse/Feed APIs with
OAuth". fmi.capture.apis.ebay implements Browse (one query at a time,
capped at 10,000 results). This module implements the Feed route, which
is the only sanctioned way to take millions of active listings in bulk
with no human in the loop.

Documented download semantics implemented here:

- One request per feed file per marketplace:
  GET /buy/feed/v1_beta/item?category_id=...&feed_scope=...&date=YYYYMMDD
  with the X-EBAY-C-MARKETPLACE-ID header.
- The Range header is REQUIRED. The server answers 206 Partial Content
  with Content-Range: bytes <start>-<end>/<total>, so the file size is
  learned from the first response and the file is pulled in chunks.
  describe_feed() uses the documented "Range: bytes=0-0" probe to read
  the total size without downloading the body.
- Feed files are gzipped TSV. They are decompressed incrementally with
  zlib and split into lines as bytes arrive, so a multi-gigabyte file
  never lands in memory. Every public row API is a generator.

Access levels, handled honestly (see FEED_ENTITLEMENT_GUARD): the Feed
API is a limited-release route gated behind eBay Partner Network
membership plus a Buy API production grant plus the buy.item.feed OAuth
scope. When the caller lacks the entitlement, eBay answers 403 and this
client raises FeedEntitlementError naming exactly what is missing. It
never degrades to an empty result, and it never retries: a 403 is a stop
condition for the route (Collection Standard step 12).

Hard data rules enforced here:

- Feed rows are ASKS on active listings. status is always active and the
  price maps to asking_price. sold_at, sold_at_precision and sold_price
  are always None (see DELISTING_GUARD): a row present in today's
  ALL_ACTIVE feed and absent from tomorrow's is a DELISTING, never a
  sale. Platform-wide sold events come only from the restricted
  Marketplace Insights API or seller-owned data.
- ITEM_END_DATE is lifecycle metadata, preserved in raw_json only.
- The exact TSV record (every column, verbatim, including empty cells)
  is preserved in raw_json beside the normalized values. Columns whose
  internal delimiters have not been verified (ITEM_ASPECTS) are kept
  verbatim in raw_json rather than guessed into normalized fields;
  missing fields stay NULL.
- Feed timestamps are used as listed_at only when the feed supplies
  them, with precision taken from the string's own resolution. Download
  time is never used as listed_at.
"""

from __future__ import annotations

import codecs
import json
import os
import re
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from types import MappingProxyType
from typing import Any, Iterable, Iterator, Mapping, Sequence

import httpx

from fmi.capture.apis import AccessBlockedError, MissingCredentialsError, raise_for_access
from fmi.capture.apis.ebay import map_item_to_intake_row
from fmi.config import settings
from fmi.vocab.controlled_values import (
    AccessBasis,
    CaptureMethod,
    ListingStatus,
    TimestampPrecision,
)

__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "DELISTING_GUARD",
    "FEED_BASE_URL",
    "FEED_ENTITLEMENT_GUARD",
    "FEED_SCOPES",
    "FEED_TYPES",
    "MAX_CHUNK_SIZE",
    "EbayFeedClient",
    "FeedEntitlementError",
    "FeedManifest",
    "FeedRead",
    "FeedType",
    "OAUTH_SCOPE",
    "feed_row_columns",
    "iter_feed_lines",
    "iter_feed_records",
    "map_feed_row_to_intake_row",
]

FEED_BASE_URL = "https://api.ebay.com/buy/feed/v1_beta"

# The documented Range guidance: chunks of 10 MB are recommended and
# 100 MB is the documented ceiling for a single Range request.
DEFAULT_CHUNK_SIZE = 10 * 1024 * 1024
MAX_CHUNK_SIZE = 100 * 1024 * 1024

OAUTH_SCOPE = "https://api.ebay.com/oauth/api_scope/buy.item.feed"
ENV_TOKEN = "EBAY_OAUTH_TOKEN"

GZIP_MAGIC = b"\x1f\x8b"

# Multi-value TSV cells (additional image URLs) are pipe delimited.
MULTI_VALUE_DELIMITER = "|"

FEED_SCOPES = ("ALL_ACTIVE", "NEWLY_LISTED")

MISSING_TOKEN_MESSAGE = (
    f"{ENV_TOKEN} is not configured; the eBay Buy Feed API requires an application "
    f"OAuth bearer token minted with the {OAUTH_SCOPE} scope. Export {ENV_TOKEN} in "
    "the environment; credentials are never read from files or code."
)

FEED_ENTITLEMENT_GUARD = (
    "The eBay Buy Feed API is not open to every application. Unlocking it requires, "
    "all three: (1) eBay Partner Network membership approved for the target "
    "marketplace, (2) a Buy API production access grant for this application from "
    "eBay (the Feed API is a limited-release beta and the grant is per application "
    f"and per marketplace), and (3) an application access token carrying the "
    f"{OAUTH_SCOPE} scope, exported as {ENV_TOKEN}. Until all three exist, HTTP 403 "
    "on this route is a stop condition (Collection Standard step 12): record the "
    "capture run as blocked and harvest through fmi.capture.apis.ebay_bulk (Browse) "
    "instead. Do not retry, rotate identity or change user agents."
)

DELISTING_GUARD = (
    "Feed files carry ACTIVE fixed-price supply. A listing present in one feed and "
    "absent from a later feed is a DELISTING, never a sale: it may have ended, been "
    "withdrawn, gone out of stock or been relisted. Platform-wide sold events come "
    "only from the restricted Marketplace Insights API or from seller-owned data. "
    "Asks, supply and sales are separate facts (Source Mappings, eBay sold_event "
    "row); never derive sold_price or sold_at from a feed diff."
)


@dataclass(frozen=True)
class FeedType:
    """One documented feed endpoint and its date semantics."""

    name: str
    path: str
    date_param: str
    date_format: str
    date_required: bool
    supports_scope: bool
    description: str


FEED_TYPES: Mapping[str, FeedType] = MappingProxyType(
    {
        "item": FeedType(
            name="item",
            path="/item",
            date_param="date",
            date_format="%Y%m%d",
            date_required=False,
            supports_scope=True,
            description=(
                "Daily item feed. feed_scope=ALL_ACTIVE is the full active snapshot "
                "and takes no date; feed_scope=NEWLY_LISTED is a single day and "
                "requires date=YYYYMMDD."
            ),
        ),
        "item_group": FeedType(
            name="item_group",
            path="/item_group",
            date_param="date",
            date_format="%Y%m%d",
            date_required=False,
            supports_scope=True,
            description="Daily multi-variation item group feed, same date rules as item.",
        ),
        "item_snapshot": FeedType(
            name="item_snapshot",
            path="/item_snapshot",
            date_param="snapshot_date",
            date_format="%Y-%m-%dT%H:00:00.000Z",
            date_required=True,
            supports_scope=False,
            description=(
                "Hourly change snapshot. snapshot_date is an ISO 8601 UTC hour and is "
                "always required; the feed carries no scope parameter."
            ),
        ),
    }
)


# Feed TSV header names mapped onto the Browse Item field they correspond
# to, so fmi.capture.apis.ebay.map_item_to_intake_row stays the single
# mapping implementation. Several names are listed per key because the
# beta feed schema has been revised more than once; the parser is
# header-driven, so a column that is absent simply leaves the field NULL
# and an unrecognized column is still preserved verbatim in raw_json.
_COLUMN_ALIASES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "item_id": ("ITEM_ID",),
        "title": ("TITLE",),
        "short_description": ("SHORT_DESCRIPTION",),
        "item_description": ("ITEM_DESCRIPTION",),
        "price_value": ("PRICE", "PRICE_VALUE", "BUY_IT_NOW_PRICE"),
        "price_currency": (
            "PRICE_CURRENCY",
            "PRICE_CURRENCY_CODE",
            "BUY_IT_NOW_PRICE_CURRENCY",
            "CURRENCY",
        ),
        "category_id": ("CATEGORY_ID", "LEAF_CATEGORY_ID", "PRIMARY_CATEGORY_ID"),
        "category_path": ("CATEGORY_PATH", "CATEGORY_NAME_PATH"),
        "condition": ("CONDITION", "CONDITION_NAME"),
        "condition_id": ("CONDITION_ID",),
        "condition_description": ("CONDITION_DESCRIPTION",),
        "seller_username": ("SELLER_USERNAME", "SELLER_ID"),
        "seller_feedback_score": ("SELLER_FEEDBACK_SCORE",),
        "seller_feedback_percentage": ("SELLER_FEEDBACK_PERCENTAGE",),
        "country": ("ITEM_LOCATION_COUNTRY", "LOCATED_IN_COUNTRY"),
        "state_or_province": ("ITEM_LOCATION_STATE_OR_PROVINCE",),
        "image_url": ("IMAGE_URL",),
        "additional_image_urls": ("ADDITIONAL_IMAGE_URLS",),
        "item_web_url": ("ITEM_WEB_URL", "ITEM_URL", "VIEW_ITEM_URL"),
        "item_creation_date": ("ITEM_CREATION_DATE", "ITEM_START_DATE", "START_DATE"),
        "item_end_date": ("ITEM_END_DATE",),
        "brand": ("BRAND",),
        "mpn": ("MPN",),
        "epid": ("EPID",),
    }
)

_CONTENT_RANGE_RE = re.compile(
    r"bytes\s+(?P<start>\d+)-(?P<end>\d+)/(?P<total>\d+|\*)", re.IGNORECASE
)


def feed_row_columns() -> tuple[str, ...]:
    """Feed TSV columns this mapper reads, first alias per canonical key."""
    return tuple(aliases[0] for aliases in _COLUMN_ALIASES.values())


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class FeedEntitlementError(AccessBlockedError):
    """The Feed API answered 403: the caller lacks the Feed entitlement.

    Subclasses AccessBlockedError so existing stop-condition handling
    keeps working, and carries the actionable FEED_ENTITLEMENT_GUARD
    text naming the membership, grant, scope and environment variable
    that would unlock the route.
    """


def _error_summary(response: httpx.Response) -> str:
    """Compact, credential-free summary of an eBay error body."""
    try:
        payload = response.json()
    except (ValueError, UnicodeDecodeError):
        return response.text[:200]
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not errors:
        return json.dumps(payload, ensure_ascii=False)[:200]
    parts = []
    for err in errors[:3]:
        if not isinstance(err, dict):
            continue
        parts.append(
            "errorId={id} {domain}: {message}".format(
                id=err.get("errorId"),
                domain=err.get("domain") or "",
                message=err.get("longMessage") or err.get("message") or "",
            ).strip()
        )
    return "; ".join(p for p in parts if p)[:400]


def _raise_for_feed_access(response: httpx.Response) -> None:
    """Map Feed API blocking statuses to actionable typed errors.

    403 means the application is not entitled to the Feed API, which is
    the failure mode a caller with ordinary Browse credentials hits, so
    it raises FeedEntitlementError with the unlock checklist. 401 means
    the token itself is missing, expired or lacks the feed scope. Every
    other status falls through to the shared raise_for_access, which
    honors Retry-After on 429.
    """
    if response.status_code == 403:
        raise FeedEntitlementError(
            f"HTTP 403 from {response.request.url}: eBay denied access to the Buy Feed "
            f"API. {FEED_ENTITLEMENT_GUARD} eBay reported: {_error_summary(response)}"
        )
    if response.status_code == 401:
        raise AccessBlockedError(
            f"HTTP 401 from {response.request.url}: the Feed API rejected the bearer "
            f"token. {ENV_TOKEN} is missing, expired, minted for the wrong environment, "
            f"or was minted without the {OAUTH_SCOPE} scope. Mint a fresh application "
            f"token with that scope and re-export {ENV_TOKEN}. Stop condition for this "
            f"route (Collection Standard step 12). eBay reported: "
            f"{_error_summary(response)}"
        )
    raise_for_access(response)


def _parse_content_range(value: str | None) -> tuple[int, int, int | None] | None:
    """Parse "bytes 0-10485759/28034735" into (start, end, total)."""
    if not value:
        return None
    match = _CONTENT_RANGE_RE.search(value)
    if match is None:
        return None
    total_raw = match.group("total")
    total = None if total_raw == "*" else int(total_raw)
    return int(match.group("start")), int(match.group("end")), total


def _format_feed_date(value: str | date | datetime | None, feed_type: FeedType) -> str | None:
    """Format a feed date exactly as the endpoint documents it."""
    if value is None:
        return None
    if isinstance(value, str):
        # Already formatted (YYYYMMDD or an ISO hour): pass through.
        return value
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        moment = moment.astimezone(timezone.utc)
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    else:
        raise TypeError(f"Cannot interpret {value!r} as a feed date")
    return moment.strftime(feed_type.date_format)


def _resolve_feed_type(feed_type: str | FeedType) -> FeedType:
    if isinstance(feed_type, FeedType):
        return feed_type
    resolved = FEED_TYPES.get(feed_type)
    if resolved is None:
        raise ValueError(
            f"Unknown feed type {feed_type!r}; the documented Buy Feed types are "
            f"{sorted(FEED_TYPES)}."
        )
    return resolved


@dataclass
class FeedManifest:
    """Provenance for one feed file, for capture_runs.query_manifest_json.

    Records what was requested (feed type, scope, category, date,
    marketplace) and what arrived (file size in bytes, chunk count, row
    count, Last-Modified). row_count is updated as rows are yielded, so
    a partially consumed feed reports the rows actually observed rather
    than a number nobody verified.
    """

    feed_type: str
    category_id: str | None = None
    feed_scope: str | None = None
    feed_date: str | None = None
    marketplace_id: str | None = None
    requested_url: str | None = None
    chunk_size: int | None = None
    file_size_bytes: int | None = None
    bytes_downloaded: int = 0
    chunk_count: int = 0
    row_count: int = 0
    last_modified: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    complete: bool = False
    notes: list[str] = field(default_factory=list)

    def add_note(self, note: str) -> None:
        if note not in self.notes:
            self.notes.append(note)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "provider": "ebay",
            "api": "buy_feed_v1_beta",
            "capture_method": CaptureMethod.OFFICIAL_API.value,
            "access_basis": AccessBasis.OFFICIAL_API.value,
            "feed_type": self.feed_type,
            "feed_scope": self.feed_scope,
            "category_id": self.category_id,
            "feed_date": self.feed_date,
            "marketplace_id": self.marketplace_id,
            "requested_url": self.requested_url,
            "chunk_size": self.chunk_size,
            "file_size_bytes": self.file_size_bytes,
            "bytes_downloaded": self.bytes_downloaded,
            "chunk_count": self.chunk_count,
            "row_count": self.row_count,
            "last_modified": self.last_modified,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "complete": self.complete,
            "notes": list(self.notes),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_json_dict(), ensure_ascii=False, sort_keys=True)


@dataclass
class FeedRead:
    """A manifest plus the lazy row stream it describes."""

    manifest: FeedManifest
    rows: Iterator[dict]


def _decompress_stream(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Incrementally gunzip a stream of byte chunks.

    Uses zlib with the gzip window so nothing is buffered beyond one
    chunk. Concatenated gzip members are handled. A stream that does not
    start with the gzip magic bytes is passed through untouched, which
    covers a transport that already decoded Content-Encoding: gzip.
    """
    iterator = iter(chunks)
    first = next(iterator, None)
    if first is None:
        return
    if not first.startswith(GZIP_MAGIC):
        yield first
        yield from iterator
        return
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    pending: bytes | None = first
    while pending is not None:
        out = decompressor.decompress(pending)
        if out:
            yield out
        if decompressor.eof:
            leftover = decompressor.unused_data
            if leftover.startswith(GZIP_MAGIC):
                decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                pending = leftover
                continue
        pending = next(iterator, None)
    tail = decompressor.flush()
    if tail:
        yield tail


def iter_feed_lines(chunks: Iterable[bytes]) -> Iterator[str]:
    """Yield decoded text lines from gzipped chunks, one at a time.

    The incremental UTF-8 decoder keeps multi-byte characters intact
    across chunk boundaries, and only the trailing partial line is held
    in memory, so file size never bounds memory.
    """
    decoder = codecs.getincrementaldecoder("utf-8")()
    tail = ""
    for block in _decompress_stream(chunks):
        text = decoder.decode(block)
        if not text:
            continue
        parts = (tail + text).split("\n")
        tail = parts.pop()
        for part in parts:
            yield part.rstrip("\r")
    final = decoder.decode(b"", True)
    if final:
        tail += final
    if tail:
        yield tail.rstrip("\r")


def iter_feed_records(lines: Iterable[str]) -> Iterator[dict[str, str]]:
    """Yield one dict per TSV data row, keyed by the header line.

    Mapping is header driven, never positional, so a schema revision
    that adds or reorders columns cannot silently shift values into the
    wrong field. Short rows leave the missing columns as empty strings
    (the exact source value), which the mapper treats as NULL.
    """
    header: list[str] | None = None
    for line in lines:
        if not line.strip():
            continue
        if header is None:
            header = [column.strip() for column in line.split("\t")]
            continue
        values = line.split("\t")
        record = {}
        for index, column in enumerate(header):
            record[column] = values[index] if index < len(values) else ""
        if len(values) > len(header):
            record["_extra_columns"] = "\t".join(values[len(header) :])
        yield record


def _pick(record: Mapping[str, str], key: str) -> str | None:
    """First non-empty value among the aliases for a canonical key."""
    for column in _COLUMN_ALIASES[key]:
        value = record.get(column)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _browse_shape(record: Mapping[str, str]) -> dict[str, Any]:
    """Build a Browse-Item-shaped dict from one feed TSV record.

    Only fields the feed actually supplies are set, so the shared Browse
    mapper leaves everything else NULL. sellerAccountType is deliberately
    absent: the feed does not publish it, so seller_type stays NULL
    rather than being guessed.
    """
    item: dict[str, Any] = {}

    item_id = _pick(record, "item_id")
    if item_id:
        item["itemId"] = item_id
    title = _pick(record, "title")
    if title:
        item["title"] = title
    short_description = _pick(record, "short_description")
    if short_description:
        item["shortDescription"] = short_description

    price_value = _pick(record, "price_value")
    if price_value is not None:
        item["price"] = {"value": price_value, "currency": _pick(record, "price_currency")}

    category_id = _pick(record, "category_id")
    if category_id:
        item["categoryId"] = category_id
    category_path = _pick(record, "category_path")
    if category_path:
        item["categoryPath"] = category_path

    condition = _pick(record, "condition")
    if condition:
        item["condition"] = condition
    condition_id = _pick(record, "condition_id")
    if condition_id:
        item["conditionId"] = condition_id

    seller: dict[str, Any] = {}
    username = _pick(record, "seller_username")
    if username:
        seller["username"] = username
    score = _pick(record, "seller_feedback_score")
    if score:
        seller["feedbackScore"] = score
    percentage = _pick(record, "seller_feedback_percentage")
    if percentage:
        seller["feedbackPercentage"] = percentage
    if seller:
        item["seller"] = seller

    location: dict[str, Any] = {}
    country = _pick(record, "country")
    if country:
        location["country"] = country
    state = _pick(record, "state_or_province")
    if state:
        location["stateOrProvince"] = state
    if location:
        item["itemLocation"] = location

    image_url = _pick(record, "image_url")
    if image_url:
        item["image"] = {"imageUrl": image_url}
    additional = _pick(record, "additional_image_urls")
    if additional:
        item["additionalImages"] = [
            {"imageUrl": url.strip()}
            for url in additional.split(MULTI_VALUE_DELIMITER)
            if url.strip()
        ]

    web_url = _pick(record, "item_web_url")
    if web_url:
        item["itemWebUrl"] = web_url
    creation = _pick(record, "item_creation_date")
    if creation:
        item["itemCreationDate"] = creation
    end_date = _pick(record, "item_end_date")
    if end_date:
        # Lifecycle only. See DELISTING_GUARD.
        item["itemEndDate"] = end_date
    return item


def _timestamp_precision(raw: str) -> str:
    """Precision of a feed timestamp, read from its own resolution."""
    text = raw.strip()
    if len(text) == 10 and text.count("-") == 2:
        return TimestampPrecision.DATE.value
    if len(text) == 7 and text.count("-") == 1:
        return TimestampPrecision.MONTH.value
    if "T" in text or " " in text:
        return TimestampPrecision.EXACT.value
    return TimestampPrecision.UNKNOWN.value


def map_feed_row_to_intake_row(
    record: Mapping[str, str],
    *,
    observed_at: str | None = None,
    requested_url: str | None = None,
    feed_type: str | None = None,
    feed_scope: str | None = None,
    feed_date: str | None = None,
    category_id: str | None = None,
) -> dict:
    """Map one feed TSV record to the canonical intake row.

    The Browse mapper (fmi.capture.apis.ebay.map_item_to_intake_row) does
    the shared work wherever the feed columns align with Browse Item
    fields, which keeps one mapping implementation for eBay. Feed-only
    columns are then applied:

    - BRAND lands in brand_raw verbatim; the normalized brand is left to
      fmi.normalize, never inferred here.
    - MPN lands in sku_style_code and EPID in product_id, the two
      catalog identifiers the feed publishes.
    - ITEM_DESCRIPTION is HTML. When no SHORT_DESCRIPTION column exists,
      its visible text becomes description and the exact HTML stays in
      raw_json.
    - ITEM_ASPECTS is preserved verbatim in raw_json. Its internal
      delimiters are not verified, so aspects are never
      split into size_label, colors or materials: missing fields stay
      NULL rather than being guessed.
    - listed_at comes from the feed's own creation timestamp with the
      precision that string actually carries. Download time is never
      used as listed_at.
    - status stays active and sold_at, sold_at_precision and sold_price
      stay None. See DELISTING_GUARD.

    raw_json is the exact TSV record, every column verbatim, including
    empty cells and any column this mapper does not recognize.
    """
    item = _browse_shape(record)
    row = map_item_to_intake_row(item, observed_at=observed_at, requested_url=requested_url)

    brand = _pick(record, "brand")
    if brand:
        row["brand_raw"] = brand
    mpn = _pick(record, "mpn")
    if mpn:
        row["sku_style_code"] = mpn
    epid = _pick(record, "epid")
    if epid:
        row["product_id"] = epid

    if row["description"] is None:
        html = _pick(record, "item_description")
        if html:
            from fmi.capture.adapters.base import strip_tags

            text = strip_tags(html)
            row["description"] = text or None

    condition_description = _pick(record, "condition_description")
    if condition_description:
        existing = row["condition_details"]
        row["condition_details"] = (
            f"{existing}; {condition_description}" if existing else condition_description
        )

    if row["listed_at_raw"]:
        row["listed_at_precision"] = _timestamp_precision(row["listed_at_raw"])

    notes = [row["evidence_notes"]] if row["evidence_notes"] else []
    provenance = {
        "feed_type": feed_type,
        "feed_scope": feed_scope,
        "feed_date": feed_date,
        "requested_category_id": category_id,
    }
    notes.extend(f"{key}={value}" for key, value in provenance.items() if value)
    row["evidence_notes"] = "; ".join(notes) if notes else None

    # Feed files are active supply. A later absence is a delisting.
    row["status"] = ListingStatus.ACTIVE.value
    row["sold_at_raw"] = None
    row["sold_at"] = None
    row["sold_at_precision"] = None
    row["sold_price"] = None

    row["raw_json"] = json.dumps(dict(record), ensure_ascii=False, sort_keys=True)
    return row


class EbayFeedClient:
    """Chunked reader for eBay Buy Feed API files.

    The OAuth bearer token comes from settings.ebay_oauth_token
    (EBAY_OAUTH_TOKEN) unless passed explicitly, and must carry the
    buy.item.feed scope. A transport can be injected for offline tests
    (httpx.MockTransport). No credential is ever logged or persisted:
    the manifest records the request shape, never the Authorization
    header.
    """

    def __init__(
        self,
        oauth_token: str | None = None,
        *,
        base_url: str = FEED_BASE_URL,
        marketplace_id: str = "EBAY_US",
        timeout: float = 120.0,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if chunk_size <= 0 or chunk_size > MAX_CHUNK_SIZE:
            raise ValueError(
                f"chunk_size must be between 1 and {MAX_CHUNK_SIZE} bytes "
                f"(the documented Range ceiling); got {chunk_size}."
            )
        self._token = oauth_token if oauth_token is not None else settings.ebay_oauth_token
        self._base_url = base_url.rstrip("/")
        self._marketplace_id = marketplace_id
        self._timeout = timeout
        self._chunk_size = int(chunk_size)
        self._transport = transport
        self._client: httpx.Client | None = None

    @property
    def chunk_size(self) -> int:
        return self._chunk_size

    def _http(self) -> httpx.Client:
        if not self._token:
            raise MissingCredentialsError(MISSING_TOKEN_MESSAGE)
        if self._client is None:
            self._client = httpx.Client(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "X-EBAY-C-MARKETPLACE-ID": self._marketplace_id,
                    "Accept": "application/json",
                    "Accept-Encoding": "application/gzip",
                },
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> EbayFeedClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def feed_params(
        self,
        *,
        feed_type: str | FeedType = "item",
        category_id: str,
        feed_date: str | date | datetime | None = None,
        feed_scope: str = "ALL_ACTIVE",
    ) -> tuple[FeedType, dict[str, str]]:
        """Validated (feed type, query params) for one feed file request.

        Documented date rules are enforced up front with actionable
        messages: ALL_ACTIVE is the full active snapshot and takes no
        date, NEWLY_LISTED covers a single day and requires one, and the
        hourly item_snapshot feed always requires snapshot_date.
        """
        resolved = _resolve_feed_type(feed_type)
        if not category_id:
            raise ValueError(
                "category_id is required: Buy Feed files are published per "
                "marketplace and per top-level eBay category id."
            )
        params: dict[str, str] = {"category_id": str(category_id)}
        formatted = _format_feed_date(feed_date, resolved)

        if resolved.supports_scope:
            scope = feed_scope.upper() if feed_scope else ""
            if scope not in FEED_SCOPES:
                raise ValueError(
                    f"feed_scope must be one of {list(FEED_SCOPES)} for the "
                    f"{resolved.name} feed; got {feed_scope!r}."
                )
            params["feed_scope"] = scope
            if scope == "NEWLY_LISTED" and not formatted:
                raise ValueError(
                    "feed_date is required when feed_scope is NEWLY_LISTED: that feed "
                    "covers a single day and eBay publishes it as date=YYYYMMDD. Pass "
                    "feed_date=date(...) or the formatted string."
                )
            if formatted:
                params[resolved.date_param] = formatted
        else:
            if not formatted:
                raise ValueError(
                    f"feed_date is required for the {resolved.name} feed: it is keyed by "
                    f"{resolved.date_param} on an hourly boundary "
                    f"({resolved.date_format})."
                )
            params[resolved.date_param] = formatted
        return resolved, params

    def _range_get(self, path: str, params: Mapping[str, str], start: int, end: int):
        headers = {"Range": f"bytes={start}-{end}"}
        response = self._http().get(path, params=dict(params), headers=headers)
        _raise_for_feed_access(response)
        return response

    def describe_feed(
        self,
        *,
        feed_type: str | FeedType = "item",
        category_id: str,
        feed_date: str | date | datetime | None = None,
        feed_scope: str = "ALL_ACTIVE",
    ) -> FeedManifest:
        """Probe a feed file with the documented Range: bytes=0-0 request.

        eBay answers 206 with Content-Range: bytes 0-0/<total>, so the
        file size and Last-Modified are learned in one cheap call with no
        body transfer. The returned manifest has row_count 0 because
        nothing has been parsed yet.
        """
        resolved, params = self.feed_params(
            feed_type=feed_type,
            category_id=category_id,
            feed_date=feed_date,
            feed_scope=feed_scope,
        )
        manifest = FeedManifest(
            feed_type=resolved.name,
            category_id=params["category_id"],
            feed_scope=params.get("feed_scope"),
            feed_date=params.get(resolved.date_param),
            marketplace_id=self._marketplace_id,
            chunk_size=self._chunk_size,
            started_at=_utc_now_iso(),
        )
        response = self._range_get(resolved.path, params, 0, 0)
        manifest.requested_url = str(response.request.url)
        manifest.last_modified = response.headers.get("Last-Modified")
        parsed = _parse_content_range(response.headers.get("Content-Range"))
        if parsed is not None and parsed[2] is not None:
            manifest.file_size_bytes = parsed[2]
        elif response.status_code == 200:
            manifest.file_size_bytes = len(response.content)
            manifest.add_note(
                "server ignored the Range header and returned 200; file size taken "
                "from the response body length"
            )
        else:
            manifest.add_note("no Content-Range total in the response; file size unknown")
        manifest.completed_at = _utc_now_iso()
        return manifest

    def download_chunks(
        self,
        *,
        feed_type: str | FeedType = "item",
        category_id: str,
        feed_date: str | date | datetime | None = None,
        feed_scope: str = "ALL_ACTIVE",
        manifest: FeedManifest | None = None,
        max_chunks: int | None = None,
    ) -> Iterator[bytes]:
        """Yield the feed file as ordered byte chunks (generator).

        Each chunk is one documented Range request of at most chunk_size
        bytes, so peak memory is bounded by chunk_size and never by file
        size. The loop stops when Content-Range says the end of the file
        was reached, when a response comes back empty, or when a
        non-206 status shows the whole body arrived at once.
        """
        resolved, params = self.feed_params(
            feed_type=feed_type,
            category_id=category_id,
            feed_date=feed_date,
            feed_scope=feed_scope,
        )
        return self._iter_chunks(resolved, params, manifest=manifest, max_chunks=max_chunks)

    def _iter_chunks(
        self,
        resolved: FeedType,
        params: Mapping[str, str],
        *,
        manifest: FeedManifest | None = None,
        max_chunks: int | None = None,
    ) -> Iterator[bytes]:
        start = 0
        total: int | None = None
        chunks = 0
        while True:
            if max_chunks is not None and chunks >= max_chunks:
                if manifest is not None:
                    manifest.add_note(f"stopped after max_chunks={max_chunks}")
                return
            end = start + self._chunk_size - 1
            response = self._range_get(resolved.path, params, start, end)
            body = response.content
            chunks += 1
            parsed = _parse_content_range(response.headers.get("Content-Range"))
            if parsed is not None and parsed[2] is not None:
                total = parsed[2]
            elif total is None and response.status_code != 206:
                total = len(body)
            if manifest is not None:
                manifest.chunk_count = chunks
                manifest.bytes_downloaded += len(body)
                if manifest.requested_url is None:
                    manifest.requested_url = str(response.request.url)
                if manifest.last_modified is None:
                    manifest.last_modified = response.headers.get("Last-Modified")
                if total is not None:
                    manifest.file_size_bytes = total
            if body:
                yield body
            else:
                return
            start += len(body)
            if total is not None and start >= total:
                return
            if response.status_code != 206:
                # The server sent the whole body in one response.
                return
            if total is None and len(body) < self._chunk_size:
                # No Content-Range total and a short read: end of file.
                if manifest is not None:
                    manifest.add_note(
                        "no Content-Range total; end of file inferred from a short read"
                    )
                return

    def open_feed(
        self,
        *,
        feed_type: str | FeedType = "item",
        category_id: str,
        feed_date: str | date | datetime | None = None,
        feed_scope: str = "ALL_ACTIVE",
        observed_at: str | None = None,
        max_rows: int | None = None,
        max_chunks: int | None = None,
    ) -> FeedRead:
        """Validate the request and return (manifest, lazy row stream).

        Nothing is requested until the row iterator is advanced. The
        manifest is the same object the iterator updates as bytes and
        rows arrive, so a caller can persist it to
        capture_runs.query_manifest_json after consuming the feed.
        """
        resolved, params = self.feed_params(
            feed_type=feed_type,
            category_id=category_id,
            feed_date=feed_date,
            feed_scope=feed_scope,
        )
        manifest = FeedManifest(
            feed_type=resolved.name,
            category_id=params["category_id"],
            feed_scope=params.get("feed_scope"),
            feed_date=params.get(resolved.date_param),
            marketplace_id=self._marketplace_id,
            chunk_size=self._chunk_size,
        )
        rows = self._iter_intake_rows(
            resolved,
            params,
            manifest,
            observed_at=observed_at,
            max_rows=max_rows,
            max_chunks=max_chunks,
        )
        return FeedRead(manifest=manifest, rows=rows)

    def feed_file_iter(
        self,
        *,
        feed_type: str | FeedType = "item",
        category_id: str,
        feed_date: str | date | datetime | None = None,
        feed_scope: str = "ALL_ACTIVE",
        observed_at: str | None = None,
        max_rows: int | None = None,
        max_chunks: int | None = None,
        manifest: FeedManifest | None = None,
    ) -> Iterator[dict]:
        """Stream one feed file as canonical intake rows (generator).

        Request validation happens eagerly so a bad date or scope fails
        immediately; the returned object is a generator, so no HTTP
        happens and no row is built until it is advanced. Pass a
        FeedManifest to have it filled in place, or use open_feed() to
        get the manifest and the stream together.
        """
        resolved, params = self.feed_params(
            feed_type=feed_type,
            category_id=category_id,
            feed_date=feed_date,
            feed_scope=feed_scope,
        )
        target = manifest if manifest is not None else FeedManifest(feed_type=resolved.name)
        target.feed_type = resolved.name
        target.category_id = params["category_id"]
        target.feed_scope = params.get("feed_scope")
        target.feed_date = params.get(resolved.date_param)
        target.marketplace_id = self._marketplace_id
        target.chunk_size = self._chunk_size
        return self._iter_intake_rows(
            resolved,
            params,
            target,
            observed_at=observed_at,
            max_rows=max_rows,
            max_chunks=max_chunks,
        )

    def _iter_intake_rows(
        self,
        resolved: FeedType,
        params: Mapping[str, str],
        manifest: FeedManifest,
        *,
        observed_at: str | None,
        max_rows: int | None,
        max_chunks: int | None,
    ) -> Iterator[dict]:
        manifest.started_at = _utc_now_iso()
        observed = observed_at or _utc_now_iso()
        chunks = self._iter_chunks(resolved, params, manifest=manifest, max_chunks=max_chunks)
        count = 0
        for record in iter_feed_records(iter_feed_lines(chunks)):
            row = map_feed_row_to_intake_row(
                record,
                observed_at=observed,
                requested_url=manifest.requested_url,
                feed_type=manifest.feed_type,
                feed_scope=manifest.feed_scope,
                feed_date=manifest.feed_date,
                category_id=manifest.category_id,
            )
            count += 1
            manifest.row_count = count
            yield row
            if max_rows is not None and count >= max_rows:
                manifest.add_note(f"stopped after max_rows={max_rows}")
                manifest.completed_at = _utc_now_iso()
                return
        manifest.complete = max_chunks is None
        manifest.completed_at = _utc_now_iso()

    def feed_rows(self, **kwargs: Any) -> list[dict]:
        """Eager list of intake rows. Only for small feeds and tests."""
        return list(self.feed_file_iter(**kwargs))

    def sold_events(self, *args: Any, **kwargs: Any) -> None:
        """Guard: feed files and feed diffs cannot produce sold events."""
        raise NotImplementedError(DELISTING_GUARD)


def feed_scopes_for(feed_type: str | FeedType) -> Sequence[str]:
    """Documented scopes for a feed type, empty when it takes none."""
    resolved = _resolve_feed_type(feed_type)
    return FEED_SCOPES if resolved.supports_scope else ()


def token_from_env() -> str:
    """Read EBAY_OAUTH_TOKEN or raise the actionable missing-credential error."""
    token = os.environ.get(ENV_TOKEN)
    if not token:
        raise MissingCredentialsError(MISSING_TOKEN_MESSAGE)
    return token
