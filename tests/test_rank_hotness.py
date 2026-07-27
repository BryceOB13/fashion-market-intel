"""Hotness ranking tests (Metrics sheet: equal-length trailing windows).

Every assertion here protects one rule, and every fixture is planted so
that removing the rule changes the result:

- an entity with accelerating new listings and rising asks outranks a flat
  one, which is the whole point of the ranking;
- a planted observation AFTER the cutoff changes nothing, and the same row
  DOES change the answer at a later cutoff, so the test depends on it;
- the recent and prior windows are equal length, on a fixture whose ranking
  would flip if the prior window were widened;
- a missing component contributes exactly zero instead of erroring, and the
  denominator still counts its weight, so the entity is pulled toward
  neutral rather than re-weighted;
- a thin entity is flagged low_sample and kept, never dropped;
- duplicate listings, once fmi.dedup publishes them, change the ranking;
- an ask is never taken from a snapshot that says sold.
"""

from __future__ import annotations

import json
import math
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from fmi.analytics.clusters import cluster_key
from fmi.db.connection import connect
from fmi.rank.hotness import (
    COMPONENT_NAMES,
    DEFAULT_WEIGHTS,
    DEFAULT_WINDOW_DAYS,
    HUB_SUPPLY_CENSUS_DDL,
    NEUTRAL_HOTNESS,
    WEIGHTS_VERSION,
    duplicate_exclusions,
    hotness_score,
    resolve_weights,
)

AS_OF = datetime(2026, 6, 30, 12, 0, 0, tzinfo=timezone.utc)
W = DEFAULT_WINDOW_DAYS

# Isolate one component so an assertion about it cannot be rescued or
# masked by another component moving at the same time.
ONLY_NEW_LISTINGS = {name: 0.0 for name in COMPONENT_NAMES} | {
    "new_listing_velocity": 1.0
}
ONLY_ASKS = {name: 0.0 for name in COMPONENT_NAMES} | {"price_momentum": 1.0}


def _in_bucket(bucket: int, offset_days: float = 3.0) -> datetime:
    """A timestamp strictly inside window `bucket`, 0 being the recent one."""
    return AS_OF - timedelta(days=bucket * W + offset_days)


def _fresh():
    return connect(":memory:", apply_schema=True)


def _score(conn, as_of=AS_OF, **kwargs):
    """hotness_score with the local Reddit archive off by default.

    The archive is a real directory on some machines and absent on others,
    so every test that is not about chatter disables it rather than letting
    the machine decide the fixture.
    """
    kwargs.setdefault("use_chatter", False)
    return hotness_score(conn, as_of, **kwargs)


def _listing(conn, listing_id, brand, category="tops", subcategory="tee", region="US"):
    conn.execute(
        "INSERT INTO resale_listings (source, listing_id, brand, brand_raw, "
        "category, subcategory, size_normalized, condition_norm, region, "
        "canonical_url, item_name) VALUES ('poshmark', ?, ?, ?, ?, ?, 'M', "
        "'good', ?, ?, ?)",
        [
            listing_id,
            brand,
            brand,
            category,
            subcategory,
            region,
            f"https://poshmark.com/brand/{listing_id}",
            f"item {listing_id}",
        ],
    )


def _snapshot(
    conn,
    listing_id,
    observed_at,
    *,
    ask=None,
    original=None,
    likes=None,
    comments=None,
    status="active",
):
    conn.execute(
        "INSERT INTO listing_snapshots (source, listing_id, observed_at, status, "
        "asking_price, original_price, currency, likes_count, comments_count) "
        "VALUES ('poshmark', ?, ?, ?, ?, ?, 'USD', ?, ?)",
        [listing_id, observed_at, status, ask, original, likes, comments],
    )


