"""Tests for the eBay Buy Feed API client (Sources sheet, eBay Feed API row).

Every request goes through httpx.MockTransport; nothing touches the
network. Coverage:

- the feed-file request shape (path, category, scope, date, marketplace
  header) and the documented Range: bytes=0-0 size probe mapped onto a
  manifest;
- RANGE chunked download reassembling a multi-chunk gzipped file byte
  for byte;
- gzipped TSV stream-parsing to intake rows, proving the row API is a
  generator that pulls one chunk at a time instead of materializing the
  file;
- the entitlement failure producing an actionable message naming the
  membership, the grant, the OAuth scope and the environment variable;
- the hard rules: feed rows are active asks, a feed diff is never a sale,
  and unverified aspect blobs stay in raw_json instead of being guessed.
"""

from __future__ import annotations

import gzip
import io
import json
import types
from datetime import date, datetime, timezone
from itertools import islice

import httpx
import pytest

from fmi.capture.apis import AccessBlockedError, ApiError, MissingCredentialsError, RateLimitedError
from fmi.capture.apis.ebay_feed import (
    DELISTING_GUARD,
    ENV_TOKEN,
    FEED_ENTITLEMENT_GUARD,
    MAX_CHUNK_SIZE,
    OAUTH_SCOPE,
    EbayFeedClient,
    FeedEntitlementError,
    FeedManifest,
    iter_feed_lines,
    iter_feed_records,
    map_feed_row_to_intake_row,
)
from fmi.spec import intake_columns

HEADER = [
    "ITEM_ID",
    "TITLE",
    "PRICE",
    "PRICE_CURRENCY",
    "CATEGORY_ID",
    "CATEGORY_PATH",
    "CONDITION",
    "CONDITION_ID",
    "CONDITION_DESCRIPTION",
    "SELLER_USERNAME",
    "SELLER_FEEDBACK_SCORE",
    "ITEM_LOCATION_COUNTRY",
    "ITEM_LOCATION_STATE_OR_PROVINCE",
    "IMAGE_URL",
    "ADDITIONAL_IMAGE_URLS",
    "ITEM_WEB_URL",
    "ITEM_CREATION_DATE",
    "ITEM_END_DATE",
    "BRAND",
    "MPN",
    "EPID",
    "ITEM_ASPECTS",
    "ITEM_DESCRIPTION",
]

ROW_ONE = [
    "v1|110586772948|0",
    "Raf Simons Riot Riot Riot Bomber AW01",
    "3500.00",
    "USD",
    "57988",
    "Clothing, Shoes & Accessories|Men|Men's Clothing",
    "Pre-owned",
    "3000",
    "Small repair at the cuff",
    "archive_dealer",
    "812",
    "US",
    "Oregon",
    "https://i.ebayimg.com/00/main.jpg",
    "https://i.ebayimg.com/00/alt1.jpg|https://i.ebayimg.com/00/alt2.jpg",
    "https://www.ebay.com/itm/110586772948",
    "2026-07-01T10:00:00.000Z",
    "2026-08-01T00:00:00.000Z",
    "Raf Simons",
    "RS-AW01-BOMBER",
    "240009876",
    "Size=M;;Colour=Black",
    "<p>Archive bomber, <b>replica patch</b> removed.</p>",
]

ROW_TWO = [
    "v1|22|0",
    "Mystery jacket",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
    "",
]


def _tsv(rows: list[list[str]], header: list[str] | None = None) -> bytes:
    lines = ["\t".join(header or HEADER)]
    lines.extend("\t".join(row) for row in rows)
    return ("\n".join(lines) + "\n").encode("utf-8")


def _gzipped(payload: bytes) -> bytes:
    buffer = io.BytesIO()
    # mtime pinned so the fixture bytes are deterministic.
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as handle:
        handle.write(payload)
    return buffer.getvalue()


FEED_BYTES = _gzipped(_tsv([ROW_ONE, ROW_TWO]))


