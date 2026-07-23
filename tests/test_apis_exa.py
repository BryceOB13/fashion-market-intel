"""Tests for the Exa client (Source Mappings Exa rows; LLM + Exa sheet).

All HTTP goes through httpx.MockTransport; nothing touches the network.
Covers the cultural_documents intake mapping, the QueryManifest
persistence shape (query, filters, request_id, cost) and build_mode_query
for all six research modes from spec/llm_exa.json, including the
contemporaneous window versus current window behavior and the as-of
clamp that prevents lookahead.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from fmi.capture.apis import MissingCredentialsError
from fmi.capture.apis.exa import (
    ExaClient,
    build_mode_query,
    contemporaneous_window,
    map_result_to_cultural_document,
    recent_window,
)

SEARCH_RESPONSE = {
    "requestId": "req-123",
    "resolvedSearchType": "neural",
    "results": [
        {
            "id": "exa-doc-1",
            "url": "https://example.com/riot-review",
            "title": "Raf Simons AW01 review",
            "author": "A Critic",
            "publishedDate": "2001-10-05T00:00:00.000Z",
            "text": "Original review text.",
            "highlights": ["riot riot riot"],
        }
    ],
    "costDollars": {"total": 0.005, "search": {"neural": 0.005}},
}

CONTENTS_RESPONSE = {
    "requestId": "req-456",
    "results": [{"url": "https://example.com/a", "text": "body"}],
    "costDollars": {"total": 0.001},
}


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def _iso_z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _client(handler) -> ExaClient:
    return ExaClient("test-key", transport=httpx.MockTransport(handler))


# Client and manifest ---------------------------------------------------


def test_search_payload_and_manifest_shape():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content)
        captured["request"] = request
        return httpx.Response(200, json=SEARCH_RESPONSE)

    result = _client(handler).search(
        "raf simons riot review",
        include_domains=["vogue.com"],
        start_published_date="2001-09-03T00:00:00.000Z",
        end_published_date="2002-04-01T00:00:00.000Z",
        num_results=5,
        text=True,
    )

    payload = captured["payload"]
    assert captured["request"].headers["x-api-key"] == "test-key"
    assert captured["request"].url.path == "/search"
    assert payload["query"] == "raf simons riot review"
    assert payload["numResults"] == 5
    assert payload["includeDomains"] == ["vogue.com"]
    assert payload["startPublishedDate"] == "2001-09-03T00:00:00.000Z"
    assert payload["endPublishedDate"] == "2002-04-01T00:00:00.000Z"
    assert payload["contents"] == {"text": True}

    assert result.results == SEARCH_RESPONSE["results"]
    manifest = result.manifest
    assert manifest.query == "raf simons riot review"
    assert manifest.request_id == "req-123"
    assert manifest.search_type == "neural"
    assert manifest.cost_total == 0.005
    assert manifest.cost_breakdown == SEARCH_RESPONSE["costDollars"]
    assert manifest.endpoint == "/search"
    # Filters persist everything but the query text itself.
    assert "query" not in manifest.filters
    assert manifest.filters["includeDomains"] == ["vogue.com"]
    assert manifest.filters["startPublishedDate"] == "2001-09-03T00:00:00.000Z"


def test_manifest_json_is_persistable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=SEARCH_RESPONSE)

    manifest = _client(handler).search("q").manifest
    doc = json.loads(manifest.to_json())
    assert doc == manifest.to_json_dict()
    assert doc["provider"] == "exa"
    for key in ("query", "filters", "request_id", "cost_total", "created_at"):
        assert key in doc


def test_get_contents_dedupes_urls_preserving_order():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content)
        captured["request"] = request
        return httpx.Response(200, json=CONTENTS_RESPONSE)

    result = _client(handler).get_contents(
        ["https://a.example", "https://b.example", "https://a.example"]
    )
    assert captured["request"].url.path == "/contents"
    assert captured["payload"]["urls"] == ["https://a.example", "https://b.example"]
    assert captured["payload"]["text"] is True
    manifest = result.manifest
    assert manifest.endpoint == "/contents"
    assert manifest.request_id == "req-456"
    assert manifest.cost_total == 0.001
    assert manifest.filters["urls"] == ["https://a.example", "https://b.example"]


def test_missing_api_key_raises(monkeypatch):
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    client = ExaClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(MissingCredentialsError, match="EXA_API_KEY"):
        client.search("q")


# Cultural document mapping ---------------------------------------------


def test_map_result_to_cultural_document():
    doc = map_result_to_cultural_document(
        SEARCH_RESPONSE["results"][0], retrieved_at="2026-07-20T12:00:00+00:00"
    )
    assert doc["source"] == "Exa"
    assert doc["url"] == "https://example.com/riot-review"
    assert doc["title"] == "Raf Simons AW01 review"
    assert doc["author"] == "A Critic"
    assert doc["published_at"] == "2001-10-05T00:00:00.000Z"
    assert doc["text"] == "Original review text."
    assert doc["highlights"] == ["riot riot riot"]
    assert doc["retrieved_at"] == "2026-07-20T12:00:00+00:00"
    assert json.loads(doc["raw_json"]) == SEARCH_RESPONSE["results"][0]


def test_map_result_missing_fields_stay_none():
    doc = map_result_to_cultural_document({"id": "exa-doc-2"})
    assert doc["url"] == "exa-doc-2"
    for key in ("title", "author", "published_at", "text", "highlights"):
        assert doc[key] is None


# Date windows -----------------------------------------------------------


def test_contemporaneous_window_brackets_event_date():
    start, end = contemporaneous_window("2001-10-03")
    assert start == _iso_z(_utc(2001, 10, 3) - timedelta(days=30))
    assert end == _iso_z(_utc(2001, 10, 3) + timedelta(days=180))


def test_recent_window_ends_at_as_of():
    start, end = recent_window("2026-01-31T10:00:00+00:00", days=365)
    assert end == _iso_z(_utc(2026, 1, 31, 10, 0, 0))
    assert start == _iso_z(_utc(2026, 1, 31, 10, 0, 0) - timedelta(days=365))


# build_mode_query: the six research modes -------------------------------

MODE_PARAMS = {
    "Contemporaneous collection language": {
        "brand": "Raf Simons",
        "collection_label": "Riot Riot Riot",
    },
    "Later resurgence": {"entity_or_term": "riot bomber"},
    "Named influence": {
        "designer_or_collection": "Raf Simons",
        "person_era_subculture_work": "Richey Edwards",
    },
    "Reception change": {"collection_or_item": "Riot Riot Riot"},
    "Commercial translation": {"collection_term": "riot bomber"},
    "Source verification": {
        "exact_phrase": "teenage riot",
        "brand_or_collection": "Raf Simons",
    },
}

MODE_KWARGS = {
    "Contemporaneous collection language": {"event_date": "2001-10-03"},
    "Reception change": {"phase": "original", "event_date": "2001-10-03"},
}


@pytest.mark.parametrize("mode_name", sorted(MODE_PARAMS))
def test_every_mode_builds_its_query_pattern(mode_name):
    query = build_mode_query(
        mode_name, **MODE_KWARGS.get(mode_name, {}), **MODE_PARAMS[mode_name]
    )
    assert query.mode == mode_name
    for value in MODE_PARAMS[mode_name].values():
        assert value in query.query


def test_contemporaneous_mode_uses_event_window():
    query = build_mode_query(
        "Contemporaneous collection language",
        event_date="2001-10-03",
        brand="Raf Simons",
        collection_label="Riot Riot Riot",
    )
    assert query.query == "Raf Simons Riot Riot Riot review inspiration materials silhouette"
    expected_start, expected_end = contemporaneous_window("2001-10-03")
    assert query.start_published_date == expected_start
    assert query.end_published_date == expected_end


def test_contemporaneous_mode_requires_event_date():
    with pytest.raises(ValueError, match="event_date"):
        build_mode_query(
            "Contemporaneous collection language",
            brand="Raf Simons",
            collection_label="Riot Riot Riot",
        )


def test_later_resurgence_uses_current_window_ending_at_as_of():
    query = build_mode_query(
        "Later resurgence",
        as_of="2026-01-31T00:00:00+00:00",
        recent_days=90,
        entity_or_term="riot bomber",
    )
    expected_start, expected_end = recent_window("2026-01-31T00:00:00+00:00", days=90)
    assert query.start_published_date == expected_start
    assert query.end_published_date == expected_end


def test_later_resurgence_defaults_to_now():
    query = build_mode_query("Later resurgence", entity_or_term="riot bomber")
    end = datetime.fromisoformat(query.end_published_date.replace("Z", "+00:00"))
    assert abs((datetime.now(timezone.utc) - end).total_seconds()) < 300


def test_reception_change_splits_phases():
    original = build_mode_query(
        "Reception change",
        phase="original",
        event_date="2001-10-03",
        collection_or_item="Riot Riot Riot",
    )
    assert original.start_published_date == contemporaneous_window("2001-10-03")[0]

    retro = build_mode_query(
        "Reception change",
        phase="retrospective",
        as_of="2026-01-31T00:00:00+00:00",
        collection_or_item="Riot Riot Riot",
    )
    assert retro.end_published_date == recent_window("2026-01-31T00:00:00+00:00")[1]

    with pytest.raises(ValueError, match="phase"):
        build_mode_query("Reception change", collection_or_item="Riot Riot Riot")
    with pytest.raises(ValueError, match="phase"):
        build_mode_query(
            "Reception change", phase="sideways", collection_or_item="Riot Riot Riot"
        )


def test_named_influence_has_no_default_window():
    query = build_mode_query("Named influence", **MODE_PARAMS["Named influence"])
    assert query.start_published_date is None
    assert query.end_published_date is None


def test_source_verification_keeps_exact_phrase_quoted():
    query = build_mode_query("Source verification", **MODE_PARAMS["Source verification"])
    assert query.query == '"teenage riot" Raf Simons'


def test_explicit_dates_override_derived_window():
    query = build_mode_query(
        "Contemporaneous collection language",
        event_date="2001-10-03",
        start_published_date="2001-01-01",
        end_published_date="2001-12-31",
        brand="Raf Simons",
        collection_label="Riot Riot Riot",
    )
    assert query.start_published_date == "2001-01-01T00:00:00.000Z"
    # Date-only end bounds are inclusive through the end of that day.
    assert query.end_published_date == "2001-12-31T23:59:59.000Z"


def test_as_of_clamps_window_end_no_lookahead():
    # Point-in-time rule: a query built as of 2001-11-01 must never see
    # documents published after that date, even though the derived
    # contemporaneous window runs 180 days past the show.
    query = build_mode_query(
        "Contemporaneous collection language",
        event_date="2001-10-03",
        as_of="2001-11-01",
        brand="Raf Simons",
        collection_label="Riot Riot Riot",
    )
    assert query.end_published_date == "2001-11-01T23:59:59.000Z"
    assert query.start_published_date == contemporaneous_window("2001-10-03")[0]


def test_missing_query_params_raise():
    with pytest.raises(ValueError, match="person_era_subculture_work"):
        build_mode_query("Named influence", designer_or_collection="Raf Simons")


def test_unknown_mode_lists_known_modes():
    with pytest.raises(ValueError, match="Known modes"):
        build_mode_query("Vibes check")


def test_mode_name_is_case_insensitive():
    query = build_mode_query("later RESURGENCE", entity_or_term="riot bomber")
    assert query.mode == "Later resurgence"
