"""Point-in-time correctness tests for the metrics engine (Metrics sheet).

These are the centerpiece tests: every metric is computed as of a
historical cutoff, and later evidence must never leak into an earlier
signal or backtest. Each assertion is written so it would FAIL if the
relevant point-in-time filter were removed, not merely pass on happy data.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

import pytest

from fmi.db import qmark
from fmi.db.connection import connect
from fmi.metrics.definitions import REGISTRY, default_params
from fmi.metrics.signals import build_signals_daily
from fmi.spec import metrics as spec_metrics

ENTITY = str(uuid.uuid4())
OTHER_ENTITY = str(uuid.uuid4())


def _ts(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture()
def conn():
    connection = connect(":memory:", apply_schema=True)
    _seed(connection)
    yield connection
    connection.close()


def _seed(conn) -> None:
    """A small event-time fixture with deliberately placed edge cases."""
    conn.execute(
        "INSERT INTO fashion_entities (entity_id, entity_type, canonical_name) "
        "VALUES (?, 'brand', 'Test House'), (?, 'brand', 'Other House')",
        [ENTITY, OTHER_ENTITY],
    )

    listings = [
        ("grailed", "L1", "Jacket One"),
        ("grailed", "L2", "Jacket Two"),
        ("grailed", "L3", "Jacket Three"),
        ("grailed", "L4", "Sold No Event"),
    ]
    for source, lid, name in listings:
        conn.execute(
            "INSERT INTO resale_listings (source, listing_id, item_name, "
            "canonical_url, region, condition_norm, size_normalized) "
            "VALUES (?, ?, ?, ?, 'US', 'good', 'M')",
            [source, lid, name, f"https://grailed.com/{lid}"],
        )
        conn.execute(
            "INSERT INTO entity_links (link_id, source_object_type, "
            "source_object_id, entity_id, link_method, confidence) "
            "VALUES (?, 'listing', ?, ?, 'exact_id', 1.0)",
            [str(uuid.uuid4()), f"{source}:{lid}", ENTITY],
        )

    def snap(lid, observed, status, **kw):
        cols = ["source", "listing_id", "observed_at", "status"]
        vals = ["grailed", lid, observed, status]
        for k, v in kw.items():
            cols.append(k)
            vals.append(v)
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO listing_snapshots ({', '.join(cols)}) "
            f"VALUES ({placeholders})",
            vals,
        )

    # L1: active throughout, listed well before the cutoffs.
    snap("L1", _ts(2026, 5, 1), "active", asking_price=200, currency="USD",
         listed_at=_ts(2026, 4, 1), listed_at_precision="date")
    snap("L1", _ts(2026, 6, 5), "active", asking_price=210, currency="USD",
         listed_at=_ts(2026, 4, 1), listed_at_precision="date")
    # L2: active, then flips to sold BEFORE the 06-10 cutoff. Its latest
    # snapshot as of 06-10 is 'sold', so it must not count as active supply.
    snap("L2", _ts(2026, 5, 2), "active", asking_price=300, currency="USD",
         listed_at=_ts(2026, 4, 15), listed_at_precision="date")
    snap("L2", _ts(2026, 6, 3), "sold", currency="USD",
         listed_at=_ts(2026, 4, 15), listed_at_precision="date")
    # L3: active, with an ask, used for spread cohort.
    snap("L3", _ts(2026, 6, 4), "active", asking_price=260, currency="USD",
         listed_at=_ts(2026, 5, 20), listed_at_precision="date")
    # L4: shows a 'sold' snapshot but NO sale_event row is ever written.
    snap("L4", _ts(2026, 6, 2), "sold", currency="USD",
         listed_at=_ts(2026, 5, 1), listed_at_precision="date")

    def sale(lid, sold_at, price, qty=1):
        conn.execute(
            "INSERT INTO sale_events (sale_event_id, source, listing_id, "
            "sold_at, sold_at_precision, sold_price, currency, quantity, "
            "evidence_observation_id) VALUES (?, 'grailed', ?, ?, 'date', "
            "?, 'USD', ?, ?)",
            [str(uuid.uuid4()), lid, sold_at, price, qty, str(uuid.uuid4())],
        )

    # Explicit sales BEFORE the 06-10 cutoff (in-window, counted).
    sale("L2", _ts(2026, 6, 3), 280, 1)
    sale("L1", _ts(2026, 6, 1), 190, 1)
    # A sale AFTER the 06-10 cutoff: must be invisible at as_of 06-10 and
    # visible at as_of 06-20. This is the leakage tripwire.
    sale("L3", _ts(2026, 6, 15), 500, 5)


def _run(conn, metric_name, as_of, **overrides):
    metric = REGISTRY[metric_name]
    binds = default_params(metric, as_of=as_of.isoformat(), **overrides)
    # qmark.fetch_rows is the production execution path: it threads the
    # name-keyed binds into the template's positional qmark placeholders.
    return qmark.fetch_rows(conn, metric.sql_template, binds)


def _entity_row(rows, entity_id=ENTITY, **eq):
    for row in rows:
        if str(row.get("entity_id")) == entity_id and all(
            row.get(k) == v for k, v in eq.items()
        ):
            return row
    return None


# --- registry / contract ---------------------------------------------------


def test_registry_keys_match_spec_exactly():
    spec_names = {row["metric"] for row in spec_metrics()}
    assert set(REGISTRY) == spec_names
    assert len(REGISTRY) == 18


def test_every_template_takes_as_of_and_runs_on_empty_schema():
    empty = connect(":memory:", apply_schema=True)
    try:
        for name, d in REGISTRY.items():
            assert "as_of" in d.params, f"{name} template must take as_of"
            assert "? /*as_of*/" in d.sql_template
            binds = default_params(d, as_of=_ts(2026, 6, 10).isoformat())
            qmark.fetch_rows(empty, d.sql_template, binds)
    finally:
        empty.close()


# --- no lookahead -----------------------------------------------------------


def test_sold_volume_ignores_sale_after_as_of(conn):
    before = _run(conn, "Sold volume", _ts(2026, 6, 10), window_days=60)
    after = _run(conn, "Sold volume", _ts(2026, 6, 20), window_days=60)
    vol_before = _entity_row(before)["sold_volume"]
    vol_after = _entity_row(after)["sold_volume"]
    # L1 (1) + L2 (1) are in-window before; L3's qty-5 sale on 06-15 is not.
    assert vol_before == 2
    # After the cutoff moves past 06-15, the qty-5 sale is included.
    assert vol_after == 7
    # The tripwire: the future sale changed the answer only when the cutoff
    # advanced, proving the <= $as_of filter is load-bearing.
    assert vol_after - vol_before == 5


def test_ask_sale_spread_never_uses_future_sales(conn):
    # As of 06-10, recent sales are 190 (L1) and 280 (L2); the 500 sale on
    # 06-15 must not enter the median. Asks in window: 210 (L1), 260 (L3).
    rows = _run(conn, "Ask–sale spread", _ts(2026, 6, 10), window_days=60)
    overall = _entity_row(rows, cohort_level=3)
    assert overall is not None
    assert overall["median_sale"] == pytest.approx(235.0)  # median(190, 280)
    # If the future 500 sale leaked in, median(190,280,500)=280 and the
    # spread would differ; assert the leak did not happen.
    assert overall["median_sale"] != pytest.approx(280.0)


def test_active_supply_uses_latest_snapshot_per_listing(conn):
    rows = _run(conn, "Active supply", _ts(2026, 6, 10), window_days=90)
    row = _entity_row(rows)
    # Active as of 06-10: L1 (latest active) and L3 (active). L2's latest
    # snapshot is 'sold', L4's latest is 'sold', so neither counts.
    assert row["active_supply"] == 2


def test_sold_volume_excludes_sold_snapshot_without_sale_event(conn):
    # L4 has a 'sold' snapshot but no sale_event row. Sold volume counts
    # only explicit sale events, so L4 contributes nothing.
    rows = _run(conn, "Sold volume", _ts(2026, 6, 10), window_days=60)
    # Two events (L1, L2); L4 would add at least 1 if status were trusted.
    assert _entity_row(rows)["sold_volume"] == 2


# --- equal-length acceleration windows -------------------------------------


def test_volume_acceleration_uses_equal_length_windows():
    """Unequal windows would flip the sign; equal windows report it right."""
    conn = connect(":memory:", apply_schema=True)
    try:
        conn.execute(
            "INSERT INTO fashion_entities (entity_id, entity_type, "
            "canonical_name) VALUES (?, 'brand', 'Accel')",
            [ENTITY],
        )
        conn.execute(
            "INSERT INTO resale_listings (source, listing_id, item_name, "
            "canonical_url) VALUES ('grailed', 'A1', 'A', 'https://x/A1')"
        )
        conn.execute(
            "INSERT INTO entity_links (link_id, source_object_type, "
            "source_object_id, entity_id, link_method, confidence) "
            "VALUES (?, 'listing', 'grailed:A1', ?, 'exact_id', 1.0)",
            [str(uuid.uuid4()), ENTITY],
        )

        def sale(day, qty):
            conn.execute(
                "INSERT INTO sale_events (sale_event_id, source, listing_id, "
                "sold_at, sold_at_precision, sold_price, currency, quantity, "
                "evidence_observation_id) VALUES (?, 'grailed', 'A1', ?, "
                "'date', 100, 'USD', ?, ?)",
                [str(uuid.uuid4()), day, qty, str(uuid.uuid4())],
            )

        as_of = _ts(2026, 6, 30)
        # Window = 10 days. w0 (06-20..06-30): 9 units. w1 (06-10..06-20):
        # 3 units. w2 (05-31..06-10): 3 units. Growth accelerates in w0.
        sale(_ts(2026, 6, 25), 9)
        sale(_ts(2026, 6, 15), 3)
        sale(_ts(2026, 6, 5), 3)
        rows = _run(conn, "Volume acceleration", as_of, window_days=10)
        row = _entity_row(rows)
        assert row is not None
        # current growth ln(10)-ln(4) > prior growth ln(4)-ln(4)=0, so
        # acceleration is strictly positive with equal 10-day windows.
        assert row["current_volume"] == 9
        assert row["prior_volume"] == 3
        assert row["prior2_volume"] == 3
        assert row["volume_acceleration"] > 0
    finally:
        conn.close()


# --- signals builder is point-in-time --------------------------------------


def test_build_signals_daily_is_point_in_time_and_idempotent(conn):
    n1 = build_signals_daily(conn, date(2026, 6, 10), "entity", window_days=60)
    assert n1 >= 1
    row = conn.execute(
        "SELECT active_supply, sold_volume, as_of_at, feature_version "
        "FROM signals_daily WHERE entity_id = ? AND signal_date = DATE '2026-06-10'",
        [ENTITY],
    ).fetchone()
    assert row is not None
    active_supply, sold_volume, as_of_at, feature_version = row
    assert active_supply == 2
    assert sold_volume == 2  # future 06-15 sale excluded at signal_date 06-10
    assert feature_version == "v1"

    # Rebuild is idempotent: same key set, no duplicate rows.
    n2 = build_signals_daily(conn, date(2026, 6, 10), "entity", window_days=60)
    assert n2 == n1
    count = conn.execute(
        "SELECT count(*) FROM signals_daily WHERE entity_id = ? "
        "AND signal_date = DATE '2026-06-10'",
        [ENTITY],
    ).fetchone()[0]
    assert count == 1
