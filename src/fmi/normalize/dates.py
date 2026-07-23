"""Precision-aware timestamp normalization.

Implements the timestamp rules of the Unified Schema and Controlled Values
sheets (timestamp_precision domain: exact, date, month, interval, relative,
unknown). The parser never invents exact timestamps: precision "exact" is
returned only when the source supplied both a calendar date and a clock
time. Relative phrases such as "3 days ago" produce precision "relative"
with conservative interval bounds derived from the observation time, and
inferred sold times are intervals bounded by listing state transitions.
Observation time is never used as a listing or sale time on its own.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import NamedTuple

from dateutil import parser as dateutil_parser
from dateutil.relativedelta import relativedelta

from fmi.vocab.controlled_values import TimestampPrecision


class IntervalBounds(NamedTuple):
    """Inclusive earliest/latest bounds for an imprecise time value."""

    earliest: datetime
    latest: datetime


# Sentinel defaults with no field in common. A field that comes back equal
# from both parses was supplied by the source; a field that differs was
# filled from the default and therefore was not supplied.
_DEFAULT_A = datetime(2001, 1, 1, 0, 0, 0)
_DEFAULT_B = datetime(2002, 2, 2, 2, 2, 2)

_WORD_NUMBERS = {"a": 1, "an": 1, "one": 1}

_REL_LONG_RE = re.compile(
    r"\b(\d+|a|an|one)\s+(second|minute|hour|day|week|month|year)s?\s+ago\b",
    re.IGNORECASE,
)
# Platform shorthand such as "3d ago" or "2mo ago". The "ago" suffix is
# required so that size or measurement text is never misread as a time.
_REL_SHORT_RE = re.compile(
    r"\b(\d+)\s*(sec|min|mo|hr|s|m|h|d|w|y)\s+ago\b",
    re.IGNORECASE,
)
_YESTERDAY_RE = re.compile(r"\byesterday\b", re.IGNORECASE)
_TODAY_RE = re.compile(r"\btoday\b|\bjust\s+now\b|\bmoments?\s+ago\b", re.IGNORECASE)
_LAST_RE = re.compile(r"\blast\s+(week|month|year)\b", re.IGNORECASE)

_SHORT_UNITS = {
    "s": "second",
    "sec": "second",
    "m": "minute",
    "min": "minute",
    "h": "hour",
    "hr": "hour",
    "d": "day",
    "w": "week",
    "mo": "month",
    "y": "year",
}

_TIMEDELTA_UNITS = {
    "second": timedelta(seconds=1),
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
}


def _shift_back(anchor: datetime, count: int, unit: str) -> datetime:
    """Move anchor back by count units, calendar-aware for months/years."""
    if unit == "month":
        return anchor - relativedelta(months=count)
    if unit == "year":
        return anchor - relativedelta(years=count)
    return anchor - count * _TIMEDELTA_UNITS[unit]


def _relative_result(
    observed_at: datetime | None, count: int, unit: str
) -> tuple[datetime | None, TimestampPrecision, IntervalBounds | None]:
    """Build the (anchor, relative, bounds) triple for "count unit ago".

    A source that displays "3 days ago" typically rounds down, so the true
    time lies between 3 and 4 days before the observation. The bounds cover
    that full window; the anchor is the nominal reading (observation minus
    the stated amount) and must never be treated as exact.
    """
    if observed_at is None:
        # Relative text was recognized but no observation time was given,
        # so no bounds can be derived. The precision still records that
        # only raw relative text is known.
        return (None, TimestampPrecision.RELATIVE, None)
    latest = _shift_back(observed_at, count, unit)
    earliest = _shift_back(observed_at, count + 1, unit)
    return (latest, TimestampPrecision.RELATIVE, IntervalBounds(earliest, latest))


def _parse_relative(
    text: str, observed_at: datetime | None
) -> tuple[datetime | None, TimestampPrecision, IntervalBounds | None] | None:
    match = _REL_LONG_RE.search(text)
    if match:
        raw_count = match.group(1).lower()
        count = _WORD_NUMBERS.get(raw_count)
        if count is None:
            count = int(raw_count)
        return _relative_result(observed_at, count, match.group(2).lower())

    match = _REL_SHORT_RE.search(text)
    if match:
        unit = _SHORT_UNITS[match.group(2).lower()]
        return _relative_result(observed_at, int(match.group(1)), unit)

    match = _LAST_RE.search(text)
    if match:
        return _relative_result(observed_at, 1, match.group(1).lower())

    if _YESTERDAY_RE.search(text):
        return _relative_result(observed_at, 1, "day")

    if _TODAY_RE.search(text):
        if observed_at is None:
            return (None, TimestampPrecision.RELATIVE, None)
        # "today" or "just now": no earlier than one day before observation
        # and no later than the observation itself.
        bounds = IntervalBounds(observed_at - timedelta(days=1), observed_at)
        return (observed_at, TimestampPrecision.RELATIVE, bounds)

    return None


def _parse_absolute(
    text: str,
) -> tuple[datetime | None, TimestampPrecision, IntervalBounds | None] | None:
    try:
        parsed_a = dateutil_parser.parse(text, default=_DEFAULT_A)
        parsed_b = dateutil_parser.parse(text, default=_DEFAULT_B)
    except (ValueError, OverflowError, TypeError):
        return None

    year_supplied = parsed_a.year == parsed_b.year
    month_supplied = parsed_a.month == parsed_b.month
    day_supplied = parsed_a.day == parsed_b.day
    hour_supplied = parsed_a.hour == parsed_b.hour
    minute_supplied = parsed_a.minute == parsed_b.minute

    if not (year_supplied and month_supplied):
        # A bare year or a bare day/time has no supported precision level,
        # so it stays unknown rather than being padded into a fake date.
        return None

    if day_supplied and hour_supplied and minute_supplied:
        # Date and time both supplied by the source: the only path to
        # precision "exact".
        return (parsed_a, TimestampPrecision.EXACT, None)

    if day_supplied:
        anchor = datetime(
            parsed_a.year, parsed_a.month, parsed_a.day, tzinfo=parsed_a.tzinfo
        )
        return (anchor, TimestampPrecision.DATE, None)

    anchor = datetime(parsed_a.year, parsed_a.month, 1, tzinfo=parsed_a.tzinfo)
    return (anchor, TimestampPrecision.MONTH, None)


def parse_source_time(
    raw_text: str | None, observed_at: datetime | None
) -> tuple[datetime | None, TimestampPrecision, IntervalBounds | None]:
    """Parse source-supplied time text into (anchor, precision, bounds).

    Absolute values map to exact (date plus clock time), date (calendar
    date only) or month (month only). Relative phrases map to precision
    "relative" with conservative bounds derived from observed_at.
    Unparseable or unsupported text maps to (None, unknown, None); nothing
    is ever guessed.
    """
    if raw_text is None:
        return (None, TimestampPrecision.UNKNOWN, None)
    text = str(raw_text).strip()
    if not text:
        return (None, TimestampPrecision.UNKNOWN, None)

    relative = _parse_relative(text, observed_at)
    if relative is not None:
        return relative

    absolute = _parse_absolute(text)
    if absolute is not None:
        return absolute

    return (None, TimestampPrecision.UNKNOWN, None)


def derive_sold_interval(
    last_active_at: datetime, first_sold_at: datetime
) -> tuple[datetime, TimestampPrecision, IntervalBounds]:
    """Derive an interval sold time from a listing state transition.

    Unified Schema, listing_snapshots.sold_at_precision: use "interval"
    when the sale time is inferred from a state transition. The sale
    happened after the last observation in an active state and no later
    than the first observation in a sold state. The anchor is the upper
    bound (first sold observation); the bounds carry the uncertainty.
    """
    if last_active_at is None or first_sold_at is None:
        raise ValueError(
            "derive_sold_interval requires both last_active_at and first_sold_at"
        )
    if last_active_at > first_sold_at:
        raise ValueError(
            "last_active_at must not be later than first_sold_at; "
            "the snapshot history is inconsistent"
        )
    bounds = IntervalBounds(earliest=last_active_at, latest=first_sold_at)
    return (first_sold_at, TimestampPrecision.INTERVAL, bounds)
