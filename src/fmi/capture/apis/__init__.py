"""Official API clients (Source Overview sheet, availability code O).

Each module in this package wraps one sanctioned API and maps its
responses to canonical intake rows or fact-table shapes:

- ebay: eBay Browse API (active listings only, never sold events).
- stockx: StockX public catalog and market-data endpoints.
- exa: Exa search and contents with persisted query manifests.

Clients use httpx (a core dependency) and accept an injectable
transport so tests run against canned JSON without any network.
All clients treat a 403 or challenge response as a stop condition
and honor Retry-After, per Collection Standard steps 12 and 13.

The shared error types live here, above the client imports, so the
submodules can import them from the package without a cycle.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fmi.capture.scope_gate import DEFAULT_SCOPE_REGISTRY, ScopeError, classify_url
from fmi.vocab.controlled_values import AccessBasis


_credential_refresh_callback: Callable[[], Any] | None = None


class ApiError(Exception):
    """Base error for official API clients."""


class MissingCredentialsError(ApiError):
    """A required API credential is not configured in the environment."""


class AccessBlockedError(ApiError):
    """The API answered 401/403.

    The API clients raise this instead of retrying the response. What a
    caller does next is the caller's decision: most record the run as
    blocked; the Grailed flow selects its browser route for the partition
    (see docs/CAPTURE_STANDARD.md).
    """


class RateLimitedError(ApiError):
    """The API answered 429.

    Collection Standard step 13: honor Retry-After and defer; do not
    hammer the endpoint. The parsed Retry-After value in seconds, when
    the server sent one, is available as retry_after.
    """

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def set_credential_refresh_callback(cb: Callable[[], Any] | None) -> None:
    """Set the process-local callback used to refresh public search credentials.

    A callback may return ``False`` to decline a refresh. Any other return
    value means the credentials were refreshed and the caller may retry the
    request once.
    """
    global _credential_refresh_callback
    _credential_refresh_callback = cb


def raise_for_access(response) -> None:
    """Map blocking status codes to typed errors; pass others through.

    Accepts an httpx.Response. Raises AccessBlockedError on 401/403 and
    RateLimitedError on 429 (with Retry-After parsed when present). Any
    other non-2xx status raises ApiError with the status and body head.
    """
    if response.status_code in (401, 403):
        try:
            access_basis = classify_url(str(response.request.url), DEFAULT_SCOPE_REGISTRY)
        except ScopeError:
            access_basis = None
        if (
            access_basis is AccessBasis.PUBLIC_PAGE_PERMITTED
            and _credential_refresh_callback is not None
            and _credential_refresh_callback() is not False
        ):
            return
        raise AccessBlockedError(
            f"HTTP {response.status_code} from {response.request.url}: stop condition "
            "for this route (Collection Standard step 12). Do not rotate identity or "
            "retry; record the capture run as blocked."
        )
    if response.status_code == 429:
        retry_after: float | None = None
        raw = response.headers.get("Retry-After")
        if raw is not None:
            try:
                retry_after = float(raw)
            except ValueError:
                retry_after = None
        raise RateLimitedError(
            f"HTTP 429 from {response.request.url}: rate limited. Honor Retry-After "
            "and defer (Collection Standard step 13).",
            retry_after=retry_after,
        )
    if response.status_code >= 400:
        raise ApiError(
            f"HTTP {response.status_code} from {response.request.url}: "
            f"{response.text[:200]}"
        )


from fmi.capture.apis.ebay import EbayBrowseClient, map_item_to_intake_row  # noqa: E402
from fmi.capture.apis.exa import (  # noqa: E402
    ExaClient,
    ExaQuery,
    QueryManifest,
    build_mode_query,
    map_result_to_cultural_document,
)
from fmi.capture.apis.grailed_algolia import (  # noqa: E402
    CredentialResolver,
    GrailedAlgoliaClient,
    GrailedAlgoliaConfig,
)
from fmi.capture.apis.stockx import StockXClient, map_market_data_to_intake_row  # noqa: E402

__all__ = [
    "AccessBlockedError",
    "ApiError",
    "CredentialResolver",
    "EbayBrowseClient",
    "ExaClient",
    "ExaQuery",
    "GrailedAlgoliaClient",
    "GrailedAlgoliaConfig",
    "MissingCredentialsError",
    "QueryManifest",
    "RateLimitedError",
    "StockXClient",
    "build_mode_query",
    "map_item_to_intake_row",
    "map_market_data_to_intake_row",
    "map_result_to_cultural_document",
    "raise_for_access",
    "set_credential_refresh_callback",
]
