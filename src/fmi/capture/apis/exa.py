"""Exa search API client (Source Mappings sheet, Exa rows; LLM + Exa sheet).

Wraps api.exa.ai /search and /contents with httpx. Every call produces
a persist-able QueryManifest (query, filters, request id and cost) that
maps to capture_runs.query_manifest_json, because reproducibility
requires persisting the query, filters and cost of every discovery run
(Source Mappings, Exa query_id row).

Date-window helpers implement the six research modes on the LLM + Exa
sheet (spec/llm_exa.json exa_research_modes). Contemporaneous windows
bound searches around the show/release date; recent windows end at the
as-of time so a signal computed as of a date can never see documents
published after it (no lookahead).

Search results map to the cultural_documents intake shape: url, title,
author, published_at, text, highlights. publishedDate is source
metadata to be verified on high-impact documents; a generated summary
is never the primary source.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from string import Formatter
from typing import Any

import httpx

from fmi.config import settings
from fmi.spec import exa_research_modes

EXA_BASE_URL = "https://api.exa.ai"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_datetime(value: str | date | datetime, *, end_of_day: bool = False) -> datetime:
    """Coerce an ISO string, date or datetime to an aware UTC datetime."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59)
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if len(value) == 10 and end_of_day:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        dt = parsed
    else:
        raise TypeError(f"Cannot interpret {value!r} as a datetime")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(value: str | date | datetime, *, end_of_day: bool = False) -> str:
    """Format a value as the ISO 8601 UTC string Exa expects."""
    return _coerce_datetime(value, end_of_day=end_of_day).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def contemporaneous_window(
    event_date: str | date | datetime,
    *,
    days_before: int = 30,
    days_after: int = 180,
) -> tuple[str, str]:
    """Publication window around a show/release date.

    Used by the contemporaneous research modes to capture original
    terms, inspirations and reactions without hindsight.
    """
    center = _coerce_datetime(event_date)
    start = center - timedelta(days=days_before)
    end = center + timedelta(days=days_after)
    return _iso(start), _iso(end, end_of_day=True)


def recent_window(
    as_of: str | date | datetime | None = None,
    *,
    days: int = 365,
) -> tuple[str, str]:
    """Publication window ending at the as-of time (no lookahead)."""
    end = _coerce_datetime(as_of) if as_of is not None else _utc_now()
    start = end - timedelta(days=days)
    return _iso(start), _iso(end, end_of_day=True)


@dataclass
class QueryManifest:
    """Persist-able record of one Exa call (capture_runs.query_manifest_json).

    Source Mappings, Exa query_id row: persist the query, filters,
    model/search type and cost alongside the provider requestId.
    """

    query: str
    filters: dict[str, Any] = field(default_factory=dict)
    request_id: str | None = None
    search_type: str | None = None
    cost_total: float | None = None
    cost_breakdown: dict[str, Any] | None = None
    endpoint: str = "/search"
    created_at: str = field(default_factory=lambda: _utc_now().isoformat())

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "provider": "exa",
            "endpoint": self.endpoint,
            "query": self.query,
            "filters": self.filters,
            "request_id": self.request_id,
            "search_type": self.search_type,
            "cost_total": self.cost_total,
            "cost_breakdown": self.cost_breakdown,
            "created_at": self.created_at,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_json_dict(), ensure_ascii=False, sort_keys=True)


@dataclass
class ExaSearchResult:
    results: list[dict]
    manifest: QueryManifest
    raw: dict


@dataclass
class ExaContentsResult:
    results: list[dict]
    manifest: QueryManifest
    raw: dict


@dataclass
class ExaQuery:
    """A fully specified, reproducible Exa search built from a research mode."""

    mode: str
    query: str
    include_domains: list[str] | None = None
    exclude_domains: list[str] | None = None
    start_published_date: str | None = None
    end_published_date: str | None = None
    purpose: str | None = None

    def to_search_kwargs(self) -> dict[str, Any]:
        return {
            "include_domains": self.include_domains,
            "exclude_domains": self.exclude_domains,
            "start_published_date": self.start_published_date,
            "end_published_date": self.end_published_date,
        }