def _seed_bucket(
    conn,
    brand,
    bucket,
    count,
    *,
    prefix=None,
    ask=200.0,
    original=None,
    likes=None,
    comments=None,
    category="tops",
    region="US",
    status="active",
):
    """count listings FIRST observed inside `bucket`, each with one snapshot."""
    prefix = prefix or brand.lower().replace(" ", "_")
    ids = []
    for index in range(count):
        listing_id = f"{prefix}_b{bucket}_{index}"
        _listing(conn, listing_id, brand, category=category, region=region)
        _snapshot(
            conn,
            listing_id,
            _in_bucket(bucket),
            ask=ask,
            original=original,
            likes=likes,
            comments=comments,
            status=status,
        )
        ids.append(listing_id)
    return ids


def _sale(conn, listing_id, sold_at, price=150.0):
    conn.execute(
        "INSERT INTO sale_events (sale_event_id, source, listing_id, sold_at, "
        "sold_at_precision, sold_price, currency, quantity, "
        "evidence_observation_id) VALUES (?, 'poshmark', ?, ?, 'date', ?, 'USD', "
        "1, ?)",
        [str(uuid.uuid4()), listing_id, sold_at, price, str(uuid.uuid4())],
    )


def _by_key(rows):
    return {row["entity_key"]: row for row in rows}


def _component(row, name):
    return row["components"][name]


# ---------------------------------------------------------------------------
# The core ranking claim.
# ---------------------------------------------------------------------------


def test_accelerating_entity_outranks_flat_entity():
    """Accelerating new listings plus rising asks beats a flat entity."""
    conn = _fresh()
    # Rising: 6 new listings in the recent window against 2 before, and the
    # ask level steps up from 175 to 220.
    _seed_bucket(conn, "Rising Label", 0, 6, ask=220.0, original=250.0)
    for bucket in range(1, 6):
        _seed_bucket(conn, "Rising Label", bucket, 2, ask=175.0, original=250.0)
    # Flat: same count and same ask in every window.
    for bucket in range(6):
        _seed_bucket(conn, "Flat Label", bucket, 3, ask=300.0, original=320.0)

    rows = _score(conn)
    assert [row["entity_key"] for row in rows] == ["rising-label", "flat-label"]

    rising, flat = _by_key(rows)["rising-label"], _by_key(rows)["flat-label"]
    assert rising["hotness"] > flat["hotness"]
    # The flat entity is exactly neutral: nothing it does deviates from its
    # own baseline, so every available component standardizes to zero.
    assert flat["hotness"] == pytest.approx(NEUTRAL_HOTNESS)
    assert _component(rising, "new_listing_velocity")["value"] > 0
    assert _component(rising, "price_momentum")["value"] > 0
    assert rising["entity_label"] == "Rising Label"


def test_deepening_discounts_cool_the_score():
    """The inverted discount sign: a deeper discount lowers hotness."""
    conn = _fresh()
    weights = {name: 0.0 for name in COMPONENT_NAMES} | {
        "discount_pressure_inverted": 1.0
    }
    # Same ask level in every window, but the list price is raised so the
    # discount depth deepens from 0.20 to 0.50 in the recent window.
    _seed_bucket(conn, "Cutting Deep", 0, 3, ask=200.0, original=400.0)
    for bucket in range(1, 6):
        _seed_bucket(conn, "Cutting Deep", bucket, 3, ask=200.0, original=250.0)
    for bucket in range(6):
        _seed_bucket(conn, "Holding Firm", bucket, 3, ask=200.0, original=250.0)

    rows = _by_key(_score(conn, weights=weights))
    deep = rows["cutting-deep"]
    firm = rows["holding-firm"]
    assert _component(deep, "discount_pressure_inverted")["raw"] > 0  # depth rose
    assert _component(deep, "discount_pressure_inverted")["value"] < 0  # cooled
    assert deep["hotness"] < NEUTRAL_HOTNESS < firm["hotness"] + 1e-9
    assert deep["hotness"] < firm["hotness"]


# ---------------------------------------------------------------------------
# Point-in-time.
# ---------------------------------------------------------------------------


