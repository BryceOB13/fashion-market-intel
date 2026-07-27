"""The lifecycle metrics, computed from repeat censuses.

These are the three the workbook defines but a snapshot-only store cannot
support, plus the supply series they rest on:

    active_supply_series    exact panel size per census, not inferred
    inventory_age           dwell time of inventory, with exit bounds
    sell_through            confirmed sales over exposed inventory
    price_velocity          robust slope of ln(ask) per listing over time

Every function is point-in-time: nothing captured after as_of is read.
Every result carries sample counts, and thin samples are flagged rather
than presented as findings. Where a figure could be misread as demand,
the unknown-exit count travels beside it so the reader can see how much
of the movement is unexplained.
"""

from __future__ import annotations

import math
from datetime import datetime
from statistics import median
from typing import Any

from fmi.census.exits import derive_exits
from fmi.census.panel import census_history, ensure_census_tables

__all__ = [
    "MIN_CENSUSES_FOR_TREND",
    "MIN_OBSERVATIONS_FOR_VELOCITY",
    "active_supply_series",
    "inventory_age",
    "price_velocity",
    "sell_through",
]

# Two censuses show a change; three are the minimum for a direction that
# is not just one difference. Below this, results are flagged low_sample.
MIN_CENSUSES_FOR_TREND = 3

# A slope through two points is exact and meaningless; require three
# priced observations of the same listing before reporting a velocity.
MIN_OBSERVATIONS_FOR_VELOCITY = 3