class ExaClient:
    """Thin httpx wrapper for api.exa.ai.

    The API key comes from settings.exa_api_key (EXA_API_KEY) unless
    passed explicitly. A transport can be injected for offline tests.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = EXA_BASE_URL,
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key if api_key is not None else settings.exa_api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.Client | None = None

    def _http(self) -> httpx.Client:
        if self._api_key is None:
            from fmi.capture.apis import MissingCredentialsError

            raise MissingCredentialsError("EXA_API_KEY is not configured.")
        if self._client is None:
            self._client = httpx.Client(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
                headers={"x-api-key": self._api_key, "Content-Type": "application/json"},
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _post(self, path: str, payload: dict[str, Any]) -> dict:
        response = self._http().post(path, json=payload)
        from fmi.capture.apis import raise_for_access

        raise_for_access(response)
        return response.json()

    def search(
        self,
        query: str,
        *,
        include_domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        start_published_date: str | None = None,
        end_published_date: str | None = None,
        num_results: int = 10,
        search_type: str = "auto",
        category: str | None = None,
        text: bool = False,
        highlights: bool = False,
    ) -> ExaSearchResult:
        """POST /search. Returns results plus a persist-able manifest."""
        payload: dict[str, Any] = {
            "query": query,
            "type": search_type,
            "numResults": num_results,
        }
        if include_domains:
            payload["includeDomains"] = list(include_domains)
        if exclude_domains:
            payload["excludeDomains"] = list(exclude_domains)
        if start_published_date:
            payload["startPublishedDate"] = start_published_date
        if end_published_date:
            payload["endPublishedDate"] = end_published_date
        if category:
            payload["category"] = category
        contents: dict[str, Any] = {}
        if text:
            contents["text"] = True
        if highlights:
            contents["highlights"] = True
        if contents:
            payload["contents"] = contents

        raw = self._post("/search", payload)
        filters = {k: v for k, v in payload.items() if k not in ("query",)}
        manifest = QueryManifest(
            query=query,
            filters=filters,
            request_id=raw.get("requestId"),
            search_type=raw.get("resolvedSearchType") or search_type,
            cost_total=((raw.get("costDollars") or {}).get("total")),
            cost_breakdown=raw.get("costDollars"),
            endpoint="/search",
        )
        return ExaSearchResult(results=raw.get("results", []), manifest=manifest, raw=raw)

    def get_contents(
        self,
        urls: list[str],
        *,
        text: bool = True,
        highlights: bool | dict[str, Any] = False,
        livecrawl: str | None = None,
    ) -> ExaContentsResult:
        """POST /contents for a list of result URLs or Exa ids.

        Canonicalize and dedupe URLs before calling (Source Mappings,
        Exa source_url row); this method deduplicates while preserving
        order as a safety net.
        """
        deduped = list(dict.fromkeys(urls))
        payload: dict[str, Any] = {"urls": deduped}
        if text:
            payload["text"] = True
        if highlights:
            payload["highlights"] = highlights if isinstance(highlights, dict) else True
        if livecrawl:
            payload["livecrawl"] = livecrawl

        raw = self._post("/contents", payload)
        manifest = QueryManifest(
            query=f"contents for {len(deduped)} urls",
            filters={k: v for k, v in payload.items() if k != "urls"} | {"urls": deduped},
            request_id=raw.get("requestId"),
            cost_total=((raw.get("costDollars") or {}).get("total")),
            cost_breakdown=raw.get("costDollars"),
            endpoint="/contents",
        )
        return ExaContentsResult(results=raw.get("results", []), manifest=manifest, raw=raw)


def map_result_to_cultural_document(result: dict, *, retrieved_at: str | None = None) -> dict:
    """Map one Exa result to the cultural_documents intake shape.

    Keeps url, title, author, published_at, text and highlights, with
    the original metadata retained verbatim (Source Mappings, Exa
    author/title and evidence_text rows). published_at is provider
    metadata; verify it on high-impact documents before treating it as
    authoritative. Missing fields stay None, never guessed.
    """
    return {
        "source": "Exa",
        "url": result.get("url") or result.get("id"),
        "title": result.get("title"),
        "author": result.get("author"),
        "published_at": result.get("publishedDate"),
        "text": result.get("text"),
        "highlights": result.get("highlights"),
        "retrieved_at": retrieved_at or _utc_now().isoformat(),
        "raw_json": json.dumps(result, ensure_ascii=False, sort_keys=True),
    }


def _mode_by_name(mode_name: str) -> dict:
    wanted = mode_name.strip().lower()
    modes = exa_research_modes()
    for mode in modes:
        if mode["research_mode"].strip().lower() == wanted:
            return mode
    known = ", ".join(m["research_mode"] for m in modes)
    raise ValueError(f"Unknown Exa research mode {mode_name!r}. Known modes: {known}")


def _pattern_fields(pattern: str) -> list[str]:
    return [name for _, name, _, _ in Formatter().parse(pattern) if name]


def build_mode_query(
    mode_name: str,
    *,
    event_date: str | date | datetime | None = None,
    as_of: str | date | datetime | None = None,
    days_before: int = 30,
    days_after: int = 180,
    recent_days: int = 365,
    phase: str | None = None,
    start_published_date: str | None = None,
    end_published_date: str | None = None,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    **params: str,
) -> ExaQuery:
    """Build a reproducible ExaQuery for one of the six research modes.

    The mode's query_pattern placeholders must all be supplied as
    keyword arguments (for example brand and collection_label for the
    contemporaneous mode). Date windows follow the mode's filter note:

    - Contemporaneous collection language: requires event_date; the
      window is [event_date - days_before, event_date + days_after].
    - Later resurgence: recent window of recent_days ending at as_of
      (or now when as_of is omitted).
    - Reception change: requires phase, either original (event_date
      window) or retrospective (recent window), because the sheet
      splits original-date and retrospective searches.
    - Named influence, Commercial translation, Source verification:
      dates are optional and may be passed explicitly.

    Explicit start_published_date/end_published_date override the
    derived window. When as_of is given, the end of the window is
    clamped to as_of so the query can never return documents published
    after the as-of time (point-in-time rule, no lookahead).
    """
    mode = _mode_by_name(mode_name)
    pattern = mode["query_pattern"]

    fields = _pattern_fields(pattern)
    missing = [f for f in fields if f not in params]
    if missing:
        raise ValueError(
            f"Mode {mode['research_mode']!r} requires query parameters: {', '.join(missing)}"
        )
    query = pattern.format(**params)

    start: str | None = None
    end: str | None = None
    canonical = mode["research_mode"].strip().lower()
    if canonical == "contemporaneous collection language":
        if event_date is None:
            raise ValueError("Contemporaneous collection language requires event_date.")
        start, end = contemporaneous_window(
            event_date, days_before=days_before, days_after=days_after
        )
    elif canonical == "later resurgence":
        start, end = recent_window(as_of, days=recent_days)
    elif canonical == "reception change":
        if phase == "original":
            if event_date is None:
                raise ValueError("Reception change phase 'original' requires event_date.")
            start, end = contemporaneous_window(
                event_date, days_before=days_before, days_after=days_after
            )
        elif phase == "retrospective":
            start, end = recent_window(as_of, days=recent_days)
        else:
            raise ValueError(
                "Reception change requires phase='original' or phase='retrospective' "
                "(the sheet splits original-date and retrospective searches)."
            )

    if start_published_date is not None:
        start = _iso(start_published_date)
    if end_published_date is not None:
        end = _iso(end_published_date, end_of_day=True)

    if as_of is not None and end is not None:
        limit = _iso(as_of, end_of_day=True)
        if end > limit:
            end = limit

    return ExaQuery(
        mode=mode["research_mode"],
        query=query,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        start_published_date=start,
        end_published_date=end,
        purpose=mode.get("purpose"),
    )
