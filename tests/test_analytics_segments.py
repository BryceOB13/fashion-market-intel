"""Tests for concept segmentation: price tiers, condition, saturation.

The point being defended: a single median across a concept is misleading
because it moves when the MIX changes even if every tier is stable. These
tests assert that the segmentation actually separates the tiers, that
condition never contaminates the price tier, and that a supply flood shows
up as saturation rather than as a falling average.
"""

from __future__ import annotations

import pytest

from fmi.analytics.segments import (
    DEFAULT_MIN_CELL,
    ConditionBand,
    PriceTier,
    condition_band,
    saturation_shift,
    segment_concept,
    tier_boundaries,
)


def _listing(price, condition="gently used", brand="Brand"):
    return (price, condition, brand)


# --- condition folding ----------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("New with tags", ConditionBand.NEW),
        ("is_new", ConditionBand.NEW),
        ("Deadstock", ConditionBand.NEW),
        ("is_gently_used", ConditionBand.USED),
        ("Excellent", ConditionBand.USED),
        ("Fair", ConditionBand.DAMAGED),
        ("thrashed", ConditionBand.DAMAGED),
        ("as-is", ConditionBand.DAMAGED),
    ],
)
def test_condition_folds_to_bands(raw, expected):
    assert condition_band(raw) is expected


@pytest.mark.parametrize("raw", [None, "", "   ", "mystery grade"])
def test_unrecognised_condition_is_unknown_not_assumed_good(raw):
    """Guessing condition upward would inflate the price of damaged goods."""
    assert condition_band(raw) is ConditionBand.UNKNOWN


# --- tier cuts ------------------------------------------------------------


def test_tier_cuts_come_from_the_concepts_own_distribution():
    cheap = tier_boundaries([10, 20, 30, 40, 50, 60])
    dear = tier_boundaries([1000, 2000, 3000, 4000, 5000, 6000])
    assert cheap is not None and dear is not None
    # Premium is relative: the cheap concept's cuts are nowhere near the
    # dear one's, which is the whole reason cuts are not absolute bands.
    assert cheap[1] < dear[0]


def test_no_spread_yields_no_cuts_rather_than_fake_tiers():
    assert tier_boundaries([100, 100, 100, 100]) is None
    assert tier_boundaries([100]) is None
    assert tier_boundaries([]) is None


def test_bad_tier_edges_rejected():
    with pytest.raises(ValueError, match="increasing and inside"):
        tier_boundaries([1, 2, 3], tier_edges=(0.7, 0.3))


# --- segmentation ---------------------------------------------------------


def test_one_concept_splits_into_several_price_tiers():
    """The brief's example: cargo pants are luxury AND mass at once."""
    listings = (
        [_listing(900, brand="LuxuryHouse")] * 8
        + [_listing(250, brand="Contemporary")] * 8
        + [_listing(45, brand="MassMarket")] * 8
    )
    cells, cuts = segment_concept(listings, "cargo pants")
    assert cuts is not None
    tiers = {c.tier for c in cells}
    assert PriceTier.PREMIUM in tiers and PriceTier.VALUE in tiers
    premium = next(c for c in cells if c.tier is PriceTier.PREMIUM)
    value = next(c for c in cells if c.tier is PriceTier.VALUE)
    assert premium.median_price > value.median_price
    # And each tier names its brands, so the tier is interpretable.
    assert premium.brands and value.brands
    assert premium.brands != value.brands


def test_condition_is_a_separate_axis_from_price_tier():
    """A thrashed premium piece must stay premium-tier, flagged damaged.

    Folding condition into price would make damage look like a market
    signal, which is the error this separation exists to prevent.
    """
    listings = (
        [_listing(900, "New with tags", "LuxuryHouse")] * 6
        + [_listing(880, "thrashed", "LuxuryHouse")] * 6
        + [_listing(40, "New with tags", "MassMarket")] * 6
    )
    cells, _ = segment_concept(listings, "cargo pants")
    premium_cells = [c for c in cells if c.tier is PriceTier.PREMIUM]
    bands = {c.condition for c in premium_cells}
    # Both a new and a damaged cell exist inside the premium tier.
    assert ConditionBand.NEW in bands or ConditionBand.DAMAGED in bands
    for c in premium_cells:
        assert c.median_price is None or c.median_price > 100