class RangeServer:
    """MockTransport handler serving one file with documented Range semantics."""

    def __init__(self, payload: bytes, *, last_modified: str = "Mon, 20 Jul 2026 07:00:00 GMT"):
        self.payload = payload
        self.last_modified = last_modified
        self.requests: list[httpx.Request] = []

    @property
    def ranges(self) -> list[tuple[int, int]]:
        parsed = []
        for request in self.requests:
            raw = request.headers["Range"].split("=", 1)[1]
            start, end = raw.split("-")
            parsed.append((int(start), int(end)))
        return parsed

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raw = request.headers["Range"].split("=", 1)[1]
        start_text, end_text = raw.split("-")
        start = int(start_text)
        end = min(int(end_text), len(self.payload) - 1)
        body = self.payload[start : end + 1]
        return httpx.Response(
            206,
            content=body,
            headers={
                "Content-Range": f"bytes {start}-{end}/{len(self.payload)}",
                "Content-Type": "application/gzip",
                "Last-Modified": self.last_modified,
            },
        )


def _client(handler, **kwargs) -> EbayFeedClient:
    return EbayFeedClient("test-token", transport=httpx.MockTransport(handler), **kwargs)


# ---------------------------------------------------------------- request shape


def test_feed_params_item_all_active_takes_no_date():
    client = _client(lambda request: httpx.Response(206))
    feed_type, params = client.feed_params(category_id="11450", feed_scope="ALL_ACTIVE")
    assert feed_type.path == "/item"
    assert params == {"category_id": "11450", "feed_scope": "ALL_ACTIVE"}


def test_feed_params_newly_listed_requires_and_formats_the_date():
    client = _client(lambda request: httpx.Response(206))
    _, params = client.feed_params(
        category_id="11450", feed_scope="NEWLY_LISTED", feed_date=date(2026, 7, 20)
    )
    assert params == {
        "category_id": "11450",
        "feed_scope": "NEWLY_LISTED",
        "date": "20260720",
    }
    with pytest.raises(ValueError, match="feed_date is required when feed_scope is NEWLY_LISTED"):
        client.feed_params(category_id="11450", feed_scope="NEWLY_LISTED")


def test_feed_params_snapshot_uses_hourly_snapshot_date():
    client = _client(lambda request: httpx.Response(206))
    feed_type, params = client.feed_params(
        feed_type="item_snapshot",
        category_id="11450",
        feed_date=datetime(2026, 7, 20, 13, 42, tzinfo=timezone.utc),
    )
    assert feed_type.path == "/item_snapshot"
    assert params["snapshot_date"] == "2026-07-20T13:00:00.000Z"
    assert "feed_scope" not in params
    with pytest.raises(ValueError, match="feed_date is required for the item_snapshot feed"):
        client.feed_params(feed_type="item_snapshot", category_id="11450")


def test_unknown_feed_type_and_missing_category_are_actionable():
    client = _client(lambda request: httpx.Response(206))
    with pytest.raises(ValueError, match="Unknown feed type"):
        client.feed_params(feed_type="sold_items", category_id="11450")
    with pytest.raises(ValueError, match="category_id is required"):
        client.feed_params(category_id="")
    with pytest.raises(ValueError, match="feed_scope must be one of"):
        client.feed_params(category_id="11450", feed_scope="EVERYTHING")


def test_chunk_size_bounded_by_documented_range_ceiling():
    with pytest.raises(ValueError, match="documented Range ceiling"):
        EbayFeedClient("t", chunk_size=MAX_CHUNK_SIZE + 1)
    with pytest.raises(ValueError, match="documented Range ceiling"):
        EbayFeedClient("t", chunk_size=0)


# ------------------------------------------------------------- manifest request


def test_describe_feed_probes_with_range_zero_and_maps_the_response():
    server = RangeServer(FEED_BYTES)
    client = _client(server)
    manifest = client.describe_feed(
        category_id="11450", feed_scope="NEWLY_LISTED", feed_date="20260720"
    )

    request = server.requests[0]
    assert request.headers["Range"] == "bytes=0-0"
    assert request.headers["Authorization"] == "Bearer test-token"
    assert request.headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
    assert request.url.path.endswith("/item")
    assert dict(request.url.params) == {
        "category_id": "11450",
        "feed_scope": "NEWLY_LISTED",
        "date": "20260720",
    }

    assert manifest.feed_type == "item"
    assert manifest.category_id == "11450"
    assert manifest.feed_scope == "NEWLY_LISTED"
    assert manifest.feed_date == "20260720"
    assert manifest.marketplace_id == "EBAY_US"
    assert manifest.file_size_bytes == len(FEED_BYTES)
    assert manifest.last_modified == "Mon, 20 Jul 2026 07:00:00 GMT"
    assert manifest.row_count == 0


