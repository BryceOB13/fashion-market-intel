"""High-volume eBay harvest over the Browse API (Source Overview, eBay row).

The Feed route (fmi.capture.apis.ebay_feed) is the bulk path when the
application holds the Feed entitlement. This module is the fallback that
works with ordinary Browse credentials, and it is what makes Browse reach
far past one query's ceiling.

The arithmetic that forces the design, all documented Browse limits:

- limit is at most 200 item summaries per call.
- offset is at most 9999, and offset plus limit may not exceed 10,000, so
  ONE query can enumerate at most 10,000 listings no matter how much
  supply matches it.
- The default application call allowance for the Browse API is 5,000
  calls per day, which is 1,000,000 item summaries per day at limit=200.

So the way to enumerate millions is not a bigger page, it is more
queries: slice the query space until every slice fits under the 10,000
ceiling. plan_slices() does that slicing as a pure function (no network,
no credentials), splitting by category, then by brand, then by price
band, exactly the order the ceiling forces.

Coverage honesty, stated once and recorded in the plan:

- Categories are a partition of the requested category list: each
  requested category appears in exactly one subtree of the plan.
- Price bands tile the whole price range with no overlap and no gap. The
  Browse price filter is inclusive on both ends, so bands are built on
  the cent grid (0.00 to 24.99, then 25.00 to 49.99, and so on) and the
  last band is open ended.
- Brand slicing is NOT a partition. A fixed brand list cannot cover the
  brands nobody listed, and Browse has no negation filter, so a
  brand-sliced subtree is an enumeration of the named brands only. The
  plan records this as coverage_notes rather than implying completeness.
- When a known estimate says a slice still exceeds the ceiling after all
  available splitting, the slice is flagged truncation_risk so the report
  says supply was left behind instead of quietly losing it.

Hard data rules: rows come from fmi.capture.apis.ebay.map_item_to_intake_row,
so they are ASKS on active listings. Nothing here ever writes sold_price
or sold_at, and a listing that disappears between pages is a delisting or
pagination drift, never a sale.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

import httpx

from fmi.capture.apis import (
    AccessBlockedError,
    ApiError,
    MissingCredentialsError,
    RateLimitedError,
)
from fmi.capture.apis.ebay import EbayBrowseClient, map_item_to_intake_row

__all__ = [
    "BROWSE_MAX_LIMIT",
    "BROWSE_MAX_OFFSET",
    "BROWSE_MAX_RESULTS_PER_QUERY",
    "DEFAULT_DAILY_CALL_BUDGET",
    "DEFAULT_PRICE_EDGES",
    "ENV_DAILY_CALL_BUDGET",
    "BrowseSlice",
    "CallBudget",
    "EbayBulkHarvester",
    "HarvestReport",
    "HarvestResult",
    "PriceBand",
    "SliceOutcome",
    "SlicePlan",
    "plan_slices",
    "price_bands",
]

# Documented Browse API caps for GET /item_summary/search.
BROWSE_MAX_LIMIT = 200
BROWSE_MAX_OFFSET = 9_999
BROWSE_MAX_RESULTS_PER_QUERY = 10_000

# Lake table bulk Browse rows land in. Browse returns ACTIVE asks observed
# at a point in time, never sales, so they are listing snapshots (the
# Unified Schema keeps asks and explicit sales as separate facts).
LAKE_TABLE = "listing_snapshots"

# Documented default application allowance for the Browse API.
DEFAULT_DAILY_CALL_BUDGET = 5_000
ENV_DAILY_CALL_BUDGET = "EBAY_BROWSE_DAILY_CALL_BUDGET"

EBAY_API_DOMAIN = "api.ebay.com"

# Dollar edges for the default price tiling: dense where resale supply is
# dense, coarse in the tail. The tiling is exhaustive whatever the edges.
DEFAULT_PRICE_EDGES: tuple[float, ...] = (0, 25, 50, 100, 250, 500, 1000, 2500)

BRAND_COVERAGE_NOTE = (
    "Brand slicing enumerates the named brands only. Browse has no negation filter, "
    "so listings outside the brand list are not reachable through a brand-sliced "
    "subtree; treat brand slices as enumeration of those brands, never as a census "
    "of the category."
)

PAGINATION_DRIFT_NOTE = (
    "Browse pages a live index: supply changes while a slice is paginated, so deep "
    "offsets can repeat or skip listings. Rows are deduplicated by listing_id within "
    "a slice and the duplicate count is reported. A listing that vanishes between "
    "pages is drift or a delisting, never a sale."
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cents(amount: float | int | str | Decimal) -> int:
    """Dollar amount to whole cents, exactly, without float drift."""
    value = Decimal(str(amount))
    if value < 0:
        raise ValueError(f"price edges must be non-negative; got {amount!r}")
    return int((value * 100).to_integral_value())


def _dollars(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f}"


@dataclass(frozen=True)
class PriceBand:
    """One inclusive price band on the cent grid.

    min_cents and max_cents are both inclusive because the Browse price
    filter is inclusive on both ends. Adjacent bands therefore differ by
    exactly one cent, which tiles the range with no overlap and no gap.
    max_cents None means open ended.
    """

    min_cents: int
    max_cents: int | None = None

    @property
    def min_amount(self) -> str:
        return _dollars(self.min_cents)

    @property
    def max_amount(self) -> str | None:
        return None if self.max_cents is None else _dollars(self.max_cents)

    @property
    def filter_value(self) -> str:
        """Browse filter range, for example [25.00..49.99] or [2500.00..]."""
        if self.max_cents is None:
            return f"[{self.min_amount}..]"
        return f"[{self.min_amount}..{self.max_amount}]"

    @property
    def label(self) -> str:
        if self.max_cents is None:
            return f"{self.min_amount}+"
        return f"{self.min_amount}-{self.max_amount}"

    def contains_cents(self, cents: int) -> bool:
        if cents < self.min_cents:
            return False
        return self.max_cents is None or cents <= self.max_cents


def price_bands(edges: Sequence[float | int | str] = DEFAULT_PRICE_EDGES) -> tuple[PriceBand, ...]:
    """Build an exhaustive, non-overlapping price tiling from dollar edges.

    Edges are lower bounds. A leading 0 is added when absent so the
    tiling always starts at 0.00, and the last band is open ended, so
    every possible price falls in exactly one band. Edges must be
    strictly increasing.
    """
    if not edges:
        raise ValueError("price_bands needs at least one edge")
    cents = [_cents(edge) for edge in edges]
    for previous, current in zip(cents, cents[1:]):
        if current <= previous:
            raise ValueError(f"price edges must be strictly increasing; got {list(edges)}")
    if cents[0] != 0:
        cents.insert(0, 0)
    bands: list[PriceBand] = []
    for index, low in enumerate(cents):
        high = cents[index + 1] - 1 if index + 1 < len(cents) else None
        bands.append(PriceBand(min_cents=low, max_cents=high))
    return tuple(bands)


@dataclass(frozen=True)
class BrowseSlice:
    """One Browse query narrow enough to enumerate under the offset cap."""

    category_id: str | None = None
    brand: str | None = None
    price_band: PriceBand | None = None
    q: str | None = None
    currency: str = "USD"
    depth: str = "category"
    estimated_total: int | None = None
    truncation_risk: bool = False
    max_results: int = BROWSE_MAX_RESULTS_PER_QUERY

    @property
    def key(self) -> tuple[str | None, str | None, str | None, str | None]:
        band = self.price_band.label if self.price_band else None
        return (self.category_id, self.brand, band, self.q)

    @property
    def label(self) -> str:
        parts = [f"category={self.category_id}" if self.category_id else "category=any"]
        if self.brand:
            parts.append(f"brand={self.brand}")
        if self.price_band:
            parts.append(f"price={self.price_band.label}")
        if self.q:
            parts.append(f"q={self.q}")
        return " ".join(parts)

    @property
    def query(self) -> str | None:
        """The Browse q value.

        The brand is folded into q because the shared EbayBrowseClient
        does not expose Browse's aspect_filter parameter. aspect_filter
        is the strict route (an exact Brand aspect match) and is recorded
        on the slice as aspect_filter for a caller that can send it; the
        keyword route is broader, which is why brand slices are declared
        an enumeration rather than a partition.
        """
        terms = [term for term in (self.q, self.brand) if term]
        return " ".join(terms) if terms else None

    @property
    def aspect_filter(self) -> str | None:
        """Browse aspect_filter for a strict Brand match, when applicable.

        Browse requires a category context for aspect filtering, so this
        is None unless the slice carries both a category and a brand.
        """
        if not (self.brand and self.category_id):
            return None
        return f"{self.category_id}:Brand:{{{self.brand}}}"

    def filters(self) -> dict[str, str]:
        """Browse filter pairs for this slice.

        The price filter requires priceCurrency alongside it, and only
        fixed-price supply is enumerable this way (auctions move).
        """
        filters: dict[str, str] = {}
        if self.price_band is not None:
            filters["price"] = self.price_band.filter_value
            filters["priceCurrency"] = self.currency
        return filters

    def offsets(self, limit: int = BROWSE_MAX_LIMIT) -> tuple[int, ...]:
        """Every offset this slice may request, honoring the caps.

        An offset is included only when offset is at most 9999 and
        offset plus limit is at most 10,000, so no planned request can
        exceed the documented pagination ceiling.
        """
        if limit <= 0 or limit > BROWSE_MAX_LIMIT:
            raise ValueError(
                f"limit must be between 1 and {BROWSE_MAX_LIMIT} (documented Browse "
                f"maximum); got {limit}."
            )
        ceiling = min(self.max_results, BROWSE_MAX_RESULTS_PER_QUERY)
        offsets: list[int] = []
        offset = 0
        while offset <= BROWSE_MAX_OFFSET and offset + limit <= ceiling:
            offsets.append(offset)
            offset += limit
        return tuple(offsets)

    def max_pages(self, limit: int = BROWSE_MAX_LIMIT) -> int:
        return len(self.offsets(limit))

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "category_id": self.category_id,
            "brand": self.brand,
            "price_band": self.price_band.label if self.price_band else None,
            "price_filter": self.price_band.filter_value if self.price_band else None,
            "q": self.q,
            "query": self.query,
            "aspect_filter": self.aspect_filter,
            "currency": self.currency,
            "depth": self.depth,
            "estimated_total": self.estimated_total,
            "truncation_risk": self.truncation_risk,
            "max_results": self.max_results,
        }


@dataclass(frozen=True)
class SlicePlan:
    """A slicing plan plus what it does and does not cover."""

    slices: tuple[BrowseSlice, ...]
    categories: tuple[str, ...] = ()
    brands: tuple[str, ...] = ()
    bands: tuple[PriceBand, ...] = ()
    limit: int = BROWSE_MAX_LIMIT
    max_results_per_slice: int = BROWSE_MAX_RESULTS_PER_QUERY
    coverage_notes: tuple[str, ...] = ()

    def __len__(self) -> int:
        return len(self.slices)

    def __iter__(self) -> Iterator[BrowseSlice]:
        return iter(self.slices)

    @property
    def max_calls(self) -> int:
        """Calls this plan would spend if every slice paginated fully."""
        return sum(slice_.max_pages(self.limit) for slice_ in self.slices)

    @property
    def max_rows(self) -> int:
        """Item summaries this plan could reach, at the documented caps."""
        return self.max_calls * self.limit

    @property
    def truncation_risks(self) -> tuple[BrowseSlice, ...]:
        return tuple(s for s in self.slices if s.truncation_risk)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "provider": "ebay",
            "api": "buy_browse_v1_item_summary_search",
            "categories": list(self.categories),
            "brands": list(self.brands),
            "price_bands": [band.label for band in self.bands],
            "limit": self.limit,
            "max_results_per_slice": self.max_results_per_slice,
            "browse_caps": {
                "max_limit": BROWSE_MAX_LIMIT,
                "max_offset": BROWSE_MAX_OFFSET,
                "max_results_per_query": BROWSE_MAX_RESULTS_PER_QUERY,
            },
            "slice_count": len(self.slices),
            "max_calls": self.max_calls,
            "max_rows": self.max_rows,
            "truncation_risk_count": len(self.truncation_risks),
            "coverage_notes": list(self.coverage_notes),
            "slices": [s.to_json_dict() for s in self.slices],
        }


def _estimate_for(
    estimates: Mapping[Any, int] | None, key: tuple[str | None, ...]
) -> int | None:
    """Look up a known result count for a partial slice key.

    Accepts tuple keys, and for the single-element case also a bare
    string, so a caller can pass {"11450": 240000} or
    {("11450", "Nike"): 12000}.
    """
    if not estimates:
        return None
    if key in estimates:
        return int(estimates[key])
    if len(key) == 1 and key[0] in estimates:
        return int(estimates[key[0]])
    return None


def plan_slices(
    categories: Sequence[str] = (),
    *,
    brands: Sequence[str] = (),
    bands: Sequence[PriceBand] = (),
    q: str | None = None,
    currency: str = "USD",
    estimates: Mapping[Any, int] | None = None,
    max_results_per_slice: int = BROWSE_MAX_RESULTS_PER_QUERY,
    limit: int = BROWSE_MAX_LIMIT,
) -> SlicePlan:
    """Slice the query space so every slice fits under the offset cap.

    Pure function: no network, no credentials, no clock. Splitting goes
    category, then brand, then price band, which is the order the Browse
    ceiling forces (a category is the coarsest filter Browse indexes, a
    brand aspect is next, and price is the only dimension that can be
    tiled exhaustively).

    estimates optionally supplies known result counts (the total field
    from a previous Browse response) keyed by (category_id,) or
    (category_id, brand). A coarse slice whose estimate already fits
    under max_results_per_slice is kept whole and NOT split, which saves
    calls; a slice with no estimate is split as far as the requested
    dimensions allow, because an unmeasured slice must not be assumed
    small. A slice whose estimate still exceeds the ceiling at maximum
    depth is flagged truncation_risk.

    Raises ValueError when limit or max_results_per_slice would exceed
    the documented caps, so an impossible plan can never be built.
    """
    if limit <= 0 or limit > BROWSE_MAX_LIMIT:
        raise ValueError(
            f"limit must be between 1 and {BROWSE_MAX_LIMIT} (documented Browse "
            f"maximum); got {limit}."
        )
    if max_results_per_slice <= 0 or max_results_per_slice > BROWSE_MAX_RESULTS_PER_QUERY:
        raise ValueError(
            f"max_results_per_slice must be between 1 and "
            f"{BROWSE_MAX_RESULTS_PER_QUERY} (offset {BROWSE_MAX_OFFSET} plus limit); "
            f"got {max_results_per_slice}."
        )
    if brands and not categories:
        raise ValueError(
            "brand slicing needs categories: Browse aspect filtering is scoped to a "
            "category, and an uncategorized brand query cannot be bounded."
        )

    category_list = tuple(dict.fromkeys(str(c) for c in categories))
    brand_list = tuple(dict.fromkeys(str(b) for b in brands))
    band_list = tuple(bands)
    slices: list[BrowseSlice] = []
    notes: list[str] = [PAGINATION_DRIFT_NOTE]
    if brand_list:
        notes.append(BRAND_COVERAGE_NOTE)

    def emit(
        category_id: str | None,
        brand: str | None,
        band: PriceBand | None,
        depth: str,
        estimate: int | None,
        truncation_risk: bool,
    ) -> None:
        slices.append(
            BrowseSlice(
                category_id=category_id,
                brand=brand,
                price_band=band,
                q=q,
                currency=currency,
                depth=depth,
                estimated_total=estimate,
                truncation_risk=truncation_risk,
                max_results=max_results_per_slice,
            )
        )

    def expand_bands(category_id: str | None, brand: str | None, depth_estimate: int | None) -> None:
        for band in band_list:
            key = (category_id, brand, band.label)
            estimate = _estimate_for(estimates, key)
            emit(
                category_id,
                brand,
                band,
                "price",
                estimate,
                truncation_risk=estimate is not None and estimate > max_results_per_slice,
            )
        if not band_list:
            emit(
                category_id,
                brand,
                None,
                "brand" if brand else "category",
                depth_estimate,
                truncation_risk=(
                    depth_estimate is not None and depth_estimate > max_results_per_slice
                ),
            )

    def expand_category(category_id: str | None) -> None:
        category_estimate = _estimate_for(estimates, (category_id,))
        if category_estimate is not None and category_estimate <= max_results_per_slice:
            emit(category_id, None, None, "category", category_estimate, False)
            return
        if not brand_list:
            expand_bands(category_id, None, category_estimate)
            return
        for brand in brand_list:
            brand_estimate = _estimate_for(estimates, (category_id, brand))
            if brand_estimate is not None and brand_estimate <= max_results_per_slice:
                emit(category_id, brand, None, "brand", brand_estimate, False)
                continue
            expand_bands(category_id, brand, brand_estimate)

    if category_list:
        for category_id in category_list:
            expand_category(category_id)
    else:
        expand_category(None)

    return SlicePlan(
        slices=tuple(slices),
        categories=category_list,
        brands=brand_list,
        bands=band_list,
        limit=limit,
        max_results_per_slice=max_results_per_slice,
        coverage_notes=tuple(notes),
    )


@dataclass
class CallBudget:
    """A hard daily call allowance, spent one API call at a time.

    The Browse API publishes a per-application daily call limit. The
    harvester spends this budget before each call and stops cleanly when
    it is gone, rather than discovering the limit by being throttled.
    """

    limit: int = DEFAULT_DAILY_CALL_BUDGET
    used: int = 0

    def __post_init__(self) -> None:
        if self.limit < 0:
            raise ValueError(f"call budget cannot be negative; got {self.limit}")

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit

    @property
    def consumed_fraction(self) -> float:
        return 0.0 if self.limit == 0 else self.used / self.limit

    def spend(self, calls: int = 1) -> bool:
        """Reserve calls. Returns False and spends nothing when short."""
        if calls <= 0:
            return True
        if self.used + calls > self.limit:
            return False
        self.used += calls
        return True

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "used": self.used,
            "remaining": self.remaining,
            "consumed_fraction": round(self.consumed_fraction, 6),
            "exhausted": self.exhausted,
        }


@dataclass
class SliceOutcome:
    """What one slice actually produced."""

    label: str
    key: tuple[str | None, str | None, str | None, str | None]
    calls: int = 0
    rows: int = 0
    duplicates: int = 0
    reported_total: int | None = None
    pages_available: int = 0
    exhausted_pages: bool = False
    truncated: bool = False
    stopped_reason: str | None = None

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "calls": self.calls,
            "rows": self.rows,
            "duplicates": self.duplicates,
            "reported_total": self.reported_total,
            "pages_available": self.pages_available,
            "exhausted_pages": self.exhausted_pages,
            "truncated": self.truncated,
            "stopped_reason": self.stopped_reason,
        }


@dataclass
class HarvestReport:
    """Provenance and budget accounting for one harvest run."""

    budget: CallBudget
    slices_planned: int = 0
    slices_started: int = 0
    slices_completed: int = 0
    calls_made: int = 0
    rows_yielded: int = 0
    rows_written: int = 0
    duplicates: int = 0
    budget_exhausted: bool = False
    stopped_reason: str | None = None
    retry_after: float | None = None
    lake_writer: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    outcomes: list[SliceOutcome] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def add_note(self, note: str) -> None:
        if note not in self.notes:
            self.notes.append(note)

    @property
    def truncated_slices(self) -> list[SliceOutcome]:
        return [outcome for outcome in self.outcomes if outcome.truncated]

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "provider": "ebay",
            "api": "buy_browse_v1_item_summary_search",
            "budget": self.budget.to_json_dict(),
            "slices_planned": self.slices_planned,
            "slices_started": self.slices_started,
            "slices_completed": self.slices_completed,
            "calls_made": self.calls_made,
            "rows_yielded": self.rows_yielded,
            "rows_written": self.rows_written,
            "duplicates": self.duplicates,
            "budget_exhausted": self.budget_exhausted,
            "stopped_reason": self.stopped_reason,
            "retry_after": self.retry_after,
            "lake_writer": self.lake_writer,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "truncated_slice_count": len(self.truncated_slices),
            "outcomes": [outcome.to_json_dict() for outcome in self.outcomes],
            "notes": list(self.notes),
        }


@dataclass
class HarvestResult:
    """Report plus the rows, when no lake writer took them."""

    report: HarvestReport
    rows: list[dict] = field(default_factory=list)


def _default_call_budget(explicit: int | None) -> CallBudget:
    if explicit is not None:
        return CallBudget(limit=int(explicit))
    raw = os.environ.get(ENV_DAILY_CALL_BUDGET)
    if raw:
        try:
            return CallBudget(limit=int(raw))
        except ValueError as exc:
            raise ValueError(
                f"{ENV_DAILY_CALL_BUDGET} must be an integer number of calls; "
                f"got {raw!r}."
            ) from exc
    return CallBudget(limit=DEFAULT_DAILY_CALL_BUDGET)


def _resolve_lake_writer(writer: Any) -> tuple[Any, str | None, str | None]:
    """Resolve a lake writer without importing the lake package eagerly.

    Returns (writer, name, note).

    Lake writing is OPT-IN: writer None or False returns rows in memory
    and writes nothing, because persisting Parquet to disk is a side
    effect a caller should ask for rather than inherit from a default.
    Pass writer=True to use fmi.lake.writer.LakeWriter with its default
    root, or pass any object exposing write_batch/write_intake_rows to
    use that instead.
    """
    if writer is False or writer is None:
        return (
            None,
            None,
            "no lake writer requested; rows are returned in memory (pass "
            "writer=True to persist through fmi.lake.writer.LakeWriter)",
        )
    if writer is not True:
        return writer, type(writer).__name__, None
    try:
        from fmi.lake.writer import LakeWriter  # type: ignore[import-not-found]
    except ImportError:
        return (
            None,
            None,
            "fmi.lake.writer.LakeWriter is not available; rows are returned in memory",
        )
    try:
        instance = LakeWriter()
    except (TypeError, ValueError, OSError) as exc:
        return (
            None,
            None,
            f"fmi.lake.writer.LakeWriter needs explicit arguments ({exc}); rows are "
            "returned in memory",
        )
    return instance, type(instance).__name__, None


def _write_rows(writer: Any, rows: Sequence[dict]) -> int:
    """Hand rows to a lake writer through whichever method it exposes.

    fmi.lake.writer.LakeWriter takes the table name first
    (write_batch(table, rows)), so that signature is tried before the
    bare row-only names a simpler injected writer may expose. Bulk eBay
    Browse rows are active asks observed at a point in time, so they land
    in the listing_snapshots table of the lake.
    """
    write_batch = getattr(writer, "write_batch", None)
    if callable(write_batch):
        result = write_batch(LAKE_TABLE, rows)
        written = getattr(result, "rows", None)
        if isinstance(written, int):
            return written
        return len(rows)
    for name in ("write_intake_rows", "write_rows", "append_intake_rows", "write"):
        method = getattr(writer, name, None)
        if callable(method):
            result = method(rows)
            if isinstance(result, int):
                return result
            return len(rows)
    raise AttributeError(
        f"{type(writer).__name__} exposes no row-writing method "
        "(write_batch, write_intake_rows, write_rows, append_intake_rows or write)"
    )


class EbayBulkHarvester:
    """Budgeted, sliced Browse harvest.

    Credentials come strictly from the environment: the injected or
    default EbayBrowseClient reads EBAY_OAUTH_TOKEN and raises
    MissingCredentialsError naming that variable when it is absent. No
    token is logged, persisted or written into any report.

    Rate discipline: calls to api.ebay.com are serialized through a
    DomainRateLimiter with a fixed delay, the daily call budget is spent
    before each call, and an exhausted budget stops the harvest exactly
    at the cap. A 403 (AccessBlockedError) stops the run as a stop
    condition and a 429 (RateLimitedError) stops it to be deferred, per
    Collection Standard steps 12 and 13.
    """

    def __init__(
        self,
        client: EbayBrowseClient | None = None,
        *,
        oauth_token: str | None = None,
        marketplace_id: str = "EBAY_US",
        transport: httpx.BaseTransport | None = None,
        daily_call_budget: int | None = None,
        limit: int = BROWSE_MAX_LIMIT,
        delay_seconds: float = 1.0,
        sort: str | None = None,
        rate_limiter: Any | None = None,
        search: Callable[..., dict] | None = None,
    ) -> None:
        if limit <= 0 or limit > BROWSE_MAX_LIMIT:
            raise ValueError(
                f"limit must be between 1 and {BROWSE_MAX_LIMIT} (documented Browse "
                f"maximum); got {limit}."
            )
        self._client = client or EbayBrowseClient(
            oauth_token, marketplace_id=marketplace_id, transport=transport
        )
        self._limit = int(limit)
        self._sort = sort
        self._search = search
        self.budget = _default_call_budget(daily_call_budget)
        if rate_limiter is None:
            from fmi.capture.rate_limit import DomainRateLimiter

            rate_limiter = DomainRateLimiter(delay_seconds=delay_seconds)
        self._rate_limiter = rate_limiter

    @property
    def client(self) -> EbayBrowseClient:
        return self._client

    @property
    def limit(self) -> int:
        return self._limit

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> EbayBulkHarvester:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _call(self, slice_: BrowseSlice, offset: int) -> dict:
        """One budgeted, rate-limited Browse search call."""
        if self._search is not None:
            return self._search(
                q=slice_.query,
                filters=slice_.filters(),
                category_ids=slice_.category_id,
                limit=self._limit,
                offset=offset,
                sort=self._sort,
                aspect_filter=slice_.aspect_filter,
            )
        with self._rate_limiter.acquire(EBAY_API_DOMAIN):
            return self._client.search(
                slice_.query or "",
                slice_.filters(),
                category_ids=slice_.category_id,
                limit=self._limit,
                offset=offset,
                sort=self._sort,
            )

    def iter_rows(
        self,
        plan: SlicePlan | Iterable[BrowseSlice],
        *,
        report: HarvestReport | None = None,
        observed_at: str | None = None,
        max_rows: int | None = None,
    ) -> Iterator[dict]:
        """Stream intake rows across a plan, spending the call budget.

        A generator: rows arrive as pages arrive, so a million-row
        harvest never materializes in memory. The report is updated in
        place and is complete once the iterator finishes.
        """
        slices = tuple(plan)
        active = report if report is not None else HarvestReport(budget=self.budget)
        active.slices_planned = len(slices)
        active.started_at = active.started_at or _utc_now_iso()
        if isinstance(plan, SlicePlan):
            for note in plan.coverage_notes:
                active.add_note(note)
        observed = observed_at or _utc_now_iso()
        total_rows = 0

        for slice_ in slices:
            outcome = SliceOutcome(
                label=slice_.label,
                key=slice_.key,
                pages_available=slice_.max_pages(self._limit),
            )
            active.outcomes.append(outcome)
            active.slices_started += 1
            seen: set[str] = set()
            stop_run = False

            for index, offset in enumerate(slice_.offsets(self._limit)):
                if not self.budget.spend(1):
                    active.budget_exhausted = True
                    active.stopped_reason = "budget_exhausted"
                    outcome.stopped_reason = "budget_exhausted"
                    stop_run = True
                    break
                active.calls_made += 1
                outcome.calls += 1
                try:
                    payload = self._call(slice_, offset)
                except MissingCredentialsError:
                    # A missing credential is a configuration fault, not a
                    # per-slice API hiccup. MissingCredentialsError
                    # subclasses ApiError, so without this branch the
                    # generic handler below would swallow it and quietly
                    # log "api_error" for every slice while harvesting
                    # nothing. Fail loudly instead.
                    raise
                except AccessBlockedError as exc:
                    active.stopped_reason = "access_blocked"
                    outcome.stopped_reason = "access_blocked"
                    active.add_note(str(exc))
                    stop_run = True
                    break
                except RateLimitedError as exc:
                    active.stopped_reason = "rate_limited"
                    active.retry_after = exc.retry_after
                    outcome.stopped_reason = "rate_limited"
                    stop_run = True
                    break
                except ApiError as exc:
                    outcome.stopped_reason = f"api_error: {exc}"
                    active.add_note(f"{slice_.label}: {exc}")
                    break

                if index == 0:
                    total = payload.get("total")
                    if isinstance(total, int):
                        outcome.reported_total = total
                        if total > slice_.max_results:
                            outcome.truncated = True

                items = payload.get("itemSummaries") or []
                for item in items:
                    listing_id = item.get("itemId")
                    if listing_id is not None:
                        if listing_id in seen:
                            outcome.duplicates += 1
                            active.duplicates += 1
                            continue
                        seen.add(str(listing_id))
                    row = map_item_to_intake_row(item, observed_at=observed)
                    outcome.rows += 1
                    active.rows_yielded += 1
                    total_rows += 1
                    yield row
                    if max_rows is not None and total_rows >= max_rows:
                        active.stopped_reason = active.stopped_reason or "max_rows"
                        active.completed_at = _utc_now_iso()
                        return

                if len(items) < self._limit:
                    outcome.exhausted_pages = True
                    break

                # Stop on the reported total as well as on a short page.
                # When the slice size is an exact multiple of the page
                # limit there is no short page to detect, and paginating
                # blindly spends one wasted call per slice on an empty
                # response. At plan scale (hundreds of slices per day
                # against a fixed call allowance) that waste is real
                # budget, so trust the total the first page reported.
                reported_total = outcome.reported_total
                if (
                    isinstance(reported_total, int)
                    and offset + len(items) >= reported_total
                ):
                    outcome.exhausted_pages = True
                    break
            else:
                outcome.exhausted_pages = True

            if outcome.stopped_reason is None:
                active.slices_completed += 1
            if stop_run:
                break

        active.completed_at = _utc_now_iso()

    def harvest(
        self,
        plan: SlicePlan | Iterable[BrowseSlice],
        *,
        observed_at: str | None = None,
        max_rows: int | None = None,
        writer: Any | None = None,
        batch_size: int = 5_000,
    ) -> HarvestResult:
        """Run a plan to completion, writing to the lake when available.

        Rows go to fmi.lake.writer.LakeWriter in batches when it can be
        imported and constructed; otherwise they are returned on the
        result, so the harvester degrades cleanly instead of failing.
        """
        report = HarvestReport(budget=self.budget, started_at=_utc_now_iso())
        resolved_writer, name, note = _resolve_lake_writer(writer)
        report.lake_writer = name
        if note:
            report.add_note(note)
        result = HarvestResult(report=report)

        batch: list[dict] = []
        for row in self.iter_rows(
            plan, report=report, observed_at=observed_at, max_rows=max_rows
        ):
            if resolved_writer is None:
                result.rows.append(row)
                continue
            batch.append(row)
            if len(batch) >= batch_size:
                report.rows_written += _write_rows(resolved_writer, batch)
                batch = []
        if batch and resolved_writer is not None:
            report.rows_written += _write_rows(resolved_writer, batch)
        flush = getattr(resolved_writer, "flush", None) if resolved_writer else None
        if callable(flush):
            flush()
        return result

    def estimate_totals(
        self,
        plan: SlicePlan | Iterable[BrowseSlice],
    ) -> dict[tuple[str | None, str | None, str | None, str | None], int | None]:
        """Spend one call per slice to read Browse's reported total.

        Cheap reconnaissance for feeding estimates back into
        plan_slices: limit=1 pages are still one call each, so the budget
        is spent and reported the same way.
        """
        totals: dict[tuple[str | None, str | None, str | None, str | None], int | None] = {}
        for slice_ in plan:
            if not self.budget.spend(1):
                break
            payload = self._call(slice_, 0)
            total = payload.get("total")
            totals[slice_.key] = total if isinstance(total, int) else None
        return totals

    def budget_report(self) -> dict[str, Any]:
        """Current budget consumption, for logging a run's cost."""
        return self.budget.to_json_dict()


def plan_for_daily_budget(
    plan: SlicePlan,
    *,
    budget: int = DEFAULT_DAILY_CALL_BUDGET,
    limit: int = BROWSE_MAX_LIMIT,
) -> int:
    """Days this plan needs at a given daily call allowance."""
    if budget <= 0:
        raise ValueError(f"budget must be positive; got {budget}")
    calls = sum(slice_.max_pages(limit) for slice_ in plan)
    return math.ceil(calls / budget)