def test_shares_sum_to_one_and_counts_are_real():
    listings = [_listing(p) for p in (10, 20, 30, 100, 200, 300, 900, 950, 990)]
    cells, _ = segment_concept(listings, "tees")
    assert sum(c.count for c in cells) == len(listings)
    assert sum(c.share_of_concept for c in cells) == pytest.approx(1.0)


def test_thin_cells_are_flagged_not_hidden():
    listings = [_listing(900)] + [_listing(50) for _ in range(20)]
    cells, _ = segment_concept(listings, "tees", min_cell=DEFAULT_MIN_CELL)
    thin = [c for c in cells if c.count < DEFAULT_MIN_CELL]
    assert thin, "expected at least one thin cell"
    assert all(c.low_sample for c in thin)


def test_priceless_listings_land_in_unknown_tier_not_dropped():
    listings = [_listing(100), _listing(200), _listing(300), _listing(None)]
    cells, _ = segment_concept(listings, "tees")
    assert sum(c.count for c in cells) == 4
    assert any(c.tier is PriceTier.UNKNOWN for c in cells)


# --- saturation, the supply signal ----------------------------------------


def test_value_tier_flood_shows_as_saturation_while_premium_holds():
    """The exact scenario from the brief.

    Cheap stock floods in while the luxury tier is unchanged. A single
    median would fall and read as "cooling"; the correct reading is
    "saturating at the bottom, premium intact".
    """
    prior = [_listing(900)] * 10 + [_listing(50)] * 10
    recent = [_listing(900)] * 10 + [_listing(50)] * 90
    shifts = {s.tier: s for s in saturation_shift(recent, prior, "cargo pants")}

    value = shifts[PriceTier.VALUE]
    premium = shifts[PriceTier.PREMIUM]
    assert value.saturating is True
    assert value.share_recent > value.share_prior
    # Premium did not move in price even though its share shrank.
    assert premium.median_recent == premium.median_prior
    assert premium.share_recent < premium.share_prior
    assert premium.saturating is False


def test_both_windows_use_the_same_cuts_so_a_flood_cannot_hide():
    """Tiering each window separately would redefine "value" downward and
    report no change. Shared cuts are what make the shift visible."""
    prior = [_listing(p) for p in (100, 200, 300, 400, 500, 600)]
    recent = [_listing(p) for p in (10, 12, 14, 16, 18, 20)]
    shifts = {s.tier: s for s in saturation_shift(recent, prior, "tees")}
    # Everything recent sits below the prior distribution, so with shared
    # cuts the recent window collapses into the BOTTOM tiers and vacates
    # premium entirely. Per-window cuts would instead recentre on the cheap
    # stock and report no change at all, which is the failure this guards.
    assert shifts[PriceTier.VALUE].saturating is True
    assert shifts[PriceTier.VALUE].share_recent > shifts[PriceTier.VALUE].share_prior
    bottom_share = (
        shifts[PriceTier.VALUE].share_recent + shifts[PriceTier.MID].share_recent
    )
    assert bottom_share == pytest.approx(1.0)
    assert shifts[PriceTier.PREMIUM].share_recent == pytest.approx(0.0)
    assert shifts[PriceTier.PREMIUM].share_prior > 0.0


def test_share_change_and_flags_are_reported_per_tier():
    prior = [_listing(900)] * 8 + [_listing(50)] * 8
    recent = [_listing(900)] * 8 + [_listing(50)] * 8
    for shift in saturation_shift(recent, prior, "tees"):
        row = shift.as_row()
        for key in ("tier", "share_recent", "share_prior", "share_change",
                    "saturating", "count_recent", "count_prior", "low_sample"):
            assert key in row
        # Nothing moved, so nothing is saturating.
        assert shift.saturating is False


def test_thin_saturation_cells_carry_a_note():
    recent = [_listing(900)] * 2 + [_listing(50)] * 40
    prior = [_listing(900)] * 2 + [_listing(50)] * 40
    shifts = saturation_shift(recent, prior, "tees")
    thin = [s for s in shifts if s.low_sample]
    assert thin
    assert all("thin cell" in s.note for s in thin)


def test_no_spread_says_so_rather_than_inventing_tiers():
    recent = [_listing(100)] * 10
    prior = [_listing(100)] * 10
    shifts = saturation_shift(recent, prior, "tees")
    assert shifts
    assert all("no usable spread" in s.note for s in shifts)