def test_manifest_json_carries_feed_provenance_and_no_credentials():
    server = RangeServer(FEED_BYTES)
    client = _client(server, chunk_size=64)
    manifest = FeedManifest(feed_type="item")
    rows = list(
        client.feed_file_iter(
            category_id="11450",
            feed_scope="NEWLY_LISTED",
            feed_date="20260720",
            manifest=manifest,
            observed_at="2026-07-26T12:00:00+00:00",
        )
    )
    payload = manifest.to_json_dict()
    assert payload["api"] == "buy_feed_v1_beta"
    assert payload["capture_method"] == "official_api"
    assert payload["access_basis"] == "official_api"
    assert payload["feed_type"] == "item"
    assert payload["feed_scope"] == "NEWLY_LISTED"
    assert payload["category_id"] == "11450"
    assert payload["feed_date"] == "20260720"
    assert payload["file_size_bytes"] == len(FEED_BYTES)
    assert payload["row_count"] == len(rows) == 2
    assert payload["chunk_count"] >= 2
    assert payload["complete"] is True
    assert "test-token" not in manifest.to_json()
    assert "Authorization" not in manifest.to_json()


# ------------------------------------------------------------- chunked download


def test_range_download_reassembles_the_file_exactly():
    server = RangeServer(FEED_BYTES)
    client = _client(server, chunk_size=32)
    manifest = FeedManifest(feed_type="item")
    chunks = list(
        client.download_chunks(category_id="11450", feed_scope="ALL_ACTIVE", manifest=manifest)
    )

    assert len(chunks) > 1, "fixture must span several chunks"
    assert b"".join(chunks) == FEED_BYTES
    assert all(len(chunk) <= 32 for chunk in chunks)
    expected_starts = list(range(0, len(FEED_BYTES), 32))
    assert [start for start, _ in server.ranges] == expected_starts
    assert [end - start + 1 for start, end in server.ranges] == [32] * len(expected_starts)
    assert manifest.bytes_downloaded == len(FEED_BYTES)
    assert manifest.file_size_bytes == len(FEED_BYTES)
    assert manifest.chunk_count == len(chunks)


def test_download_chunks_is_a_generator_and_defers_every_request():
    server = RangeServer(FEED_BYTES)
    client = _client(server, chunk_size=32)
    chunks = client.download_chunks(category_id="11450")
    assert isinstance(chunks, types.GeneratorType)
    assert server.requests == []
    next(chunks)
    assert len(server.requests) == 1


def test_whole_file_in_one_200_response_is_handled():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Range"] == "bytes=0-1023"
        return httpx.Response(200, content=FEED_BYTES)

    client = _client(handler, chunk_size=1024)
    rows = list(client.feed_file_iter(category_id="11450"))
    assert len(rows) == 2


def test_plain_uncompressed_body_is_parsed_too():
    # A transport that already decoded Content-Encoding: gzip hands over
    # plain TSV; the reader must not choke on the missing gzip header.
    payload = _tsv([ROW_ONE])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)

    rows = list(_client(handler).feed_file_iter(category_id="11450"))
    assert rows[0]["listing_id"] == "v1|110586772948|0"


# ------------------------------------------------------- streaming, not loading


def _big_feed(row_count: int) -> bytes:
    rows = []
    for index in range(row_count):
        row = list(ROW_ONE)
        row[0] = f"v1|{index}|0"
        row[1] = f"Listing number {index}"
        rows.append(row)
    return _gzipped(_tsv(rows))