def active_supply_series(
    conn: Any,
    source: str,
    panel_key: str,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    """Panel size at each census: the one supply figure that is measured.

    This is materially better than counting listings whose newest snapshot
    says "active", because that count never decreases when inventory
    quietly disappears. A census counts what was actually enumerated.
    """
    history = census_history(conn, source, panel_key, as_of, complete_only=True)
    points = [
        {"captured_at": h["captured_at"], "active_supply": h["member_count"]}
        for h in history
    ]
    counts = [p["active_supply"] for p in points]
    return {
        "source": source,
        "panel_key": panel_key,
        "as_of": as_of,
        "points": points,
        "census_count": len(points),
        "low_sample": len(points) < MIN_CENSUSES_FOR_TREND,
        "first_captured_at": points[0]["captured_at"] if points else None,
        "last_captured_at": points[-1]["captured_at"] if points else None,
        "min_supply": min(counts) if counts else None,
        "max_supply": max(counts) if counts else None,
        "latest_supply": counts[-1] if counts else None,
    }


def inventory_age(
    conn: Any,
    source: str,
    panel_key: str,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    """Dwell time of panel inventory, separating resident from departed.

    Residents (still present in the newest census) have a dwell time that
    is a lower bound: they have been listed at least this long and are
    still going. Departed listings have a bounded dwell: at least until
    last_seen, at most until first_missed. Mixing the two would understate
    resident age, so they are reported separately.
    """
    ensure_census_tables(conn)
    history = census_history(conn, source, panel_key, as_of, complete_only=True)
    if not history:
        return {
            "source": source,
            "panel_key": panel_key,
            "resident_count": 0,
            "departed_count": 0,
            "low_sample": True,
            "note": "no complete censuses for this panel at this cutoff",
        }

    latest_id = history[-1]["census_id"]
    rows = conn.execute(
        "SELECT listing_id, MIN(captured_at) AS first_seen, MAX(captured_at) AS last_seen, "
        "COUNT(*) AS seen_count FROM census_members "
        "WHERE source = ? AND panel_key = ? AND captured_at <= ? GROUP BY listing_id",
        [source, panel_key, history[-1]["captured_at"]],
    ).fetchall()
    resident_ids = {
        str(r[0])
        for r in conn.execute(
            "SELECT listing_id FROM census_members WHERE census_id = ?", [latest_id]
        ).fetchall()
    }

    reference = history[-1]["captured_at"]
    resident_ages: list[float] = []
    for listing_id, first_seen, _last_seen, _seen in rows:
        if str(listing_id) in resident_ids:
            resident_ages.append((reference - first_seen).total_seconds() / 86400.0)

    exits = derive_exits(conn, source, panel_key, as_of, persist=False)
    departed_lower = [e.dwell_days_lower for e in exits]
    departed_upper = [e.dwell_days_upper for e in exits]

    return {
        "source": source,
        "panel_key": panel_key,
        "as_of": as_of,
        "reference_at": reference,
        "resident_count": len(resident_ages),
        "resident_median_age_days": median(resident_ages) if resident_ages else None,
        "resident_max_age_days": max(resident_ages) if resident_ages else None,
        "resident_age_is_lower_bound": True,
        "departed_count": len(exits),
        "departed_median_dwell_days_lower": (
            median(departed_lower) if departed_lower else None
        ),
        "departed_median_dwell_days_upper": (
            median(departed_upper) if departed_upper else None
        ),
        "census_count": len(history),
        "low_sample": len(history) < MIN_CENSUSES_FOR_TREND,
    }


def sell_through(
    conn: Any,
    source: str,
    panel_key: str,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    """Confirmed sales over inventory that was actually exposed.

    Denominator is opening inventory plus listings that entered during the
    window, which is the workbook's definition and only computable because
    a census records entries and the exit logic records departures.

    Two rates are returned on purpose. confirmed_sell_through counts only
    corroborated sales, so it is a floor. exit_rate counts every departure
    including unexplained ones, so it is a ceiling. The truth sits between
    them, and the gap is exactly the measurement uncertainty a single
    blended number would hide.
    """
    history = census_history(
        conn, source, panel_key, as_of, panel_state="active", complete_only=True
    )
    if len(history) < 2:
        return {
            "source": source,
            "panel_key": panel_key,
            "confirmed_sell_through": None,
            "exit_rate": None,
            "low_sample": True,
            "note": (
                "fewer than two complete censuses; sell-through needs a before "
                "and an after"
            ),
        }

    opening_id = history[0]["census_id"]
    opening = history[0]["member_count"]
    first_at = history[0]["captured_at"]

    entered = conn.execute(
        "SELECT COUNT(DISTINCT listing_id) FROM census_members "
        "WHERE source = ? AND panel_key = ? AND captured_at > ? AND captured_at <= ? "
        "AND listing_id NOT IN (SELECT listing_id FROM census_members WHERE census_id = ?)",
        [source, panel_key, first_at, history[-1]["captured_at"], opening_id],
    ).fetchone()[0]

    exits = derive_exits(conn, source, panel_key, as_of, persist=False)
    confirmed = sum(1 for e in exits if e.confirmed_sold)
    unknown = len(exits) - confirmed
    exposed = opening + int(entered or 0)

    return {
        "source": source,
        "panel_key": panel_key,
        "as_of": as_of,
        "window_start": first_at,
        "window_end": history[-1]["captured_at"],
        "opening_inventory": opening,
        "entered": int(entered or 0),
        "exposed_inventory": exposed,
        "exits_total": len(exits),
        "exits_confirmed_sold": confirmed,
        "exits_unknown": unknown,
        "confirmed_sell_through": (confirmed / exposed) if exposed else None,
        "exit_rate": (len(exits) / exposed) if exposed else None,
        "census_count": len(history),
        "low_sample": len(history) < MIN_CENSUSES_FOR_TREND,
        "note": (
            "confirmed_sell_through counts only corroborated sales and is a floor; "
            "exit_rate counts every departure and is a ceiling. An unknown exit is "
            "not a sale."
        ),
    }


def price_velocity(
    conn: Any,
    source: str,
    panel_key: str,
    as_of: datetime | None = None,
    *,
    min_observations: int = MIN_OBSERVATIONS_FOR_VELOCITY,
) -> dict[str, Any]:
    """Per-listing slope of ln(ask) over time, plus the panel median.

    Only the SAME listing priced across several censuses contributes, so
    this measures actual repricing rather than changes in the mix of what
    happens to be listed. Listings priced fewer than min_observations
    times are excluded and counted, so the coverage is visible.
    """
    ensure_census_tables(conn)
    upper = as_of
    clauses = ["source = ?", "panel_key = ?", "asking_price IS NOT NULL", "asking_price > 0"]
    params: list[Any] = [source, panel_key]
    if upper is not None:
        clauses.append("captured_at <= ?")
        params.append(upper)
    rows = conn.execute(
        "SELECT listing_id, captured_at, asking_price FROM census_members WHERE "
        + " AND ".join(clauses)
        + " ORDER BY listing_id, captured_at",
        params,
    ).fetchall()

    series: dict[str, list[tuple[datetime, float]]] = {}
    for listing_id, captured_at, price in rows:
        series.setdefault(str(listing_id), []).append((captured_at, float(price)))

    slopes: list[dict[str, Any]] = []
    excluded = 0
    for listing_id, points in series.items():
        if len(points) < min_observations:
            excluded += 1
            continue
        base = points[0][0]
        xs = [(t - base).total_seconds() / 86400.0 for t, _ in points]
        ys = [math.log(p) for _, p in points]
        n = len(xs)
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        denom = sum((x - mean_x) ** 2 for x in xs)
        if denom == 0:
            # Every observation at the same instant: no time base, no slope.
            excluded += 1
            continue
        slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom
        slopes.append(
            {
                "listing_id": listing_id,
                "ln_price_slope_per_day": slope,
                "observations": n,
                "first_ask": points[0][1],
                "last_ask": points[-1][1],
                "span_days": xs[-1],
            }
        )

    values = [s["ln_price_slope_per_day"] for s in slopes]
    return {
        "source": source,
        "panel_key": panel_key,
        "as_of": as_of,
        "listings_scored": len(slopes),
        "listings_excluded_thin": excluded,
        "min_observations": min_observations,
        "median_ln_price_slope_per_day": median(values) if values else None,
        "repricing_listings": sum(1 for v in values if abs(v) > 1e-9),
        "per_listing": sorted(
            slopes, key=lambda s: s["ln_price_slope_per_day"], reverse=True
        ),
        "low_sample": len(slopes) < MIN_CENSUSES_FOR_TREND,
    }