def test_observation_after_as_of_changes_nothing():
    """No lookahead: a later row is invisible at as_of and visible after it.

    The second half of this test is what makes the first half meaningful:
    the very same planted rows DO move the answer once the cutoff moves past
    them, so the "changed nothing" assertion cannot be passing because the
    plant was inert.
    """
    conn = _fresh()
    _seed_bucket(conn, "Ahead", 0, 5, ask=210.0)
    for bucket in range(1, 6):
        _seed_bucket(conn, "Ahead", bucket, 2, ask=200.0)
    _seed_bucket(conn, "Behind", 0, 3, ask=200.0)
    for bucket in range(1, 6):
        _seed_bucket(conn, "Behind", bucket, 2, ask=200.0)

    before = [(row["entity_key"], row["hotness"]) for row in _score(conn)]
    assert [key for key, _ in before] == ["ahead", "behind"]
    behind_before = dict(before)["behind"]

    # Plant a burst for the trailing entity one day AFTER the cutoff.
    planted = _seed_bucket(
        conn, "Behind", -1, 14, prefix="behind_future", ask=600.0, original=620.0
    )
    assert planted, "the fixture must actually plant rows"
    for listing_id in planted:
        conn.execute(
            "UPDATE listing_snapshots SET observed_at = ? WHERE listing_id = ?",
            [AS_OF + timedelta(days=1), listing_id],
        )

    after = [(row["entity_key"], row["hotness"]) for row in _score(conn)]
    assert after == before

    # The planted rows are real: move the cutoff past them and they land.
    later = _by_key(_score(conn, as_of=AS_OF + timedelta(days=2)))
    assert later["behind"]["hotness"] > behind_before
    assert later["behind"]["hotness"] > later["ahead"]["hotness"]


def test_first_seen_is_not_lowered_by_a_later_observation():
    """A listing already known before the span never counts as new.

    first_seen_at is a minimum over observations at or before the cutoff, so
    re-observing an old listing inside the recent window must not make it
    look newly listed.
    """
    conn = _fresh()
    _listing(conn, "old_1", "Long Standing")
    _snapshot(conn, "old_1", _in_bucket(9), ask=200.0)  # outside the span
    _snapshot(conn, "old_1", _in_bucket(0), ask=200.0)  # re-observed recently

    rows = _by_key(_score(conn))
    series = _component(rows["long-standing"], "new_listing_velocity")["series"]
    assert series == [0, 0, 0, 0, 0, 0]
    # It is still supply, and still counted in the sample.
    assert rows["long-standing"]["sample_count"] == 1


def test_windows_are_equal_length():
    """Equal-length windows, on a fixture where widening the prior flips it.

    Wide Base has a burst two windows back. With equal windows its recent
    burst reads as acceleration; if the prior window were twice as long it
    would swallow that older burst and Wide Base would rank below Even Pace.
    The test asserts both the stored per-window series (which proves the
    grid) and the direction of the flip.
    """
    conn = _fresh()
    counts_wide = {0: 6, 1: 2, 2: 8, 3: 2, 4: 2, 5: 2}
    counts_even = {0: 4, 1: 3, 2: 3, 3: 3, 4: 3, 5: 3}
    for bucket, count in counts_wide.items():
        _seed_bucket(conn, "Wide Base", bucket, count, ask=200.0)
    for bucket, count in counts_even.items():
        _seed_bucket(conn, "Even Pace", bucket, count, ask=200.0)

    rows = _by_key(_score(conn, weights=ONLY_NEW_LISTINGS))
    wide = _component(rows["wide-base"], "new_listing_velocity")
    even = _component(rows["even-pace"], "new_listing_velocity")

    # The window grid itself: one bucket per window, equal length, no bleed.
    assert wide["series"] == [6, 2, 8, 2, 2, 2]
    assert even["series"] == [4, 3, 3, 3, 3, 3]

    # Equal windows: Wide Base accelerates harder and ranks first.
    assert wide["raw"] > even["raw"]
    assert rows["wide-base"]["hotness"] > rows["even-pace"]["hotness"]

    # An unequal comparison (prior window widened to two windows) would
    # reverse the raw signal ordering. This is the property the equal-length
    # rule protects, computed here from the same stored series.
    def unequal(series):
        return math.log1p(series[0]) - math.log1p(series[1] + series[2])

    assert unequal(wide["series"]) < unequal(even["series"])


