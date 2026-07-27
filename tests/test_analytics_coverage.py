"""Hermetic DuckDB tests for source-partitioned coverage analytics."""

from datetime import datetime, timezone
from decimal import Decimal

import duckdb
import pytest

from fmi.analytics.coverage import (
    ask_side_summary,
    crossover_floor,
    department_coverage,
)

AS_OF = datetime(2026, 7, 3, tzinfo=timezone.utc)


@pytest.fixture()
def conn(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    connection = duckdb.connect(":memory:")
    connection.execute(
        """
        CREATE TABLE resale_listings (
            source VARCHAR,
            listing_id VARCHAR,
            brand VARCHAR,
            brand_raw VARCHAR,
            item_name VARCHAR,
            department VARCHAR,
            category VARCHAR
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE listing_snapshots (
            source VARCHAR,
            listing_id VARCHAR,
            observed_at TIMESTAMPTZ,
            status VARCHAR,
            asking_price DECIMAL(18, 2),
            currency VARCHAR
        )
        """
    )
    connection.executemany(
        "INSERT INTO resale_listings VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("Grailed", "shared", "House A", None, "Silk Maxi Skirt", "womenswear", "Bottoms"),
            ("Grailed", "g2", "House B", None, "Leather Jacket", "menswear", "Outerwear"),
            ("Depop", "shared", "House C", None, "Pleated Skirt", "womenswear", "Bottoms"),
            ("Depop", "d2", "House D", None, "Leather Jacket", None, "Outerwear"),
        ],
    )
    connection.executemany(
        "INSERT INTO listing_snapshots VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("Grailed", "shared", "2026-07-01T00:00:00Z", "active", "100", "USD"),
            ("Grailed", "shared", "2026-07-02T00:00:00Z", "sold", None, "USD"),
            ("Grailed", "shared", "2026-08-01T00:00:00Z", "active", "80", "USD"),
            ("Grailed", "g2", "2026-07-02T00:00:00Z", "active", "200", "USD"),
            ("Depop", "shared", "2026-07-01T00:00:00Z", "active", "60", "USD"),
            ("Depop", "shared", "2026-07-02T00:00:00Z", "active", "70", "USD"),
            ("Depop", "d2", "2026-07-02T00:00:00Z", "active", "90", "GBP"),
        ],
    )
    yield connection
    connection.close()


def test_department_coverage_keeps_grailed_and_depop_in_separate_rows(conn):
    rows = department_coverage(conn, as_of=AS_OF)
    womenswear = {row.source: row for row in rows if row.department == "womenswear"}

    assert set(womenswear) == {"Grailed", "Depop"}
    assert womenswear["Grailed"].listing_count == 1
    assert womenswear["Grailed"].sold_status_count == 1
    assert womenswear["Depop"].listing_count == 1
    assert womenswear["Depop"].sold_status_count == 0
    assert womenswear["Grailed"].last_observation_date.isoformat() == "2026-07-02"


def test_crossover_floor_refuses_to_pool_sources(conn):
    rows = crossover_floor(conn, "skirt", "all", as_of=AS_OF)

    assert [row.source for row in rows] == ["Depop", "Grailed"]
    assert all(row.estimate_kind == "floor" for row in rows)
    assert all(row.term_listing_count == 1 for row in rows)
    assert all(row.term_womenswear_share == Decimal("1") for row in rows)
    assert all(row.baseline_womenswear_share == Decimal("0.5") for row in rows)
    assert not any(row.source.lower() in {"all", "pooled"} for row in rows)

    with pytest.raises(ValueError, match="pooled"):
        crossover_floor(conn, "skirt", "pooled", as_of=AS_OF)


def test_crossover_floor_sold_universe_means_status_not_realized_sale(conn):
    rows = crossover_floor(conn, "skirt", "sold", as_of=AS_OF)

    assert len(rows) == 1
    assert rows[0].source == "Grailed"
    assert rows[0].universe == "sold"
    assert rows[0].term_listing_count == 1


def test_ask_side_summary_never_reads_sold_price_and_partitions_currency(conn):
    # The fixture intentionally has no sold_price column. Any reference to it
    # would make this query fail at bind time.
    rows = ask_side_summary(conn, "Depop", as_of=AS_OF)

    assert [(row.source, row.currency) for row in rows] == [
        ("Depop", "GBP"),
        ("Depop", "USD"),
    ]
    usd = next(row for row in rows if row.currency == "USD")
    assert usd.listing_count == 1
    assert usd.median == Decimal("70.00")
    assert usd.price_basis == "asking_price"


def test_every_metric_ignores_snapshots_after_as_of(conn):
    rows = ask_side_summary(conn, "Grailed", currency="USD", as_of=AS_OF)

    assert len(rows) == 1
    assert rows[0].listing_count == 1
    assert rows[0].median == Decimal("200.00")
