from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from fmi.analytics.language import (
    classify_lifecycle,
    term_trajectory,
    term_value,
)
from fmi.db.connection import connect


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    connection = connect(tmp_path / "language.duckdb")
    connection.execute(
        """
        CREATE TABLE resale_listings (
            source VARCHAR, listing_id VARCHAR, brand VARCHAR, brand_raw VARCHAR,
            category VARCHAR, item_name VARCHAR,
            PRIMARY KEY (source, listing_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE listing_snapshots (
            source VARCHAR, listing_id VARCHAR, observed_at TIMESTAMPTZ,
            status VARCHAR, sold_price DECIMAL(18,2),
            PRIMARY KEY (source, listing_id, observed_at)
        )
        """
    )
    yield connection
    connection.close()


def _sale(conn, listing_id, title, price, year, brand="Supreme"):
    conn.execute(
        "INSERT INTO resale_listings VALUES ('Grailed', ?, ?, ?, 'tops', ?)",
        [listing_id, brand, brand, title],
    )
    conn.execute(
        "INSERT INTO listing_snapshots VALUES ('Grailed', ?, ?, 'sold', ?)",
        [listing_id, datetime(year, 6, 15, tzinfo=timezone.utc), price],
    )


def test_classify_lifecycle_labels():
    assert classify_lifecycle({2026: 5}, 2026) == "emerging"
    assert classify_lifecycle({2025: 2, 2026: 40}, 2026) == "spiking"
    assert classify_lifecycle(
        {2020: 30, 2021: 28, 2022: 30, 2023: 31, 2024: 29, 2025: 30, 2026: 27}, 2026
    ) == "holding"
    assert classify_lifecycle({2019: 50, 2020: 40, 2026: 3}, 2026) == "faded"
    assert classify_lifecycle({}, 2026) == "emerging"


def test_term_value_premium_against_scope_median(conn):
    # 4 bogo sales at 200, 4 plain sales at 50 -> scope median 125.
    for index in range(4):
        _sale(conn, f"bogo-{index}", "Box Logo Hoodie", Decimal(200), 2024)
    for index in range(4):
        _sale(conn, f"tee-{index}", "Plain Classic Tee", Decimal(50), 2024)

    terms = {tv.term: tv for tv in term_value(conn, brand="Supreme", min_n=2)}
    assert terms["logo"].n_sold == 4
    assert terms["logo"].median_sold == Decimal(200)
    assert terms["logo"].premium == Decimal(200) / Decimal(125)
    assert terms["plain"].premium < 1
    # The brand token itself is stripped -- it carries no information.
    assert "supreme" not in terms


def test_term_value_respects_min_n_and_noise(conn):
    _sale(conn, "one", "Rare Grail Jacket", Decimal(500), 2025)
    _sale(conn, "two", "Rare Vintage Jacket", Decimal(300), 2025)
    terms = {tv.term: tv for tv in term_value(conn, brand="Supreme", min_n=2)}
    assert "jacket" in terms
    assert "grail" not in terms  # n=1 < min_n
    assert "rare" not in terms   # transaction noise, not product vocabulary


def test_term_trajectory_orders_years(conn):
    _sale(conn, "a", "Camo Cargo Pant", Decimal(80), 2022)
    _sale(conn, "b", "Camo Field Jacket", Decimal(120), 2024)
    _sale(conn, "c", "Camo Shorts", Decimal(60), 2024)

    points = term_trajectory(conn, "camo", brand="Supreme")
    assert [point.year for point in points] == [2022, 2024]
    assert points[1].n_sold == 2
    assert points[1].median_sold == Decimal(90)
    assert term_trajectory(conn, "", brand="Supreme") == []


def test_empty_scope_returns_empty(conn):
    assert term_value(conn, brand="Nonexistent") == []
