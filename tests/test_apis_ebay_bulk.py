"""Tests for the sliced, budgeted eBay Browse harvester.

All HTTP goes through httpx.MockTransport; nothing touches the network,
and plan_slices is exercised as a pure function with no client at all.
Coverage:

- plan_slices tiles the query space without overlap, keeps categories a
  partition, prunes with known estimates, and can never emit a slice
  whose pagination would breach the documented offset cap;
- the daily call budget stops the harvest exactly at the cap instead of
  hammering the API;
- 403 and 429 stop the run per Collection Standard steps 12 and 13;
- rows go through the shared Browse mapping (active asks, never sales);
- the lake writer is optional: rows come back in memory when it is
  absent and are written in batches when it is present;
- a missing credential raises the actionable error naming the exact
  environment variable.
"""

from __future__ import annotations

import math
import types

import httpx
import pytest

from fmi.capture.apis import AccessBlockedError, MissingCredentialsError
from fmi.capture.apis.ebay import EbayBrowseClient
from fmi.capture.apis.ebay_bulk import (
    BROWSE_MAX_LIMIT,
    BROWSE_MAX_OFFSET,
    BROWSE_MAX_RESULTS_PER_QUERY,
    DEFAULT_DAILY_CALL_BUDGET,
    ENV_DAILY_CALL_BUDGET,
    BrowseSlice,
    CallBudget,
    EbayBulkHarvester,
    PriceBand,
    plan_for_daily_budget,
    plan_slices,
    price_bands,
)

CATEGORIES = ("57988", "11450", "15709")
BRANDS = ("Raf Simons", "Palace", "Nike")


class FakeLimiter:
    """DomainRateLimiter stand-in: records domains, never sleeps."""

    def __init__(self) -> None:
        self.domains: list[str] = []

    def acquire(self, domain: str):
        self.domains.append(domain)
        from contextlib import nullcontext

        return nullcontext()


def _summary(index: int) -> dict:
    return {
        "itemId": f"v1|{index}|0",
        "title": f"Listing {index}",
        "price": {"value": f"{100 + index}.00", "currency": "USD"},
        "itemLocation": {"country": "US", "stateOrProvince": "Oregon"},
        "itemEndDate": "2026-08-01T00:00:00.000Z",
    }


class BrowseServer:
    """MockTransport handler paging synthetic Browse results."""

    def __init__(self, total: int = 1_000, *, status: int = 200, headers: dict | None = None):
        self.total = total
        self.status = status
        self.headers = headers or {}
        self.requests: list[httpx.Request] = []

    @property
    def offsets(self) -> list[int]:
        return [int(request.url.params["offset"]) for request in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"errors": []}, headers=self.headers)
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params.get("limit", BROWSE_MAX_LIMIT))
        items = [_summary(i) for i in range(offset, min(offset + limit, self.total))]
        return httpx.Response(200, json={"total": self.total, "itemSummaries": items})


def _harvester(server, **kwargs) -> EbayBulkHarvester:
    client = EbayBrowseClient("test-token", transport=httpx.MockTransport(server))
    kwargs.setdefault("rate_limiter", FakeLimiter())
    return EbayBulkHarvester(client, **kwargs)


# ------------------------------------------------------------------ price bands


def test_price_bands_tile_the_whole_range_without_overlap_or_gap():
    bands = price_bands((0, 25, 50, 100))
    assert [band.label for band in bands] == [
        "0.00-24.99",
        "25.00-49.99",
        "50.00-99.99",
        "100.00+",
    ]
    assert bands[0].min_cents == 0
    for previous, current in zip(bands, bands[1:]):
        # Inclusive Browse ranges: adjacent bands differ by exactly one cent.
        assert previous.max_cents is not None
        assert current.min_cents == previous.max_cents + 1
    assert bands[-1].max_cents is None
    # Every price on the cent grid falls in exactly one band.
    for cents in (0, 1, 2499, 2500, 4999, 5000, 9999, 10_000, 999_999):
        matches = [band for band in bands if band.contains_cents(cents)]
        assert len(matches) == 1, cents


def test_price_band_filter_syntax_carries_currency_requirement():
    band = PriceBand(min_cents=2500, max_cents=4999)
    assert band.filter_value == "[25.00..49.99]"
    assert PriceBand(min_cents=250_000).filter_value == "[2500.00..]"
    slice_ = BrowseSlice(category_id="11450", price_band=band, currency="USD")
    # Browse requires priceCurrency whenever price is filtered.
    assert slice_.filters() == {"price": "[25.00..49.99]", "priceCurrency": "USD"}


