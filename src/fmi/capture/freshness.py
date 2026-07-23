"""Refresh, priority and budget policy for the fetch planner.

Pure functions only: no database, no network, no clock reads except the
explicit fallback documented on next_refresh_at. Everything here is a
decision rule, so it can be unit tested exhaustively and reused by both
the queue (fmi.capture.queue) and any human-in-the-loop runner.

Implements the parts of the Collection Standard sheet that govern how
often a page may be revisited and how a run stays inside its budget:

- Step 12 (Rate and concurrency): a conservative default pace, one page
  at a time per domain. plan_budget carries the per-source delay into the
  plan so the runner paces itself.
- Step 13 (Retries): deferral rather than repetition. The adaptive
  refetch curve here is the non-error twin of that rule; a page that
  keeps coming back byte-identical is not worth refetching at the same
  cadence.
- Step 15 (Consistency sample): recapture is a deliberate, budgeted
  activity, so truncation of a plan is always reported, never silent.

Two url kinds exist. A "hub" is a page that lists other pages (a brand
page, a search result grid, a designer index): it is the discovery
frontier, changes often, and is cheap to re-read. An "item" is a single
listing or product page: it changes rarely once captured, and its value
is mostly in being captured at all.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "DEFAULT_BASE_HOURS",
    "DEFAULT_MAX_HOURS",
    "DROP_MAX_PAGES",
    "DROP_PER_SOURCE_CAP",
    "STALENESS_CAP_DAYS",
    "URL_KINDS",
    "next_refresh_at",
    "plan_budget",
    "priority_score",
    "refresh_interval_hours",
    "summarize_drops",
]

URL_KINDS: tuple[str, ...] = ("hub", "item")

# Floor of the adaptive refetch curve, per url kind, in hours. A page
# whose content hash changes on every capture is refetched at this
# interval and no faster. Hubs are the discovery frontier so they sit
# well below items.
DEFAULT_BASE_HOURS: dict[str, float] = {"hub": 6.0, "item": 24.0}

# Ceiling of the adaptive refetch curve, per url kind, in hours. A page
# that has come back unchanged many times in a row backs off to here and
# stops backing off further, so nothing is abandoned permanently.
DEFAULT_MAX_HOURS: dict[str, float] = {"hub": 72.0, "item": 336.0}

# Staleness stops accumulating priority after this many days. Without a
# cap, one forgotten URL from a year ago would outrank the entire
# current frontier forever.
STALENESS_CAP_DAYS: float = 30.0

# Base priority per url kind, before bonuses.
_KIND_BASE_PRIORITY: dict[str, float] = {"hub": 10.0, "item": 6.0}

# Priority bonus for a URL that has never been captured successfully.
_NEW_BONUS: float = 8.0

# Priority bonus for a URL attributed to a tracked brand or designer.
_ENTITY_BONUS: float = 2.0

# Priority added per day since the last successful capture.
_STALENESS_PER_DAY: float = 0.5

# Reasons plan_budget reports for dropping a candidate.
DROP_PER_SOURCE_CAP = "per_source_cap"
DROP_MAX_PAGES = "max_pages"


def _normalize_kind(url_kind: str) -> str:
    """Validate and lowercase a url kind, or raise ValueError."""
    kind = (url_kind or "").strip().lower()
    if kind not in URL_KINDS:
        raise ValueError(
            f"url_kind {url_kind!r} is not one of {URL_KINDS}; a queue row is "
            f"either a hub (lists other pages) or an item (one listing)."
        )
    return kind


def refresh_interval_hours(
    url_kind: str,
    unchanged_streak: int = 0,
    base_hours: float | None = None,
    max_hours: float | None = None,
) -> float:
    """Adaptive refetch interval in hours (conditional refetch policy).

    The interval doubles for each consecutive capture that produced the
    same content hash, and is clamped to the per-kind ceiling:

        interval = min(base * 2 ** unchanged_streak, ceiling)

    So a page that changes every time stays at the floor (base_hours),
    while a page that has been byte-identical five times in a row is
    revisited 32x less often. This is the "smart fetching" half of
    conditional requests: the cheapest fetch is the one not made.

    unchanged_streak below zero is treated as zero. base_hours and
    max_hours override the per-kind defaults; if base exceeds the
    ceiling, the ceiling wins so the return value is never above it.
    """
    kind = _normalize_kind(url_kind)
    base = float(DEFAULT_BASE_HOURS[kind] if base_hours is None else base_hours)
    ceiling = float(DEFAULT_MAX_HOURS[kind] if max_hours is None else max_hours)
    if base <= 0.0:
        raise ValueError(f"base_hours must be positive, got {base!r}")
    if ceiling <= 0.0:
        raise ValueError(f"max_hours must be positive, got {ceiling!r}")
    streak = max(0, int(unchanged_streak))
    # Cap the exponent so a very long streak cannot overflow the float;
    # the clamp below makes anything past the ceiling irrelevant anyway.
    interval = base * float(2 ** min(streak, 40))
    return min(interval, ceiling) if ceiling >= base else ceiling


def next_refresh_at(
    url_kind: str,
    last_success_at: datetime | None,
    unchanged_streak: int = 0,
    base_hours: float | None = None,
    max_hours: float | None = None,
    now: datetime | None = None,
) -> datetime:
    """When a URL becomes eligible again after a successful capture.

    Returns last_success_at plus the adaptive interval from
    refresh_interval_hours. A URL with no successful capture yet is
    eligible immediately, which is returned as now (defaulting to the
    current UTC time, the one clock read in this module).

    Naive datetimes are rejected: every timestamp in the capture path is
    timezone aware UTC so that TIMESTAMPTZ round trips are unambiguous.
    """
    interval = refresh_interval_hours(url_kind, unchanged_streak, base_hours, max_hours)
    if last_success_at is None:
        anchor = now if now is not None else datetime.now(timezone.utc)
        _require_aware(anchor, "now")
        return anchor
    _require_aware(last_success_at, "last_success_at")
    return last_success_at + timedelta(hours=interval)


def _require_aware(value: datetime, name: str) -> None:
    """Reject naive datetimes (UTC-aware is required end to end)."""
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be timezone aware (UTC), got {value!r}")


def priority_score(
    url_kind: str,
    entity_hint: str | None = None,
    days_since_success: float = 0.0,
    is_new: bool = False,
    signal_weight: float = 1.0,
) -> float:
    """Rank a queue candidate; higher is fetched sooner.

    The score is a documented linear sum, multiplied by an external
    demand signal:

        (kind_base + new_bonus + entity_bonus + staleness) * signal_weight

        kind_base     hub 10.0, item 6.0
        new_bonus     8.0 when the URL has never been captured
        entity_bonus  2.0 when the row names a brand or designer
        staleness     0.5 per day since last success, capped at 30 days

    The ordering this produces is the point: a hub (10) and a never-seen
    item (14) both outrank an already-captured, stable item (6), which
    is exactly the "capture the frontier before re-reading known pages"
    rule. Staleness is ignored when is_new is set, because a URL with no
    successful capture has no meaningful age and would otherwise let a
    sentinel value dominate the queue.

    signal_weight scales the whole score for entity-level demand (a
    brand under active analysis). It must not be negative.
    """
    kind = _normalize_kind(url_kind)
    if signal_weight < 0.0:
        raise ValueError(f"signal_weight must not be negative, got {signal_weight!r}")
    score = _KIND_BASE_PRIORITY[kind]
    if is_new:
        score += _NEW_BONUS
    else:
        days = max(0.0, min(float(days_since_success), STALENESS_CAP_DAYS))
        score += days * _STALENESS_PER_DAY
    if entity_hint is not None and str(entity_hint).strip():
        score += _ENTITY_BONUS
    return score * float(signal_weight)


def plan_budget(
    candidates: Iterable[Mapping[str, Any]],
    max_pages: int,
    per_source_cap: int,
    crawl_delays: Mapping[str, float] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Cut a candidate list down to one run's budget, reporting every cut.

    Returns (selected, dropped_reasons). Candidates are ordered by
    descending priority with url as a deterministic tie break, then two
    limits are applied in order:

    1. per_source_cap: at most this many URLs per source in one run, so
       a single site never absorbs the whole run (step 12's conservative
       stance, expressed as breadth).
    2. max_pages: the total page budget for the run.

    Truncation is NEVER silent. Every candidate that does not make the
    cut appears in dropped_reasons as
    {"url", "source", "priority", "reason", "detail"} with reason set to
    "per_source_cap" or "max_pages", so a run log can state exactly what
    was left behind and why.

    When crawl_delays maps a source to its delay in seconds (from a
    conservative default), each selected row carries plan_offset_seconds:
    the earliest offset from run start at which that URL may be fetched,
    spacing same-source fetches by the delay.
    """
    if max_pages < 0:
        raise ValueError(f"max_pages must not be negative, got {max_pages!r}")
    if per_source_cap < 0:
        raise ValueError(f"per_source_cap must not be negative, got {per_source_cap!r}")

    ordered = sorted(
        (dict(row) for row in candidates),
        key=lambda row: (-float(row.get("priority") or 0.0), str(row.get("url") or "")),
    )

    selected: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    per_source_count: dict[str, int] = {}

    for row in ordered:
        source = str(row.get("source") or "")
        taken = per_source_count.get(source, 0)
        if taken >= per_source_cap:
            dropped.append(
                _drop(
                    row,
                    DROP_PER_SOURCE_CAP,
                    f"source {source!r} already has {taken} of {per_source_cap} "
                    f"allowed pages in this run",
                )
            )
            continue
        if len(selected) >= max_pages:
            dropped.append(
                _drop(
                    row,
                    DROP_MAX_PAGES,
                    f"run page budget of {max_pages} is full",
                )
            )
            continue
        row["plan_order"] = len(selected)
        if crawl_delays is not None:
            delay = float(crawl_delays.get(source, 0.0) or 0.0)
            row["plan_offset_seconds"] = round(max(0.0, delay) * taken, 3)
        per_source_count[source] = taken + 1
        selected.append(row)

    return selected, dropped


def _drop(row: Mapping[str, Any], reason: str, detail: str) -> dict[str, Any]:
    """One dropped-candidate report row."""
    return {
        "url": row.get("url"),
        "source": row.get("source"),
        "priority": row.get("priority"),
        "reason": reason,
        "detail": detail,
    }


def summarize_drops(dropped: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Count dropped candidates by reason, for a one-line run log."""
    counts: dict[str, int] = {DROP_PER_SOURCE_CAP: 0, DROP_MAX_PAGES: 0}
    for row in dropped:
        reason = str(row.get("reason") or "")
        counts[reason] = counts.get(reason, 0) + 1
    return counts