def test_feed_file_iter_is_a_generator_that_pulls_one_chunk_at_a_time():
    payload = _big_feed(20_000)
    server = RangeServer(payload)
    chunk_size = 8192
    client = _client(server, chunk_size=chunk_size)

    rows = client.feed_file_iter(category_id="11450")
    assert isinstance(rows, types.GeneratorType)
    # Nothing is requested until the generator is advanced.
    assert server.requests == []

    first_three = list(islice(rows, 3))
    assert [row["listing_id"] for row in first_three] == ["v1|0|0", "v1|1|0", "v1|2|0"]
    # A 20k-row file compresses to many chunks; only the first was fetched,
    # so the file was never materialized to reach row three.
    assert len(payload) > chunk_size * 3
    assert len(server.requests) == 1
    # Peak bytes in flight are bounded by chunk_size, never by file size.
    assert all(end - start + 1 <= chunk_size for start, end in server.ranges)

    rest = sum(1 for _ in rows)
    assert 3 + rest == 20_000
    assert len(server.requests) > 3


def test_row_count_grows_incrementally_during_iteration():
    server = RangeServer(_big_feed(500))
    client = _client(server, chunk_size=4096)
    read = client.open_feed(category_id="11450")
    assert read.manifest.row_count == 0
    next(read.rows)
    assert read.manifest.row_count == 1
    next(read.rows)
    assert read.manifest.row_count == 2
    assert read.manifest.complete is False
    assert sum(1 for _ in read.rows) == 498
    assert read.manifest.row_count == 500
    assert read.manifest.complete is True


def test_max_rows_stops_the_stream_early():
    server = RangeServer(_big_feed(1_000))
    client = _client(server, chunk_size=4096)
    manifest = FeedManifest(feed_type="item")
    rows = list(client.feed_file_iter(category_id="11450", max_rows=5, manifest=manifest))
    assert len(rows) == 5
    assert manifest.row_count == 5
    assert manifest.complete is False
    assert any("max_rows=5" in note for note in manifest.notes)


def test_line_and_record_iterators_handle_split_multibyte_and_short_rows():
    payload = _gzipped("A\tB\nvaleur é\t2\nonly-one-cell\n".encode("utf-8"))
    chunks = [payload[i : i + 3] for i in range(0, len(payload), 3)]
    records = list(iter_feed_records(iter_feed_lines(chunks)))
    assert records == [
        {"A": "valeur é", "B": "2"},
        {"A": "only-one-cell", "B": ""},
    ]


def test_crlf_and_blank_lines_are_tolerated():
    payload = _gzipped(b"A\tB\r\n1\t2\r\n\r\n")
    assert list(iter_feed_records(iter_feed_lines([payload]))) == [{"A": "1", "B": "2"}]


# ------------------------------------------------------------------ entitlement


ACCESS_DENIED_BODY = {
    "errors": [
        {
            "errorId": 1100,
            "domain": "ACCESS",
            "category": "REQUEST",
            "message": "Access denied",
            "longMessage": "Insufficient permissions to fulfill the request.",
        }
    ]
}


def test_missing_entitlement_raises_an_actionable_error():
    client = _client(lambda request: httpx.Response(403, json=ACCESS_DENIED_BODY))
    with pytest.raises(FeedEntitlementError) as excinfo:
        next(client.feed_file_iter(category_id="11450"))
    message = str(excinfo.value)
    # Names exactly what is needed, in order, and where to put it.
    assert "eBay Partner Network" in message
    assert "Buy API production access grant" in message
    assert OAUTH_SCOPE in message
    assert ENV_TOKEN in message
    assert "stop condition" in message
    assert "ebay_bulk" in message
    assert "errorId=1100" in message
    assert FEED_ENTITLEMENT_GUARD in message


def test_entitlement_error_is_a_stop_condition_subclass():
    assert issubclass(FeedEntitlementError, AccessBlockedError)
    assert issubclass(FeedEntitlementError, ApiError)


def test_entitlement_error_is_raised_not_swallowed_into_empty_rows():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(403, json=ACCESS_DENIED_BODY)

    client = _client(handler)
    with pytest.raises(FeedEntitlementError):
        list(client.feed_file_iter(category_id="11450"))
    # A 403 is a stop condition: exactly one attempt, no retry.
    assert calls["n"] == 1