def test_price_bands_reject_unsorted_edges_and_insert_the_zero_floor():
    with pytest.raises(ValueError, match="strictly increasing"):
        price_bands((0, 50, 25))
    with pytest.raises(ValueError, match="non-negative"):
        price_bands((-5, 25))
    bands = price_bands((25, 50))
    assert bands[0].min_cents == 0 and bands[0].max_cents == 2499


# ------------------------------------------------------------------ plan_slices


def test_plan_slices_is_pure_and_needs_no_client_or_network():
    plan = plan_slices(CATEGORIES, brands=BRANDS, bands=price_bands((0, 100)))
    assert len(plan) == len(CATEGORIES) * len(BRANDS) * 2
    assert plan.categories == CATEGORIES
    assert plan.brands == BRANDS


def test_plan_covers_every_category_exactly_once_with_no_duplicate_slices():
    plan = plan_slices(CATEGORIES, brands=BRANDS, bands=price_bands((0, 50, 250)))
    keys = [slice_.key for slice_ in plan]
    assert len(keys) == len(set(keys)), "overlapping slices would double count supply"
    planned_categories = {slice_.category_id for slice_ in plan}
    assert planned_categories == set(CATEGORIES)
    # Within each (category, brand) subtree the bands are the full tiling.
    expected_bands = {band.label for band in price_bands((0, 50, 250))}
    for category in CATEGORIES:
        for brand in BRANDS:
            labels = {
                slice_.price_band.label
                for slice_ in plan
                if slice_.category_id == category and slice_.brand == brand
            }
            assert labels == expected_bands


def test_no_planned_slice_can_breach_the_documented_offset_cap():
    plan = plan_slices(CATEGORIES, brands=BRANDS, bands=price_bands((0, 100)))
    for slice_ in plan:
        offsets = slice_.offsets(plan.limit)
        assert offsets[0] == 0
        assert max(offsets) <= BROWSE_MAX_OFFSET
        for offset in offsets:
            assert offset + plan.limit <= BROWSE_MAX_RESULTS_PER_QUERY
        assert len(offsets) == BROWSE_MAX_RESULTS_PER_QUERY // plan.limit
        assert slice_.max_results <= BROWSE_MAX_RESULTS_PER_QUERY


def test_offsets_respect_a_smaller_ceiling_and_reject_illegal_limits():
    slice_ = BrowseSlice(category_id="11450", max_results=1_000)
    assert slice_.offsets(200) == tuple(range(0, 1_000, 200))
    with pytest.raises(ValueError, match="documented Browse"):
        slice_.offsets(500)
    with pytest.raises(ValueError, match="documented Browse"):
        plan_slices(CATEGORIES, limit=201)
    with pytest.raises(ValueError, match="offset"):
        plan_slices(CATEGORIES, max_results_per_slice=BROWSE_MAX_RESULTS_PER_QUERY + 1)


def test_known_estimates_prune_slices_that_already_fit():
    plan = plan_slices(
        CATEGORIES,
        brands=BRANDS,
        bands=price_bands((0, 100)),
        estimates={("57988",): 4_000},
    )
    small = [slice_ for slice_ in plan if slice_.category_id == "57988"]
    # A category proven to fit under the cap is kept whole: one slice, and
    # therefore no overlap with brand or band children.
    assert len(small) == 1
    assert small[0].depth == "category"
    assert small[0].brand is None and small[0].price_band is None
    assert small[0].estimated_total == 4_000
    assert small[0].truncation_risk is False
    others = [slice_ for slice_ in plan if slice_.category_id != "57988"]
    assert len(others) == 2 * len(BRANDS) * 2


def test_brand_level_estimates_stop_the_split_before_price_bands():
    plan = plan_slices(
        ("11450",),
        brands=("Palace",),
        bands=price_bands((0, 100)),
        estimates={("11450",): 500_000, ("11450", "Palace"): 900},
    )
    assert len(plan) == 1
    assert plan.slices[0].depth == "brand"
    assert plan.slices[0].price_band is None


