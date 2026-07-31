"""Client for Grailed's publicly exposed, read-only Algolia search route."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from pydantic import BaseModel

from fmi.capture.apis import (
    AccessBlockedError,
    ApiError,
    RateLimitedError,
    raise_for_access,
    set_credential_refresh_callback,
)

DEFAULT_PAGE_URL = "https://www.grailed.com/shop"
FIXED_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36 fashion-market-intel/0.1"
)


DEFAULT_RATE_LIMIT_DELAY = 0.5


class AggregateRateLimiter:
    """Paces request STARTS across every thread sharing this instance.

    A per-client delay cannot bound a fleet: each partition builds its own
    client, and at one request per partition that client's "time since my last
    request" is always None, so it never sleeps and the configured aggregate
    is silently unenforced. Handing every worker the same limiter is what
    makes the number real.

    Reserves the next slot under a lock and sleeps outside it, so threads
    queue on arithmetic rather than on each other's sleeping.
    """

    def __init__(self, requests_per_second: float, clock=time.monotonic, sleep=time.sleep):
        self.requests_per_second = float(requests_per_second)
        self._interval = 1.0 / self.requests_per_second if self.requests_per_second > 0 else 0.0
        self._lock = threading.Lock()
        self._next_slot = 0.0
        self._clock = clock
        self._sleep = sleep
        self.starts: list[float] = []

    def acquire(self) -> float:
        if self._interval <= 0:
            return self._clock()
        with self._lock:
            now = self._clock()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._interval
        delay = slot - self._clock()
        if delay > 0:
            self._sleep(delay)
        started = self._clock()
        with self._lock:
            self.starts.append(started)
        return started

    def measured_rps(self) -> float:
        """Observed aggregate starts per second across the recorded window."""
        with self._lock:
            if len(self.starts) < 2:
                return 0.0
            span = self.starts[-1] - self.starts[0]
        return (len(self.starts) - 1) / span if span > 0 else float("inf")


def _rate_limit_from_env() -> float:
    """Minimum seconds between Algolia requests (FMI_ALGOLIA_RATE_LIMIT).

    Defaults to 0.5s (2 requests/second). Applies to every request the
    client issues, so partition planning's count-only queries are paced
    the same as listing pagination. Set to 0 to disable.
    """
    raw = os.environ.get("FMI_ALGOLIA_RATE_LIMIT", "").strip()
    if not raw:
        return DEFAULT_RATE_LIMIT_DELAY
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_RATE_LIMIT_DELAY


def _proxy_from_env() -> str | None:
    """Optional egress proxy for Grailed traffic (FMI_PROXY_URL).

    Only consulted for clients this module creates itself; injected test
    clients are used as-is. httpx also honors HTTPS_PROXY/ALL_PROXY, but
    the explicit setting keeps Grailed traffic on the proxy even when the
    generic variables are unset.
    """
    proxy = os.environ.get("FMI_PROXY_URL", "").strip()
    return proxy or None


class GrailedAlgoliaConfig(BaseModel):
    """Public search configuration discovered from Grailed's page payload."""

    application_id: str
    search_key: str
    index_active: str
    index_sold: str
    discovered_at: datetime