# ---------------------------------------------------------------------------
# Degradation, sample size, entity survival.
# ---------------------------------------------------------------------------


def test_missing_components_degrade_neutrally_without_dropping_the_entity():
    """A sales-only entity keeps its place and its missing parts score zero.

    The entity has no snapshot at all, so asks, discounts, engagement and
    observed supply have no input. It must still appear, must not raise, and
    its hotness must equal the ONE available component's contribution
    divided by the TOTAL weight, which is what makes a missing component
    neutral rather than silently re-weighting the survivors.
    """
    conn = _fresh()
    _listing(conn, "sales_only_1", "Ledger Only")
    _sale(conn, "sales_only_1", _in_bucket(0))
    _listing(conn, "sales_only_2", "Ledger Only")
    _sale(conn, "sales_only_2", _in_bucket(1))
    # A normal entity alongside it, so the run is not degenerate.
    for bucket in range(6):
        _seed_bucket(conn, "Normal Label", bucket, 3, ask=100.0, original=120.0)

    rows = _by_key(_score(conn))
    assert "ledger-only" in rows
    ledger = rows["ledger-only"]

    for name in (
        "price_momentum",
        "discount_pressure_inverted",
        "engagement_velocity",
        "supply_change",
    ):
        component = _component(ledger, name)
        assert component["available"] is False
        assert component["value"] == 0.0
        assert component["raw"] is None
    assert _component(ledger, "supply_change")["basis"] == "unavailable"

    new_component = _component(ledger, "new_listing_velocity")
    assert new_component["available"] is True
    expected = NEUTRAL_HOTNESS + 50.0 * (
        DEFAULT_WEIGHTS["new_listing_velocity"] * new_component["value"]
    ) / sum(DEFAULT_WEIGHTS.values())
    assert ledger["hotness"] == pytest.approx(expected)


def test_every_component_missing_scores_exactly_neutral():
    """An entity whose every component is flat or absent scores 50.0."""
    conn = _fresh()
    # One listing, first observed long before the span, observed once inside
    # it with no price, no engagement and no comparable window.
    _listing(conn, "quiet_1", "Quiet Label")
    _snapshot(conn, "quiet_1", _in_bucket(9), status="active")
    _snapshot(conn, "quiet_1", _in_bucket(0), status="active")

    rows = _by_key(_score(conn))
    quiet = rows["quiet-label"]
    assert quiet["hotness"] == pytest.approx(NEUTRAL_HOTNESS)
    assert json.loads(quiet["components_json"])["available_components"] == [
        "new_listing_velocity"
    ]


def test_low_sample_is_flagged_and_the_entity_is_kept():
    conn = _fresh()
    _seed_bucket(conn, "Thin One", 0, 1, ask=200.0)
    for bucket in range(6):
        _seed_bucket(conn, "Thick One", bucket, 4, ask=200.0)

    rows = _by_key(_score(conn))
    assert rows["thin-one"]["sample_count"] == 1
    assert rows["thin-one"]["low_sample"] is True
    assert rows["thick-one"]["low_sample"] is False
    # min_samples is a threshold, not a filter.
    assert set(rows) == {"thin-one", "thick-one"}

    strict = _by_key(_score(conn, min_samples=99))
    assert all(row["low_sample"] for row in strict.values())


def test_empty_database_returns_no_rows():
    conn = _fresh()
    assert _score(conn) == []
    assert _score(conn, grain="cluster") == []
    assert _score(conn, grain="category") == []


