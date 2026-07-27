from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from fmi.analytics.market_metrics import (
    brand_leaderboard,
    category_spread,
    condition_premium,
    price_distribution,
    seller_concentration,
)
from fmi.analytics.supply import active_supply, price_movement
from fmi.db.connection import connect


def _ts(day: int) -> datetime:
    return datetime(2026, 1, day, 12, tzinfo=timezone.utc)


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    connection = connect(tmp_path / "analytics.duckdb")
    connection.execute(
        """
        CREATE TABLE resale_listings (
            source VARCHAR NOT NULL,
            listing_id VARCHAR NOT NULL,
            brand VARCHAR,
            brand_raw VARCHAR,
            condition_raw VARCHAR,
            category_path VARCHAR,
            seller_id VARCHAR,
            PRIMARY KEY (source, listing_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE listing_snapshots (
            source VARCHAR NOT NULL,
            listing_id VARCHAR NOT NULL,
            observed_at TIMESTAMPTZ NOT NULL,
            status VARCHAR,
            asking_price DECIMAL(18,2),
            sold_price DECIMAL(18,2),
            currency VARCHAR,
            PRIMARY KEY (source, listing_id, observed_at)
        )
        """
    )
    yield connection
    connection.close()


def _listing(conn, listing_id, brand="Gucci", condition="used", category="tops",
             seller="seller-1"):
    conn.execute(
        "INSERT INTO resale_listings VALUES ('Grailed', ?, ?, ?, ?, ?, ?)",
        [listing_id, brand, brand, condition, category, seller],
    )


def _snapshot(
    conn, listing_id, day, price, status="active", sold_price=None, currency="USD"
):
    conn.execute(
        "INSERT INTO listing_snapshots VALUES ('Grailed', ?, ?, ?, ?, ?, ?)",
        [listing_id, _ts(day), status, price, sold_price, currency],
    )


def test_empty_tables_return_honest_empty_results(conn):
    distribution = price_distribution(conn, as_of=_ts(31))
    assert distribution.count == 0
    assert distribution.minimum is None
    assert distribution.median is None
    assert condition_premium(conn, "Gucci", as_of=_ts(31)) == []
    assert brand_leaderboard(conn, as_of=_ts(31)) == []
    assert category_spread(conn, "Gucci", as_of=_ts(31)) == []
    concentration = seller_concentration(conn, as_of=_ts(31))
    assert concentration.listing_count == 0
    assert concentration.gini is None


def test_single_listing_and_null_price_is_not_zero(conn):
    _listing(conn, "priced")
    _snapshot(conn, "priced", 1, Decimal("125.00"))
    _listing(conn, "missing", seller="seller-2")
    _snapshot(conn, "missing", 1, None)

    result = price_distribution(conn, brand="gucci", as_of=_ts(2))
    assert result.count == 1
    assert result.minimum == result.median == result.maximum == Decimal("125.00")
    board = brand_leaderboard(conn, as_of=_ts(2))
    assert board[0].listing_count == 2
    assert board[0].median_ask == Decimal("125.00")


def test_tied_middle_values_use_continuous_median(conn):
    for index, price in enumerate((10, 20, 20, 40), start=1):
        listing_id = f"tie-{index}"
        _listing(conn, listing_id, seller=f"seller-{index}")
        _snapshot(conn, listing_id, 1, price)

    result = price_distribution(conn, as_of=_ts(2))
    assert result.count == 4
    assert result.median == Decimal("20.00")
    assert result.p25 == Decimal("17.50")
    assert result.p75 == Decimal("25.00")


def test_price_distribution_filters_currency_before_quantiles(conn):
    _listing(conn, "usd", seller="seller-usd")
    _snapshot(conn, "usd", 1, 100, currency="USD")
    _listing(conn, "eur", seller="seller-eur")
    _snapshot(conn, "eur", 1, 9999, currency="EUR")

    result = price_distribution(conn, currency="USD", as_of=_ts(2))
    assert result.count == 1
    assert result.median == Decimal("100.00")
    assert result.currency == "USD"


def test_latest_snapshot_wins_and_as_of_prevents_future_leakage(conn):
    _listing(conn, "moving")
    _snapshot(conn, "moving", 1, 100)
    _snapshot(conn, "moving", 5, 80)
    _snapshot(conn, "moving", 10, 999)

    early = price_distribution(conn, as_of=_ts(6))
    late = price_distribution(conn, as_of=_ts(12))
    assert early.count == 1 and early.median == Decimal("80.00")
    assert late.count == 1 and late.median == Decimal("999.00")


