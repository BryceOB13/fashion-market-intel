"""Tests for the repeat-census lifecycle engine.

The engine exists because price velocity, sell-through and inventory age
need repeat observations that snapshots alone cannot provide. These tests
pin the behaviours that make the numbers trustworthy, especially the one
that matters most: a listing disappearing is NOT a sale.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fmi.census import (
    active_supply_series,
    census_history,
    derive_exits,
    inventory_age,
    price_velocity,
    record_census,
    sell_through,
)
from fmi.db.connection import connect

SOURCE = "Grailed"
PANEL = "designers/palace"
DAY0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _conn():
    return connect(":memory:", apply_schema=True)


def _day(n: int) -> datetime:
    return DAY0 + timedelta(days=n)


def _member(listing_id: str, price: float | None = None):
    return {"listing_id": listing_id, "asking_price": price, "currency": "USD"}


# --- census recording ------------------------------------------------------


def test_census_records_exact_membership_and_collapses_duplicates():
    conn = _conn()
    result = record_census(
        conn, SOURCE, PANEL,
        [_member("A", 100), _member("B", 200), _member("A", 100)],
        captured_at=_day(0),
    )
    assert result.member_count == 2
    assert result.duplicates_dropped == 1
    assert any("duplicate" in n for n in result.notes)


def test_history_is_point_in_time():
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(5))
    # A cutoff before the second census must not see it.
    assert len(census_history(conn, SOURCE, PANEL, as_of=_day(2))) == 1
    assert len(census_history(conn, SOURCE, PANEL, as_of=_day(9))) == 2


# --- the core guard: an exit is not a sale --------------------------------


def test_disappearance_alone_is_an_unknown_exit_never_a_sale():
    """The single most important rule in the engine.

    B vanishes between two complete censuses with no corroboration at all.
    It must be recorded as an exit, and it must NOT be counted as sold.
    """
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B")], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(1))

    exits = derive_exits(conn, SOURCE, PANEL, as_of=_day(2))
    assert [e.listing_id for e in exits] == ["B"]
    assert exits[0].exit_reason == "unknown_exit"
    assert exits[0].confirmed_sold is False

    rates = sell_through(conn, SOURCE, PANEL, as_of=_day(2))
    assert rates["exits_total"] == 1
    assert rates["exits_unknown"] == 1
    assert rates["exits_confirmed_sold"] == 0
    # The floor is zero: nothing was confirmed sold.
    assert rates["confirmed_sell_through"] == 0.0
    # The ceiling shows something left, so the uncertainty stays visible.
    assert rates["exit_rate"] > 0


def test_a_sold_panel_census_corroborates_the_sale():
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B")], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(1))
    # The marketplace itself lists B in a sold-state panel.
    record_census(
        conn, SOURCE, f"{PANEL}?sold=true", [_member("B")],
        captured_at=_day(1), panel_state="sold",
    )

    exits = derive_exits(conn, SOURCE, PANEL, as_of=_day(2))
    assert exits[0].exit_reason == "sold_panel"
    assert exits[0].confirmed_sold is True
    rates = sell_through(conn, SOURCE, PANEL, as_of=_day(2))
    assert rates["exits_confirmed_sold"] == 1
    assert rates["exits_unknown"] == 0
    assert rates["confirmed_sell_through"] > 0


def test_an_explicit_sale_event_corroborates_the_sale():
    conn = _conn()
    conn.execute(
        "INSERT INTO resale_listings (source, listing_id, item_name, canonical_url) "
        "VALUES (?, 'B', 'Thing', 'https://x/B')", [SOURCE]
    )
    conn.execute(
        "INSERT INTO sale_events (sale_event_id, source, listing_id, sold_at, "
        "sold_at_precision, sold_price, currency, quantity, evidence_observation_id) "
        "VALUES (?, ?, 'B', ?, 'date', 250, 'USD', 1, ?)",
        [str(uuid.uuid4()), SOURCE, _day(1), str(uuid.uuid4())],
    )
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B")], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(2))

    exits = derive_exits(conn, SOURCE, PANEL, as_of=_day(3))
    assert exits[0].exit_reason == "sale_event"
    assert exits[0].confirmed_sold is True


def test_sale_confirmation_after_the_cutoff_does_not_leak_backwards():
    conn = _conn()
    conn.execute(
        "INSERT INTO resale_listings (source, listing_id, item_name, canonical_url) "
        "VALUES (?, 'B', 'Thing', 'https://x/B')", [SOURCE]
    )
    # The sale is recorded on day 10, well after the evaluation cutoff.
    conn.execute(
        "INSERT INTO sale_events (sale_event_id, source, listing_id, sold_at, "
        "sold_at_precision, sold_price, currency, quantity, evidence_observation_id) "
        "VALUES (?, ?, 'B', ?, 'date', 250, 'USD', 1, ?)",
        [str(uuid.uuid4()), SOURCE, _day(10), str(uuid.uuid4())],
    )
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B")], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(1))

    early = derive_exits(conn, SOURCE, PANEL, as_of=_day(2))
    assert early[0].confirmed_sold is False, "a later sale must not confirm an earlier exit"
    late = derive_exits(conn, SOURCE, PANEL, as_of=_day(11))
    assert late[0].confirmed_sold is True


# --- incomplete censuses cannot manufacture exits ------------------------


def test_an_incomplete_census_never_implies_an_exit():
    """A listing missing from page one of a hub was not shown to be gone."""
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B")], captured_at=_day(0))
    record_census(
        conn, SOURCE, PANEL, [_member("A")], captured_at=_day(1),
        complete=False, truncated_reason="only first page captured",
    )
    assert derive_exits(conn, SOURCE, PANEL, as_of=_day(2)) == []


def test_a_single_census_yields_no_exits():
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(0))
    assert derive_exits(conn, SOURCE, PANEL, as_of=_day(1)) == []


# --- exit timing is an interval ------------------------------------------


def test_exit_time_is_an_interval_with_both_bounds():
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B")], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B")], captured_at=_day(4))
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(10))

    exit_row = derive_exits(conn, SOURCE, PANEL, as_of=_day(11))[0]
    assert exit_row.exit_precision == "interval"
    assert exit_row.last_seen_at == _day(4)
    assert exit_row.first_missed_at == _day(10)
    # Dwell is bounded, not asserted as a point value.
    assert exit_row.dwell_days_lower == 4.0
    assert exit_row.dwell_days_upper == 10.0


# --- supply is measured, not inferred ------------------------------------


def test_active_supply_falls_when_inventory_leaves():
    """The defect this engine fixes: snapshot-derived supply never drops."""
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B"), _member("C")], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(1))
    series = active_supply_series(conn, SOURCE, PANEL, as_of=_day(2))
    assert [p["active_supply"] for p in series["points"]] == [3, 1]
    assert series["latest_supply"] == 1
    assert series["max_supply"] == 3


# --- inventory age -------------------------------------------------------


def test_inventory_age_separates_residents_from_departed():
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B")], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A"), _member("B")], captured_at=_day(6))
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(10))

    age = inventory_age(conn, SOURCE, PANEL, as_of=_day(11))
    # A is still listed: its age is measured to the newest census and is a
    # lower bound, because it has not finished being listed.
    assert age["resident_count"] == 1
    assert age["resident_median_age_days"] == 10.0
    assert age["resident_age_is_lower_bound"] is True
    # B departed, with a bounded dwell.
    assert age["departed_count"] == 1
    assert age["departed_median_dwell_days_lower"] == 6.0
    assert age["departed_median_dwell_days_upper"] == 10.0


# --- price velocity ------------------------------------------------------


def test_price_velocity_needs_the_same_listing_priced_repeatedly():
    conn = _conn()
    # A is repriced downward across four censuses.
    for n, price in ((0, 400.0), (2, 380.0), (4, 360.0), (6, 340.0)):
        record_census(conn, SOURCE, PANEL, [_member("A", price), _member("B", 100.0)], captured_at=_day(n))

    result = price_velocity(conn, SOURCE, PANEL, as_of=_day(7))
    scored = {r["listing_id"]: r for r in result["per_listing"]}
    assert "A" in scored
    # Falling ask means a negative slope of ln(price) over days.
    assert scored["A"]["ln_price_slope_per_day"] < 0
    assert scored["A"]["observations"] == 4
    assert scored["A"]["first_ask"] == 400.0
    assert scored["A"]["last_ask"] == 340.0


def test_thin_listings_are_excluded_and_counted_not_scored():
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A", 100.0)], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A", 90.0)], captured_at=_day(1))
    result = price_velocity(conn, SOURCE, PANEL, as_of=_day(2))
    # Two observations is not enough for a slope worth reporting.
    assert result["listings_scored"] == 0
    assert result["listings_excluded_thin"] == 1
    assert result["median_ln_price_slope_per_day"] is None


def test_velocity_ignores_prices_after_the_cutoff():
    conn = _conn()
    for n, price in ((0, 100.0), (1, 110.0), (2, 120.0)):
        record_census(conn, SOURCE, PANEL, [_member("A", price)], captured_at=_day(n))
    # A big later jump must not affect an earlier evaluation.
    record_census(conn, SOURCE, PANEL, [_member("A", 900.0)], captured_at=_day(9))

    early = price_velocity(conn, SOURCE, PANEL, as_of=_day(3))["per_listing"][0]
    late = price_velocity(conn, SOURCE, PANEL, as_of=_day(10))["per_listing"][0]
    assert early["observations"] == 3
    assert early["last_ask"] == 120.0
    assert late["last_ask"] == 900.0
    assert late["ln_price_slope_per_day"] != early["ln_price_slope_per_day"]


# --- thin panels are flagged ---------------------------------------------


def test_thin_panels_are_flagged_rather_than_reported_as_trends():
    conn = _conn()
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(0))
    record_census(conn, SOURCE, PANEL, [_member("A")], captured_at=_day(1))
    assert sell_through(conn, SOURCE, PANEL, as_of=_day(2))["low_sample"] is True
    assert active_supply_series(conn, SOURCE, PANEL, as_of=_day(2))["low_sample"] is True
