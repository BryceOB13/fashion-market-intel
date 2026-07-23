"""Precision matrix tests for fmi.normalize.dates.

Covers the timestamp rules of the Unified Schema and Controlled Values
sheets: absolute values map to exact, date or month precision, relative
phrases map to precision relative with conservative bounds derived from the
observation time, unparseable text stays unknown, and inferred sold times
are intervals. Precision exact is never produced unless the source supplied
both a calendar date and a clock time.
"""

from datetime import datetime, timedelta

import pytest

from fmi.normalize.dates import IntervalBounds, derive_sold_interval, parse_source_time
from fmi.vocab.controlled_values import TimestampPrecision

OBSERVED = datetime(2026, 7, 20, 12, 0, 0)


class TestAbsolute:
    def test_date_and_time_is_exact(self):
        anchor, precision, bounds = parse_source_time("2024-03-15 14:30", OBSERVED)
        assert anchor == datetime(2024, 3, 15, 14, 30)
        assert precision is TimestampPrecision.EXACT
        assert bounds is None

    def test_iso_datetime_is_exact(self):
        anchor, precision, bounds = parse_source_time(
            "2024-03-15T14:30:05", OBSERVED
        )
        assert anchor == datetime(2024, 3, 15, 14, 30, 5)
        assert precision is TimestampPrecision.EXACT
        assert bounds is None

    def test_calendar_date_only_is_date(self):
        anchor, precision, bounds = parse_source_time("March 15, 2024", OBSERVED)
        assert anchor == datetime(2024, 3, 15)
        assert precision is TimestampPrecision.DATE
        assert bounds is None

    def test_numeric_date_only_is_date(self):
        anchor, precision, _ = parse_source_time("2024-03-15", OBSERVED)
        assert anchor == datetime(2024, 3, 15)
        assert precision is TimestampPrecision.DATE

    @pytest.mark.parametrize("raw", ["March 2024", "2024-03", "03/2024"])
    def test_month_only_is_month(self, raw):
        anchor, precision, bounds = parse_source_time(raw, OBSERVED)
        assert anchor == datetime(2024, 3, 1)
        assert precision is TimestampPrecision.MONTH
        assert bounds is None

    @pytest.mark.parametrize(
        "raw",
        [
            "March 15, 2024",
            "2024-03-15",
            "March 2024",
            "2024-03",
            "3 days ago",
            "yesterday",
        ],
    )
    def test_never_exact_without_supplied_clock_time(self, raw):
        _, precision, _ = parse_source_time(raw, OBSERVED)
        assert precision is not TimestampPrecision.EXACT


class TestRelative:
    def test_days_ago_bounds_from_observation(self):
        anchor, precision, bounds = parse_source_time("3 days ago", OBSERVED)
        assert precision is TimestampPrecision.RELATIVE
        assert anchor == OBSERVED - timedelta(days=3)
        assert bounds == IntervalBounds(
            OBSERVED - timedelta(days=4), OBSERVED - timedelta(days=3)
        )

    def test_relative_anchor_is_not_observation_time(self):
        anchor, precision, _ = parse_source_time("3 days ago", OBSERVED)
        assert anchor != OBSERVED
        assert precision is not TimestampPrecision.EXACT

    def test_months_ago_is_calendar_aware(self):
        anchor, precision, bounds = parse_source_time(
            "posted 2 months ago", OBSERVED
        )
        assert precision is TimestampPrecision.RELATIVE
        assert anchor == datetime(2026, 5, 20, 12, 0, 0)
        assert bounds.earliest == datetime(2026, 4, 20, 12, 0, 0)
        assert bounds.latest == datetime(2026, 5, 20, 12, 0, 0)

    def test_bumped_yesterday(self):
        anchor, precision, bounds = parse_source_time("bumped yesterday", OBSERVED)
        assert precision is TimestampPrecision.RELATIVE
        assert anchor == OBSERVED - timedelta(days=1)
        assert bounds == IntervalBounds(
            OBSERVED - timedelta(days=2), OBSERVED - timedelta(days=1)
        )

    def test_word_count_a_week_ago(self):
        anchor, precision, bounds = parse_source_time("a week ago", OBSERVED)
        assert precision is TimestampPrecision.RELATIVE
        assert anchor == OBSERVED - timedelta(weeks=1)
        assert bounds.earliest == OBSERVED - timedelta(weeks=2)

    def test_platform_shorthand(self):
        anchor, precision, bounds = parse_source_time("3d ago", OBSERVED)
        assert precision is TimestampPrecision.RELATIVE
        assert anchor == OBSERVED - timedelta(days=3)
        assert bounds.earliest == OBSERVED - timedelta(days=4)

    def test_last_month(self):
        anchor, precision, _ = parse_source_time("last month", OBSERVED)
        assert precision is TimestampPrecision.RELATIVE
        assert anchor == datetime(2026, 6, 20, 12, 0, 0)

    def test_just_now_bounded_by_observation(self):
        anchor, precision, bounds = parse_source_time("just now", OBSERVED)
        assert precision is TimestampPrecision.RELATIVE
        assert bounds.latest == OBSERVED
        assert bounds.earliest < OBSERVED

    def test_bounds_are_ordered(self):
        for raw in ["3 days ago", "2 weeks ago", "5 months ago", "yesterday"]:
            _, _, bounds = parse_source_time(raw, OBSERVED)
            assert bounds.earliest <= bounds.latest

    def test_relative_without_observation_time_has_no_bounds(self):
        anchor, precision, bounds = parse_source_time("3 days ago", None)
        assert anchor is None
        assert precision is TimestampPrecision.RELATIVE
        assert bounds is None


class TestUnknown:
    @pytest.mark.parametrize(
        "raw",
        [
            None,
            "",
            "   ",
            "garbage text here",
            "sold",
            "2024",
            "14:30",
            "Wednesday",
            "Jan 5",
        ],
    )
    def test_unparseable_or_unsupported_stays_unknown(self, raw):
        anchor, precision, bounds = parse_source_time(raw, OBSERVED)
        assert anchor is None
        assert precision is TimestampPrecision.UNKNOWN
        assert bounds is None


class TestSoldInterval:
    def test_interval_from_state_transition(self):
        last_active = datetime(2026, 7, 1, 9, 0, 0)
        first_sold = datetime(2026, 7, 3, 18, 0, 0)
        anchor, precision, bounds = derive_sold_interval(last_active, first_sold)
        assert precision is TimestampPrecision.INTERVAL
        assert anchor == first_sold
        assert bounds == IntervalBounds(last_active, first_sold)

    def test_same_instant_is_allowed(self):
        instant = datetime(2026, 7, 3, 18, 0, 0)
        anchor, precision, bounds = derive_sold_interval(instant, instant)
        assert precision is TimestampPrecision.INTERVAL
        assert bounds.earliest == bounds.latest == instant

    def test_reversed_order_raises(self):
        with pytest.raises(ValueError):
            derive_sold_interval(
                datetime(2026, 7, 5), datetime(2026, 7, 3)
            )

    def test_missing_endpoint_raises(self):
        with pytest.raises(ValueError):
            derive_sold_interval(None, datetime(2026, 7, 3))
        with pytest.raises(ValueError):
            derive_sold_interval(datetime(2026, 7, 3), None)