def test_unmeasured_slices_are_split_as_deep_as_the_dimensions_allow():
    # No estimates means no proof of smallness, so nothing is assumed.
    plan = plan_slices(("11450",), brands=("Palace",), bands=price_bands((0, 100)))
    assert [slice_.depth for slice_ in plan] == ["price", "price"]
    assert all(slice_.estimated_total is None for slice_ in plan)
    assert plan.truncation_risks == ()


def test_a_slice_still_over_the_cap_at_max_depth_is_flagged_not_hidden():
    plan = plan_slices(
        ("11450",),
        brands=("Nike",),
        bands=price_bands((0, 100)),
        estimates={("11450", "Nike", "0.00-99.99"): 250_000},
    )
    flagged = plan.truncation_risks
    assert len(flagged) == 1
    assert flagged[0].price_band is not None
    assert flagged[0].price_band.label == "0.00-99.99"
    assert flagged[0].estimated_total == 250_000
    assert plan.to_json_dict()["truncation_risk_count"] == 1


def test_brand_slicing_declares_that_it_is_not_a_partition():
    plan = plan_slices(CATEGORIES, brands=BRANDS)
    notes = " ".join(plan.coverage_notes)
    assert "no negation filter" in notes
    assert "never as a census" in notes
    # Without brands the note is absent, because bands do tile completely.
    assert all("negation" not in note for note in plan_slices(CATEGORIES).coverage_notes)


def test_brand_slicing_requires_categories():
    with pytest.raises(ValueError, match="brand slicing needs categories"):
        plan_slices((), brands=BRANDS)


def test_brand_slice_exposes_both_query_and_strict_aspect_filter():
    slice_ = BrowseSlice(category_id="11450", brand="Palace", q="jacket")
    assert slice_.query == "jacket Palace"
    assert slice_.aspect_filter == "11450:Brand:{Palace}"
    # Browse cannot aspect-filter without a category context.
    assert BrowseSlice(brand="Palace").aspect_filter is None


