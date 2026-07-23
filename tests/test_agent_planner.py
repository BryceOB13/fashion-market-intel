"""Tests for fmi.agent.planner (LLM + Exa sheet, step 3)."""

from __future__ import annotations

from datetime import date, datetime, timezone

from fmi.agent.intent import Comparison, QueryIntent, TimeRange
from fmi.agent.planner import (
    SALES_MART,
    SNAPSHOT_MART,
    build_plan,
    known_measures,
)

NOW = datetime(2026, 7, 1, tzinfo=timezone.utc)


def _intent(**overrides) -> QueryIntent:
    base = dict(
        question="How did Rick Owens sold prices move in 2024?",
        entities=["Rick Owens"],
        terms=["dust"],
        time_range=TimeRange(start=date(2024, 1, 1), end=date(2024, 12, 31)),
        regions=["US"],
        market_measures=["Median sold price"],
        evidence_need=["market"],
    )
    base.update(overrides)
    return QueryIntent(**base)


def test_plan_is_deterministic():
    intent = _intent()
    assert build_plan(intent, now=NOW) == build_plan(intent, now=NOW)


def test_known_measures_are_the_18_spec_metrics():
    from fmi import spec as fmi_spec

    assert known_measures() == [row["metric"] for row in fmi_spec.metrics()]
    assert len(known_measures()) == 18


def test_measures_map_to_marts():
    plan = build_plan(
        _intent(market_measures=["Median sold price", "Active supply"]),
        now=NOW,
    )
    assert SALES_MART in plan.marts
    assert SNAPSHOT_MART in plan.marts


def test_plan_marts_are_allowlisted_views():
    from fmi.db.views import ALLOWLISTED_VIEWS

    plan = build_plan(
        _intent(
            market_measures=["Median sold price", "Active supply", "Resurgence score"],
            evidence_need=["market", "cultural"],
        ),
        now=NOW,
    )
    assert plan.marts
    assert set(plan.marts) <= ALLOWLISTED_VIEWS


def test_unknown_measure_dropped_with_note_and_default():
    plan = build_plan(_intent(market_measures=["Not a metric"]), now=NOW)
    assert "Not a metric" not in plan.measures
    assert plan.measures  # falls back to defaults
    assert any("unknown measure" in n for n in plan.notes)


def test_as_of_prefers_intent_as_of():
    explicit = datetime(2025, 3, 1, tzinfo=timezone.utc)
    plan = build_plan(_intent(as_of=explicit), now=NOW)
    assert plan.as_of == explicit


def test_as_of_falls_back_to_time_range_end():
    plan = build_plan(_intent(), now=NOW)
    assert plan.as_of.date() == date(2024, 12, 31)


def test_as_of_falls_back_to_caller_clock():
    plan = build_plan(_intent(time_range=None), now=NOW)
    assert plan.as_of == NOW


def test_cohorts_from_entities_and_terms():
    plan = build_plan(_intent(), now=NOW)
    assert "entity:Rick Owens" in plan.cohorts
    assert "term:dust" in plan.cohorts


def test_previous_period_baseline_mirrors_window():
    plan = build_plan(
        _intent(comparison=Comparison(mode="previous_period")), now=NOW
    )
    assert plan.comparison_baseline is not None
    assert plan.comparison_baseline.startswith("previous_period:")
    # 2024 is 365 days long; the mirrored window ends the day before it starts.
    assert "2023-12-31" in plan.comparison_baseline


def test_year_over_year_baseline_shifts_one_year():
    plan = build_plan(
        _intent(comparison=Comparison(mode="year_over_year")), now=NOW
    )
    assert plan.comparison_baseline == "year_over_year:2023-01-01..2023-12-31"


def test_entity_comparison_baseline():
    plan = build_plan(
        _intent(comparison=Comparison(mode="entity", against="Raf Simons")),
        now=NOW,
    )
    assert plan.comparison_baseline == "entity:Raf Simons"


def test_no_comparison_means_no_baseline():
    plan = build_plan(_intent(comparison=None), now=NOW)
    assert plan.comparison_baseline is None
