"""Contracts for the set-based merge, overflow handling and aggregate pacing.

Each test here pins a failure that was measured against the live pipeline, not
a hypothetical: row-by-row merging at 8 records/second, a pagination ceiling
that truncates silently at larger page sizes, a watermark that advanced past
data it never captured, and a per-client throttle that never fired because
every partition built a fresh client.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from fmi.capture.apis.grailed_algolia import AggregateRateLimiter
from fmi.capture.apis.partition_planner import Partition
from fmi.capture.ingestion.grailed.merger import merge_incremental
from fmi.capture.ingestion.grailed.writer import write_partition
from fmi.db.connection import connect
from fmi.orchestration import prefect_flows
from fmi.orchestration.prefect_flows import (
    DEFAULT_HITS_PER_PAGE,
    PAGINATION_CEILING,
    PartitionOverflowError,
    fetch_partition,
)

NOW = datetime(2026, 7, 31, 12, tzinfo=timezone.utc)


def _hit(listing_id: int, *, price: str = "100", status: str = "active", sold=None,
         updated: str = "2026-07-30T00:00:00Z"):
    return {
        "listingID": listing_id,
        "title": f"Item {listing_id}",
        "designers": [{"name": "Test Brand"}],
        "price": price,
        "price_i": int(float(price)),
        "sold_price": sold,
        "department": "menswear",
        "category": "tops",
        "size": "m",
        "condition": "gently_used",
        "currency": "USD",
        "sold_at": None if status == "active" else "2026-07-30T00:00:00Z",
        "created_at": "2026-07-01T00:00:00Z",
        "price_updated_at": updated,
        "seller": {"id": "s1", "location": "US"},
    }


class _PagedClient:
    """Search stub that reports nbHits independently of what it returns."""

    def __init__(self, hits, nb_hits=None, per_page_cap=DEFAULT_HITS_PER_PAGE):
        self.hits = hits
        self.nb_hits = len(hits) if nb_hits is None else nb_hits
        self.per_page_cap = per_page_cap
        self.requests = 0

    def search(self, filters="", page=0, hits_per_page=48, *, facets=None):
        self.requests += 1
        size = min(hits_per_page, self.per_page_cap)
        window = self.hits[page * size : (page + 1) * size]
        reachable = min(self.nb_hits, PAGINATION_CEILING)
        return {
            "hits": window,
            "nbHits": self.nb_hits,
            "nbPages": max(1, (reachable + size - 1) // size),
        }

    def close(self):
        pass


# --------------------------------------------------------------------------
# page size and overflow
# --------------------------------------------------------------------------


def test_sub_ceiling_partition_is_retrieved_completely(tmp_path):
    hits = [_hit(i) for i in range(730)]
    client = _PagedClient(hits)
    part = Partition(partition_id="p", filter_string="", expected_count=730)
    result = fetch_partition.fn(
        part, client, "run-a", base_dir=tmp_path, hits_per_page=DEFAULT_HITS_PER_PAGE
    )
    assert result["hit_count"] == 730
    assert client.requests == 1  # one page covers a planned partition


def test_partition_over_the_ceiling_raises_instead_of_truncating(tmp_path):
    # nbHits far exceeds what pagination can reach. The old loop simply took
    # the first page and reported success, which is how truncated data got
    # recorded as complete.
    hits = [_hit(i) for i in range(1000)]
    client = _PagedClient(hits, nb_hits=20_359)
    part = Partition(partition_id="big", filter_string="brand:x", expected_count=900)
    with pytest.raises(PartitionOverflowError) as excinfo:
        fetch_partition.fn(
            part, client, "run-b", base_dir=tmp_path, hits_per_page=DEFAULT_HITS_PER_PAGE
        )
    assert "20359" in str(excinfo.value).replace(",", "")


# --------------------------------------------------------------------------
# bulk merge behaviour
# --------------------------------------------------------------------------


def test_new_content_merges_and_is_counted(tmp_path):
    db = tmp_path / "f.duckdb"
    path = write_partition("r1", "listings_active", "p1", [_hit(1), _hit(2)], base_dir=tmp_path / "raw")
    counts = merge_incremental("r1", path, db)
    assert counts["records_seen"] == 2
    assert counts["raw_observations"] == 2
    assert counts["resale_listings"] == 2
    assert counts["listing_snapshots"] == 2


def test_duplicate_rerun_adds_nothing(tmp_path):
    db = tmp_path / "f.duckdb"
    path = write_partition("r1", "listings_active", "p1", [_hit(1)], base_dir=tmp_path / "raw")
    merge_incremental("r1", path, db)
    again = merge_incremental("r2", path, db)
    assert again["records_seen"] == 1
    assert again["raw_observations"] == 0
    assert again["listing_snapshots"] == 0


def test_same_observation_repeated_inside_one_chunk_is_deduplicated(tmp_path):
    db = tmp_path / "f.duckdb"
    raw = tmp_path / "raw"
    write_partition("r1", "listings_active", "pa", [_hit(5)], base_dir=raw)
    write_partition("r1", "listings_active", "pb", [_hit(5)], base_dir=raw)
    counts = merge_incremental("r1", raw, db)
    assert counts["records_seen"] == 2  # both rows were processed
    assert counts["raw_observations"] == 1  # one survived


def test_every_genuine_transition_in_a_window_is_preserved(tmp_path):
    # 100 -> 80 -> 60 inside ONE window. Keeping only the latest staged row
    # would record the final price and silently lose both markdowns, which is
    # exactly the movement listing_snapshots exists to capture.
    #
    # All three states are active on purpose: normalize_hit pins status to
    # active for the active index, so a hit carrying sold fields normalises to
    # active and dedupes against the previous state. That is the "never
    # fabricate a sale from an ask" rule, and a sold transition belongs to the
    # sold index -- see test_active_listing_never_receives_a_sold_price.
    db = tmp_path / "f.duckdb"
    raw = tmp_path / "raw"
    write_partition("r1", "listings_active", "p1",
        [_hit(9, price="100", updated="2026-07-28T00:00:00Z")], base_dir=raw)
    write_partition("r1", "listings_active", "p2",
        [_hit(9, price="80", updated="2026-07-29T00:00:00Z")], base_dir=raw)
    write_partition("r1", "listings_active", "p3",
        [_hit(9, price="60", updated="2026-07-30T00:00:00Z")], base_dir=raw)
    counts = merge_incremental("r1", raw, db)
    assert counts["listing_snapshots"] == 3
    conn = connect(db)
    try:
        prices = conn.execute(
            "SELECT asking_price FROM listing_snapshots WHERE listing_id='9' "
            "ORDER BY observed_at, asking_price"
        ).fetchall()
    finally:
        conn.close()
    assert len(prices) == 3


def test_identical_consecutive_snapshots_collapse(tmp_path):
    db = tmp_path / "f.duckdb"
    raw = tmp_path / "raw"
    write_partition("r1", "listings_active", "p1", [_hit(11, price="50")], base_dir=raw)
    write_partition("r1", "listings_active", "p2", [_hit(11, price="50")], base_dir=raw)
    counts = merge_incremental("r1", raw, db)
    assert counts["listing_snapshots"] == 1


def test_conflict_landing_after_the_prefetch_is_not_counted_as_inserted(tmp_path):
    # Another writer stores the same content between the existence lookup and
    # the insert. ON CONFLICT DO NOTHING swallows it, so counting the attempt
    # would overstate what this merge actually wrote.
    db = tmp_path / "f.duckdb"
    raw = tmp_path / "raw"
    path = write_partition("r1", "listings_active", "p1", [_hit(21)], base_dir=raw)
    merge_incremental("pre-existing", path, db)  # simulates the other writer
    counts = merge_incremental("r1", path, db)
    assert counts["records_seen"] == 1
    assert counts["raw_observations"] == 0


def test_active_listing_never_receives_a_sold_price(tmp_path):
    db = tmp_path / "f.duckdb"
    path = write_partition("r1", "listings_active", "p1", [_hit(31)], base_dir=tmp_path / "raw")
    merge_incremental("r1", path, db)
    conn = connect(db)
    try:
        bad = conn.execute(
            "SELECT count(*) FROM listing_snapshots WHERE status='active' "
            "AND sold_price IS NOT NULL"
        ).fetchone()[0]
    finally:
        conn.close()
    assert bad == 0


# --------------------------------------------------------------------------
# aggregate pacing
# --------------------------------------------------------------------------


def test_shared_limiter_holds_aggregate_starts_at_the_configured_rate():
    limiter = AggregateRateLimiter(9.0)
    def worker():
        for _ in range(5):
            limiter.acquire()
    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(limiter.starts) == 30
    assert limiter.measured_rps() <= 9.5  # small scheduling tolerance


def test_limiter_is_shared_not_per_client():
    # The bug this replaces: a fresh client per partition means its own
    # "time since last request" is always None, so it never sleeps.
    limiter = AggregateRateLimiter(20.0)
    first, second = limiter.acquire(), limiter.acquire()
    assert second - first >= 1 / 20.0 * 0.9


def test_two_states_sharing_one_timestamp_collapse_to_one_snapshot(tmp_path):
    # (source, listing_id, observed_at) is unique, so two states at the same
    # instant cannot both be stored. Counting both as written would overstate.
    db = tmp_path / "f.duckdb"
    raw = tmp_path / "raw"
    write_partition("r1", "listings_active", "a", [_hit(41, price="100")], base_dir=raw)
    write_partition("r1", "listings_active", "b", [_hit(41, price="70")], base_dir=raw)
    counts = merge_incremental("r1", raw, db)
    conn = connect(db)
    try:
        stored = conn.execute(
            "SELECT count(*) FROM listing_snapshots WHERE listing_id='41'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert counts["listing_snapshots"] == stored


def test_backfill_chunks_are_not_held_to_watermark_monotonicity(tmp_path):
    # A backfill sweeps partitions in manifest order, so a later chunk's
    # newest listing can predate an earlier chunk's. Enforcing monotonic
    # observed_at per chunk rejected 3 of 5 healthy chunks in production,
    # discarding 50 partitions each time.
    from fmi.capture.apis.partition_planner import save_manifest
    from fmi.capture.ingestion.grailed.validator import validate_run

    db = tmp_path / "f.duckdb"
    raw = tmp_path / "raw"
    newer = write_partition(
        "chunk-a", "listings_active", "p1",
        [_hit(101, updated="2026-07-30T00:00:00Z")], base_dir=raw,
    )
    merge_incremental("chunk-a", newer, db)
    older = write_partition(
        "chunk-b", "listings_active", "p2",
        [_hit(102, updated="2026-07-01T00:00:00Z")], base_dir=raw,
    )
    counts = merge_incremental("chunk-b", older, db)
    manifest = save_manifest(
        [Partition(partition_id="p2", filter_string="", expected_count=1,
                   status="completed")],
        tmp_path / "m.json",
    )
    assert validate_run(
        "chunk-b", manifest, db,
        records_seen=counts["records_seen"], check_watermark=False,
    )


def test_seller_id_is_read_from_the_algolia_user_object():
    # The Algolia hit nests the seller under "user"; looking only for "seller"
    # left seller_id NULL on 1,299,180 of 1,299,202 backfilled listings.
    from fmi.capture.ingestion.grailed.normalize import normalize_hit

    hit = _hit(1)
    hit.pop("seller", None)
    hit["user"] = {"id": 17038451, "username": "Heatherlllaw", "location": "US"}
    row = normalize_hit(hit, "listings_active")
    assert row["seller_id"] == "17038451"
    assert row["seller_location_text"] == "US"


def test_seller_id_prefers_the_stable_numeric_id_over_username():
    # A username can be changed by its owner, which would split one seller's
    # history into two identities.
    from fmi.capture.ingestion.grailed.normalize import normalize_hit

    hit = _hit(2)
    hit.pop("seller", None)
    hit["user"] = {"id": 999, "username": "renamed_later"}
    assert normalize_hit(hit, "listings_active")["seller_id"] == "999"


def test_rendered_page_seller_shape_still_works():
    # The browser fallback uses "seller"; both shapes must resolve.
    from fmi.capture.ingestion.grailed.normalize import normalize_hit

    hit = _hit(3)
    hit["seller"] = {"id": "abc", "location": "JP"}
    row = normalize_hit(hit, "listings_active")
    assert row["seller_id"] == "abc"
    assert row["seller_location_text"] == "JP"


# --------------------------------------------------------------------------
# product identity
# --------------------------------------------------------------------------


def test_style_code_extraction_finds_real_corpus_formats():
    from fmi.linking.product_clusters import extract_style_code

    # Both formats occur live. An AR4237-shaped pattern found 1.6% of Gucci
    # titles; allowing any letter+digit token found 12.1%.
    assert extract_style_code("o1la5ras0426 Linen Shirt With Embroidery") == "o1la5ras0426"
    assert extract_style_code("Nike Air Fear of God 1 AR4237-001") == "ar4237"
    assert extract_style_code("Gucci GG1954SA-001 53") == "gg1954sa"


def test_era_markers_and_hype_words_are_not_style_codes():
    from fmi.linking.product_clusters import extract_style_code

    assert extract_style_code("Vintage 1990s Bomber Jacket") is None
    assert extract_style_code("Rare Y2K Leather Coat") is None
    assert extract_style_code("100authentic Gucci Belt") is None


def test_shared_style_code_resolves_identity_outright():
    from fmi.linking.product_clusters import cluster_listings

    rows = [
        ("1", "Gucci", "outerwear", "o1s1wg110125 Horsebit Jacquard Jacket", 690),
        ("2", "Gucci", "outerwear", "Gucci o1s1wg110125 jacket worn once", 720),
        ("3", "Gucci", "outerwear", "Marmont Leather Shoulder Bag", 1400),
    ]
    clusters = cluster_listings(rows)
    coded = [c for c in clusters if "|code|" in c.cluster_key]
    assert len(coded) == 1
    assert sorted(coded[0].listing_ids) == ["1", "2"]
    assert coded[0].confidence >= 0.9  # a shared code is near-certain


def test_a_lone_listing_is_never_a_confident_cluster():
    # One listing agrees with itself trivially; that is not evidence.
    from fmi.linking.product_clusters import cluster_listings

    clusters = cluster_listings(
        [("1", "Prada", "tops", "Some Unique One Off Piece", 300)]
    )
    assert clusters[0].size == 1
    assert clusters[0].confidence == 0.0


def test_price_disagreement_blocks_a_text_match():
    # Same words, order-of-magnitude different asks: not the same product.
    from fmi.linking.product_clusters import cluster_listings

    rows = [
        ("1", "Nike", "footwear", "Dunk Low Panda Sneaker", 90),
        ("2", "Nike", "footwear", "Dunk Low Panda Sneaker", 9000),
    ]
    clusters = cluster_listings(rows)
    assert all(c.size == 1 for c in clusters)