def test_unkeyable_rows_are_skipped_not_pooled():
    """A listing with no brand does not become an "unknown brand" entity."""
    conn = _fresh()
    conn.execute(
        "INSERT INTO resale_listings (source, listing_id, category, region, "
        "canonical_url, item_name) VALUES ('poshmark', 'nameless', 'tops', "
        "'US', 'https://poshmark.com/brand/x', 'no brand')"
    )
    _snapshot(conn, "nameless", _in_bucket(0), ask=200.0)
    _seed_bucket(conn, "Named Label", 0, 2, ask=200.0)

    assert set(_by_key(_score(conn))) == {"named-label"}
    # The same row is perfectly keyable at category grain.
    assert "tops" in _by_key(_score(conn, grain="category"))


# ---------------------------------------------------------------------------
# Duplicates.
# ---------------------------------------------------------------------------


def _seed_duplicate_fixture(conn):
    """Twin Post's recent count is inflated by 5 cross-posted duplicates."""
    genuine = _seed_bucket(conn, "Twin Post", 0, 3, prefix="twin_real", ask=200.0)
    dupes = _seed_bucket(conn, "Twin Post", 0, 5, prefix="twin_dupe", ask=200.0)
    for bucket in range(1, 6):
        _seed_bucket(conn, "Twin Post", bucket, 2, prefix="twin_real", ask=200.0)
    _seed_bucket(conn, "Clean Feed", 0, 6, ask=200.0)
    for bucket in range(1, 6):
        _seed_bucket(conn, "Clean Feed", bucket, 2, ask=200.0)
    return genuine, dupes


def test_duplicates_excluded_change_the_ranking():
    conn = _fresh()
    genuine, dupes = _seed_duplicate_fixture(conn)

    without = _score(conn, weights=ONLY_NEW_LISTINGS)
    assert [row["entity_key"] for row in without] == ["twin-post", "clean-feed"]
    assert json.loads(without[0]["components_json"])["duplicates_basis"] == "absent"
    assert _component(_by_key(without)["twin-post"], "new_listing_velocity")[
        "series"
    ] == [8, 2, 2, 2, 2, 2]

    conn.execute(
        "CREATE TABLE listing_duplicates (source VARCHAR, listing_id VARCHAR, "
        "group_id VARCHAR, is_canonical BOOLEAN)"
    )
    for listing_id in genuine:
        conn.execute(
            "INSERT INTO listing_duplicates VALUES ('poshmark', ?, 'g', TRUE)",
            [listing_id],
        )
    for listing_id in dupes:
        conn.execute(
            "INSERT INTO listing_duplicates VALUES ('poshmark', ?, 'g', FALSE)",
            [listing_id],
        )

    excluded, basis = duplicate_exclusions(conn)
    assert basis == "is_canonical"
    assert excluded == {("poshmark", listing_id) for listing_id in dupes}

    with_dedup = _score(conn, weights=ONLY_NEW_LISTINGS)
    assert [row["entity_key"] for row in with_dedup] == ["clean-feed", "twin-post"]
    assert _component(_by_key(with_dedup)["twin-post"], "new_listing_velocity")[
        "series"
    ] == [3, 2, 2, 2, 2, 2]
    payload = json.loads(_by_key(with_dedup)["twin-post"]["components_json"])
    assert payload["duplicates_basis"] == "is_canonical"
    assert payload["duplicates_excluded"] == len(dupes)
    # sample_count drops with the duplicates, so a thin entity padded out by
    # cross-posts cannot look well sampled.
    assert _by_key(with_dedup)["twin-post"]["sample_count"] == 5