def test_filters_condition_premium_and_category_spread(conn):
    rows = [
        ("new-1", "deadstock", "tops > tees", 200),
        ("new-2", "deadstock", "tops > tees", 300),
        ("used-1", "used", "tops > tees", 100),
        ("bag-1", "used", "accessories > bags", 500),
    ]
    for index, (listing_id, condition, category, price) in enumerate(rows):
        _listing(conn, listing_id, condition=condition, category=category,
                 seller=f"seller-{index}")
        _snapshot(conn, listing_id, 1, price)

    distribution = price_distribution(
        conn, brand="Gucci", category="tops > tees", as_of=_ts(2)
    )
    assert distribution.count == 3
    assert distribution.median == Decimal("200.00")

    premiums = {row.condition_raw: row for row in condition_premium(conn, "Gucci", as_of=_ts(2))}
    assert premiums["deadstock"].median_ask == Decimal("250.00")
    assert premiums["deadstock"].premium_ratio == Decimal("1")
    assert premiums["used"].listing_count == 2

    spread = category_spread(conn, "Gucci", as_of=_ts(2))
    assert [row.category_path for row in spread] == ["accessories > bags", "tops > tees"]
    assert spread[0].median_ask == Decimal("500.00")


def test_brand_leaderboard_and_seller_concentration(conn):
    for index in range(4):
        listing_id = f"gucci-{index}"
        _listing(conn, listing_id, seller="bulk" if index < 3 else "small")
        _snapshot(conn, listing_id, 1, 100 + index * 10)
    for index in range(2):
        listing_id = f"prada-{index}"
        _listing(conn, listing_id, brand="Prada", seller=f"prada-{index}")
        _snapshot(conn, listing_id, 1, 50 + index * 10)

    board = brand_leaderboard(conn, limit=1, as_of=_ts(2))
    assert len(board) == 1
    assert board[0].brand == "Gucci"
    assert board[0].listing_count == 4
    assert board[0].distinct_sellers == 2
    assert board[0].price_dispersion == Decimal("122.5") / Decimal("107.5")

    concentration = seller_concentration(conn, brand="Gucci", as_of=_ts(2))
    assert concentration.listing_count == 4
    assert concentration.distinct_sellers == 2
    assert concentration.top_1_share == Decimal("0.75")
    assert concentration.top_5_share == Decimal("1")
    assert concentration.gini == Decimal("0.25")


def test_active_supply_uses_latest_snapshot_at_cutoff(conn):
    _listing(conn, "sold-later", category="tops > shirts")
    _snapshot(conn, "sold-later", 1, 100, "active")
    _snapshot(conn, "sold-later", 5, None, "sold", 90)
    _listing(conn, "still-active", category="tops > shirts", seller="seller-2")
    _snapshot(conn, "still-active", 2, 120, "active")

    early = active_supply(conn, "Gucci", _ts(3))
    late = active_supply(conn, "Gucci", _ts(6))
    assert [row.listing_id for row in early] == ["sold-later", "still-active"]
    assert [row.listing_id for row in late] == ["still-active"]
    assert early[0].asking_price == Decimal("100.00")


def test_sold_listings_leave_supply_metrics(conn):
    """The sold backfill must not inflate supply: latest-status sold is out."""
    _listing(conn, "live", seller="seller-live")
    _snapshot(conn, "live", 1, 100)
    _listing(conn, "gone", seller="seller-gone")
    _snapshot(conn, "gone", 1, 200)
    _snapshot(conn, "gone", 5, None, "sold", 180)
    # A listing known ONLY from the sold index: its sole snapshot is sold.
    _listing(conn, "sold-only", seller="seller-sold")
    _snapshot(conn, "sold-only", 3, None, "sold", 90)

    distribution = price_distribution(conn, brand="Gucci", as_of=_ts(10))
    assert distribution.count == 1
    assert distribution.median == Decimal("100.00")

    board = brand_leaderboard(conn, as_of=_ts(10))
    assert board[0].listing_count == 1

    concentration = seller_concentration(conn, brand="Gucci", as_of=_ts(10))
    assert concentration.listing_count == 1
    assert concentration.distinct_sellers == 1


def test_sold_latest_does_not_resurrect_older_active_snapshot(conn):
    """Status must be tested AFTER ranking: filtering it before would make the
    older active snapshot rank 1 again and a sold listing would reappear in
    supply at its stale ask."""
    _listing(conn, "zombie")
    _snapshot(conn, "zombie", 1, 500)
    _snapshot(conn, "zombie", 8, None, "sold", 450)

    at_cutoff = price_distribution(conn, brand="Gucci", as_of=_ts(9))
    assert at_cutoff.count == 0
    assert brand_leaderboard(conn, as_of=_ts(9)) == []
    # Before the sale the listing was genuinely active supply.
    before_sale = price_distribution(conn, brand="Gucci", as_of=_ts(5))
    assert before_sale.count == 1
    assert before_sale.median == Decimal("500.00")


def test_price_movement_orders_snapshots_and_preserves_fact_separation(conn):
    _listing(conn, "markdown")
    _snapshot(conn, "markdown", 5, 80)
    _snapshot(conn, "markdown", 1, 100)
    _snapshot(conn, "markdown", 9, None, "sold", 75)

    points = price_movement(conn, "markdown")
    assert [point.observed_at for point in points] == [_ts(1), _ts(5), _ts(9)]
    assert [point.asking_price for point in points] == [
        Decimal("100.00"), Decimal("80.00"), None
    ]
    assert points[-1].sold_price == Decimal("75.00")
    assert price_movement(conn, "unknown") == []
