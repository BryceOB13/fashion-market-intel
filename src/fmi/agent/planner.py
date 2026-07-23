"""Deterministic analysis planning.

Implements step 3 of the LLM + Exa sheet: "Choose marts, measures, cohorts,
point-in-time cutoff and comparison baseline." This module is the rule
layer; an LLM planner may propose refinements, but the plan the agent
executes always comes from these deterministic rules so it is reproducible
and unit-testable.

Point-in-time rule: every plan carries a mandatory as-of cutoff and local
analytics may only use observations available by that cutoff. The cutoff is
taken from the intent when supplied, otherwise from the caller's clock
argument; it is never invented.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from pydantic import BaseModel, Field

from fmi import spec as fmi_spec
from fmi.agent.intent import QueryIntent, TimeRange

# Mart names are read views from fmi.db.views.ALLOWLISTED_VIEWS, so every
# planned mart is queryable by policy-validated agent SQL.
SNAPSHOT_MART = "v_listing_snapshots"
SALES_MART = "v_sales"
SIGNALS_MART = "v_signals"
DOCUMENTS_MART = "v_documents"

DEFAULT_MEASURES: tuple[str, ...] = ("Active supply", "Sold volume")


class QueryPlan(BaseModel):
    """Step 3 persisted output: the reproducible analysis plan."""

    marts: list[str] = Field(default_factory=list)
    measures: list[str] = Field(default_factory=list)
    cohorts: list[str] = Field(default_factory=list)
    regions: list[str] = Field(default_factory=list)
    as_of: datetime
    time_range: TimeRange | None = None
    comparison_baseline: str | None = None
    evidence_need: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


def known_measures() -> list[str]:
    """The 18 exact metric names from the Metrics sheet, in sheet order."""
    return [row["metric"] for row in fmi_spec.metrics()]


def marts_for_measure(measure: str) -> list[str]:
    """Deterministic mart choice for one Metrics sheet measure.

    Asks and sales are separate facts, so measures that relate them (spread,
    sell-through) read both marts; pure supply measures read snapshots, pure
    demand measures read sale events, and derived signal measures read the
    signals mart.
    """
    lowered = measure.lower()
    if "spread" in lowered or "sell-through" in lowered:
        return [SNAPSHOT_MART, SALES_MART]
    if "supply" in lowered or "inventory" in lowered:
        return [SNAPSHOT_MART]
    if "sold" in lowered or "sale" in lowered or "price" in lowered:
        return [SALES_MART]
    return [SIGNALS_MART]


def _end_of_day(day: date) -> datetime:
    return datetime.combine(day, time(23, 59, 59), tzinfo=timezone.utc)


def _select_as_of(intent: QueryIntent, now: datetime | None) -> tuple[datetime, str]:
    if intent.as_of is not None:
        return intent.as_of, "as-of taken from the question"
    if intent.time_range is not None and intent.time_range.end is not None:
        return (
            _end_of_day(intent.time_range.end),
            "as-of taken from the end of the requested time range",
        )
    if now is not None:
        return now, "as-of taken from the caller clock"
    return (
        datetime.now(timezone.utc),
        "as-of taken from the system clock; pass now= for reproducibility",
    )


def _comparison_baseline(intent: QueryIntent) -> str | None:
    """Deterministic comparison baseline selection.

    previous_period mirrors the requested window immediately before it;
    year_over_year shifts the window back one year; entity comparisons name
    the baseline cohort. Without a comparison request there is no baseline.
    """
    comparison = intent.comparison
    if comparison is None or comparison.mode == "none":
        return None
    if comparison.mode == "entity":
        target = comparison.against or "unspecified"
        return f"entity:{target}"
    window = intent.time_range
    if window is None or window.start is None or window.end is None:
        return f"{comparison.mode}:window-unbound"
    if comparison.mode == "year_over_year":
        start = window.start.replace(year=window.start.year - 1)
        end = window.end.replace(year=window.end.year - 1)
        return f"year_over_year:{start.isoformat()}..{end.isoformat()}"
    length = window.end - window.start
    baseline_end = window.start - timedelta(days=1)
    baseline_start = baseline_end - length
    return (
        f"previous_period:{baseline_start.isoformat()}..{baseline_end.isoformat()}"
    )


def build_plan(intent: QueryIntent, now: datetime | None = None) -> QueryPlan:
    """Build the deterministic query plan for a parsed intent (step 3).

    The same intent and the same now always produce the same plan. Unknown
    measure names are dropped with a note rather than guessed into a metric,
    and when no measure survives the plan falls back to the default supply
    and demand pair.
    """
    notes: list[str] = []
    valid = set(known_measures())

    measures: list[str] = []
    for measure in intent.market_measures:
        if measure in valid:
            if measure not in measures:
                measures.append(measure)
        else:
            notes.append(f"unknown measure dropped: {measure}")
    if not measures:
        measures = list(DEFAULT_MEASURES)
        notes.append("no known measures requested; defaulted to supply and demand")

    marts: list[str] = []
    for measure in measures:
        for mart in marts_for_measure(measure):
            if mart not in marts:
                marts.append(mart)
    if "cultural" in intent.evidence_need and DOCUMENTS_MART not in marts:
        marts.append(DOCUMENTS_MART)

    cohorts: list[str] = []
    for entity in intent.entities:
        cohort = f"entity:{entity}"
        if cohort not in cohorts:
            cohorts.append(cohort)
    for term in intent.terms:
        cohort = f"term:{term}"
        if cohort not in cohorts:
            cohorts.append(cohort)

    as_of, as_of_note = _select_as_of(intent, now)
    notes.append(as_of_note)

    return QueryPlan(
        marts=marts,
        measures=measures,
        cohorts=cohorts,
        regions=list(dict.fromkeys(intent.regions)),
        as_of=as_of,
        time_range=intent.time_range,
        comparison_baseline=_comparison_baseline(intent),
        evidence_need=list(dict.fromkeys(intent.evidence_need)),
        notes=notes,
    )