def test_duplicate_table_shapes_are_probed_not_assumed():
    """A canonical-pointer shape works; an uninterpretable one excludes none."""
    conn = _fresh()
    _, dupes = _seed_duplicate_fixture(conn)

    conn.execute(
        "CREATE TABLE listing_duplicates (source VARCHAR, listing_id VARCHAR, "
        "canonical_listing_id VARCHAR)"
    )
    for listing_id in dupes:
        conn.execute(
            "INSERT INTO listing_duplicates VALUES ('poshmark', ?, 'twin_real_b0_0')",
            [listing_id],
        )
    excluded, basis = duplicate_exclusions(conn)
    assert basis == "canonical_listing_id"
    assert excluded == {("poshmark", listing_id) for listing_id in dupes}
    assert [row["entity_key"] for row in _score(conn, weights=ONLY_NEW_LISTINGS)] == [
        "clean-feed",
        "twin-post",
    ]

    other = _fresh()
    _seed_duplicate_fixture(other)
    other.execute(
        "CREATE TABLE listing_duplicates (pair_hash VARCHAR, note VARCHAR)"
    )
    excluded, basis = duplicate_exclusions(other)
    assert basis == "unrecognized"
    assert excluded == set()
    # Nothing is excluded on a shape this reader cannot interpret, and the
    # row says so rather than guessing which side of a pair to drop.
    rows = _score(other, weights=ONLY_NEW_LISTINGS)
    assert json.loads(rows[0]["components_json"])["duplicates_basis"] == "unrecognized"
    assert [row["entity_key"] for row in rows] == ["twin-post", "clean-feed"]


# ---------------------------------------------------------------------------
# Fact separation and the individual components.
# ---------------------------------------------------------------------------


def test_ask_is_never_taken_from_a_sold_snapshot():
    """A sold status contributes no ask and no sale is invented from it."""
    conn = _fresh()
    _listing(conn, "gone_1", "Sold Out")
    _snapshot(conn, "gone_1", _in_bucket(1), ask=100.0, status="active")
    _snapshot(conn, "gone_1", _in_bucket(0), ask=500.0, status="sold")

    rows = _by_key(_score(conn))
    momentum = _component(rows["sold-out"], "price_momentum")
    assert momentum["series"][0] is None
    assert momentum["series"][1] == pytest.approx(100.0)
    assert momentum["available"] is False
    # No sale event exists, and nothing here created one.
    assert conn.execute("SELECT count(*) FROM sale_events").fetchone()[0] == 0


def test_engagement_uses_snapshot_changes_on_a_matched_panel():
    conn = _fresh()
    weights = {name: 0.0 for name in COMPONENT_NAMES} | {"engagement_velocity": 1.0}
    # One listing observed in four consecutive windows with a rising
    # cumulative like count: flows are 40, 10, 10 going back in time.
    _listing(conn, "eng_1", "Buzzy")
    for bucket, likes in ((3, 10), (2, 20), (1, 30), (0, 70)):
        _snapshot(conn, "eng_1", _in_bucket(bucket), ask=200.0, likes=likes, comments=0)
    _listing(conn, "eng_2", "Steady Buzz")
    for bucket, likes in ((3, 10), (2, 20), (1, 30), (0, 40)):
        _snapshot(conn, "eng_2", _in_bucket(bucket), ask=200.0, likes=likes, comments=0)

    rows = _by_key(_score(conn, weights=weights))
    buzzy = _component(rows["buzzy"], "engagement_velocity")
    assert buzzy["series"][:3] == [40.0, 10.0, 10.0]
    assert buzzy["available"] is True
    assert rows["buzzy"]["hotness"] > rows["steady-buzz"]["hotness"]
    # The last two windows have no matched panel, so their flow is None and
    # is dropped from the baseline rather than read as zero engagement.
    assert buzzy["series"][3] is None


