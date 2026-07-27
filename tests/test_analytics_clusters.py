"""Cohort clustering tests (Metrics sheet cohort grain).

The centrepiece is point-in-time correctness: cluster membership computed
at a historical cutoff must not see a listing that was first observed
later. The leakage assertions depend on a deliberately planted late
listing, so removing the as-of filter in sql/cluster_members.sql makes
them fail rather than pass on happy data.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import datetime, timezone

import pytest

from fmi.analytics import clusters
from fmi.analytics.clusters import (
    MISSING,
    assign_clusters,
    cluster_key,
    fold,
    fold_decade,
    stable_group_id,
)
from fmi.db.connection import connect

AS_OF = datetime(2026, 6, 30, 12, 0, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 7, 31, 12, 0, 0, tzinfo=timezone.utc)

SKLEARN_PRESENT = importlib.util.find_spec("sklearn") is not None


def _ts(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, 12, 0, 0, tzinfo=timezone.utc)


def _listing(conn, listing_id: str, brand: str, category: str, subcategory: str,
             size: str, condition: str) -> None:
    conn.execute(
        "INSERT INTO resale_listings (source, listing_id, item_name, "
        "canonical_url, brand, category, subcategory, size_normalized, "
        "condition_norm, region) VALUES ('grailed', ?, ?, ?, ?, ?, ?, ?, ?, 'US')",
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


def _snapshot(conn, listing_id: str, observed_at: datetime, status: str = "active",
              asking_price: float | None = 100.0) -> None:
    conn.execute(
        "INSERT INTO listing_snapshots (source, listing_id, observed_at, status, "
        "asking_price, currency) VALUES ('grailed', ?, ?, ?, ?, 'USD')",
        [listing_id, observed_at, status, asking_price],
    )


@pytest.fixture()
def conn():
    connection = connect(":memory:", apply_schema=True)
    # Cohort K: three comparable listings observed before the cutoff.
    for listing_id in ("K1", "K2", "K3"):
        _listing(connection, listing_id, "Basic Coat Co", "outerwear", "coat", "M", "good")
        _snapshot(connection, listing_id, _ts(2026, 5, 1))
    # The leakage tripwire: same attributes as cohort K, but its only
    # observation is AFTER the cutoff. It must not join cohort K at AS_OF
    # and must not change cohort K's member_count.
    _listing(connection, "K_LATE", "Basic Coat Co", "outerwear", "coat", "M", "good")
    _snapshot(connection, "K_LATE", _ts(2026, 7, 15))
    # Cohort J: different brand, so a separate cohort.
    for listing_id in ("J1", "J2"):
        _listing(connection, listing_id, "Mid Coat Co", "outerwear", "coat", "M", "good")
        _snapshot(connection, listing_id, _ts(2026, 5, 2))
    # A singleton: not a price cohort at the default min_members.
    _listing(connection, "S1", "Lonely Brand", "outerwear", "coat", "XL", "fair")
    _snapshot(connection, "S1", _ts(2026, 5, 3))
    yield connection
    connection.close()


def _cohort(conn, cluster_key_value: str, as_of: datetime) -> list[tuple]:
    return conn.execute(
        "SELECT listing_id, member_count FROM item_clusters "
        "WHERE cluster_key = ? AND as_of_at = ? ORDER BY listing_id",
        [cluster_key_value, as_of],
    ).fetchall()


COHORT_K = cluster_key("Basic Coat Co", "outerwear", "coat", "M", "good")
COHORT_J = cluster_key("Mid Coat Co", "outerwear", "coat", "M", "good")


def test_cluster_key_groups_comparable_items():
    """Casing, punctuation, spacing and accents fold to one cohort key."""
    assert cluster_key("Maison Margiela", "Outerwear", "Coat", "M", "Good") == cluster_key(
        "  maison   margiela. ", "outerwear", "coat", "m", "good"
    )
    assert cluster_key("Comme des Garcons", "tops", "shirt") == cluster_key(
        "Comme des Garçons", "tops", "shirt"
    )


def test_cluster_key_separates_brand_category_and_size():
    """Any differing cohort attribute yields a different key."""
    base = cluster_key("Brand A", "outerwear", "coat", "M", "good")
    assert base != cluster_key("Brand B", "outerwear", "coat", "M", "good")
    assert base != cluster_key("Brand A", "tops", "coat", "M", "good")
    assert base != cluster_key("Brand A", "outerwear", "jacket", "M", "good")
    assert base != cluster_key("Brand A", "outerwear", "coat", "S", "good")
    assert base != cluster_key("Brand A", "outerwear", "coat", "M", "fair")
    assert base != cluster_key("Brand A", "outerwear", "coat", "M", "good", 1998)


def test_cluster_key_missing_attributes_are_their_own_cohort():
    """A missing brand never merges into a named brand."""
    unknown = cluster_key(None, "tops", None)
    assert f"brand={MISSING}" in unknown
    assert f"subcategory={MISSING}" in unknown
    assert unknown != cluster_key("Some Brand", "tops", None)
    # Field prefixes prevent a shifted-attribute collision.
    assert cluster_key(None, "nike", None) != cluster_key("nike", None, None)


def test_fold_and_fold_decade_rules():
    assert fold(None) == MISSING
    assert fold("   ") == MISSING
    assert fold("A/W 1997!") == "a-w-1997"
    assert fold_decade(None) == MISSING
    assert fold_decade(1998) == "1990s"
    assert fold_decade("1990s") == "1990s"
    assert fold_decade("S/S 1997") == "1990s"
    with pytest.raises(ValueError):
        fold_decade("nineties")
    with pytest.raises(ValueError):
        fold_decade(1700)
    with pytest.raises(ValueError):
        fold_decade(True)


def test_stable_group_id_is_deterministic():
    key = cluster_key("Brand A", "outerwear", "coat", "M", "good")
    assert stable_group_id(key) == stable_group_id(key)
    assert uuid.UUID(stable_group_id(key))
    assert stable_group_id(key) != stable_group_id(key + "x")


def test_assign_clusters_is_point_in_time(conn):
    """A listing first observed after the cutoff changes nothing at it.

    K_LATE shares every cohort attribute with K1-K3 and would be a fourth
    member if the as-of filter were dropped. At AS_OF the cohort must hold
    exactly three members; at LATER it holds four. Both halves depend on
    the planted row.
    """
    assign_clusters(conn, as_of=AS_OF, min_members=2)
    at_cutoff = _cohort(conn, COHORT_K, AS_OF)
    assert [row[0] for row in at_cutoff] == ["K1", "K2", "K3"]
    assert {row[1] for row in at_cutoff} == {3}

    assign_clusters(conn, as_of=LATER, min_members=2)
    later = _cohort(conn, COHORT_K, LATER)
    assert [row[0] for row in later] == ["K1", "K2", "K3", "K_LATE"]
    assert {row[1] for row in later} == {4}

    # The earlier slice is untouched by the later recomputation.
    assert [row[0] for row in _cohort(conn, COHORT_K, AS_OF)] == ["K1", "K2", "K3"]
    slices = conn.execute("SELECT count(DISTINCT as_of_at) FROM item_clusters").fetchone()
    assert slices[0] == 2


def test_assign_clusters_separates_cohorts_and_drops_singletons(conn):
    written = assign_clusters(conn, as_of=AS_OF, min_members=2)
    # K1-K3 plus J1-J2; the singleton is not a cohort at min_members=2.
    assert written == 5
    keys = conn.execute(
        "SELECT DISTINCT cluster_key FROM item_clusters WHERE as_of_at = ?", [AS_OF]
    ).fetchall()
    assert {row[0] for row in keys} == {COHORT_K, COHORT_J}
    assert [row[1] for row in _cohort(conn, COHORT_J, AS_OF)] == [2, 2]

    # min_members=1 keeps the singleton and reports member_count 1.
    assign_clusters(conn, as_of=AS_OF, min_members=1)
    singleton = conn.execute(
        "SELECT member_count FROM item_clusters WHERE listing_id = 'S1' "
        "AND as_of_at = ?",
        [AS_OF],
    ).fetchall()
    assert singleton == [(1,)]


def test_assign_clusters_cluster_id_is_stable_and_rerun_is_idempotent(conn):
    first = assign_clusters(conn, as_of=AS_OF, min_members=2)
    cluster_ids = conn.execute(
        "SELECT DISTINCT cluster_id FROM item_clusters WHERE cluster_key = ?",
        [COHORT_K],
    ).fetchall()
    assert [str(row[0]) for row in cluster_ids] == [stable_group_id(COHORT_K)]

    second = assign_clusters(conn, as_of=AS_OF, min_members=2)
    assert second == first
    total = conn.execute(
        "SELECT count(*) FROM item_clusters WHERE as_of_at = ?", [AS_OF]
    ).fetchone()[0]
    assert total == first


def test_assign_clusters_includes_sales_only_listings():
    """A listing observed only through a sale event still clusters."""
    connection = connect(":memory:", apply_schema=True)
    try:
        for listing_id in ("P1", "P2"):
            _listing(connection, listing_id, "Sales Only", "tops", "tee", "M", "good")
            connection.execute(
                "INSERT INTO sale_events (sale_event_id, source, listing_id, sold_at, "
                "sold_at_precision, sold_price, currency, quantity, "
                "evidence_observation_id) VALUES (?, 'grailed', ?, ?, 'date', 40, "
                "'USD', 1, ?)",
                [str(uuid.uuid4()), listing_id, _ts(2026, 5, 5), str(uuid.uuid4())],
            )
        assert assign_clusters(connection, as_of=AS_OF, min_members=2) == 2
    finally:
        connection.close()


def test_assign_clusters_rejects_bad_min_members(conn):
    with pytest.raises(ValueError):
        assign_clusters(conn, as_of=AS_OF, min_members=0)


def test_as_of_timestamp_coercions():
    from datetime import date

    naive = clusters.as_of_timestamp(datetime(2026, 6, 30, 12, 0, 0))
    assert naive == AS_OF
    end_of_day = clusters.as_of_timestamp(date(2026, 6, 30))
    assert end_of_day.hour == 23 and end_of_day.tzinfo is timezone.utc
    assert clusters.as_of_timestamp("2026-06-30T12:00:00+00:00") == AS_OF
    assert clusters.as_of_timestamp(None) <= datetime.now(timezone.utc)
    with pytest.raises(TypeError):
        clusters.as_of_timestamp(12345)


@pytest.mark.skipif(SKLEARN_PRESENT, reason="scikit-learn is installed here")
def test_refine_clusters_kmeans_reports_the_missing_optional_dependency(conn):
    """The optional pass fails loudly and names the install, nothing else."""
    with pytest.raises(ImportError) as excinfo:
        clusters.refine_clusters_kmeans(conn, as_of=AS_OF)
    message = str(excinfo.value)
    assert "scikit-learn" in message
    assert "pip install scikit-learn" in message
    # No table is created as a side effect of the failed optional pass.
    tables = conn.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE table_name = "
        "'item_cluster_refinements'"
    ).fetchone()[0]
    assert tables == 0


@pytest.mark.skipif(not SKLEARN_PRESENT, reason="scikit-learn is not installed here")
def test_refine_clusters_kmeans_splits_a_bimodal_cohort(conn):
    for index, price in enumerate((100, 105, 110, 900, 950, 1000)):
        listing_id = f"B{index}"
        _listing(conn, listing_id, "Bimodal Brand", "tops", "tee", "M", "good")
        conn.execute(
            "INSERT INTO sale_events (sale_event_id, source, listing_id, sold_at, "
            "sold_at_precision, sold_price, currency, quantity, "
            "evidence_observation_id) VALUES (?, 'grailed', ?, ?, 'date', ?, 'USD', "
            "1, ?)",
            [str(uuid.uuid4()), listing_id, _ts(2026, 5, 6), price, str(uuid.uuid4())],
        )
    written = clusters.refine_clusters_kmeans(conn, as_of=AS_OF, n_subclusters=2)
    assert written == 6
    groups = conn.execute(
        "SELECT subcluster_index, count(*) FROM item_cluster_refinements "
        "GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert [row[1] for row in groups] == [3, 3]