class _NextDataParser(HTMLParser):
    """Extract the text of the script whose id is ``__NEXT_DATA__``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._capturing = False
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag.lower() == "script" and attributes.get("id") == "__NEXT_DATA__":
            self._capturing = True

    def handle_data(self, data: str) -> None:
        if self._capturing:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._capturing:
            self._capturing = False

    @property
    def payload(self) -> str:
        return "".join(self._chunks).strip()


def _normalized_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _walk_mappings(value: Any):
    if isinstance(value, Mapping):
        yield value
        for child in value.values():
            yield from _walk_mappings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_mappings(child)


def _first_value(value: Any, aliases: tuple[str, ...]) -> Any:
    wanted = {_normalized_key(alias) for alias in aliases}
    for mapping in _walk_mappings(value):
        for key, candidate in mapping.items():
            if _normalized_key(str(key)) in wanted and candidate not in (None, ""):
                return candidate
    return None


def _indexes_from_catalog(section: Any) -> tuple[str | None, str | None]:
    """Resolve active/sold index names from an indexes.listings catalog.

    Grailed's page payload (observed 2026-07) stopped exposing flat
    index_active/index_sold fields; indexes now arrive as
    {"indexes": {"listings": [{"name": "default", "value":
    "Listing_production"}, ...]}} with sold variants prefixed "sold ".
    """
    for mapping in _walk_mappings(section):
        listings = mapping.get("listings")
        if not isinstance(listings, list):
            continue
        named: dict[str, str] = {}
        for entry in listings:
            if isinstance(entry, Mapping) and entry.get("name") and entry.get("value"):
                named[str(entry["name"])] = str(entry["value"])
        if not named:
            continue
        active = named.get("default")
        sold = named.get("sold default") or next(
            (value for name, value in named.items() if name.startswith("sold ")), None
        )
        if active:
            return active, sold
    return None, None


_APP_ID_ALIASES = ("application_id", "applicationId", "app_id", "appId", "algoliaApplicationId")


def _algolia_section(payload: Mapping[str, Any]) -> Any:
    """Pick an algolia config section that actually carries an app id.

    The page can embed several algolia-keyed objects, some empty
    placeholders; when none is populated, fall back to scanning the whole
    payload so keys hosted outside a named section are still found.
    """
    for mapping in _walk_mappings(payload):
        for key, value in mapping.items():
            if _normalized_key(str(key)) in {
                "algolia",
                "algoliaconfig",
                "algoliaconfiguration",
                "searchconfig",
            }:
                if _first_value(value, _APP_ID_ALIASES):
                    return value
    return payload


class CredentialResolver:
    """Discover and cache public Algolia search configuration for one hour."""

    def __init__(
        self,
        *,
        http_client: Any | None = None,
        ttl: timedelta = timedelta(hours=1),
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._http_client = http_client
        self._ttl = ttl
        self._clock = clock
        self._cached: GrailedAlgoliaConfig | None = None

    def invalidate(self) -> None:
        """Discard the cached page-derived configuration."""
        self._cached = None

    def fetch_config(self, page_url: str = DEFAULT_PAGE_URL) -> GrailedAlgoliaConfig:
        """Fetch ``__NEXT_DATA__`` and resolve the public search fields."""
        headers = {"User-Agent": FIXED_USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
        if self._http_client is None:
            with httpx.Client(
                follow_redirects=True,
                timeout=20.0,
                headers=headers,
                proxy=_proxy_from_env(),
            ) as client:
                response = client.get(page_url)
        else:
            response = self._http_client.get(page_url, headers=headers)

        if response.status_code in (401, 403):
            raise AccessBlockedError(
                f"HTTP {response.status_code} while discovering Grailed search configuration"
            )
        if response.status_code == 429:
            raw_retry = response.headers.get("Retry-After")
            try:
                retry_after = float(raw_retry) if raw_retry is not None else None
            except ValueError:
                retry_after = None
            raise RateLimitedError(
                "Grailed limited the configuration discovery request",
                retry_after=retry_after,
            )
        if response.status_code >= 400:
            raise ApiError(
                f"HTTP {response.status_code} while discovering Grailed search configuration"
            )

        parser = _NextDataParser()
        parser.feed(response.text)
        if not parser.payload:
            raise ApiError("Grailed page did not contain a __NEXT_DATA__ payload")
        try:
            payload = json.loads(parser.payload)
        except json.JSONDecodeError as exc:
            raise ApiError("Grailed __NEXT_DATA__ payload was not valid JSON") from exc
        if not isinstance(payload, Mapping):
            raise ApiError("Grailed __NEXT_DATA__ payload was not an object")

        section = _algolia_section(payload)
        application_id = _first_value(section, _APP_ID_ALIASES)
        search_key = _first_value(
            section,
            (
                "search_key",
                "searchKey",
                "searchApiKey",
                "apiKey",
                "algoliaSearchKey",
                "publicSearchKey",
            ),
        )
        active_index = _first_value(
            section,
            (
                "index_active",
                "indexActive",
                "activeIndex",
                "activeIndexName",
                "indexName",
                "listings_active",
            ),
        )
        sold_index = _first_value(
            section,
            (
                "index_sold",
                "indexSold",
                "soldIndex",
                "soldIndexName",
                "listings_sold",
            ),
        )
        if not active_index or not sold_index:
            catalog_active, catalog_sold = _indexes_from_catalog(section)
            active_index = active_index or catalog_active
            sold_index = sold_index or catalog_sold
        if not application_id or not search_key or not active_index:
            raise ApiError(
                "Grailed page did not expose application_id, search_key, and active index"
            )
        if not sold_index:
            sold_index = active_index

        config = GrailedAlgoliaConfig(
            application_id=str(application_id),
            search_key=str(search_key),
            index_active=str(active_index),
            index_sold=str(sold_index),
            discovered_at=self._clock(),
        )
        self._cached = config
        return config

    def refresh_if_needed(self) -> GrailedAlgoliaConfig:
        """Return the cached configuration while it is inside the TTL."""
        if self._cached is not None:
            discovered = self._cached.discovered_at
            if discovered.tzinfo is None:
                discovered = discovered.replace(tzinfo=timezone.utc)
            if self._clock() - discovered < self._ttl:
                return self._cached
        return self.fetch_config()


class GrailedAlgoliaClient:
    """Synchronous Algolia client with bounded retry and one key refresh."""

    def __init__(
        self,
        resolver: CredentialResolver,
        index: str = "listings_active",
        *,
        http_client: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 3,
        rate_limit_delay: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        proxy: str | None = None,
        limiter: "AggregateRateLimiter | None" = None,
    ) -> None:
        self.resolver = resolver
        self.index = index
        # An explicit proxy lets concurrent workers each bind a different
        # egress IP; None keeps the environment default.
        self.proxy = proxy
        # A shared limiter outranks the client-local floor: it is the only one
        # that can bound a fleet of single-request clients.
        self.limiter = limiter
        self._config = resolver.refresh_if_needed()
        self._http_client = http_client
        self._owns_client = http_client is None
        self._sleep = sleep
        self._max_attempts = max(1, int(max_attempts))
        self._refresh_allowed = False
        self.rate_limit_delay = (
            _rate_limit_from_env() if rate_limit_delay is None else max(0.0, float(rate_limit_delay))
        )
        self._clock = clock
        self._last_request_at: float | None = None
        set_credential_refresh_callback(self._refresh)

    def _throttle(self) -> None:
        if self.limiter is not None:
            self.limiter.acquire()
            self._last_request_at = self._clock()
            return

        """Hold the configured floor between consecutive requests.

        Composes with the 429 backoff in search(): time already spent
        backing off counts toward the floor, so the two never stack.
        """
        if self.rate_limit_delay <= 0:
            self._last_request_at = self._clock()
            return
        if self._last_request_at is not None:
            remaining = self.rate_limit_delay - (self._clock() - self._last_request_at)
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_at = self._clock()

    @property
    def config(self) -> GrailedAlgoliaConfig:
        return self._config

    @property
    def index_name(self) -> str:
        if self.index in {"listings_active", "active"}:
            return self._config.index_active
        if self.index in {"listings_sold", "sold"}:
            return self._config.index_sold
        return self.index

    def _refresh(self) -> bool:
        if not self._refresh_allowed:
            return False
        self._refresh_allowed = False
        self.resolver.invalidate()
        self._config = self.resolver.fetch_config()
        return True

    def close(self) -> None:
        if self._owns_client and self._http_client is not None:
            self._http_client.close()
            self._http_client = None

    def __enter__(self) -> "GrailedAlgoliaClient":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def search(
        self,
        filters: str = "",
        page: int = 0,
        hits_per_page: int = 48,
        *,
        facets: list[str] | None = None,
    ) -> dict:
        """Search the configured index and return the raw Algolia response."""
        params: list[tuple[str, str | int]] = [
            ("filters", filters),
            ("page", int(page)),
            ("hitsPerPage", int(hits_per_page)),
        ]
        if facets:
            params.append(("facets", json.dumps(facets, separators=(",", ":"))))
        body = {"params": urlencode(params)}
        self._refresh_allowed = True
        set_credential_refresh_callback(self._refresh)
        if self._http_client is None:
            self._http_client = httpx.Client(
                timeout=30.0, proxy=self.proxy or _proxy_from_env()
            )

        last_error: Exception | None = None
        for attempt in range(self._max_attempts):
            endpoint = (
                f"https://{self._config.application_id}-dsn.algolia.net/1/indexes/"
                f"{quote(self.index_name, safe='')}/query"
            )
            headers = {
                "X-Algolia-Application-Id": self._config.application_id,
                "X-Algolia-API-Key": self._config.search_key,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": FIXED_USER_AGENT,
            }
            try:
                self._throttle()
                response = self._http_client.post(endpoint, headers=headers, json=body)
                if response.status_code in (401, 403):
                    raise_for_access(response)
                    continue
                raise_for_access(response)
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ApiError("Algolia search response was not a JSON object")
                self._refresh_allowed = False
                return payload
            except AccessBlockedError:
                self._refresh_allowed = False
                raise
            except RateLimitedError as exc:
                last_error = exc
                if attempt + 1 >= self._max_attempts:
                    raise
                delay = max(2**attempt, exc.retry_after or 0.0)
                self._sleep(delay)
            except (httpx.TransportError, ApiError, ValueError) as exc:
                last_error = exc
                if attempt + 1 >= self._max_attempts:
                    raise
                self._sleep(2**attempt)

        raise ApiError(f"Algolia search failed after retries: {last_error}")


__all__ = [
    "CredentialResolver",
    "GrailedAlgoliaClient",
    "GrailedAlgoliaConfig",
]
