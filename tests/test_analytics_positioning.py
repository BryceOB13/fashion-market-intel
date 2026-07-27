"""Tests for the attention x demand market-position cross.

The load-bearing behaviours: the four quadrants are assigned correctly, a
missing half is never guessed into a position, windows must be equal and
non-overlapping, and a thin match count withholds the demand side instead
of letting a couple of items decide that something is luxury.
"""

from __future__ import annotations

import pytest

from fmi.analytics.positioning import (
    DEFAULT_MIN_MATCHES,
    DemandBasis,
    Position,
    classify_position,
    cross_attention_and_demand,
    trend_ratio,
)

RECENT = ("2026-01", "2026-02")
PRIOR = ("2025-01", "2025-02")


def _attention(concept, recent_rate, prior_rate):
    return [(concept, p, recent_rate) for p in RECENT] + [
        (concept, p, prior_rate) for p in PRIOR
    ]


def _demand(concept, recent_price, prior_price, n=DEFAULT_MIN_MATCHES + 3):
    rows = []
    for p in RECENT:
        rows += [(concept, p, recent_price)] * n
    for p in PRIOR:
        rows += [(concept, p, prior_price)] * n
    return rows


# --- trend ratio ----------------------------------------------------------


def test_trend_ratio_basic():
    assert trend_ratio(2.0, 1.0) == 2.0
    assert trend_ratio(0.5, 1.0) == 0.5


@pytest.mark.parametrize("recent,prior", [(1.0, 0.0), (1.0, None), (None, 1.0)])
def test_trend_ratio_refuses_impossible_baselines(recent, prior):
    """No prior means no trend. Never infinity, never a silent zero."""
    assert trend_ratio(recent, prior) is None


# --- the four quadrants ---------------------------------------------------


def test_premium_heating_attention_and_price_both_up():
    pos, reason = classify_position(1.5, 1.4)
    assert pos is Position.PREMIUM_HEATING
    assert "luxury" in reason


def test_mainstreaming_attention_up_price_down():
    """The quadrant the brief cares most about: talked about more, worth less."""
    pos, reason = classify_position(1.6, 0.7)
    assert pos is Position.MAINSTREAMING
    assert "general consumer" in reason


def test_quiet_premium_price_up_without_chatter():
    pos, reason = classify_position(0.8, 1.5)
    assert pos is Position.QUIET_PREMIUM
    assert "ahead of the conversation" in reason


def test_declining_both_down():
    assert classify_position(0.6, 0.7)[0] is Position.DECLINING


def test_flat_band_keeps_noise_out_of_the_quadrants():
    """Small wobbles are not trends; both inside the band means stable."""
    assert classify_position(1.02, 0.98)[0] is Position.STABLE
    # And the band is load-bearing: widen the move and it classifies.
    assert classify_position(1.40, 0.98)[0] is not Position.STABLE


# --- refusing to guess ----------------------------------------------------


def test_missing_demand_is_unknown_not_a_position():
    """Attention alone cannot say luxury. That is the whole thesis."""
    pos, reason = classify_position(2.0, None)
    assert pos is Position.UNKNOWN
    assert "attention alone cannot say luxury" in reason


def test_missing_attention_is_unknown_not_a_position():
    pos, reason = classify_position(None, 2.0)
    assert pos is Position.UNKNOWN
    assert "price move alone is not a position" in reason


def test_both_missing_is_unknown():
    assert classify_position(None, None)[0] is Position.UNKNOWN


# --- the cross ------------------------------------------------------------


def test_cross_identifies_mainstreaming_on_real_shaped_input():
    attention = _attention("cargo pants", recent_rate=900.0, prior_rate=400.0)
    demand = _demand("cargo pants", recent_price=60.0, prior_price=120.0)
    rows = cross_attention_and_demand(attention, demand, RECENT, PRIOR)
    row = next(r for r in rows if r.concept == "cargo pants")
    assert row.position is Position.MAINSTREAMING
    assert row.attention_ratio == pytest.approx(2.25)
    assert row.price_ratio == pytest.approx(0.5)
    assert row.demand_basis is DemandBasis.ASKING_PRICE
    assert row.low_sample is False


def test_cross_identifies_premium_heating():
    attention = _attention("m65 jacket", 300.0, 150.0)
    demand = _demand("m65 jacket", 400.0, 250.0)
    rows = cross_attention_and_demand(attention, demand, RECENT, PRIOR)
    row = rows[0]
    assert row.position is Position.PREMIUM_HEATING
    assert row.matched_items_recent > 0 and row.matched_items_prior > 0


def test_thin_match_count_withholds_demand_rather_than_deciding_luxury():
    """Two matched items must not be allowed to declare something luxury."""
    attention = _attention("obscure thing", 500.0, 100.0)
    demand = _demand("obscure thing", 900.0, 100.0, n=1)
    rows = cross_attention_and_demand(attention, demand, RECENT, PRIOR)
    row = rows[0]
    assert row.low_sample is True
    assert row.price_ratio is None
    assert row.position is Position.UNKNOWN
    assert "below min_matches" in row.reason
    # Give it enough matches and the same prices now classify.
    plenty = _demand("obscure thing", 900.0, 100.0, n=DEFAULT_MIN_MATCHES + 1)
    row2 = cross_attention_and_demand(attention, plenty, RECENT, PRIOR)[0]
    assert row2.low_sample is False
    assert row2.position is Position.PREMIUM_HEATING


def test_attention_without_any_demand_rows_is_unknown():
    rows = cross_attention_and_demand(_attention("chatter only", 500.0, 100.0), [], RECENT, PRIOR)
    assert rows[0].position is Position.UNKNOWN
    assert rows[0].matched_items_recent == 0


def test_unequal_windows_are_rejected():
    with pytest.raises(ValueError, match="equal length"):
        cross_attention_and_demand([], [], ("2026-01",), ("2025-01", "2025-02"))


def test_overlapping_windows_are_rejected():
    """A period in both windows would compare a thing against itself."""
    with pytest.raises(ValueError, match="must not overlap"):
        cross_attention_and_demand(
            [], [], ("2026-01", "2026-02"), ("2026-02", "2026-03")
        )


def test_demand_basis_records_sale_versus_ask():
    attention = _attention("loafers", 300.0, 150.0)
    demand = _demand("loafers", 400.0, 250.0)
    rows = cross_attention_and_demand(
        attention, demand, RECENT, PRIOR, demand_basis=DemandBasis.REALIZED_SALE
    )
    assert rows[0].demand_basis is DemandBasis.REALIZED_SALE


def test_every_row_carries_its_audit_fields():
    attention = _attention("camo", 300.0, 150.0)
    demand = _demand("camo", 400.0, 250.0)
    row = cross_attention_and_demand(attention, demand, RECENT, PRIOR)[0].as_row()
    for key in ("concept", "position", "attention_ratio", "price_ratio",
                "matched_items_recent", "matched_items_prior", "low_sample", "reason"):
        assert key in row
    assert row["reason"]
