"""The high-level query surface: what is hot right now, hottest first.

Four questions, four functions, each returning compact rows that render
directly as a CLI table or an API payload without further arithmetic:

    brand_summary     which brands are hot
    category_summary  which categories are hot
    cluster_summary   which price cohorts are hot
    movers            what changed since a lookback date, and which way

Every row carries the same small vocabulary: entity, n, median_ask,
price_tier, hotness, direction, notable_change, low_sample. Nothing is
recomputed here that another engine already owns. hotness and the component
detail come from fmi.rank.hotness (which stores them in hotness_daily);
median_ask is read out of the stored price-momentum component rather than
re-queried; and price_tier comes from fmi.analytics.pricing.price_tiers, so
"premium" means in a rollup exactly what it means in the pricing engine
(relative to comparable garments in the same category, on the ask basis).

Three rules hold on every row:

- Point-in-time. A summary as of a date is built from the hotness slice for
  that date, and each such slice was computed only from observations at or
  before its own cutoff. A direction compares two such slices, both bounded.
- Guarded denominators. Percentile ranks, ratios and deltas all check their
  base; an empty database returns an empty list, never a division error.
- No single-observation trends. sample_count travels on every row, and an
  entity below min_samples is reported with direction 'insufficient' rather
  than a trend word. It is flagged, never silently dropped.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Mapping, Sequence

from fmi.analytics.clusters import as_of_timestamp
from fmi.analytics.pricing import DEFAULT_MIN_SAMPLES
from fmi.rank.hotness import (
    DEFAULT_BASELINE_WINDOWS,
    DEFAULT_WINDOW_DAYS,
    GRAINS,
    hotness_score,
    load_sql,
    resolve_weights,
)

__all__ = [
    "DEFAULT_DIRECTION_LOOKBACK_DAYS",
    "DEFAULT_MIN_HOTNESS_DELTA",
    "brand_summary",
    "category_summary",
    "cluster_summary",
    "movers",
]

# Default comparison horizon for the direction column. One week is short
# enough that "heating" means now and long enough that a single capture day
# cannot flip it.
DEFAULT_DIRECTION_LOOKBACK_DAYS = 7

# Smallest hotness move, on the 0..100 scale, that is called a move at all.
# Below this an entity is 'stable': the components are bounded and squashed,
# so sub-point wobble is noise, not news.
DEFAULT_MIN_HOTNESS_DELTA = 1.0

# Tier edges shared with fmi.analytics.pricing.price_tiers defaults, so a
# tier label means the same thing in a rollup as in the pricing engine.
DEFAULT_TIER_EDGES = (0.33, 0.66)

_NOTABLE_EPSILON = 1e-6

# One short human phrase per component, positive contribution first. These
# are what the notable_change column says; they are deliberately plain, and
# none of them claims a sale.
_COMPONENT_PHRASES: dict[str, tuple[str, str]] = {
    "new_listing_velocity": ("new listings up", "new listings down"),
    "price_momentum": ("asks rising", "asks falling"),
    "discount_pressure_inverted": ("discounts easing", "discounts deepening"),
    "supply_change": ("supply expanding", "supply contracting"),
    "engagement_velocity": ("engagement accelerating", "engagement slowing"),
    "chatter_momentum": ("chatter rising", "chatter fading"),
}


# --------------------------------------------------------------------------
# Reading a hotness slice.
# --------------------------------------------------------------------------


def _slice_rows(
    conn: Any,
    as_of: Any,
    grain: str,
    region: str,
    weights: Mapping[str, float] | None,
    options: Mapping[str, Any],
    recompute: bool,
) -> list[dict[str, Any]]:
    """The hotness slice for one date, grain and region, hottest first.

    Served from the stored hotness_daily slice when one exists for the same
    weights_version, otherwise computed and stored. recompute=True always
    recomputes, which is what a caller wants after new captures have landed
    for a date that was already scored, or after changing a window option:
    the stored slice records its own window_days and baseline_windows in
    components_json, and only the weights version is checked here.
    """
    if grain not in GRAINS:
        raise ValueError(f"grain must be one of {list(GRAINS)}")
    _, weights_version = resolve_weights(weights)
    if not recompute:
        stored = _read_stored(conn, as_of, grain, region)
        if stored and all(r["weights_version"] == weights_version for r in stored):
            return stored
    return hotness_score(
        conn, as_of, grain=grain, region=region, weights=weights, **dict(options)
    )


def _read_stored(
    conn: Any, as_of: Any, grain: str, region: str
) -> list[dict[str, Any]]:
    """Stored hotness_daily rows for the slice, or [] when there are none."""
    cursor = conn.cursor()
    try:
        result = cursor.execute(
            load_sql("hotness_leaderboard"),
            {
                "as_of": as_of_timestamp(as_of).date(),
                "grain": grain,
                "region": region,
            },
        )
        columns = [d[0] for d in result.description]
        return [dict(zip(columns, row)) for row in result.fetchall()]
    except Exception:
        # No hotness_daily table yet: the slice simply has to be computed.
        return []
    finally:
        cursor.close()


def _components(row: Mapping[str, Any]) -> dict[str, Any]:
    """Component detail for a row from either source shape.

    hotness_score returns the components as a dict; hotness_daily stores
    them as JSON text. Both are read here so a summary behaves identically
    whether it was served from the table or just computed.
    """
    inline = row.get("components")
    if isinstance(inline, dict):
        return inline
    payload = row.get("components_json")
    if isinstance(payload, (str, bytes)):
        try:
            return dict(json.loads(payload).get("components") or {})
        except (ValueError, AttributeError):
            return {}
    if isinstance(payload, dict):
        return dict(payload.get("components") or {})
    return {}


def _median_ask(components: Mapping[str, Any]) -> float | None:
    """Recent-window median ask, read out of the price-momentum component.

    The component already computed it from admissible active asks; reading
    it back is cheaper than a second query and guarantees the number in the
    table is the number the score was built on.
    """
    component = components.get("price_momentum") or {}
    series = component.get("series")
    if not isinstance(series, Sequence) or not series:
        return None
    value = series[0]
    return None if value is None else float(value)


def _notable_change(components: Mapping[str, Any]) -> str:
    """The component that moved this entity most, as a short phrase.

    Ranked by the absolute weighted contribution, so a heavily weighted
    small move can outrank a lightly weighted large one, which is the same
    ordering the composite itself applies. Missing components are not
    candidates. 'no movement' when nothing available moved.
    """
    best_name: str | None = None
    best_score = 0.0
    for name in sorted(components):
        component = components[name] or {}
        if not component.get("available"):
            continue
        try:
            score = abs(float(component.get("weight") or 0.0) * float(component.get("value") or 0.0))
        except (TypeError, ValueError):
            continue
        if score > best_score:
            best_name, best_score = name, score
    if best_name is None or best_score < _NOTABLE_EPSILON:
        return "no movement"
    phrases = _COMPONENT_PHRASES.get(best_name)
    if phrases is None:  # pragma: no cover - components are a closed set
        return best_name
    value = float(components[best_name].get("value") or 0.0)
    return phrases[0] if value > 0 else phrases[1]


def _direction(
    delta: float | None, low_sample: bool, min_delta: float
) -> str:
    """'heating', 'cooling', 'stable', 'new' or 'insufficient'.

    A thin entity gets 'insufficient': one or two observations is not a
    trend, and naming it one would be the single most misleading thing this
    module could do. An entity with no prior slice gets 'new', which is an
    appearance rather than a move.
    """
    if low_sample:
        return "insufficient"
    if delta is None:
        return "new"
    if delta >= min_delta:
        return "heating"
    if delta <= -min_delta:
        return "cooling"
    return "stable"


# --------------------------------------------------------------------------
# Price tiers, borrowed from the pricing engine.
# --------------------------------------------------------------------------


def _percentile_ranks(values: Mapping[str, float]) -> dict[str, float | None]:
    """percent_rank of each value among its peers, guarded for n < 2.

    Same convention as fmi.analytics.pricing._category_percentiles:
    (count of strictly smaller peers) / (n - 1), so the cheapest is 0.0 and
    the dearest 1.0. Fewer than two peers means there is nothing to rank
    against and the answer is None, never a fabricated 0.5.
    """
    count = len(values)
    if count < 2:
        return {key: None for key in values}
    ordered = list(values.values())
    return {
        key: sum(1 for other in ordered if other < value) / (count - 1)
        for key, value in values.items()
    }


def _tier_from_percentile(
    percentile: float | None, edges: tuple[float, float]
) -> str | None:
    """Tier label from a percentile, or None when there is no comparable.

    Uses the pricing engine's edges. Unlike price_tiers, which must write a
    non-null tier, a rollup reports None for "no comparable set" rather
    than labelling a lone entity 'mid', because 'mid' would imply a
    standing that was never measured.
    """
    if percentile is None:
        return None
    if percentile < edges[0]:
        return "value"
    if percentile < edges[1]:
        return "mid"
    return "premium"


def _price_tiers(
    conn: Any,
    as_of: Any,
    grain: str,
    window_days: int,
    edges: tuple[float, float],
    base_currency: str,
    min_samples: int,
    medians: Mapping[str, float],
) -> dict[str, str | None]:
    """entity_key to price tier, on the ask basis, for the recent window.

    Brand and cluster grains delegate to
    fmi.analytics.pricing.price_tiers, whose group_label is the folded
    brand at brand grain and the cluster key at cluster grain, matching the
    hotness entity_key exactly. When a brand spans several categories it
    holds several tier rows; the one with the largest sample is reported,
    ties broken on the higher median, because that is the group the tier
    claim is best supported by.

    Category grain has no in-category comparable by construction, so
    categories are ranked against each other on their own recent median ask
    using the same edges. That is a different question from the pricing
    engine's and is labelled as such by the caller's price_tier_basis.

    Note that price_tiers is not region-scoped, so a regional summary
    carries a tier computed across regions.
    """
    if grain == "category":
        ranks = _percentile_ranks(medians)
        return {key: _tier_from_percentile(rank, edges) for key, rank in ranks.items()}

    from fmi.analytics.pricing import price_tiers

    try:
        rows = price_tiers(
            conn,
            as_of,
            tier_edges=edges,
            grain=grain,
            price_basis="ask",
            base_currency=base_currency,
            min_samples=min_samples,
            window_days=window_days,
        )
    except Exception:
        # A tier is decoration on a hotness answer, never a precondition
        # for it: if the pricing engine cannot profile this slice the
        # summary still ranks, with price_tier left null.
        return {}
    best: dict[str, tuple[int, float, str]] = {}
    for row in rows:
        key = str(row["group_label"])
        candidate = (
            int(row["sample_count"]),
            float(row["q_median"] or 0.0),
            str(row["tier"]),
        )
        if key not in best or candidate[:2] > best[key][:2]:
            best[key] = candidate
    return {key: value[2] for key, value in best.items()}


# --------------------------------------------------------------------------
# The four public answers.
# --------------------------------------------------------------------------


def _summary(
    conn: Any,
    as_of: Any,
    grain: str,
    *,
    region: str = "global",
    limit: int | None = None,
    weights: Mapping[str, float] | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    baseline_windows: int = DEFAULT_BASELINE_WINDOWS,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    base_currency: str = "USD",
    tier_edges: tuple[float, float] = DEFAULT_TIER_EDGES,
    direction_lookback_days: int | None = DEFAULT_DIRECTION_LOOKBACK_DAYS,
    min_delta: float = DEFAULT_MIN_HOTNESS_DELTA,
    recompute: bool = False,
    use_chatter: bool = True,
    chatter_archive: Any | None = None,
) -> list[dict[str, Any]]:
    """Shared body of the three summaries. Hottest first."""
    options = {
        "window_days": window_days,
        "baseline_windows": baseline_windows,
        "min_samples": min_samples,
        "base_currency": base_currency,
        "use_chatter": use_chatter,
        "chatter_archive": chatter_archive,
    }
    rows = _slice_rows(conn, as_of, grain, region, weights, options, recompute)
    if not rows:
        return []

    prior: dict[str, float] = {}
    if direction_lookback_days:
        if direction_lookback_days <= 0:
            raise ValueError("direction_lookback_days must be positive when given")
        then = as_of_timestamp(as_of) - timedelta(days=direction_lookback_days)
        prior = {
            str(row["entity_key"]): float(row["hotness"])
            for row in _slice_rows(conn, then, grain, region, weights, options, recompute)
        }

    components_by_key = {str(row["entity_key"]): _components(row) for row in rows}
    medians = {
        key: value
        for key, value in (
            (key, _median_ask(components))
            for key, components in components_by_key.items()
        )
        if value is not None
    }
    tiers = _price_tiers(
        conn, as_of, grain, window_days, tier_edges, base_currency, min_samples, medians
    )

    out: list[dict[str, Any]] = []
    for row in rows:
        key = str(row["entity_key"])
        components = components_by_key[key]
        hotness = float(row["hotness"])
        prior_hotness = prior.get(key)
        delta = None if prior_hotness is None else hotness - prior_hotness
        low_sample = bool(row["low_sample"])
        out.append(
            {
                "entity": row.get("entity_label") or key,
                "entity_key": key,
                "grain": grain,
                "region": region,
                "as_of_date": row["as_of_date"],
                "n": int(row["sample_count"]),
                "median_ask": medians.get(key),
                "price_tier": tiers.get(key),
                "price_tier_basis": "ask_percentile_across_categories"
                if grain == "category"
                else "pricing.price_tiers_ask",
                "hotness": round(hotness, 1),
                "hotness_delta": None if delta is None else round(delta, 1),
                "direction": _direction(delta, low_sample, min_delta)
                if direction_lookback_days
                else "unknown",
                "notable_change": "insufficient sample"
                if low_sample
                else _notable_change(components),
                "low_sample": low_sample,
                "weights_version": row["weights_version"],
            }
        )
    out.sort(key=lambda r: (-r["hotness"], -r["n"], r["entity_key"]))
    return out if limit is None else out[: max(int(limit), 0)]


def brand_summary(conn: Any, as_of: Any, **options: Any) -> list[dict[str, Any]]:
    """Which brands are hot as of a date, hottest first.

    One row per brand observed in the window span, carrying the brand's
    source spelling, the number of distinct listings behind it (n), its
    recent-window median ask, its ask-basis price tier from the pricing
    engine, its hotness, the direction it has moved over the last
    direction_lookback_days and the single component that moved it most.

    Every keyword accepted by _summary is accepted here, including region,
    limit, weights, window_days, min_samples, direction_lookback_days and
    recompute. An empty database returns an empty list.
    """
    return _summary(conn, as_of, "brand", **options)


def category_summary(conn: Any, as_of: Any, **options: Any) -> list[dict[str, Any]]:
    """Which categories are hot as of a date, hottest first.

    Same row shape as brand_summary. price_tier here ranks each category
    against the other categories on its recent median ask (price_tier_basis
    says so), because "premium within its own category" is not a question a
    category can be asked.
    """
    return _summary(conn, as_of, "category", **options)


def cluster_summary(conn: Any, as_of: Any, **options: Any) -> list[dict[str, Any]]:
    """Which price cohorts are hot as of a date, hottest first.

    entity is the deterministic cohort key from fmi.analytics.clusters
    (brand, category, subcategory, size, condition, decade), so a row joins
    straight to item_clusters.cluster_key and to price_tiers.group_label.
    Cohorts are narrow by design, so expect low_sample to be set often;
    raise window_days or lower min_samples deliberately rather than reading
    a one-listing cohort as a trend.
    """
    return _summary(conn, as_of, "cluster", **options)


def movers(
    conn: Any,
    as_of: Any,
    lookback_days: int = DEFAULT_DIRECTION_LOOKBACK_DAYS,
    limit: int | None = 10,
    *,
    grain: str = "brand",
    region: str = "global",
    weights: Mapping[str, float] | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    baseline_windows: int = DEFAULT_BASELINE_WINDOWS,
    min_samples: int = 2,
    hotness_min_samples: int = DEFAULT_MIN_SAMPLES,
    base_currency: str = "USD",
    min_delta: float = DEFAULT_MIN_HOTNESS_DELTA,
    recompute: bool = False,
    use_chatter: bool = True,
    chatter_archive: Any | None = None,
) -> list[dict[str, Any]]:
    """What moved between as_of - lookback_days and as_of, biggest move first.

    Both slices are computed point-in-time at their own cutoff, so the
    comparison is a valid backtest: the earlier slice cannot see anything
    the later one added.

    direction is 'heating' when hotness rose by at least min_delta,
    'cooling' when it fell by at least that much, and 'stable' otherwise.
    An entity absent from the earlier slice is 'new' and reports a null
    delta rather than a fabricated one; those rows sort last.

    min_samples is the floor for appearing at all (default 2): a single
    observation cannot be a mover, so it is excluded rather than reported
    with a trend word. hotness_min_samples is passed through to the scorer
    and only decides the low_sample flag. Every returned row still carries
    n and low_sample.

    limit=None returns every mover.
    """
    if lookback_days <= 0:
        raise ValueError("lookback_days must be positive")
    if min_samples < 1:
        raise ValueError("min_samples must be at least 1")
    options = {
        "window_days": window_days,
        "baseline_windows": baseline_windows,
        "min_samples": hotness_min_samples,
        "base_currency": base_currency,
        "use_chatter": use_chatter,
        "chatter_archive": chatter_archive,
    }
    current = _slice_rows(conn, as_of, grain, region, weights, options, recompute)
    if not current:
        return []
    then = as_of_timestamp(as_of) - timedelta(days=lookback_days)
    prior = {
        str(row["entity_key"]): float(row["hotness"])
        for row in _slice_rows(conn, then, grain, region, weights, options, recompute)
    }

    out: list[dict[str, Any]] = []
    for row in current:
        sample_count = int(row["sample_count"])
        if sample_count < min_samples:
            continue
        key = str(row["entity_key"])
        components = _components(row)
        hotness = float(row["hotness"])
        prior_hotness = prior.get(key)
        delta = None if prior_hotness is None else hotness - prior_hotness
        low_sample = bool(row["low_sample"])
        out.append(
            {
                "entity": row.get("entity_label") or key,
                "entity_key": key,
                "grain": grain,
                "region": region,
                "as_of_date": row["as_of_date"],
                "lookback_days": int(lookback_days),
                "n": sample_count,
                "median_ask": _median_ask(components),
                "hotness": round(hotness, 1),
                "prior_hotness": None
                if prior_hotness is None
                else round(prior_hotness, 1),
                "hotness_delta": None if delta is None else round(delta, 1),
                "direction": _direction(delta, low_sample, min_delta),
                "notable_change": "insufficient sample"
                if low_sample
                else _notable_change(components),
                "low_sample": low_sample,
                "weights_version": row["weights_version"],
            }
        )
    # Biggest absolute move first; 'new' rows have no delta and sort last.
    out.sort(
        key=lambda r: (
            0 if r["hotness_delta"] is None else 1,
            abs(r["hotness_delta"] or 0.0),
            r["hotness"],
        ),
        reverse=True,
    )
    return out if limit is None else out[: max(int(limit), 0)]
