"""Pricing-tier engine tests (Metrics sheet, Product Model sheet).

Three properties are asserted with planted fixtures, so each assertion
fails if the rule it protects is removed:

- premium and value are relative to the category, not to absolute price;
- asks never contribute to a sold-price statistic, and a 'sold' status on
  a snapshot without a sale_events row is not a sale;
- every price input is bounded at the as-of cutoff, in both the tier
  profile and the migration comparison.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from fmi.analytics.clusters import assign_clusters, cluster_key, stable_group_id
from fmi.analytics.pricing import (
    archive_premium,
    price_tiers,
    quantile,
    tier_migration,
)
from fmi.db.connection import connect

AS_OF = datetime(2026, 6, 30, 12, 0, 0, tzinfo=timezone.utc)
# 90 days before AS_OF, the boundary between the migration windows.
CURRENT_SALE_AT = datetime(2026, 5, 15, 12, 0, 0, tzinfo=timezone.utc)
PRIOR_SALE_AT = datetime(2026, 2, 15, 12, 0, 0, tzinfo=timezone.utc)
ASK_OBSERVED_AT = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
AFTER_CUTOFF = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc)

# Ask price offset over the realized price for every seeded listing, so an
# ask and a sale for the same listing are always distinguishable.
ASK_OFFSET = 50.0


def _insert_listing(conn, listing_id, brand, category, subcategory, size, condition):
    conn.execute(
        "INSERT INTO resale_listings (source, listing_id, item_name, canonical_url, "
        "brand, category, subcategory, size_normalized, condition_norm, region) "
        "VALUES ('grailed', ?, ?, ?, ?, ?, ?, ?, ?, 'US')",
        [
            listing_id,
            f"item {listing_id}",
            f"https://www.grailed.com/listings/{listing_id}",
            brand,
            category,
            subcategory,
            size,
            condition,
        ],
    )


def _insert_sale(conn, listing_id, price, sold_at):
    conn.execute(
        "INSERT INTO sale_events (sale_event_id, source, listing_id, sold_at, "
        "sold_at_precision, sold_price, currency, quantity, evidence_observation_id) "
        "VALUES (?, 'grailed', ?, ?, 'date', ?, 'USD', 1, ?)",
        [str(uuid.uuid4()), listing_id, sold_at, price, str(uuid.uuid4())],
    )


def _seed_cohort(
    conn,
    prefix,
    brand,
    category,
    subcategory,
    prices,
    size="M",
    condition="good",
    sold_at=CURRENT_SALE_AT,
    with_ask=True,
):
    """One listing per price: an active ask plus an explicit sale event."""
    listing_ids = []
    for index, price in enumerate(prices):
        listing_id = f"{prefix}_{index}"
        listing_ids.append(listing_id)
        _insert_listing(conn, listing_id, brand, category, subcategory, size, condition)
        if with_ask:
            conn.execute(
                "INSERT INTO listing_snapshots (source, listing_id, observed_at, "
                "status, asking_price, currency) VALUES ('grailed', ?, ?, 'active', "
                "?, 'USD')",
                [listing_id, ASK_OBSERVED_AT, price + ASK_OFFSET],
            )
        _insert_sale(conn, listing_id, price, sold_at)
    return listing_ids


def _link_collection(conn, listing_ids, collection_year, brand="Old Atelier"):
    """Link listings to a collection entity carrying collections.year."""
    collection_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO fashion_entities (entity_id, entity_type, canonical_name) "
        "VALUES (?, 'collection', ?)",
        [collection_id, f"{brand} {collection_year}"],
    )
    conn.execute(
        "INSERT INTO collections (collection_id, brand, collection_label_raw, year) "
        "VALUES (?, ?, ?, ?)",
        [collection_id, brand, f"{brand} {collection_year} collection", collection_year],
    )
    for listing_id in listing_ids:
        conn.execute(
            "INSERT INTO entity_links (link_id, source_object_type, source_object_id, "
            "entity_id, link_method, confidence) VALUES (?, 'listing', ?, ?, "
            "'exact_id', 1.0)",
            [str(uuid.uuid4()), f"grailed:{listing_id}", collection_id],
        )


# Cohort keys used by the assertions.
KEY_T1 = cluster_key("Vintage Tee Co", "tops", "tee", "M", "good")
KEY_T2 = cluster_key("Mid Tee Co", "tops", "tee", "M", "good")
KEY_T3 = cluster_key("Rare Tee Co", "tops", "tee", "M", "good")
KEY_O1 = cluster_key("Basic Coat Co", "outerwear", "coat", "M", "good")
KEY_O2 = cluster_key("Mid Coat Co", "outerwear", "coat", "M", "good")
KEY_O3 = cluster_key("Top Coat Co", "outerwear", "coat", "M", "good")


@pytest.fixture()
def conn():
    """Two price levels across several categories, plus planted traps."""
    connection = connect(":memory:", apply_schema=True)

    # Cheap category. Three cohorts so all three tiers are reachable.
    _seed_cohort(connection, "T1", "Vintage Tee Co", "tops", "tee", [20, 22, 24])
    _seed_cohort(connection, "T2", "Mid Tee Co", "tops", "tee", [45, 50, 55])
    _seed_cohort(connection, "T3", "Rare Tee Co", "tops", "tee", [90, 100, 110])

    # Expensive category. Its cheapest cohort still costs far more than the
    # cheap category's dearest cohort.
    _seed_cohort(connection, "O1", "Basic Coat Co", "outerwear", "coat", [400, 420, 440])
    _seed_cohort(connection, "O2", "Mid Coat Co", "outerwear", "coat", [700, 750, 800])
    _seed_cohort(connection, "O3", "Top Coat Co", "outerwear", "coat", [1000, 1100, 1200])

    # Archive comparison: an archive-era cohort against a contemporary one.
    archive_dresses = _seed_cohort(
        connection, "A1", "Old Atelier", "dresses", "dress", [800, 900, 1000]
    )
    new_dresses = _seed_cohort(
        connection, "N1", "New Atelier", "dresses", "dress", [400, 450, 500]
    )
    _link_collection(connection, archive_dresses, 1998, brand="Old Atelier")
    # A recent collection link must NOT read as archive.
    _link_collection(connection, new_dresses[:1], 2020, brand="New Atelier")

    # A thin archive comparison: one observation on each side.
    archive_shoes = _seed_cohort(
        connection, "A2", "Old Cobbler", "shoes", "sneaker", [300], size="10"
    )
    _seed_cohort(connection, "N2", "New Cobbler", "shoes", "sneaker", [150], size="10")
    _link_collection(connection, archive_shoes, 1995, brand="Old Cobbler")

    # One brand across two categories, for the brand grain. Each category
    # holds a single cohort, which is also the no-comparables guard.
    _seed_cohort(connection, "X1", "Cross Brand", "accessories", "belt", [60, 70, 80])
    _seed_cohort(connection, "X2", "Cross Brand", "bags", "tote", [200, 220, 240])

    # Trap 1: a snapshot that says 'sold' and carries both an asking_price
    # and a snapshot sold_price, with NO sale_events row. It shares cohort
    # O1's attributes, so if a sale were inferred from it, or if the
    # snapshot sold_price were read, cohort O1's sold statistics would
    # move. It is also excluded from asks, because the latest snapshot is
    # not active.
    _insert_listing(
        connection, "TRAP", "Basic Coat Co", "outerwear", "coat", "M", "good"
    )
    connection.execute(
        "INSERT INTO listing_snapshots (source, listing_id, observed_at, status, "
        "asking_price, sold_price, currency) VALUES ('grailed', 'TRAP', ?, 'sold', "
        "9999, 9999, 'USD')",
        [datetime(2026, 5, 20, 12, 0, 0, tzinfo=timezone.utc)],
    )

    # Trap 2: a real sale AFTER the cutoff on an existing cohort T1
    # listing. Point-in-time leakage would move T1's median off 22.
    _insert_sale(connection, "T1_0", 50000, AFTER_CUTOFF)

    yield connection
    connection.close()


def _by_group(rows):
    return {(row["price_basis"], row["group_label"]): row for row in rows}


def test_quantile_matches_linear_interpolation():
    assert quantile([10.0], 0.5) == 10.0
    assert quantile([10.0, 20.0], 0.5) == pytest.approx(15.0)
    assert quantile([1.0, 2.0, 3.0], 0.5) == pytest.approx(2.0)
    assert quantile([1.0, 2.0, 3.0, 4.0], 0.33) == pytest.approx(1.99)
    with pytest.raises(ValueError):
        quantile([], 0.5)
    with pytest.raises(ValueError):
        quantile([1.0], 1.5)


def test_price_tiers_are_relative_to_category(conn):
    """A cheap category's dearest cohort is premium within that category.

    The dearest tops cohort has a median of 100 and is premium; the
    cheapest outerwear cohort has a median of 420 and is value. An
    absolute-dollar tier rule would rank them the other way round, so this
    assertion depends on the category-relative ranking.
    """
    rows = _by_group(price_tiers(conn, AS_OF, grain="cluster"))

    assert rows[("sold", KEY_T1)]["tier"] == "value"
    assert rows[("sold", KEY_T2)]["tier"] == "mid"
    assert rows[("sold", KEY_T3)]["tier"] == "premium"
    assert rows[("sold", KEY_O1)]["tier"] == "value"
    assert rows[("sold", KEY_O2)]["tier"] == "mid"
    assert rows[("sold", KEY_O3)]["tier"] == "premium"

    premium_tee = rows[("sold", KEY_T3)]
    value_coat = rows[("sold", KEY_O1)]
    assert premium_tee["q_median"] == pytest.approx(100.0)
    assert value_coat["q_median"] == pytest.approx(420.0)
    assert premium_tee["q_median"] < value_coat["q_median"]

    assert rows[("sold", KEY_T1)]["category_percentile"] == pytest.approx(0.0)
    assert rows[("sold", KEY_T2)]["category_percentile"] == pytest.approx(0.5)
    assert rows[("sold", KEY_T3)]["category_percentile"] == pytest.approx(1.0)
    assert rows[("sold", KEY_T1)]["category_group_count"] == 3

    # The ask basis is ranked separately and reaches the same ordering.
    assert rows[("ask", KEY_T3)]["tier"] == "premium"
    assert rows[("ask", KEY_T3)]["q_median"] == pytest.approx(100.0 + ASK_OFFSET)


def test_price_tiers_report_quantile_edges_and_sample_counts(conn):
    rows = _by_group(price_tiers(conn, AS_OF, tier_edges=(0.25, 0.75), grain="cluster"))
    cohort = rows[("sold", KEY_O2)]
    assert cohort["sample_count"] == 3
    assert cohort["listing_count"] == 3
    assert cohort["price_min"] == pytest.approx(700.0)
    assert cohort["price_max"] == pytest.approx(800.0)
    assert cohort["q_low"] == pytest.approx(725.0)
    assert cohort["q_median"] == pytest.approx(750.0)
    assert cohort["q_high"] == pytest.approx(775.0)
    assert cohort["tier_edge_low"] == 0.25
    assert cohort["tier_edge_high"] == 0.75
    assert cohort["low_sample"] is False


def test_price_tiers_flag_low_sample_and_guard_lone_categories(conn):
    rows = _by_group(price_tiers(conn, AS_OF, grain="cluster", min_samples=3))
    thin = rows[("sold", cluster_key("Old Cobbler", "shoes", "sneaker", "10", "good"))]
    assert thin["sample_count"] == 1
    assert thin["low_sample"] is True

    # A category with a single cohort has no comparables: it is reported
    # mid with a NULL percentile rather than being called premium.
    lone = rows[("sold", cluster_key("Cross Brand", "accessories", "belt", "M", "good"))]
    assert lone["category_group_count"] == 1
    assert lone["category_percentile"] is None
    assert lone["tier"] == "mid"
    assert lone["low_sample"] is False


def test_asks_never_contribute_to_a_sold_price_statistic(conn):
    """The planted sold-status snapshot with no sale_event is excluded.

    Cohort O1 has exactly three explicit sales at 400/420/440. The trap
    listing shares the cohort and carries asking_price = sold_price = 9999
    on a snapshot whose status is 'sold'. Reading the snapshot sold_price,
    or treating the ask as a sale, would show up here.
    """
    rows = _by_group(price_tiers(conn, AS_OF, grain="cluster"))
    sold_cohort = rows[("sold", KEY_O1)]
    assert sold_cohort["sample_count"] == 3
    assert sold_cohort["listing_count"] == 3
    assert sold_cohort["price_max"] == pytest.approx(440.0)
    assert sold_cohort["q_median"] == pytest.approx(420.0)

    # The stale ask on a non-active snapshot is not a current ask either.
    ask_cohort = rows[("ask", KEY_O1)]
    assert ask_cohort["sample_count"] == 3
    assert ask_cohort["price_max"] == pytest.approx(440.0 + ASK_OFFSET)

    assert all(row["price_max"] < 9999 for row in rows.values())
    assert all(row["q_median"] < 9999 for row in rows.values())


def test_price_tiers_are_point_in_time(conn):
    """A sale after the cutoff cannot move an earlier tier profile.

    Cohort T1 has a planted 50000 sale dated after AS_OF. Its median must
    stay at 22 and its sample count at 3 at the cutoff, and the later sale
    must appear once the cutoff moves past it.
    """
    at_cutoff = _by_group(price_tiers(conn, AS_OF, grain="cluster"))[("sold", KEY_T1)]
    assert at_cutoff["sample_count"] == 3
    assert at_cutoff["q_median"] == pytest.approx(22.0)
    assert at_cutoff["price_max"] == pytest.approx(24.0)

    # Moving the cutoff past the sale makes it visible, which proves the
    # assertions above were constrained by the as-of bound rather than by
    # an accident of the fixture. The median is robust to the outlier, so
    # the sample count, the maximum and the median shift are the evidence.
    later = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
    after = _by_group(price_tiers(conn, later, grain="cluster"))[("sold", KEY_T1)]
    assert after["sample_count"] == 4
    assert after["price_max"] == pytest.approx(50000.0)
    assert after["q_median"] == pytest.approx(23.0)
    assert after["q_high"] == pytest.approx(quantile([20.0, 22.0, 24.0, 50000.0], 0.66))


def test_price_tiers_group_id_matches_item_clusters(conn):
    assign_clusters(conn, as_of=AS_OF, min_members=2)
    rows = _by_group(price_tiers(conn, AS_OF, grain="cluster"))
    stored = conn.execute(
        "SELECT cluster_id FROM item_clusters WHERE cluster_key = ? AND as_of_at = ? "
        "LIMIT 1",
        [KEY_O1, AS_OF],
    ).fetchone()
    assert str(stored[0]) == stable_group_id(KEY_O1)
    assert rows[("sold", KEY_O1)]["group_id"] == str(stored[0])


def test_price_tiers_materializes_the_table_per_basis_slice(conn):
    written = price_tiers(conn, AS_OF, grain="cluster")
    stored = conn.execute("SELECT count(*) FROM price_tiers").fetchone()[0]
    assert stored == len(written)

    # Re-running the same slice replaces it rather than duplicating.
    price_tiers(conn, AS_OF, grain="cluster")
    assert conn.execute("SELECT count(*) FROM price_tiers").fetchone()[0] == stored

    # Recomputing only one basis leaves the other basis's rows in place.
    price_tiers(conn, AS_OF, grain="cluster", price_basis="sold")
    bases = conn.execute(
        "SELECT price_basis, count(*) FROM price_tiers GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert [row[0] for row in bases] == ["ask", "sold"]


def test_price_tiers_brand_grain_splits_a_brand_by_category(conn):
    rows = price_tiers(conn, AS_OF, grain="brand", price_basis="sold")
    cross = [row for row in rows if row["group_label"] == "cross-brand"]
    assert len(cross) == 2
    assert {row["category"] for row in cross} == {"accessories", "bags"}
    assert len({row["group_id"] for row in cross}) == 2
    assert all(row["grain"] == "brand" for row in rows)


def test_price_tiers_window_days_restricts_the_profile(conn):
    """A 30-day window excludes the May sales that a 90-day window keeps."""
    windowed = price_tiers(conn, AS_OF, grain="cluster", window_days=30)
    assert _by_group(windowed).get(("sold", KEY_T1)) is None
    wide = _by_group(price_tiers(conn, AS_OF, grain="cluster", window_days=90))
    assert wide[("sold", KEY_T1)]["sample_count"] == 3
    assert wide[("sold", KEY_T1)]["window_start"] is not None


def test_price_tiers_validates_its_arguments(conn):
    with pytest.raises(ValueError):
        price_tiers(conn, AS_OF, tier_edges=(0.66, 0.33))
    with pytest.raises(ValueError):
        price_tiers(conn, AS_OF, tier_edges=(0.0, 0.66))
    with pytest.raises(ValueError):
        price_tiers(conn, AS_OF, tier_edges=(0.2, 0.4, 0.6))
    with pytest.raises(ValueError):
        price_tiers(conn, AS_OF, grain="silhouette")
    with pytest.raises(ValueError):
        price_tiers(conn, AS_OF, price_basis="listing_snapshot_sold_price")
    with pytest.raises(ValueError):
        price_tiers(conn, AS_OF, window_days=0)


@pytest.fixture()
def migration_conn():
    """Two comparable windows: one cohort moves upmarket, three do not."""
    connection = connect(":memory:", apply_schema=True)

    def two_windows(prefix, brand, category, subcategory, prior, current):
        _seed_cohort(
            connection,
            f"{prefix}p",
            brand,
            category,
            subcategory,
            prior,
            sold_at=PRIOR_SALE_AT,
            with_ask=False,
        )
        _seed_cohort(
            connection,
            f"{prefix}c",
            brand,
            category,
            subcategory,
            current,
            sold_at=CURRENT_SALE_AT,
            with_ask=False,
        )

    # The mover: cheapest outerwear cohort in the prior window, dearest in
    # the current window, so it crosses from value to premium.
    two_windows("MO1", "Basic Coat Co", "outerwear", "coat", [400, 420, 440],
                [1300, 1400, 1500])
    two_windows("MO2", "Mid Coat Co", "outerwear", "coat", [700, 750, 800],
                [700, 750, 800])
    two_windows("MO3", "Top Coat Co", "outerwear", "coat", [1000, 1100, 1200],
                [1000, 1100, 1200])

    # A category where nothing moves at all, in price or in standing.
    two_windows("MT1", "Vintage Tee Co", "tops", "tee", [20, 22, 24], [20, 22, 24])
    two_windows("MT2", "Mid Tee Co", "tops", "tee", [45, 50, 55], [45, 50, 55])
    two_windows("MT3", "Rare Tee Co", "tops", "tee", [90, 100, 110], [90, 100, 110])

    # Leakage tripwire: a huge sale after the cutoff on the flat cohort.
    _insert_sale(connection, "MT1c_0", 40000, AFTER_CUTOFF)

    yield connection
    connection.close()


def test_tier_migration_detects_a_planted_upmarket_move(migration_conn):
    rows = {row["group_label"]: row for row in tier_migration(migration_conn, AS_OF)}
    mover = rows[KEY_O1]
    assert mover["prior_tier"] == "value"
    assert mover["current_tier"] == "premium"
    assert mover["tier_delta"] == 2
    assert mover["direction"] == "upmarket"
    assert mover["magnitude"] == pytest.approx(2.0)
    assert mover["magnitude_basis"] == "tier"
    assert mover["prior_median"] == pytest.approx(420.0)
    assert mover["current_median"] == pytest.approx(1400.0)
    assert mover["median_pct_change"] == pytest.approx((1400.0 - 420.0) / 420.0)
    assert mover["prior_percentile"] == pytest.approx(0.0)
    assert mover["current_percentile"] == pytest.approx(1.0)
    assert mover["prior_sample_count"] == 3
    assert mover["current_sample_count"] == 3
    assert mover["low_sample"] is False
    # Ranked most-moved first.
    assert tier_migration(migration_conn, AS_OF)[0]["group_label"] == KEY_O1


def test_tier_migration_reports_stable_when_nothing_moved(migration_conn):
    rows = {row["group_label"]: row for row in tier_migration(migration_conn, AS_OF)}
    for key, tier in ((KEY_T1, "value"), (KEY_T2, "mid"), (KEY_T3, "premium")):
        row = rows[key]
        assert row["direction"] == "stable"
        assert row["magnitude"] == pytest.approx(0.0)
        assert row["magnitude_basis"] == "none"
        assert row["prior_tier"] == tier
        assert row["current_tier"] == tier
        assert row["percentile_delta"] == pytest.approx(0.0)
        assert row["median_pct_change"] == pytest.approx(0.0)
        assert row["prior_sample_count"] == 3
        assert row["current_sample_count"] == 3


def test_tier_migration_is_point_in_time(migration_conn):
    """The post-cutoff 40000 sale must not make the flat cohort move."""
    flat = {row["group_label"]: row for row in tier_migration(migration_conn, AS_OF)}[
        KEY_T1
    ]
    assert flat["current_median"] == pytest.approx(22.0)
    assert flat["direction"] == "stable"

    later = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
    leaked = {
        row["group_label"]: row for row in tier_migration(migration_conn, later)
    }
    # With the cutoff moved past it the sale is visible, which proves the
    # earlier assertion was constrained by the as-of bound and not by an
    # accident of the fixture.
    assert leaked[KEY_T1]["current_median"] > 22.0
    assert leaked[KEY_T1]["direction"] == "upmarket"


def test_tier_migration_reports_windows_and_validates_arguments(migration_conn):
    rows = tier_migration(migration_conn, AS_OF, lookback_days=90)
    row = rows[0]
    assert row["lookback_days"] == 90
    assert row["prior_window_end"] == row["current_window_start"]
    assert row["current_window_end"] == AS_OF
    assert (row["current_window_start"] - row["prior_window_start"]).days == 90
    assert row["price_basis"] == "sold"

    with pytest.raises(ValueError):
        tier_migration(migration_conn, AS_OF, lookback_days=0)
    with pytest.raises(ValueError):
        tier_migration(migration_conn, AS_OF, price_basis=("sold", "ask"))
    with pytest.raises(ValueError):
        tier_migration(migration_conn, AS_OF, percentile_threshold=-0.1)


def test_archive_premium_computes_the_expected_ratio(conn):
    rows = {
        (row["price_basis"], row["category"]): row
        for row in archive_premium(conn, AS_OF, archive_before_year=2010)
    }
    dresses = rows[("sold", "dresses")]
    assert dresses["archive_median"] == pytest.approx(900.0)
    assert dresses["non_archive_median"] == pytest.approx(450.0)
    assert dresses["archive_premium_ratio"] == pytest.approx(2.0)
    assert dresses["archive_premium_pct"] == pytest.approx(100.0)
    assert dresses["archive_sample_count"] == 3
    assert dresses["archive_listing_count"] == 3
    assert dresses["archive_cluster_count"] == 1
    assert dresses["archive_earliest_year"] == 1998
    assert dresses["low_sample"] is False
    # The listing linked to a 2020 collection stays on the comparable side.
    assert dresses["non_archive_sample_count"] == 3
    assert dresses["non_archive_listing_count"] == 3

    # Asks are reported separately and never pooled with sales.
    ask_dresses = rows[("ask", "dresses")]
    assert ask_dresses["archive_median"] == pytest.approx(900.0 + ASK_OFFSET)
    assert ask_dresses["archive_premium_ratio"] == pytest.approx(950.0 / 500.0)

    # Categories with no archive association are not reported at all.
    assert ("sold", "tops") not in rows
    assert ("sold", "outerwear") not in rows


def test_archive_premium_flags_low_sample(conn):
    rows = {
        (row["price_basis"], row["category"]): row
        for row in archive_premium(conn, AS_OF, archive_before_year=2010)
    }
    shoes = rows[("sold", "shoes")]
    assert shoes["archive_sample_count"] == 1
    assert shoes["non_archive_sample_count"] == 1
    assert shoes["archive_premium_ratio"] == pytest.approx(2.0)
    assert shoes["low_sample"] is True


def test_archive_premium_honours_the_archive_year_boundary(conn):
    # Both planted collections are from 1995 and 1998, so a 1990 boundary
    # leaves nothing archive-era.
    assert archive_premium(conn, AS_OF, archive_before_year=1990) == []
    # A 2021 boundary pulls the 2020 collection in as well, moving one
    # dress listing from the comparable side to the archive side.
    rows = {
        (row["price_basis"], row["category"]): row
        for row in archive_premium(conn, AS_OF, archive_before_year=2021)
    }
    dresses = rows[("sold", "dresses")]
    assert dresses["archive_sample_count"] == 4
    assert dresses["archive_cluster_count"] == 2
    assert dresses["non_archive_sample_count"] == 2


def test_archive_premium_is_point_in_time_on_price(conn):
    """Only prices at or before the cutoff enter either side of the ratio."""
    _insert_sale(conn, "A1_0", 90000, AFTER_CUTOFF)
    at_cutoff = {
        (row["price_basis"], row["category"]): row
        for row in archive_premium(conn, AS_OF, archive_before_year=2010)
    }
    assert at_cutoff[("sold", "dresses")]["archive_median"] == pytest.approx(900.0)
    assert at_cutoff[("sold", "dresses")]["archive_sample_count"] == 3

    later = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
    after = {
        (row["price_basis"], row["category"]): row
        for row in archive_premium(conn, later, archive_before_year=2010)
    }
    assert after[("sold", "dresses")]["archive_sample_count"] == 4
    assert after[("sold", "dresses")]["archive_median"] > 900.0


def test_archive_premium_guards_a_missing_comparable_side():
    """An all-archive category reports no ratio instead of dividing by zero."""
    connection = connect(":memory:", apply_schema=True)
    try:
        listing_ids = _seed_cohort(
            connection, "ONLY", "Old Atelier", "dresses", "dress", [500, 600]
        )
        _link_collection(connection, listing_ids, 1996)
        rows = archive_premium(connection, AS_OF, price_basis="sold")
        assert len(rows) == 1
        row = rows[0]
        assert row["archive_sample_count"] == 2
        assert row["non_archive_sample_count"] == 0
        assert row["non_archive_median"] is None
        assert row["archive_premium_ratio"] is None
        assert row["archive_premium_pct"] is None
        assert row["low_sample"] is True
    finally:
        connection.close()