def test_supply_component_prefers_the_hub_census():
    conn = _fresh()
    weights = {name: 0.0 for name in COMPONENT_NAMES} | {"supply_change": 1.0}
    for bucket in range(6):
        _seed_bucket(conn, "Census Brand", bucket, 2, ask=200.0)

    fallback = _by_key(_score(conn, weights=weights))["census-brand"]
    assert _component(fallback, "supply_change")["basis"] == (
        "observed_active_listing_count"
    )

    conn.execute(HUB_SUPPLY_CENSUS_DDL)
    counts = {0: 9600, 1: 8000, 2: 7900, 3: 7950, 4: 7900, 5: 7900}
    for bucket, count in counts.items():
        conn.execute(
            "INSERT INTO hub_supply_census (source, hub_url, observed_at, brand, "
            "category, listings_count, listings_count_raw) VALUES ('poshmark', "
            "'https://poshmark.com/brand/Census-Brand', ?, 'Census Brand', "
            "'tops', ?, ?)",
            [_in_bucket(bucket), count, f"{count} Listings"],
        )

    with_census = _by_key(_score(conn, weights=weights))["census-brand"]
    component = _component(with_census, "supply_change")
    assert component["basis"] == "hub_listing_count_census"
    assert component["series"] == [float(counts[b]) for b in range(6)]
    assert component["raw"] == pytest.approx((9600 - 8000) / 8000)
    assert with_census["hotness"] > NEUTRAL_HOTNESS

    # A regional slice cannot use a global hub total, and says so.
    regional = _by_key(_score(conn, weights=weights, region="US"))["census-brand"]
    assert _component(regional, "supply_change")["basis"] == (
        "observed_active_listing_count"
    )


class _StubArchive:
    """Minimal stand-in for fmi.capture.imports.reddit_local.RedditLocalArchive."""

    def __init__(self, rows):
        self._rows = rows
        self.available = True

    def mentions(self, subreddits=None, *, start=None, end=None, limit=None):
        return [
            row
            for row in self._rows
            if (start is None or row["created_at"] > start)
            and (end is None or row["created_at"] <= end)
        ]


def test_chatter_component_reads_the_local_archive():
    conn = _fresh()
    weights = {name: 0.0 for name in COMPONENT_NAMES} | {"chatter_momentum": 1.0}
    for bucket in range(6):
        _seed_bucket(conn, "Talked About", bucket, 2, ask=200.0)
        _seed_bucket(conn, "Ignored", bucket, 2, ask=200.0)

    mentions = []
    plan = {0: 9, 1: 2, 2: 2, 3: 2, 4: 2, 5: 2}
    for bucket, count in plan.items():
        for index in range(count):
            mentions.append(
                {
                    "created_at": _in_bucket(bucket, 2.0 + index * 0.01),
                    "text": f"picked up a Talked About piece today {index}",
                }
            )
    # One mention after the cutoff, which must not be counted.
    mentions.append(
        {"created_at": AS_OF + timedelta(days=1), "text": "Talked About restock"}
    )

    rows = _by_key(
        _score(
            conn,
            weights=weights,
            use_chatter=True,
            chatter_archive=_StubArchive(mentions),
        )
    )
    hot = _component(rows["talked-about"], "chatter_momentum")
    assert hot["series"] == [9.0, 2.0, 2.0, 2.0, 2.0, 2.0]
    assert hot["available"] is True
    assert rows["talked-about"]["hotness"] > rows["ignored"]["hotness"]
    # No term match at all degrades to neutral, it does not drop the entity.
    cold = _component(rows["ignored"], "chatter_momentum")
    assert cold["value"] == 0.0
    assert rows["ignored"]["hotness"] == pytest.approx(NEUTRAL_HOTNESS)


def test_region_filter_restricts_the_entity_universe():
    conn = _fresh()
    _seed_bucket(conn, "Split Region", 0, 3, prefix="us", ask=200.0, region="US")
    _seed_bucket(conn, "Split Region", 0, 5, prefix="eu", ask=200.0, region="EU")

    globally = _by_key(_score(conn))["split-region"]
    us_only = _by_key(_score(conn, region="US"))["split-region"]
    assert globally["sample_count"] == 8
    assert us_only["sample_count"] == 3
    assert us_only["region"] == "US"