def test_401_names_the_token_variable_and_the_scope():
    client = _client(lambda request: httpx.Response(401, json={"errors": []}))
    with pytest.raises(AccessBlockedError) as excinfo:
        client.describe_feed(category_id="11450")
    message = str(excinfo.value)
    assert ENV_TOKEN in message
    assert OAUTH_SCOPE in message
    assert not isinstance(excinfo.value, FeedEntitlementError)


def test_429_still_honors_retry_after():
    client = _client(lambda request: httpx.Response(429, headers={"Retry-After": "30"}))
    with pytest.raises(RateLimitedError) as excinfo:
        client.describe_feed(category_id="11450")
    assert excinfo.value.retry_after == 30.0


def test_missing_token_raises_missing_credentials_naming_the_variable(monkeypatch):
    monkeypatch.delenv(ENV_TOKEN, raising=False)
    client = EbayFeedClient(transport=httpx.MockTransport(lambda r: httpx.Response(206)))
    with pytest.raises(MissingCredentialsError) as excinfo:
        next(client.feed_file_iter(category_id="11450"))
    message = str(excinfo.value)
    assert ENV_TOKEN in message
    assert OAUTH_SCOPE in message


def test_token_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv(ENV_TOKEN, "env-token")
    server = RangeServer(FEED_BYTES)
    client = EbayFeedClient(transport=httpx.MockTransport(server))
    list(client.feed_file_iter(category_id="11450"))
    assert server.requests[0].headers["Authorization"] == "Bearer env-token"


# ----------------------------------------------------------------- row mapping


def _first_row() -> dict:
    server = RangeServer(FEED_BYTES)
    client = _client(server, chunk_size=64)
    return next(
        client.feed_file_iter(
            category_id="11450",
            feed_scope="NEWLY_LISTED",
            feed_date="20260720",
            observed_at="2026-07-26T12:00:00+00:00",
        )
    )


def test_feed_rows_map_through_the_shared_browse_mapping():
    row = _first_row()
    assert set(row) == set(intake_columns())
    assert row["source"] == "eBay"
    assert row["capture_method"] == "official_api"
    assert row["source_record_type"] == "listing"
    assert row["observed_at"] == "2026-07-26T12:00:00+00:00"
    assert row["listing_id"] == "v1|110586772948|0"
    assert row["item_name"] == "Raf Simons Riot Riot Riot Bomber AW01"
    assert row["asking_price"] == "3500.00"
    assert row["currency"] == "USD"
    assert row["category"] == "Clothing, Shoes & Accessories|Men|Men's Clothing"
    assert row["condition_raw"] == "Pre-owned"
    assert row["condition_details"] == "conditionId=3000; Small repair at the cuff"
    assert row["seller_id"] == "archive_dealer"
    assert row["final_url"] == "https://www.ebay.com/itm/110586772948"
    assert row["image_urls"] == (
        "https://i.ebayimg.com/00/main.jpg;"
        "https://i.ebayimg.com/00/alt1.jpg;"
        "https://i.ebayimg.com/00/alt2.jpg"
    )


def test_feed_only_columns_land_in_their_canonical_fields():
    row = _first_row()
    assert row["brand_raw"] == "Raf Simons"
    # Normalized brand is the normalize layer's job, never inferred here.
    assert row["brand"] is None
    assert row["sku_style_code"] == "RS-AW01-BOMBER"
    assert row["product_id"] == "240009876"
    assert row["description"] == "Archive bomber, replica patch removed."


def test_location_is_coarse_and_seller_type_is_never_guessed():
    row = _first_row()
    assert row["country_code"] == "US"
    assert row["region"] == "Oregon"
    assert row["seller_location_text"] == "Oregon, US"
    # The feed publishes no seller account type, so it stays NULL.
    assert row["seller_type"] is None


def test_listed_at_precision_follows_the_source_resolution():
    row = _first_row()
    assert row["listed_at_raw"] == "2026-07-01T10:00:00.000Z"
    assert row["listed_at_precision"] == "exact"

    day_only = dict(zip(HEADER, ROW_ONE))
    day_only["ITEM_CREATION_DATE"] = "2026-07-01"
    mapped = map_feed_row_to_intake_row(day_only)
    assert mapped["listed_at_raw"] == "2026-07-01"
    assert mapped["listed_at_precision"] == "date"

    undated = dict(zip(HEADER, ROW_ONE))
    undated["ITEM_CREATION_DATE"] = ""
    absent = map_feed_row_to_intake_row(undated)
    assert absent["listed_at"] is None
    assert absent["listed_at_precision"] is None


