"""Tests for the refresh, priority and budget policy (steps 12, 13, 15)."""

from datetime import datetime, timedelta, timezone

import pytest

from fmi.capture import freshness
from fmi.capture.freshness import (
    DEFAULT_BASE_HOURS,
    DEFAULT_MAX_HOURS,
    DROP_MAX_PAGES,
    DROP_PER_SOURCE_CAP,
    next_refresh_at,
    plan_budget,
    priority_score,
    refresh_interval_hours,
    summarize_drops,
)

NOW = datetime(2026, 7, 26, 12, 0, tzinfo=timezone.utc)


# ---- adaptive refetch curve ---------------------------------------


def test_unchanged_streak_backoff_is_geometric():
    """Each consecutive unchanged capture doubles the refresh interval."""
    base = DEFAULT_BASE_HOURS["item"]
    intervals = [refresh_interval_hours("item", streak) for streak in range(4)]
    assert intervals == [base, base * 2, base * 4, base * 8]
    # With a high ceiling the doubling continues unimpeded.
    wide = [
        refresh_interval_hours("item", streak, base_hours=1.0, max_hours=1e9)
        for streak in range(8)
    ]
    assert wide == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 128.0]
    for previous, current in zip(wide, wide[1:]):
        assert current == pytest.approx(previous * 2)


def test_changing_page_stays_at_the_floor():
    """A page that changes every time is never slowed down."""
    assert refresh_interval_hours("item", 0) == DEFAULT_BASE_HOURS["item"]
    assert refresh_interval_hours("hub", 0) == DEFAULT_BASE_HOURS["hub"]
    # A negative streak is treated as no streak, not as a faster cadence.
    assert refresh_interval_hours("item", -3) == DEFAULT_BASE_HOURS["item"]


def test_unchanged_backoff_is_capped_per_kind():
    """The curve saturates at the ceiling and never grows past it."""
    for kind in ("hub", "item"):
        assert refresh_interval_hours(kind, 50) == DEFAULT_MAX_HOURS[kind]
        assert refresh_interval_hours(kind, 5000) == DEFAULT_MAX_HOURS[kind]


def test_hubs_refresh_faster_than_items():
    assert DEFAULT_BASE_HOURS["hub"] < DEFAULT_BASE_HOURS["item"]
    assert refresh_interval_hours("hub", 2) < refresh_interval_hours("item", 2)


def test_next_refresh_at_anchors_on_last_success():
    when = next_refresh_at("item", NOW, unchanged_streak=1)
    assert when == NOW + timedelta(hours=DEFAULT_BASE_HOURS["item"] * 2)


def test_never_captured_url_is_eligible_immediately():
    assert next_refresh_at("item", None, 0, now=NOW) == NOW


def test_next_refresh_at_honors_overrides():
    when = next_refresh_at("item", NOW, 3, base_hours=1.0, max_hours=4.0)
    assert when == NOW + timedelta(hours=4.0)  # 1 * 2**3 clamped to 4


def test_naive_timestamps_are_rejected():
    with pytest.raises(ValueError, match="timezone aware"):
        next_refresh_at("item", datetime(2026, 7, 26, 12, 0), 0)


def test_unknown_url_kind_is_rejected():
    with pytest.raises(ValueError, match="url_kind"):
        refresh_interval_hours("listing", 0)
    with pytest.raises(ValueError, match="url_kind"):
        priority_score("page")


def test_nonpositive_bounds_rejected():
    with pytest.raises(ValueError, match="base_hours"):
        refresh_interval_hours("item", 0, base_hours=0.0)
    with pytest.raises(ValueError, match="max_hours"):
        refresh_interval_hours("item", 0, max_hours=-1.0)


# ---- priority -----------------------------------------------------


def test_hubs_and_new_items_outrank_stable_captured_items():
    stable_item = priority_score("item", days_since_success=0.0, is_new=False)
    hub = priority_score("hub", days_since_success=0.0, is_new=False)
    new_item = priority_score("item", days_since_success=0.0, is_new=True)
    new_hub = priority_score("hub", is_new=True)
    assert hub > stable_item
    assert new_item > stable_item
    assert new_hub > new_item > stable_item
    assert new_hub == max(stable_item, hub, new_item, new_hub)


def test_staleness_raises_priority_but_is_capped():
    fresh = priority_score("item", days_since_success=0.0)
    week = priority_score("item", days_since_success=7.0)
    capped = priority_score("item", days_since_success=freshness.STALENESS_CAP_DAYS)
    forever = priority_score("item", days_since_success=100000.0)
    assert fresh < week < capped
    assert capped == forever


def test_new_url_ignores_days_since_success():
    """A sentinel age on a never-captured URL must not dominate the queue."""
    assert priority_score("item", is_new=True, days_since_success=9999.0) == priority_score(
        "item", is_new=True, days_since_success=0.0
    )


def test_entity_hint_and_signal_weight():
    plain = priority_score("item")
    hinted = priority_score("item", entity_hint="rick-owens")
    assert hinted > plain
    assert priority_score("item", entity_hint="   ") == plain
    assert priority_score("item", signal_weight=2.0) == pytest.approx(plain * 2)
    assert priority_score("item", signal_weight=0.0) == 0.0
    with pytest.raises(ValueError, match="signal_weight"):
        priority_score("item", signal_weight=-1.0)


