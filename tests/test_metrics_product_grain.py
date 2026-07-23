"""Sale metrics must see product-grain sources, not silently return zero.

The Unified Schema makes sale_events.listing_id nullable "for
aggregate-only sources" and names product_id the key "used for
product-grained data". Every sale-based metric template originally joined
entity identity on listing_id alone, so a product-grain source matched
nothing and every metric returned an empty result. That is the worst kind
of defect: a confident zero rather than an error.

Found by importing 99,956 real StockX transactions and watching the
official Price velocity template return 0 rows while the same computation
written directly against sale_events returned 26 products.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from fmi.db import qmark
from fmi.db.connection import connect
from fmi.metrics.definitions import REGISTRY, default_params

AS_OF = datetime(2026, 6, 30, tzinfo=timezone.utc)

# Every metric whose input is sale_events, and the column each returns.
SALE_METRICS = [
    ("Sold volume", "sold_volume", {"window_days": 90}),
    ("Median sold price", "median_sold_price", {"window_days": 90}),
    ("Price velocity", "price_velocity", {"window_days": 90, "min_sales": 3}),
    ("Volatility", "volatility", {"window_days": 90, "min_samples": 3}),
]


def _run(conn, label, **extra):
    metric = REGISTRY[label]
    binds = default_params(metric, as_of=AS_OF.isoformat(), **extra)
    # qmark.fetch_rows is the production execution path: it threads the
    # name-keyed binds into the template's positional qmark placeholders.
    rows = qmark.fetch_rows(conn, metric.sql_template, binds)
    columns = list(rows[0].keys()) if rows else []
    return columns, [tuple(r.values()) for r in rows]


def _seed(conn, *, grain: str) -> str:
    """Seed sales at one grain and link identity at that grain."""
    entity_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO fashion_entities (entity_id, entity_type, canonical_name) "
        "VALUES (?, 'garment', 'Test Model')",
        [entity_id],
    )
    key = "SRC:P-1" if grain == "product" else "SRC:L-1"
    conn.execute(
        "INSERT INTO entity_links (link_id, source_object_type, source_object_id, "
        "entity_id, link_method, confidence) VALUES (?, ?, ?, ?, 'exact_id', 1.0)",
        [str(uuid.uuid4()), grain, key, entity_id],
    )
    if grain == "listing":
        conn.execute(
            "INSERT INTO resale_listings (source, listing_id, item_name, canonical_url) "
            "VALUES ('SRC', 'L-1', 'Test', 'https://x/L-1')"
        )

    for offset, price in ((40, 100.0), (30, 120.0), (20, 140.0), (10, 160.0)):
        conn.execute(
            "INSERT INTO sale_events (sale_event_id, source, listing_id, product_id, "
            "variant_id, sold_at, sold_at_precision, sold_price, currency, quantity, "
            "evidence_observation_id) VALUES (?, 'SRC', ?, ?, NULL, ?, 'date', ?, "
            "'USD', 1, ?)",
            [
                str(uuid.uuid4()),
                "L-1" if grain == "listing" else None,
                "P-1" if grain == "product" else None,
                AS_OF - timedelta(days=offset),
                price,
                str(uuid.uuid4()),
            ],
        )
    return entity_id


@pytest.mark.parametrize("label,column,extra", SALE_METRICS, ids=[m[0] for m in SALE_METRICS])
def test_product_grain_sales_are_visible_to_sale_metrics(label, column, extra):
    """A product-grain source must produce a row, not a silent zero."""
    conn = connect(":memory:", apply_schema=True)
    entity_id = _seed(conn, grain="product")
    columns, rows = _run(conn, label, **extra)
    assert rows, (
        f"{label} returned no rows for a product-grain source; listing_id is "
        "nullable for aggregate-only sources per the Unified Schema"
    )
    assert str(rows[0][columns.index("entity_id")]) == entity_id


@pytest.mark.parametrize("label,column,extra", SALE_METRICS, ids=[m[0] for m in SALE_METRICS])
def test_listing_grain_still_works(label, column, extra):
    """The grain fix must not break the listing-grain path it started with."""
    conn = connect(":memory:", apply_schema=True)
    entity_id = _seed(conn, grain="listing")
    columns, rows = _run(conn, label, **extra)
    assert rows, f"{label} regressed for listing-grain sales"
    assert str(rows[0][columns.index("entity_id")]) == entity_id


def test_product_and_listing_grain_agree_on_the_same_numbers():
    """Grain should change identity resolution, never the arithmetic."""
    product_conn = connect(":memory:", apply_schema=True)
    _seed(product_conn, grain="product")
    listing_conn = connect(":memory:", apply_schema=True)
    _seed(listing_conn, grain="listing")

    for label, column, extra in SALE_METRICS:
        p_cols, p_rows = _run(product_conn, label, **extra)
        l_cols, l_rows = _run(listing_conn, label, **extra)
        p_value = p_rows[0][p_cols.index(column)]
        l_value = l_rows[0][l_cols.index(column)]
        assert p_value == pytest.approx(float(l_value)), (
            f"{label} disagrees between grains: {p_value} vs {l_value}"
        )


def test_a_sale_with_no_identity_at_any_grain_is_not_attributed():
    """No listing, no product, no variant means no entity: it must not match."""
    conn = connect(":memory:", apply_schema=True)
    entity_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO fashion_entities (entity_id, entity_type, canonical_name) "
        "VALUES (?, 'garment', 'Orphan')", [entity_id]
    )
    conn.execute(
        "INSERT INTO entity_links (link_id, source_object_type, source_object_id, "
        "entity_id, link_method, confidence) VALUES (?, 'product', 'SRC:', ?, "
        "'exact_id', 1.0)",
        [str(uuid.uuid4()), entity_id],
    )
    for offset in (30, 20, 10):
        conn.execute(
            "INSERT INTO sale_events (sale_event_id, source, listing_id, product_id, "
            "variant_id, sold_at, sold_at_precision, sold_price, currency, quantity, "
            "evidence_observation_id) VALUES (?, 'SRC', NULL, NULL, NULL, ?, 'date', "
            "100, 'USD', 1, ?)",
            [str(uuid.uuid4()), AS_OF - timedelta(days=offset), str(uuid.uuid4())],
        )
    _columns, rows = _run(conn, "Sold volume", window_days=90)
    # coalesce over three NULLs is NULL, so the key cannot equal 'SRC:'.
    assert rows == [], "a sale with no identity at any grain must not be attributed"
