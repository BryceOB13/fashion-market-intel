"""End-to-end contracts for the Grailed Algolia capture engine."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from fmi.capture.apis import (
    AccessBlockedError,
    raise_for_access,
    set_credential_refresh_callback,
)
from fmi.capture.apis.grailed_algolia import (
    CredentialResolver,
    GrailedAlgoliaClient,
    GrailedAlgoliaConfig,
)
from fmi.capture.apis.partition_planner import (
    Partition,
    PartitionPlanner,
    load_manifest,
    save_manifest,
)
from fmi.capture.ingestion.grailed.merger import capture_uuid, merge_incremental
from fmi.capture.ingestion.grailed.normalize import normalize_hit
from fmi.capture.ingestion.grailed.validator import ValidationError, validate_run
from fmi.capture.ingestion.grailed.writer import write_partition
from fmi.db.connection import connect
from fmi.capture.scope_gate import classify_url
from fmi.vocab.controlled_values import AccessBasis, CaptureMethod


@pytest.fixture(autouse=True)
def _reset_refresh_callback():
    set_credential_refresh_callback(None)
    yield
    set_credential_refresh_callback(None)


def _config(
    *,
    app_id: str = "APP1",
    key: str = "KEY1",
    discovered_at: datetime | None = None,
) -> GrailedAlgoliaConfig:
    return GrailedAlgoliaConfig(
        application_id=app_id,
        search_key=key,
        index_active="active_index",
        index_sold="sold_index",
        discovered_at=discovered_at or datetime.now(timezone.utc),
    )


def test_credential_resolver_extracts_next_data_and_honors_one_hour_ttl():
    now = [datetime(2026, 7, 29, 12, tzinfo=timezone.utc)]
    requests = 0
    payload = {
        "props": {
            "pageProps": {
                "algolia": {
                    "applicationId": "PUBLICAPP",
                    "searchApiKey": "PUBLICKEY",
                    "activeIndexName": "grailed_active",
                    "soldIndexName": "grailed_sold",
                }
            }
        }
    }
    html = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(payload)}</script></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert request.headers["User-Agent"].endswith("fashion-market-intel/0.1")
        return httpx.Response(200, text=html)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    resolver = CredentialResolver(http_client=client, clock=lambda: now[0])
    first = resolver.refresh_if_needed()
    assert first.application_id == "PUBLICAPP"
    assert first.search_key == "PUBLICKEY"
    assert first.index_active == "grailed_active"
    assert first.index_sold == "grailed_sold"
    assert resolver.refresh_if_needed() is first
    assert requests == 1

    now[0] += timedelta(hours=1, seconds=1)
    assert resolver.refresh_if_needed().discovered_at == now[0]
    assert requests == 2
    client.close()


def test_default_scope_registry_allows_reviewed_capture_hosts():
    assert (
        classify_url("https://public-app-dsn.algolia.net/1/indexes/x/query")
        is AccessBasis.PUBLIC_PAGE_PERMITTED
    )
    assert (
        classify_url("https://www.goat.com/sneakers/air-jordan-4-black-cat")
        is AccessBasis.PUBLIC_PAGE_PERMITTED
    )


def test_access_refresh_callback_is_not_used_for_unregistered_domains():
    called = False

    def refresh():
        nonlocal called
        called = True

    set_credential_refresh_callback(refresh)
    request = httpx.Request("GET", "https://private.example.test/data")
    with pytest.raises(AccessBlockedError):
        raise_for_access(httpx.Response(403, request=request))
    assert called is False


class _RefreshingResolver:
    def __init__(self) -> None:
        self.config = _config()
        self.invalidations = 0
        self.fetches = 0

    def refresh_if_needed(self):
        return self.config

    def invalidate(self):
        self.invalidations += 1

    def fetch_config(self):
        self.fetches += 1
        self.config = _config(app_id="APP2", key="KEY2")
        return self.config


def test_client_refreshes_once_after_403_and_retries_with_new_headers():
    resolver = _RefreshingResolver()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(403, request=request)
        return httpx.Response(
            200,
            request=request,
            json={"hits": [{"listingID": 1}], "nbHits": 1, "nbPages": 1},
        )

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = GrailedAlgoliaClient(
        resolver,
        http_client=transport_client,
        sleep=lambda _: None,
    )
    result = client.search(filters="price >= 10", page=2, hits_per_page=24)
    assert result["nbHits"] == 1
    assert resolver.invalidations == 1
    assert resolver.fetches == 1
    assert len(requests) == 2
    assert requests[0].headers["X-Algolia-API-Key"] == "KEY1"
    assert requests[1].headers["X-Algolia-API-Key"] == "KEY2"
    assert requests[1].url.host == "app2-dsn.algolia.net"
    params = parse_qs(json.loads(requests[1].content)["params"])
    assert params == {
        "filters": ["price >= 10"],
        "page": ["2"],
        "hitsPerPage": ["24"],
    }
    transport_client.close()


def test_client_stops_after_persistent_403_following_refresh():
    resolver = _RefreshingResolver()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(403, request=request)

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = GrailedAlgoliaClient(
        resolver,
        http_client=transport_client,
        sleep=lambda _: None,
    )
    with pytest.raises(AccessBlockedError):
        client.search()
    assert calls == 2
    assert resolver.fetches == 1
    transport_client.close()


class _PlannerClient:
    def __init__(self) -> None:
        self.filters: list[str] = []

    def search(self, filters="", page=0, hits_per_page=48, *, facets=None):
        self.filters.append(filters)
        assert hits_per_page == 0
        assert facets == ["price_i", "price"]
        if not filters:
            return {"nbHits": 1200, "facets": {"price": {"10": 600, "20": 600}}}
        return {"nbHits": 600, "facets": {"price": {"10": 300, "20": 300}}}


def test_partition_planner_produces_disjoint_half_open_ranges(tmp_path):
    client = _PlannerClient()
    partitions = PartitionPlanner(client, max_hits=900).plan()
    assert len(partitions) == 2
    assert {partition.expected_count for partition in partitions} == {600}
    filters = {partition.filter_string for partition in partitions}
    assert filters == {
        "price >= 0 AND price < 20",
        "price >= 20 AND price < 1000000000",
    }
    assert len({partition.partition_id for partition in partitions}) == 2

    manifest = save_manifest(partitions, tmp_path / "manifest.json")
    assert load_manifest(manifest) == partitions


def _active_hit(listing_id: int, *, price: int = 100, updated: str = "2026-07-29T12:00:00Z"):
    return {
        "listingID": listing_id,
        "title": f"Listing {listing_id}",
        "designers": [{"name": "Test Brand"}],
        "price": price,
        "price_updated_at": updated,
        "created_at": "2026-07-01T00:00:00Z",
        "currency": "USD",
        "size": "M",
        "condition": "used",
        "seller": {"username": "seller", "location": "US"},
    }


def test_normalizer_keeps_active_and_sold_prices_separate():
    active = normalize_hit(_active_hit(1), "listings_active")
    assert active["asking_price"] == 100
    assert active["sold_price"] is None
    assert active["brand_name"] == "Test Brand"
    assert active["observed_at"] == datetime(2026, 7, 29, 12, tzinfo=timezone.utc)

    sold_hit = _active_hit(2)
    sold_hit.update(
        {
            "price": 300,
            "soldPrice": 0,
            "sold_at": "2026-07-30T12:00:00Z",
        }
    )
    sold = normalize_hit(sold_hit, "listings_sold")
    # The sold hit's "price" is its FINAL ASK (verified live 2026-08-01);
    # keeping it is not fabricating a sale -- status carries that fact, and
    # sold_price stays the only transaction figure.
    assert sold["asking_price"] == 300
    assert sold["sold_price"] == 0
    assert sold["observed_at"] == datetime(2026, 7, 30, 12, tzinfo=timezone.utc)


def test_normalizer_recovers_initial_ask_from_price_drops():
    sold_hit = _active_hit(3)
    sold_hit.update(
        {
            "price": 30,
            "soldPrice": 30,
            "sold_at": "2026-07-30T12:00:00Z",
            "price_drops": [75, 67, 60, 55, 44, 39, 35, 31, 30],
            "sold_shipping_price": 8.5,
        }
    )
    sold = normalize_hit(sold_hit, "listings_sold")
    assert sold["original_price"] == 75  # first ask, head of the drop path
    assert sold["asking_price"] == 30  # final ask
    assert sold["sold_price"] == 30
    assert sold["shipping_price"] == 8.5

    no_drops = normalize_hit(_active_hit(4), "listings_active")
    assert no_drops["original_price"] is None


def test_writer_merger_dedup_and_validator_end_to_end(tmp_path):
    run_id = "7d7c50cb-9465-4758-bdc8-d613fa2cf288"
    raw_root = tmp_path / "raw"
    db_path = tmp_path / "fmi.duckdb"
    path = write_partition(
        run_id,
        "listings_active",
        "p1",
        [_active_hit(1), _active_hit(2)],
        base_dir=raw_root,
    )
    manifest = save_manifest(
        [
            Partition(
                partition_id="p1",
                filter_string="",
                expected_count=2,
                status="completed",
            )
        ],
        tmp_path / "manifest.json",
    )

    counts = merge_incremental(run_id, path, db_path)
    assert counts == {
        "raw_observations": 2,
        "resale_listings": 2,
        "listing_snapshots": 2,
        "records_seen": 2,
    }
    assert validate_run(run_id, manifest, db_path) is True

    # Re-merging the same immutable file is idempotent.
    # Re-merging processes the same records but inserts none of them.
    assert merge_incremental(run_id, path, db_path) == {
        "raw_observations": 0,
        "resale_listings": 0,
        "listing_snapshots": 0,
        "records_seen": 2,
    }
    assert validate_run(run_id, manifest, db_path) is True

    conn = connect(db_path)
    try:
        capture = conn.execute(
            "SELECT capture_method, access_basis, result_status FROM capture_runs"
        ).fetchone()
        assert capture == ("algolia_direct", "public_page_permitted", "success")
        assert (
            conn.execute(
                "SELECT count(*) FROM listing_snapshots WHERE sold_price IS NOT NULL"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute("SELECT count(DISTINCT raw_html_path) FROM raw_observations").fetchone()[0]
            == 1
        )
    finally:
        conn.close()

    changed_run = "66dd3d8b-84ab-4ef5-a77a-129da5ea7daf"
    changed = write_partition(
        changed_run,
        "listings_active",
        "p1",
        [_active_hit(1, price=125, updated="2026-07-30T12:00:00Z")],
        base_dir=raw_root,
    )
    merge_incremental(changed_run, changed, db_path)
    conn = connect(db_path)
    try:
        assert (
            conn.execute(
                "SELECT count(*) FROM listing_snapshots WHERE listing_id = '1'"
            ).fetchone()[0]
            == 2
        )
    finally:
        conn.close()


def test_validator_rejects_manifest_count_mismatch(tmp_path):
    run_id = "f5de25a1-ddab-4f9b-acd3-823a4d4a65b3"
    path = write_partition(
        run_id,
        "listings_active",
        "p1",
        [_active_hit(1)],
        base_dir=tmp_path / "raw",
    )
    db_path = tmp_path / "fmi.duckdb"
    merge_incremental(run_id, path, db_path)
    manifest = save_manifest(
        [
            Partition(
                partition_id="p1",
                filter_string="",
                expected_count=10,
                status="completed",
            )
        ],
        tmp_path / "manifest.json",
    )
    with pytest.raises(ValidationError, match="completeness mismatch"):
        validate_run(run_id, manifest, db_path)


def test_incremental_flow_dry_run_with_one_mocked_partition(monkeypatch, tmp_path):
    from fmi.orchestration import prefect_flows

    config = _config()

    def fake_fetch_config(self, page_url="https://www.grailed.com/shop"):
        self._cached = config
        return config

    def fake_search(self, filters="", page=0, hits_per_page=48, *, facets=None):
        return {
            "hits": [_active_hit(91)],
            "nbHits": 1,
            "nbPages": 1,
            "page": 0,
        }

    monkeypatch.setattr(CredentialResolver, "fetch_config", fake_fetch_config)
    monkeypatch.setattr(GrailedAlgoliaClient, "search", fake_search)
    monkeypatch.setattr(
        prefect_flows,
        "_run_manifest_path",
        lambda run_id: tmp_path / "manifests" / f"{run_id}.json",
    )

    plan_manifest = save_manifest(
        [Partition(partition_id="only", filter_string="", expected_count=1)],
        tmp_path / "plan.json",
    )
    result = prefect_flows.grailed_daily_incremental(
        manifest_path=plan_manifest,
        raw_dir=tmp_path / "raw",
        db_path=tmp_path / "fmi.duckdb",
        single_partition=True,
    )
    assert result["merge_counts"]["raw_observations"] == 1
    assert Path(result["manifest_path"]).is_file()

    conn = connect(tmp_path / "fmi.duckdb")
    try:
        assert conn.execute(
            "SELECT capture_method, count(*) FROM capture_runs GROUP BY capture_method"
        ).fetchone() == (CaptureMethod.ALGOLIA_DIRECT.value, 1)
        assert conn.execute(
            "SELECT observed_at FROM watermarks WHERE index_name = 'listings_active'"
        ).fetchone()[0] == datetime(2026, 7, 29, 12, tzinfo=timezone.utc)
    finally:
        conn.close()


def test_browser_fallback_path_writes_the_same_raw_partition(monkeypatch, tmp_path):
    from fmi.orchestration import prefect_flows

    class MockLogger:
        def warning(self, msg, *args, **kwargs):
            pass

    class BlockedClient:
        def search(self, **_kwargs):
            raise AccessBlockedError("persistent 403")

    class FakeCollector:
        def __init__(self, proxy=None, proxy_rotation_threshold=50, enable_stealth=True, **kwargs):
            # Accept new parameters but ignore them
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return None

        def collect_listing_urls_from_hub(self, _url):
            return ["https://www.grailed.com/listings/7"]

        def bulk_collect(self, _urls):
            yield _active_hit(7)

    # Mock get_run_logger to avoid Prefect context errors
    monkeypatch.setattr(prefect_flows, "get_run_logger", lambda: MockLogger())
    monkeypatch.setattr(prefect_flows, "BrowserFallbackCollector", FakeCollector)

    task_fn = getattr(prefect_flows.fetch_partition, "fn", prefect_flows.fetch_partition)
    result = task_fn(
        Partition(partition_id="fallback", filter_string="", expected_count=1),
        BlockedClient(),
        "run-fallback",
        base_dir=tmp_path,
    )
    assert result["hit_count"] == 1
    assert Path(result["path"]).is_file()


def test_non_uuid_run_ids_map_to_stable_capture_ids():
    assert capture_uuid("named-run") == capture_uuid("named-run")
    assert capture_uuid("named-run") != capture_uuid("another-run")


class _StaticResolver:
    """Resolver that always returns the same public configuration."""

    def refresh_if_needed(self) -> GrailedAlgoliaConfig:
        return _config()

    def fetch_config(self) -> GrailedAlgoliaConfig:
        return _config()

    def invalidate(self) -> None:
        return None


def _throttle_harness(*, delay, statuses=(200,)):
    """Client wired to a fake clock; returns (client, sleeps, close)."""
    now = [1000.0]
    sleeps: list[float] = []
    remaining = list(statuses)

    def handler(request: httpx.Request) -> httpx.Response:
        status = remaining.pop(0) if remaining else 200
        if status == 429:
            return httpx.Response(429, request=request, headers={"Retry-After": "4"})
        return httpx.Response(200, request=request, json={"hits": [], "nbHits": 0, "nbPages": 1})

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    transport_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = GrailedAlgoliaClient(
        _StaticResolver(),
        http_client=transport_client,
        sleep=sleep,
        rate_limit_delay=delay,
        clock=lambda: now[0],
    )
    return client, sleeps, transport_client.close


def test_client_paces_consecutive_requests_by_the_rate_limit_floor():
    client, sleeps, close = _throttle_harness(delay=0.5)
    client.search(filters="a")
    assert sleeps == []  # first request is never delayed
    client.search(filters="b")
    client.search(filters="c")
    assert sleeps == [0.5, 0.5]
    close()


def test_rate_limit_floor_reads_the_environment(monkeypatch):
    monkeypatch.setenv("FMI_ALGOLIA_RATE_LIMIT", "2.5")
    client, sleeps, close = _throttle_harness(delay=None)
    assert client.rate_limit_delay == 2.5
    client.search(filters="a")
    client.search(filters="b")
    assert sleeps == [2.5]
    close()


def test_rate_limit_can_be_disabled_with_zero():
    client, sleeps, close = _throttle_harness(delay=0)
    client.search(filters="a")
    client.search(filters="b")
    assert sleeps == []
    close()


def test_backoff_time_counts_toward_the_rate_limit_floor():
    # 429 then success: the Retry-After backoff already exceeds the floor,
    # so the throttle must not stack an extra sleep on top of it.
    client, sleeps, close = _throttle_harness(delay=0.5, statuses=(429, 200))
    client.search(filters="a")
    assert sleeps == [4.0]
    close()


def test_overlapping_partitions_store_one_observation_per_listing(tmp_path):
    # Partitions overlap by construction: a $600 Supreme listing matches both
    # the brand filter and the 500-1000 price band, so the same hit arrives in
    # two Parquet files. Keying the observation on the file that carried it
    # stored it twice -- measured on the first live run as 61,947 observations
    # for 30,722 listings, half of them byte-identical.
    raw_root = tmp_path / "raw"
    db_path = tmp_path / "fmi.duckdb"
    run_id = "overlap-run"

    brand_partition = write_partition(
        run_id,
        "listings_active",
        "brand-supreme",
        [_active_hit(1), _active_hit(2)],
        base_dir=raw_root,
    )
    price_partition = write_partition(
        run_id,
        "listings_active",
        "price-500-1000",
        [_active_hit(2), _active_hit(3)],
        base_dir=raw_root,
    )
    assert brand_partition != price_partition

    first = merge_incremental(run_id, brand_partition, db_path)
    assert first["raw_observations"] == 2
    second = merge_incremental(run_id, price_partition, db_path)

    # Listing 2 appears in both files with identical content: it must not
    # produce a second observation just because a different file carried it.
    assert second["raw_observations"] == 1
    conn = connect(db_path)
    try:
        total, distinct = conn.execute(
            "SELECT count(*), count(DISTINCT source_record_id) FROM raw_observations"
        ).fetchone()
        assert total == distinct == 3
        assert (
            conn.execute(
                "SELECT count(*) - count(DISTINCT content_sha256) FROM raw_observations"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()


def test_runtime_secrets_prefer_the_existing_environment(monkeypatch):
    # A value already in the environment must win, so local runs and tests
    # never reach for Prefect Cloud.
    from fmi.orchestration.prefect_flows import load_runtime_secrets

    monkeypatch.setenv("FMI_LOAD_RUNTIME_SECRETS", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://local/dev")
    resolved = load_runtime_secrets({"DATABASE_URL": "fmi-postgres-dsn"})
    assert resolved == []
    assert os.environ["DATABASE_URL"] == "postgresql://local/dev"


def test_missing_secret_block_is_not_fatal(monkeypatch):
    # The pipeline has working local fallbacks (DuckDB, on-disk artifacts), so
    # an unreachable block should degrade to them rather than refuse to start.
    from fmi.orchestration import prefect_flows

    monkeypatch.setenv("FMI_LOAD_RUNTIME_SECRETS", "1")
    monkeypatch.delenv("FMI_NONEXISTENT", raising=False)
    resolved = prefect_flows.load_runtime_secrets({"FMI_NONEXISTENT": "no-such-block"})
    assert resolved == []
    assert "FMI_NONEXISTENT" not in os.environ


def test_prefect_yaml_carries_no_resolved_secret_templates():
    # Templating a secret into job_variables resolves it at deploy time and
    # writes the literal into the deployment record, where `deployment
    # inspect` prints it in clear text.
    from pathlib import Path

    text = Path(__file__).resolve().parent.parent.joinpath("prefect.yaml").read_text()
    assert "prefect.blocks.secret.fmi-postgres-dsn" not in text
    assert "prefect.blocks.secret.fmi-proxy-url" not in text
    assert "prefect.blocks.secret.fmi-r2-secret-access-key" not in text
    # Public repository: the clone step needs no credential either.
    assert "access_token:" not in text


def test_the_shipped_example_manifest_loads_and_ids_match_their_filters():
    # The repository ships one synthetic manifest so the schema has a
    # worked example; real manifests are regenerated by the planner.
    import hashlib
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent.joinpath(
        "data", "manifests", "grailed", "partitions.example.json"
    )
    partitions = load_manifest(path)
    assert 2 <= len(partitions) <= 3
    for partition in partitions:
        expected = hashlib.sha256(partition.filter_string.encode("utf-8")).hexdigest()
        assert partition.partition_id == expected
        assert partition.status == "planned"


def test_runtime_secrets_are_inert_unless_explicitly_armed(monkeypatch):
    # The guard that stops a local test from pulling production blocks and
    # repointing connect() at the live database.
    from fmi.orchestration.prefect_flows import load_runtime_secrets

    monkeypatch.delenv("FMI_LOAD_RUNTIME_SECRETS", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert load_runtime_secrets({"DATABASE_URL": "fmi-postgres-dsn"}) == []
    assert "DATABASE_URL" not in os.environ


def test_backfill_keeps_earlier_chunks_when_a_later_one_fails(monkeypatch, tmp_path):
    # The container disk is ephemeral, so an all-or-nothing run that dies late
    # loses every hour of rate-limited fetching. A chunk failure must cost at
    # most that chunk.
    from fmi.orchestration import prefect_flows

    config = _config()
    monkeypatch.setattr(
        CredentialResolver,
        "fetch_config",
        lambda self, page_url="https://www.grailed.com/shop": config,
    )
    listing_ids = iter(range(1000, 2000))
    monkeypatch.setattr(
        GrailedAlgoliaClient,
        "search",
        lambda self, filters="", page=0, hits_per_page=48, *, facets=None: {
            "hits": [_active_hit(next(listing_ids))],
            "nbHits": 1,
            "nbPages": 1,
            "page": 0,
        },
    )
    monkeypatch.setattr(
        prefect_flows,
        "_run_manifest_path",
        lambda run_id: tmp_path / "manifests" / f"{run_id}.json",
    )

    calls: list[str] = []

    def flaky_merge(run_id, parquet_dir, db_path=None):
        calls.append(run_id)
        if len(calls) == 2:  # blow up on the second chunk only
            raise RuntimeError("simulated merge failure")
        return {"raw_observations": 1, "resale_listings": 1, "listing_snapshots": 1}

    monkeypatch.setattr(prefect_flows, "normalize_and_merge", flaky_merge)
    monkeypatch.setattr(prefect_flows, "validate", lambda *a, **k: True)
    monkeypatch.setattr(prefect_flows, "advance_watermark", lambda *a, **k: None)

    manifest = save_manifest(
        [Partition(partition_id=f"p{i}", filter_string=str(i), expected_count=1) for i in range(6)],
        tmp_path / "plan.json",
    )

    result = prefect_flows.grailed_full_backfill(
        manifest_path=manifest,
        raw_dir=tmp_path / "raw",
        db_path=tmp_path / "fmi.duckdb",
        merge_chunk_size=2,
    )

    # Three chunks: first succeeds, second fails, third still runs.
    assert result["chunks_failed"] == 1
    assert result["chunks_merged"] == 2
    assert result["partitions_completed"] == 4
    assert result["merge_counts"]["resale_listings"] == 2


def test_backfill_does_not_advance_the_watermark_when_nothing_merged(monkeypatch, tmp_path):
    # Advancing past a window that was never collected would silently skip it.
    from fmi.orchestration import prefect_flows

    config = _config()
    monkeypatch.setattr(
        CredentialResolver,
        "fetch_config",
        lambda self, page_url="https://www.grailed.com/shop": config,
    )
    monkeypatch.setattr(
        GrailedAlgoliaClient,
        "search",
        lambda self, filters="", page=0, hits_per_page=48, *, facets=None: {
            "hits": [_active_hit(5)],
            "nbHits": 1,
            "nbPages": 1,
            "page": 0,
        },
    )
    monkeypatch.setattr(
        prefect_flows,
        "_run_manifest_path",
        lambda run_id: tmp_path / "manifests" / f"{run_id}.json",
    )

    def always_fails(*a, **k):
        raise RuntimeError("merge down")

    advanced: list[bool] = []
    monkeypatch.setattr(prefect_flows, "normalize_and_merge", always_fails)
    monkeypatch.setattr(prefect_flows, "validate", lambda *a, **k: True)
    monkeypatch.setattr(prefect_flows, "advance_watermark", lambda *a, **k: advanced.append(True))

    manifest = save_manifest(
        [Partition(partition_id="p0", filter_string="1", expected_count=1)],
        tmp_path / "plan.json",
    )
    result = prefect_flows.grailed_full_backfill(
        manifest_path=manifest,
        raw_dir=tmp_path / "raw",
        db_path=tmp_path / "fmi.duckdb",
        merge_chunk_size=1,
    )
    assert result["chunks_merged"] == 0
    assert advanced == []


def test_reobserving_unchanged_content_in_a_later_run_adds_no_observation(tmp_path):
    # dedup/exact.py: "the correct record of the repeat is a skipped capture
    # run", not a second observation. Keying on capture_id let every run
    # re-record every listing it saw and the table grew without bound on
    # unchanged data -- 79,703 observations for 31,165 listings across two runs.
    db_path = tmp_path / "fmi.duckdb"
    raw_root = tmp_path / "raw"

    first = write_partition("run-a", "listings_active", "p1", [_active_hit(7)], base_dir=raw_root)
    assert merge_incremental("run-a", first, db_path)["raw_observations"] == 1

    # A different run, a different capture, byte-identical content.
    second = write_partition("run-b", "listings_active", "p1", [_active_hit(7)], base_dir=raw_root)
    assert merge_incremental("run-b", second, db_path)["raw_observations"] == 0

    conn = connect(db_path)
    try:
        total, distinct = conn.execute(
            "SELECT count(*), count(DISTINCT content_sha256) FROM raw_observations"
        ).fetchone()
        assert total == distinct == 1
    finally:
        conn.close()


def test_changed_content_still_records_a_new_observation(tmp_path):
    # The dedup must not swallow real changes: a price move is new content.
    db_path = tmp_path / "fmi.duckdb"
    raw_root = tmp_path / "raw"

    original = write_partition(
        "run-a", "listings_active", "p1", [_active_hit(8, price=100)], base_dir=raw_root
    )
    merge_incremental("run-a", original, db_path)
    dropped = write_partition(
        "run-b", "listings_active", "p1", [_active_hit(8, price=80)], base_dir=raw_root
    )
    assert merge_incremental("run-b", dropped, db_path)["raw_observations"] == 1


def test_per_task_delay_keeps_the_aggregate_rate_honest():
    # A throttle is per client. Six workers each pausing 0.5s issue 12 req/s,
    # not 2 -- describing that as "respecting the 0.5s throttle" would be
    # false. The delay has to scale with the worker count.
    from fmi.orchestration.prefect_flows import per_task_delay

    assert per_task_delay(1, aggregate_rps=6.0) == pytest.approx(1 / 6)
    assert per_task_delay(6, aggregate_rps=6.0) == pytest.approx(1.0)
    assert per_task_delay(12, aggregate_rps=6.0) == pytest.approx(2.0)
    # Six workers pausing 1.0s each => 6 requests per second in aggregate.
    workers, rps = 6, 6.0
    assert workers / per_task_delay(workers, rps) == pytest.approx(rps)


def test_proxy_pool_prefers_the_list_then_the_single_then_direct(monkeypatch):
    from fmi.orchestration.prefect_flows import proxy_pool

    monkeypatch.setenv("FMI_PROXY_LIST", "http://a:1, http://b:2 ,http://c:3")
    assert proxy_pool() == ["http://a:1", "http://b:2", "http://c:3"]

    monkeypatch.delenv("FMI_PROXY_LIST")
    monkeypatch.setenv("FMI_PROXY_URL", "http://only:9")
    assert proxy_pool() == ["http://only:9"]

    monkeypatch.delenv("FMI_PROXY_URL")
    assert proxy_pool() == [None]


def test_partitions_distribute_evenly_across_proxies():
    # offset % len(proxies) is what spreads load; with 3 IPs and 6 workers
    # each IP must carry exactly two.
    proxies = ["ip1", "ip2", "ip3"]
    assignment = [proxies[i % len(proxies)] for i in range(6)]
    assert assignment == ["ip1", "ip2", "ip3", "ip1", "ip2", "ip3"]
    assert {p: assignment.count(p) for p in proxies} == {"ip1": 2, "ip2": 2, "ip3": 2}


def test_client_accepts_an_explicit_proxy_over_the_environment(monkeypatch):
    # Concurrent workers each bind a different egress IP, so the explicit
    # argument has to win over FMI_PROXY_URL.
    monkeypatch.setenv("FMI_PROXY_URL", "http://from-env:1")
    client = GrailedAlgoliaClient(_StaticResolver(), proxy="http://explicit:2")
    assert client.proxy == "http://explicit:2"
    client.close()


def test_validation_counts_what_was_stored_not_what_was_inserted(tmp_path):
    # Dedup means an overlapping partition inserts nothing while still being
    # fully stored, and the deduped row keeps its ORIGINAL capture_id -- so a
    # capture-scoped count reads a healthy chunk as data loss. Measured live:
    # "expected 14692, observed 8248" discarded all 50 of its partitions.
    db_path = tmp_path / "fmi.duckdb"
    raw_root = tmp_path / "raw"

    first = write_partition(
        "run-a",
        "listings_active",
        "p1",
        [_active_hit(1), _active_hit(2)],
        base_dir=raw_root,
    )
    merge_incremental("run-a", first, db_path)

    # A second run re-observes the same two listings: nothing new inserts.
    second = write_partition(
        "run-b",
        "listings_active",
        "p2",
        [_active_hit(1), _active_hit(2)],
        base_dir=raw_root,
    )
    counts = merge_incremental("run-b", second, db_path)
    assert counts["raw_observations"] == 0  # correctly deduplicated
    assert counts["records_seen"] == 2  # but both were processed

    manifest = save_manifest(
        [Partition(partition_id="p2", filter_string="", expected_count=2, status="completed")],
        tmp_path / "m.json",
    )

    # Capture-scoped counting sees zero and rejects the chunk.
    with pytest.raises(ValidationError):
        validate_run("run-b", manifest, db_path)

    # records_seen is the like-for-like figure and passes.
    assert validate_run("run-b", manifest, db_path, records_seen=counts["records_seen"])