def test_feed_row_is_an_active_ask_never_a_sale():
    row = _first_row()
    assert row["status"] == "active"
    assert row["sold_at"] is None
    assert row["sold_at_raw"] is None
    assert row["sold_at_precision"] is None
    assert row["sold_price"] is None
    # ITEM_END_DATE is lifecycle metadata, preserved in raw_json only.
    assert json.loads(row["raw_json"])["ITEM_END_DATE"] == "2026-08-01T00:00:00.000Z"
    for column, value in row.items():
        if column == "raw_json":
            continue
        assert "2026-08-01" not in str(value), column


def test_sold_events_guard_refuses_feed_diffs():
    client = _client(lambda request: httpx.Response(206))
    with pytest.raises(NotImplementedError) as excinfo:
        client.sold_events()
    assert str(excinfo.value) == DELISTING_GUARD
    assert "DELISTING" in str(excinfo.value)


def test_raw_json_preserves_every_column_verbatim_including_unmapped_aspects():
    row = _first_row()
    raw = json.loads(row["raw_json"])
    assert raw == dict(zip(HEADER, ROW_ONE))
    # ITEM_ASPECTS delimiters are unverified, so nothing is
    # guessed into size_label, colors or materials.
    assert raw["ITEM_ASPECTS"] == "Size=M;;Colour=Black"
    assert row["size_label"] is None
    assert row["size_system"] is None
    assert row["colors"] is None
    assert row["materials"] is None
    # The exact source HTML survives beside the normalized description.
    assert raw["ITEM_DESCRIPTION"] == "<p>Archive bomber, <b>replica patch</b> removed.</p>"


def test_empty_cells_stay_null_and_never_get_guessed():
    server = RangeServer(FEED_BYTES)
    client = _client(server, chunk_size=64)
    rows = list(client.feed_file_iter(category_id="11450"))
    sparse = rows[1]
    assert sparse["listing_id"] == "v1|22|0"
    assert sparse["item_name"] == "Mystery jacket"
    for column in (
        "asking_price",
        "currency",
        "category",
        "condition_raw",
        "condition_details",
        "seller_id",
        "brand_raw",
        "sku_style_code",
        "product_id",
        "listed_at",
        "listed_at_precision",
        "image_urls",
        "description",
    ):
        assert sparse[column] is None, column
    assert json.loads(sparse["raw_json"])["PRICE"] == ""


def test_evidence_notes_record_the_feed_provenance():
    row = _first_row()
    notes = row["evidence_notes"]
    assert "categoryId=57988" in notes
    assert "feed_type=item" in notes
    assert "feed_scope=NEWLY_LISTED" in notes
    assert "feed_date=20260720" in notes
    assert "requested_category_id=11450" in notes


def test_header_driven_mapping_survives_reordered_columns():
    reordered = list(reversed(HEADER))
    values = {column: value for column, value in zip(HEADER, ROW_ONE)}
    payload = _gzipped(_tsv([[values[column] for column in reordered]], header=reordered))
    rows = list(_client(RangeServer(payload)).feed_file_iter(category_id="11450"))
    assert rows[0]["listing_id"] == "v1|110586772948|0"
    assert rows[0]["asking_price"] == "3500.00"
    assert rows[0]["brand_raw"] == "Raf Simons"


def test_unknown_columns_are_preserved_without_breaking_the_mapping():
    header = HEADER + ["SOME_NEW_COLUMN"]
    payload = _gzipped(_tsv([ROW_ONE + ["surprise"]], header=header))
    rows = list(_client(RangeServer(payload)).feed_file_iter(category_id="11450"))
    assert json.loads(rows[0]["raw_json"])["SOME_NEW_COLUMN"] == "surprise"
    assert rows[0]["item_name"] == "Raf Simons Riot Riot Riot Bomber AW01"