# ---- budget -------------------------------------------------------


def _candidates():
    return [
        {"url": "https://a.test/1", "source": "grailed", "priority": 10.0},
        {"url": "https://a.test/2", "source": "grailed", "priority": 9.0},
        {"url": "https://a.test/3", "source": "grailed", "priority": 8.0},
        {"url": "https://b.test/1", "source": "goat", "priority": 7.0},
        {"url": "https://b.test/2", "source": "goat", "priority": 6.0},
    ]


def test_budget_selects_highest_priority_first():
    selected, dropped = plan_budget(_candidates(), max_pages=3, per_source_cap=10)
    assert [row["url"] for row in selected] == [
        "https://a.test/1",
        "https://a.test/2",
        "https://a.test/3",
    ]
    assert [row["plan_order"] for row in selected] == [0, 1, 2]
    assert {row["reason"] for row in dropped} == {DROP_MAX_PAGES}
    assert len(dropped) == 2


def test_per_source_cap_truncation_reports_what_it_dropped():
    selected, dropped = plan_budget(_candidates(), max_pages=10, per_source_cap=2)
    assert [row["url"] for row in selected] == [
        "https://a.test/1",
        "https://a.test/2",
        "https://b.test/1",
        "https://b.test/2",
    ]
    assert len(dropped) == 1
    only = dropped[0]
    assert only["url"] == "https://a.test/3"
    assert only["source"] == "grailed"
    assert only["priority"] == 8.0
    assert only["reason"] == DROP_PER_SOURCE_CAP
    assert "grailed" in only["detail"] and "2" in only["detail"]


def test_truncation_is_never_silent():
    """Every candidate is accounted for as selected or explicitly dropped."""
    candidates = _candidates()
    selected, dropped = plan_budget(candidates, max_pages=2, per_source_cap=1)
    assert len(selected) + len(dropped) == len(candidates)
    accounted = {row["url"] for row in selected} | {row["url"] for row in dropped}
    assert accounted == {row["url"] for row in candidates}
    for row in dropped:
        assert row["reason"] in (DROP_MAX_PAGES, DROP_PER_SOURCE_CAP)
        assert row["detail"]
    assert summarize_drops(dropped) == {DROP_PER_SOURCE_CAP: 3, DROP_MAX_PAGES: 0}


def test_zero_budget_drops_everything_with_a_reason():
    selected, dropped = plan_budget(_candidates(), max_pages=0, per_source_cap=5)
    assert selected == []
    assert len(dropped) == 5
    assert {row["reason"] for row in dropped} == {DROP_MAX_PAGES}
    selected, dropped = plan_budget(_candidates(), max_pages=5, per_source_cap=0)
    assert selected == []
    assert {row["reason"] for row in dropped} == {DROP_PER_SOURCE_CAP}


def test_negative_budget_is_an_error():
    with pytest.raises(ValueError, match="max_pages"):
        plan_budget([], max_pages=-1, per_source_cap=1)
    with pytest.raises(ValueError, match="per_source_cap"):
        plan_budget([], max_pages=1, per_source_cap=-1)


def test_crawl_delay_is_honored_in_the_returned_plan():
    """A published Crawl-delay spaces same-source fetches inside the plan."""
    selected, _ = plan_budget(
        _candidates(),
        max_pages=5,
        per_source_cap=5,
        crawl_delays={"grailed": 10.0, "goat": 2.5},
    )
    offsets = {row["url"]: row["plan_offset_seconds"] for row in selected}
    assert offsets["https://a.test/1"] == 0.0
    assert offsets["https://a.test/2"] == 10.0
    assert offsets["https://a.test/3"] == 20.0
    # Different sources are independent; each starts at zero.
    assert offsets["https://b.test/1"] == 0.0
    assert offsets["https://b.test/2"] == 2.5


def test_missing_crawl_delay_defaults_to_no_spacing():
    selected, _ = plan_budget(_candidates(), max_pages=5, per_source_cap=5, crawl_delays={})
    assert all(row["plan_offset_seconds"] == 0.0 for row in selected)
    selected, _ = plan_budget(_candidates(), max_pages=5, per_source_cap=5)
    assert all("plan_offset_seconds" not in row for row in selected)


def test_plan_budget_does_not_mutate_input_rows():
    candidates = _candidates()
    plan_budget(candidates, max_pages=5, per_source_cap=5, crawl_delays={"grailed": 5.0})
    assert all("plan_order" not in row for row in candidates)


def test_ties_break_deterministically_on_url():
    tied = [
        {"url": "https://z.test/1", "source": "s", "priority": 1.0},
        {"url": "https://a.test/1", "source": "s", "priority": 1.0},
    ]
    first, _ = plan_budget(tied, max_pages=2, per_source_cap=2)
    second, _ = plan_budget(list(reversed(tied)), max_pages=2, per_source_cap=2)
    assert [row["url"] for row in first] == [row["url"] for row in second]
    assert first[0]["url"] == "https://a.test/1"