# ---------------------------------------------------------------------------
# Grains, weights, persistence.
# ---------------------------------------------------------------------------


def test_cluster_and_category_grains_use_the_shared_keys():
    conn = _fresh()
    for bucket in range(6):
        _seed_bucket(conn, "Cohort Brand", bucket, 2, ask=200.0, category="outerwear")

    clusters = _by_key(_score(conn, grain="cluster"))
    expected = cluster_key("Cohort Brand", "outerwear", "tee", "M", "good")
    assert expected in clusters
    assert clusters[expected]["grain"] == "cluster"

    categories = _by_key(_score(conn, grain="category"))
    assert set(categories) == {"outerwear"}


def test_weights_are_validated_and_versioned():
    assert resolve_weights(None) == (DEFAULT_WEIGHTS, WEIGHTS_VERSION)
    effective, version = resolve_weights({"price_momentum": 0.5})
    assert effective["price_momentum"] == 0.5
    assert effective["new_listing_velocity"] == DEFAULT_WEIGHTS["new_listing_velocity"]
    assert version.startswith("custom_")
    # The same override is the same version; a different one is not.
    assert resolve_weights({"price_momentum": 0.5})[1] == version
    assert resolve_weights({"price_momentum": 0.6})[1] != version

    with pytest.raises(ValueError):
        resolve_weights({"not_a_component": 1.0})
    with pytest.raises(ValueError):
        resolve_weights({"price_momentum": -1.0})
    with pytest.raises(ValueError):
        resolve_weights({name: 0.0 for name in COMPONENT_NAMES})


def test_invalid_arguments_raise():
    conn = _fresh()
    with pytest.raises(ValueError):
        _score(conn, grain="designer")
    with pytest.raises(ValueError):
        _score(conn, window_days=0)
    with pytest.raises(ValueError):
        _score(conn, min_samples=0)


def test_slice_is_replaced_not_appended_and_carries_the_contract():
    conn = _fresh()
    for bucket in range(6):
        _seed_bucket(conn, "Persisted", bucket, 3, ask=200.0, original=250.0)

    _score(conn)
    _score(conn)
    rows = conn.execute(
        "SELECT entity_key, grain, region, as_of_date, hotness, sample_count, "
        "low_sample, weights_version, components_json FROM hotness_daily"
    ).fetchall()
    assert len(rows) == 1
    entity_key, grain, region, as_of_date, hotness, sample, low, version, payload = (
        rows[0]
    )
    assert (entity_key, grain, region) == ("persisted", "brand", "global")
    assert as_of_date == AS_OF.date()
    assert version == WEIGHTS_VERSION
    # sample_count spans the recent OR prior window (the documented
    # contract in hotness.py and entity_snapshot_windows.sql), so buckets
    # 0 and 1 both contribute their 3 distinct listings. Seeding 6 buckets
    # does not inflate it further, which is what proves the window is
    # bounded rather than counting all history.
    assert sample == 6 and low is False
    assert hotness == pytest.approx(NEUTRAL_HOTNESS)

    parsed = json.loads(payload)
    assert set(parsed["components"]) == set(COMPONENT_NAMES)
    assert parsed["window_days"] == W
    assert parsed["weights_version"] == WEIGHTS_VERSION
    # Both window bounds are stored, and both end at or before the cutoff.
    assert parsed["recent_window"][1] == AS_OF.isoformat()
    assert parsed["prior_window"][1] == parsed["recent_window"][0]

    # A different grain is a different slice, not an overwrite.
    _score(conn, grain="category")
    assert conn.execute("SELECT count(*) FROM hotness_daily").fetchone()[0] == 2


def test_persist_false_scores_without_writing():
    conn = _fresh()
    _seed_bucket(conn, "Ephemeral", 0, 2, ask=200.0)
    rows = _score(conn, persist=False)
    assert rows
    with pytest.raises(Exception):
        conn.execute("SELECT count(*) FROM hotness_daily").fetchone()