def test_plan_reaches_far_more_than_one_query_can():
    plan = plan_slices(CATEGORIES, brands=BRANDS, bands=price_bands())
    reach = plan.max_rows
    assert reach == len(plan) * BROWSE_MAX_RESULTS_PER_QUERY
    # The whole point: one query tops out at 10,000 results.
    assert reach > 50 * BROWSE_MAX_RESULTS_PER_QUERY
    assert plan.max_calls == len(plan) * (BROWSE_MAX_RESULTS_PER_QUERY // BROWSE_MAX_LIMIT)
    # Days needed is derived from the plan, not a hardcoded guess: this plan
    # is 72 slices x 50 pages = 3,600 calls, which fits inside one day's
    # 5,000-call allowance.
    expected_days = math.ceil(plan.max_calls / DEFAULT_DAILY_CALL_BUDGET)
    assert plan_for_daily_budget(plan, budget=DEFAULT_DAILY_CALL_BUDGET) == expected_days
    # A tighter allowance must need strictly more days (the budget actually
    # drives the answer rather than being ignored).
    assert plan_for_daily_budget(plan, budget=500) == math.ceil(plan.max_calls / 500)
    assert plan_for_daily_budget(plan, budget=500) > expected_days
    with pytest.raises(ValueError, match="budget must be positive"):
        plan_for_daily_budget(plan, budget=0)


def test_plan_json_records_the_documented_caps_for_provenance():
    payload = plan_slices(("11450",), bands=price_bands((0, 100))).to_json_dict()
    assert payload["browse_caps"] == {
        "max_limit": BROWSE_MAX_LIMIT,
        "max_offset": BROWSE_MAX_OFFSET,
        "max_results_per_query": BROWSE_MAX_RESULTS_PER_QUERY,
    }
    assert payload["slice_count"] == 2
    assert payload["slices"][0]["price_filter"] == "[0.00..99.99]"


def test_plan_without_categories_still_yields_one_slice_per_band():
    plan = plan_slices(bands=price_bands((0, 100)))
    assert [slice_.category_id for slice_ in plan] == [None, None]
    assert len(plan) == 2


# ----------------------------------------------------------------- call budget


def test_call_budget_arithmetic_and_reporting():
    budget = CallBudget(limit=3)
    assert budget.remaining == 3 and not budget.exhausted
    assert budget.spend() and budget.spend(2)
    assert budget.exhausted and budget.remaining == 0
    assert budget.spend() is False
    assert budget.used == 3, "a refused call must not be charged"
    assert budget.to_json_dict() == {
        "limit": 3,
        "used": 3,
        "remaining": 0,
        "consumed_fraction": 1.0,
        "exhausted": True,
    }
    with pytest.raises(ValueError, match="negative"):
        CallBudget(limit=-1)


def test_default_budget_comes_from_the_documented_allowance(monkeypatch):
    monkeypatch.delenv(ENV_DAILY_CALL_BUDGET, raising=False)
    harvester = _harvester(BrowseServer())
    assert harvester.budget.limit == DEFAULT_DAILY_CALL_BUDGET


def test_budget_can_be_overridden_from_the_environment(monkeypatch):
    monkeypatch.setenv(ENV_DAILY_CALL_BUDGET, "42")
    assert _harvester(BrowseServer()).budget.limit == 42
    monkeypatch.setenv(ENV_DAILY_CALL_BUDGET, "many")
    with pytest.raises(ValueError, match=ENV_DAILY_CALL_BUDGET):
        _harvester(BrowseServer())


def test_budget_stops_the_harvest_exactly_at_the_cap():
    server = BrowseServer(total=1_000_000)
    harvester = _harvester(server, daily_call_budget=7, limit=10)
    plan = plan_slices(CATEGORIES, bands=price_bands((0, 100)))
    result = harvester.harvest(plan)
    report = result.report

    # Exactly seven calls were made: not six, not eight.
    assert len(server.requests) == 7
    assert report.calls_made == 7
    assert harvester.budget.used == 7
    assert harvester.budget.remaining == 0
    assert report.budget_exhausted is True
    assert report.stopped_reason == "budget_exhausted"
    assert report.rows_yielded == 70
    assert len(result.rows) == 70
    # The plan was far bigger than the budget; the rest is simply not run.
    assert report.slices_planned == 6
    assert report.slices_started < report.slices_planned + 1
    assert report.budget.to_json_dict()["consumed_fraction"] == 1.0


def test_exhausted_budget_makes_no_call_at_all():
    server = BrowseServer()
    harvester = _harvester(server, daily_call_budget=0, limit=10)
    result = harvester.harvest(plan_slices(("11450",)))
    assert server.requests == []
    assert result.rows == []
    assert result.report.budget_exhausted is True
    assert result.report.stopped_reason == "budget_exhausted"


def test_budget_report_exposes_consumption():
    server = BrowseServer(total=50)
    harvester = _harvester(server, daily_call_budget=100, limit=10)
    harvester.harvest(plan_slices(("11450",)))
    consumption = harvester.budget_report()
    assert consumption["used"] == 5
    assert consumption["remaining"] == 95
    assert 0 < consumption["consumed_fraction"] < 1


# --------------------------------------------------------------- pagination


def test_pagination_walks_offsets_and_stops_on_a_short_page():
    server = BrowseServer(total=45)
    harvester = _harvester(server, limit=20)
    result = harvester.harvest(plan_slices(("11450",)))
    assert server.offsets == [0, 20, 40]
    assert len(result.rows) == 45
    outcome = result.report.outcomes[0]
    assert outcome.rows == 45
    assert outcome.reported_total == 45
    assert outcome.exhausted_pages is True
    assert outcome.truncated is False
    assert result.report.slices_completed == 1


def test_pagination_stops_at_the_offset_cap_and_reports_truncation():
    server = BrowseServer(total=500_000)
    harvester = _harvester(server, limit=BROWSE_MAX_LIMIT, daily_call_budget=10_000)
    result = harvester.harvest(plan_slices(("11450",)))
    calls = BROWSE_MAX_RESULTS_PER_QUERY // BROWSE_MAX_LIMIT
    assert len(server.requests) == calls
    assert max(server.offsets) == BROWSE_MAX_OFFSET - (BROWSE_MAX_OFFSET % BROWSE_MAX_LIMIT)
    assert max(server.offsets) + BROWSE_MAX_LIMIT <= BROWSE_MAX_RESULTS_PER_QUERY
    assert len(result.rows) == BROWSE_MAX_RESULTS_PER_QUERY
    outcome = result.report.outcomes[0]
    assert outcome.reported_total == 500_000
    assert outcome.truncated is True, "supply beyond the cap must be reported, not hidden"


def test_duplicate_listing_ids_within_a_slice_are_dropped_and_counted():
    class DriftingServer(BrowseServer):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            # Every page returns the same window: live-index drift.
            return httpx.Response(
                200, json={"total": 30, "itemSummaries": [_summary(i) for i in range(10)]}
            )

    server = DriftingServer()
    harvester = _harvester(server, limit=10)
    result = harvester.harvest(plan_slices(("11450",)))
    assert len(result.rows) == 10
    assert result.report.duplicates > 0
    assert result.report.outcomes[0].duplicates == result.report.duplicates


def test_slice_filters_and_category_reach_the_request():
    server = BrowseServer(total=5)
    harvester = _harvester(server, limit=5)
    plan = plan_slices(("11450",), brands=("Palace",), bands=price_bands((0, 100)))
    harvester.harvest(plan)
    params = server.requests[0].url.params
    assert params["category_ids"] == "11450"
    assert params["q"] == "Palace"
    assert params["filter"] == "price:[0.00..99.99],priceCurrency:USD"
    assert params["limit"] == "5"


def test_rate_limiter_serializes_calls_on_the_ebay_domain():
    limiter = FakeLimiter()
    server = BrowseServer(total=20)
    harvester = _harvester(server, limit=10, rate_limiter=limiter)
    harvester.harvest(plan_slices(("11450",)))
    assert limiter.domains == ["api.ebay.com", "api.ebay.com"]


# ------------------------------------------------------------------- row shape


def test_rows_are_active_asks_through_the_shared_browse_mapping():
    server = BrowseServer(total=1)
    harvester = _harvester(server, limit=1)
    result = harvester.harvest(
        plan_slices(("11450",)), observed_at="2026-07-26T12:00:00+00:00"
    )
    row = result.rows[0]
    assert row["source"] == "eBay"
    assert row["capture_method"] == "official_api"
    assert row["observed_at"] == "2026-07-26T12:00:00+00:00"
    assert row["listing_id"] == "v1|0|0"
    assert row["asking_price"] == "100.00"
    assert row["status"] == "active"
    # itemEndDate is lifecycle: never a sale.
    assert row["sold_at"] is None and row["sold_price"] is None


def test_iter_rows_is_a_generator_that_pages_lazily():
    server = BrowseServer(total=100)
    harvester = _harvester(server, limit=10)
    rows = harvester.iter_rows(plan_slices(("11450",)))
    assert isinstance(rows, types.GeneratorType)
    assert server.requests == []
    next(rows)
    assert len(server.requests) == 1
    next(rows)
    assert len(server.requests) == 1, "the second row comes from the page already fetched"


def test_max_rows_stops_the_stream():
    server = BrowseServer(total=1_000)
    harvester = _harvester(server, limit=10)
    result = harvester.harvest(plan_slices(("11450",)), max_rows=15)
    assert len(result.rows) == 15
    assert result.report.stopped_reason == "max_rows"
    assert len(server.requests) == 2


# ------------------------------------------------------------ stop conditions


def test_403_stops_the_run_as_a_stop_condition():
    server = BrowseServer(status=403)
    harvester = _harvester(server, daily_call_budget=50, limit=10)
    result = harvester.harvest(plan_slices(CATEGORIES))
    assert result.report.stopped_reason == "access_blocked"
    # One attempt, then stop: no retry and no further slices.
    assert len(server.requests) == 1
    assert result.report.slices_started == 1
    assert result.rows == []
    assert any("stop condition" in note for note in result.report.notes)


def test_429_stops_the_run_and_records_retry_after():
    server = BrowseServer(status=429, headers={"Retry-After": "60"})
    harvester = _harvester(server, limit=10)
    result = harvester.harvest(plan_slices(CATEGORIES))
    assert result.report.stopped_reason == "rate_limited"
    assert result.report.retry_after == 60.0
    assert len(server.requests) == 1


def test_a_server_error_ends_the_slice_but_not_the_run():
    class FlakyServer(BrowseServer):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.params["category_ids"] == "57988":
                return httpx.Response(500, text="boom")
            return httpx.Response(
                200, json={"total": 1, "itemSummaries": [_summary(1)]}
            )

    server = FlakyServer()
    harvester = _harvester(server, limit=10)
    result = harvester.harvest(plan_slices(CATEGORIES))
    assert result.report.stopped_reason is None
    assert len(result.rows) == 2
    assert result.report.outcomes[0].stopped_reason.startswith("api_error")
    assert result.report.slices_completed == 2


# ------------------------------------------------------------------ lake writer


def test_rows_come_back_in_memory_when_the_lake_writer_is_absent():
    server = BrowseServer(total=5)
    harvester = _harvester(server, limit=5)
    result = harvester.harvest(plan_slices(("11450",)))
    assert len(result.rows) == 5
    assert result.report.rows_written == 0
    if result.report.lake_writer is None:
        assert any("LakeWriter" in note for note in result.report.notes)


def test_rows_are_written_in_batches_when_a_writer_is_supplied():
    class RecordingWriter:
        def __init__(self) -> None:
            self.batches: list[int] = []
            self.rows: list[dict] = []
            self.flushed = False

        def write_intake_rows(self, rows):
            self.batches.append(len(rows))
            self.rows.extend(rows)
            return len(rows)

        def flush(self):
            self.flushed = True

    writer = RecordingWriter()
    server = BrowseServer(total=25)
    harvester = _harvester(server, limit=5)
    result = harvester.harvest(plan_slices(("11450",)), writer=writer, batch_size=10)
    assert writer.batches == [10, 10, 5]
    assert len(writer.rows) == 25
    assert writer.flushed is True
    assert result.report.rows_written == 25
    assert result.report.lake_writer == "RecordingWriter"
    # Written rows are not also held in memory.
    assert result.rows == []


def test_writer_false_keeps_rows_in_memory_even_if_a_lake_exists():
    server = BrowseServer(total=3)
    harvester = _harvester(server, limit=3)
    result = harvester.harvest(plan_slices(("11450",)), writer=False)
    assert len(result.rows) == 3
    assert result.report.lake_writer is None
    assert result.report.rows_written == 0


def test_a_writer_without_a_write_method_is_reported_clearly():
    class Useless:
        pass

    server = BrowseServer(total=1)
    harvester = _harvester(server, limit=1)
    with pytest.raises(AttributeError, match="no row-writing method"):
        harvester.harvest(plan_slices(("11450",)), writer=Useless(), batch_size=1)


# ------------------------------------------------------------------ credentials


def test_missing_credential_raises_the_actionable_error_naming_the_variable(monkeypatch):
    monkeypatch.delenv("EBAY_OAUTH_TOKEN", raising=False)
    harvester = EbayBulkHarvester(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
        rate_limiter=FakeLimiter(),
    )
    with pytest.raises(MissingCredentialsError, match="EBAY_OAUTH_TOKEN"):
        harvester.harvest(plan_slices(("11450",)))


def test_credentials_are_read_from_the_environment_only(monkeypatch):
    monkeypatch.setenv("EBAY_OAUTH_TOKEN", "env-token")
    server = BrowseServer(total=1)
    harvester = EbayBulkHarvester(
        transport=httpx.MockTransport(server), limit=1, rate_limiter=FakeLimiter()
    )
    harvester.harvest(plan_slices(("11450",)))
    assert server.requests[0].headers["Authorization"] == "Bearer env-token"
    # No report field can leak the token.
    assert "env-token" not in str(harvester.budget_report())


def test_illegal_harvester_limit_is_rejected_up_front():
    with pytest.raises(ValueError, match="documented Browse maximum"):
        EbayBulkHarvester(
            EbayBrowseClient("t", transport=httpx.MockTransport(BrowseServer())),
            limit=BROWSE_MAX_LIMIT + 1,
            rate_limiter=FakeLimiter(),
        )


# ------------------------------------------------------------- reconnaissance


def test_estimate_totals_spends_one_call_per_slice_and_feeds_plan_slices():
    server = BrowseServer(total=4_200)
    harvester = _harvester(server, daily_call_budget=2, limit=10)
    plan = plan_slices(CATEGORIES)
    totals = harvester.estimate_totals(plan)
    assert len(server.requests) == 2, "the budget caps reconnaissance too"
    assert set(totals.values()) == {4_200}
    estimates = {(key[0],): value for key, value in totals.items() if value is not None}
    replanned = plan_slices(CATEGORIES[:2], brands=BRANDS, estimates=estimates)
    assert len(replanned) == 2
    assert all(slice_.depth == "category" for slice_ in replanned)


def test_access_blocked_propagates_out_of_estimate_totals():
    server = BrowseServer(status=403)
    harvester = _harvester(server, daily_call_budget=5, limit=10)
    with pytest.raises(AccessBlockedError):
        harvester.estimate_totals(plan_slices(("11450",)))
