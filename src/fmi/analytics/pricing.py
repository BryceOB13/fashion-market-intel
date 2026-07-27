"""Pricing-tier engine: premium versus value, and where it is shifting.

Implements the Metrics sheet price statistics at cohort grain ("cohort x
region x period") and the Product Model sheet data products that consume
them ("Market Microstructure Panel" for the level, "Market shift" and
"Archive resurgence" for the change). Three questions are answered:

- price_tiers: which cohorts can be marketed as premium and which as
  value, judged relative to comparable garments in the same category
  rather than in absolute dollars, so the top t-shirt cohort can be
  premium at a price a coat cohort would call cheap.
- tier_migration: which cohorts moved tier or moved their category price
  percentile between the prior window and the current window, with a
  direction and a magnitude. This is where the market is shifting.
- archive_premium: what an archive-era association is worth, as a ratio
  against non-archive comparables in the same category.

Two rules are hard and are enforced structurally, not by convention:

1. Point-in-time. Every price input is filtered to <= as_of in
   sql/listing_prices.sql. Nothing observed later can change an earlier
   answer, so a tier history is a valid backtest.
2. Fact separation. Asks and explicit sales never mix. Asks come from
   listing_snapshots.asking_price on the latest in-window snapshot when it
   says status = 'active'; sales come from sale_events.sold_price only. A
   'sold' status on a snapshot is not a sale and contributes no sold
   price, and listing_snapshots.sold_price is never read. Every output row
   carries the price_basis it was computed from.

Every ratio guards its denominator, every row reports sample_count, and a
row computed on fewer than min_samples observations is flagged low_sample
instead of being presented as a number worth acting on.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from fmi.analytics.clusters import (
    as_of_timestamp,
    cluster_key_for_row,
    fetch_rows,
    fold,
    load_sql,
    stable_group_id,
)

# Tier labels, cheapest first. The order is also the migration rank.
TIER_LABELS = ("value", "mid", "premium")
_TIER_RANK = {label: index for index, label in enumerate(TIER_LABELS)}

# The two price facts. Never combined inside one output row.
PRICE_BASES = ("sold", "ask")

# Smallest sample that is not flagged low_sample. Matches the metrics
# engine default (fmi.metrics.definitions.DEFAULT_PARAM_VALUES min_samples).
DEFAULT_MIN_SAMPLES = 3

PRICE_TIERS_DDL = """
CREATE TABLE IF NOT EXISTS price_tiers (
    as_of_at TIMESTAMPTZ NOT NULL,
    grain VARCHAR NOT NULL,
    price_basis VARCHAR NOT NULL,
    group_id UUID NOT NULL,
    group_label VARCHAR NOT NULL,
    category VARCHAR NOT NULL,
    window_start TIMESTAMPTZ,
    q_low DOUBLE,
    q_median DOUBLE,
    q_high DOUBLE,
    price_min DOUBLE,
    price_max DOUBLE,
    category_percentile DOUBLE,
    category_group_count BIGINT NOT NULL,
    tier VARCHAR NOT NULL,
    sample_count BIGINT NOT NULL,
    listing_count BIGINT NOT NULL,
    low_sample BOOLEAN NOT NULL,
    tier_edge_low DOUBLE NOT NULL,
    tier_edge_high DOUBLE NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (as_of_at, grain, price_basis, group_id)
);
"""


def _validate_tier_edges(tier_edges: Sequence[float]) -> tuple[float, float]:
    """Two increasing quantile edges strictly inside (0, 1)."""
    if len(tier_edges) != 2:
        raise ValueError("tier_edges must be exactly two quantiles")
    low, high = float(tier_edges[0]), float(tier_edges[1])
    if not 0.0 < low < high < 1.0:
        raise ValueError("tier_edges must satisfy 0 < low < high < 1")
    return low, high


def _validate_bases(price_basis: str | Iterable[str]) -> tuple[str, ...]:
    """Normalize the price_basis argument to a tuple of known bases."""
    bases = (price_basis,) if isinstance(price_basis, str) else tuple(price_basis)
    if not bases:
        raise ValueError("price_basis must name at least one basis")
    unknown = [b for b in bases if b not in PRICE_BASES]
    if unknown:
        raise ValueError(f"unknown price_basis {unknown!r}; use {list(PRICE_BASES)}")
    # Preserve caller order, drop duplicates.
    seen: list[str] = []
    for basis in bases:
        if basis not in seen:
            seen.append(basis)
    return tuple(seen)


def _validate_grain(grain: str) -> str:
    if grain not in ("cluster", "brand"):
        raise ValueError("grain must be 'cluster' or 'brand'")
    return grain


def quantile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolated quantile, matching DuckDB quantile_cont.

    sorted_values must be non-empty and ascending. The index is
    q * (n - 1), interpolated between neighbours, so a two-value cohort
    reports the arithmetic midpoint at q = 0.5.
    """
    if not sorted_values:
        raise ValueError("quantile of an empty sample is undefined")
    if not 0.0 <= q <= 1.0:
        raise ValueError("q must be within [0, 1]")
    count = len(sorted_values)
    if count == 1:
        return float(sorted_values[0])
    position = q * (count - 1)
    low_index = int(position)
    high_index = min(low_index + 1, count - 1)
    fraction = position - low_index
    low_value = float(sorted_values[low_index])
    high_value = float(sorted_values[high_index])
    return low_value + (high_value - low_value) * fraction


def _window_start(as_of_at: datetime, window_days: int | None) -> datetime | None:
    """Exclusive lower bound of a rolling window, or None for all history."""
    if window_days is None:
        return None
    if window_days <= 0:
        raise ValueError("window_days must be positive when given")
    return as_of_at - timedelta(days=window_days)


def _price_rows(
    conn: Any,
    as_of_at: datetime,
    window_start: datetime | None,
    price_basis: str,
    base_currency: str,
) -> list[dict[str, Any]]:
    """Point-in-time price observations for exactly one price basis."""
    return fetch_rows(
        conn,
        load_sql("listing_prices"),
        {
            "as_of": as_of_at.isoformat(),
            "window_start": None if window_start is None else window_start.isoformat(),
            "price_basis": price_basis,
            "base_currency": base_currency,
        },
    )


def _group_of(row: dict[str, Any], grain: str) -> tuple[str, str]:
    """(group_id, group_label) for one price observation at this grain.

    Cluster grain uses the deterministic cohort key, so group_id equals the
    matching item_clusters.cluster_id. Brand grain groups a brand within
    one category, because a tier is only meaningful against comparable
    garments and a brand can span categories.
    """
    if grain == "cluster":
        label = cluster_key_for_row(row)
        return stable_group_id(label), label
    label = fold(row.get("brand"))
    key = f"brand={label}|category={fold(row.get('category'))}"
    return stable_group_id(key), label


def _bucket_prices(
    rows: Iterable[dict[str, Any]], grain: str
) -> dict[str, dict[str, Any]]:
    """Collect prices per group. Rows without a category are skipped.

    A listing with no category has no comparable set, so calling it
    premium or value would be unfounded. Such rows are excluded from
    tiering rather than pooled into a meaningless bucket.
    """
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        category = row.get("category")
        price = row.get("price")
        if category is None or price is None:
            continue
        group_id, label = _group_of(row, grain)
        bucket = buckets.setdefault(
            group_id,
            {
                "group_id": group_id,
                "group_label": label,
                "category": category,
                "prices": [],
                "listings": set(),
            },
        )
        bucket["prices"].append(float(price))
        bucket["listings"].add((row["source"], row["listing_id"]))
    return buckets


def _category_percentiles(
    buckets: dict[str, dict[str, Any]],
) -> dict[str, tuple[float | None, int]]:
    """Per group: where its median sits among its category's medians.

    Uses the SQL percent_rank convention, (rank - 1) / (n - 1) with tied
    medians sharing the lowest rank, so the cheapest cohort in a category
    is 0.0 and the dearest is 1.0. A category holding a single cohort has
    no comparables: its percentile is None and the caller labels it mid
    rather than inventing a standing.
    """
    by_category: dict[str, list[tuple[str, float]]] = {}
    for group_id, bucket in buckets.items():
        by_category.setdefault(bucket["category"], []).append(
            (group_id, bucket["median"])
        )
    out: dict[str, tuple[float | None, int]] = {}
    for category, entries in by_category.items():
        count = len(entries)
        medians = [median for _, median in entries]
        for group_id, median in entries:
            if count < 2:
                out[group_id] = (None, count)
                continue
            lower = sum(1 for other in medians if other < median)
            out[group_id] = (lower / (count - 1), count)
    return out


def _tier_for(percentile: float | None, edges: tuple[float, float]) -> str:
    """Tier label from a category percentile.

    percentile None means the category has a single cohort, so there is
    nothing to be premium or value against: the cohort is reported mid.
    """
    if percentile is None:
        return "mid"
    if percentile < edges[0]:
        return "value"
    if percentile < edges[1]:
        return "mid"
    return "premium"


def _group_stats(
    conn: Any,
    as_of_at: datetime,
    window_start: datetime | None,
    price_basis: str,
    grain: str,
    edges: tuple[float, float],
    base_currency: str,
    min_samples: int,
) -> list[dict[str, Any]]:
    """Per-group price profile and category-relative tier for one basis.

    Shared by price_tiers and tier_migration so a tier means exactly the
    same thing in both. Groups with no admissible price observation do not
    appear at all; groups with a thin sample appear with low_sample set.
    """
    rows = _price_rows(conn, as_of_at, window_start, price_basis, base_currency)
    buckets = _bucket_prices(rows, grain)
    for bucket in buckets.values():
        prices = sorted(bucket["prices"])
        bucket["prices"] = prices
        bucket["median"] = quantile(prices, 0.5)
    percentiles = _category_percentiles(buckets)

    stats: list[dict[str, Any]] = []
    for group_id in sorted(buckets):
        bucket = buckets[group_id]
        prices = bucket["prices"]
        percentile, group_count = percentiles[group_id]
        sample_count = len(prices)
        stats.append(
            {
                "grain": grain,
                "price_basis": price_basis,
                "group_id": group_id,
                "group_label": bucket["group_label"],
                "category": bucket["category"],
                "as_of_at": as_of_at,
                "window_start": window_start,
                "q_low": quantile(prices, edges[0]),
                "q_median": bucket["median"],
                "q_high": quantile(prices, edges[1]),
                "price_min": prices[0],
                "price_max": prices[-1],
                "category_percentile": percentile,
                "category_group_count": group_count,
                "tier": _tier_for(percentile, edges),
                "sample_count": sample_count,
                "listing_count": len(bucket["listings"]),
                "low_sample": sample_count < min_samples,
                "tier_edge_low": edges[0],
                "tier_edge_high": edges[1],
            }
        )
    stats.sort(key=lambda s: (s["category"], -s["q_median"], s["group_label"]))
    return stats


def price_tiers(
    conn: Any,
    as_of: Any,
    tier_edges: Sequence[float] = (0.33, 0.66),
    grain: str = "cluster",
    *,
    price_basis: str | Iterable[str] = PRICE_BASES,
    base_currency: str = "USD",
    min_samples: int = DEFAULT_MIN_SAMPLES,
    window_days: int | None = None,
) -> list[dict[str, Any]]:
    """Materialize price_tiers and return the rows written.

    One row per group (cohort at grain='cluster', brand within category at
    grain='brand') per price basis, carrying the group's own price
    quantiles at tier_edges plus its median, and a tier label of 'value',
    'mid' or 'premium' taken from where that median sits in the
    distribution of medians for the same category. Premium is therefore
    relative to comparable garments: the dearest cohort of a cheap
    category is premium within it, and a dear category's cheapest cohort
    is value within that category.

    Asks and sales are never mixed: rows are emitted per price_basis, and
    tiers are ranked within (category, price_basis).

    window_days=None uses every price observation at or before as_of; give
    it to restrict the profile to a rolling window. sample_count is on
    every row and low_sample marks rows below min_samples.

    Re-running replaces the (as_of, grain, price_basis) slice.
    """
    edges = _validate_tier_edges(tier_edges)
    bases = _validate_bases(price_basis)
    grain = _validate_grain(grain)
    if min_samples < 1:
        raise ValueError("min_samples must be at least 1")
    as_of_at = as_of_timestamp(as_of)
    window_start = _window_start(as_of_at, window_days)
    computed_at = datetime.now(timezone.utc)

    conn.execute(PRICE_TIERS_DDL)
    columns = (
        "as_of_at",
        "grain",
        "price_basis",
        "group_id",
        "group_label",
        "category",
        "window_start",
        "q_low",
        "q_median",
        "q_high",
        "price_min",
        "price_max",
        "category_percentile",
        "category_group_count",
        "tier",
        "sample_count",
        "listing_count",
        "low_sample",
        "tier_edge_low",
        "tier_edge_high",
        "computed_at",
    )
    insert = (
        f"INSERT INTO price_tiers ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})"
    )

    written: list[dict[str, Any]] = []
    for basis in bases:
        stats = _group_stats(
            conn,
            as_of_at,
            window_start,
            basis,
            grain,
            edges,
            base_currency,
            min_samples,
        )
        conn.execute(
            "DELETE FROM price_tiers WHERE as_of_at = ? AND grain = ? "
            "AND price_basis = ?",
            [as_of_at, grain, basis],
        )
        # Batched via executemany: per-row execute is a network round
        # trip against Postgres, and the adapter pipelines the batch.
        batch: list[list[Any]] = []
        for stat in stats:
            row = dict(stat)
            row["computed_at"] = computed_at
            batch.append([row[column] for column in columns])
            written.append(row)
        if batch:
            conn.executemany(insert, batch)
    return written


def _pct_change(current: float, prior: float) -> float | None:
    """Guarded relative change; None when the base is not positive."""
    if prior is None or prior <= 0:
        return None
    return (current - prior) / prior


def tier_migration(
    conn: Any,
    as_of: Any,
    lookback_days: int = 90,
    *,
    grain: str = "cluster",
    price_basis: str = "sold",
    tier_edges: Sequence[float] = (0.33, 0.66),
    base_currency: str = "USD",
    min_samples: int = DEFAULT_MIN_SAMPLES,
    percentile_threshold: float = 0.10,
    min_pct_change: float = 0.05,
) -> list[dict[str, Any]]:
    """Groups whose tier or category price percentile moved between windows.

    The current window is (as_of - lookback_days, as_of] and the prior
    window is (as_of - 2 * lookback_days, as_of - lookback_days]. Both
    windows are computed independently with the same tier rules, so a
    percentile is always a standing among the comparables that actually
    traded in that window.

    direction is decided in this documented precedence:
      1. tier changed, so the cohort crossed a marketing boundary;
      2. otherwise the category percentile moved by at least
         percentile_threshold, so the cohort moved against comparables;
      3. otherwise the cohort's own median moved by at least
         min_pct_change;
      4. otherwise 'stable'.
    magnitude reports the size of whichever signal decided it and
    magnitude_basis names which one, because the three are not in the same
    units. median_pct_change guards its denominator and is None when the
    prior median is not positive.

    Only groups with at least one admissible observation in both windows
    are returned; a cohort with nothing to compare against has not
    migrated, it has simply appeared. Both windows' sample counts are on
    every row and low_sample is set when either side is thin.

    Point-in-time: both windows end at or before as_of, so no later
    observation can alter a historical migration call.
    """
    edges = _validate_tier_edges(tier_edges)
    grain = _validate_grain(grain)
    bases = _validate_bases(price_basis)
    if len(bases) != 1:
        raise ValueError("tier_migration compares one price basis at a time")
    basis = bases[0]
    if lookback_days <= 0:
        raise ValueError("lookback_days must be positive")
    if percentile_threshold < 0 or min_pct_change < 0:
        raise ValueError("thresholds must not be negative")

    as_of_at = as_of_timestamp(as_of)
    current_start = as_of_at - timedelta(days=lookback_days)
    prior_start = as_of_at - timedelta(days=2 * lookback_days)

    current = {
        stat["group_id"]: stat
        for stat in _group_stats(
            conn, as_of_at, current_start, basis, grain, edges, base_currency, min_samples
        )
    }
    prior = {
        stat["group_id"]: stat
        for stat in _group_stats(
            conn,
            current_start,
            prior_start,
            basis,
            grain,
            edges,
            base_currency,
            min_samples,
        )
    }

    rows: list[dict[str, Any]] = []
    for group_id in sorted(set(current) & set(prior)):
        now, before = current[group_id], prior[group_id]
        tier_delta = _TIER_RANK[now["tier"]] - _TIER_RANK[before["tier"]]
        now_pct = now["category_percentile"]
        before_pct = before["category_percentile"]
        percentile_delta = (
            None if now_pct is None or before_pct is None else now_pct - before_pct
        )
        median_pct_change = _pct_change(now["q_median"], before["q_median"])

        if tier_delta != 0:
            direction = "upmarket" if tier_delta > 0 else "downmarket"
            magnitude: float = abs(float(tier_delta))
            magnitude_basis = "tier"
        elif (
            percentile_delta is not None
            and abs(percentile_delta) >= percentile_threshold
        ):
            direction = "upmarket" if percentile_delta > 0 else "downmarket"
            magnitude = abs(percentile_delta)
            magnitude_basis = "percentile"
        elif (
            median_pct_change is not None
            and abs(median_pct_change) >= min_pct_change
        ):
            direction = "upmarket" if median_pct_change > 0 else "downmarket"
            magnitude = abs(median_pct_change)
            magnitude_basis = "median_pct_change"
        else:
            direction = "stable"
            magnitude = 0.0
            magnitude_basis = "none"

        rows.append(
            {
                "grain": grain,
                "price_basis": basis,
                "group_id": group_id,
                "group_label": now["group_label"],
                "category": now["category"],
                "as_of_at": as_of_at,
                "lookback_days": lookback_days,
                "prior_window_start": prior_start,
                "prior_window_end": current_start,
                "current_window_start": current_start,
                "current_window_end": as_of_at,
                "prior_median": before["q_median"],
                "current_median": now["q_median"],
                "median_delta": now["q_median"] - before["q_median"],
                "median_pct_change": median_pct_change,
                "prior_percentile": before_pct,
                "current_percentile": now_pct,
                "percentile_delta": percentile_delta,
                "prior_tier": before["tier"],
                "current_tier": now["tier"],
                "tier_delta": tier_delta,
                "direction": direction,
                "magnitude": magnitude,
                "magnitude_basis": magnitude_basis,
                "prior_sample_count": before["sample_count"],
                "current_sample_count": now["sample_count"],
                "low_sample": bool(before["low_sample"] or now["low_sample"]),
            }
        )
    rows.sort(key=lambda r: (-r["magnitude"], r["category"], r["group_label"]))
    return rows


def archive_premium(
    conn: Any,
    as_of: Any,
    archive_before_year: int = 2010,
    *,
    price_basis: str | Iterable[str] = PRICE_BASES,
    base_currency: str = "USD",
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_confidence: float = 0.0,
    window_days: int | None = None,
) -> list[dict[str, Any]]:
    """What an archive-era association is worth, per category.

    A listing carries an archive-era association when it is linked to a
    collection entity whose collections.year is before
    archive_before_year (sql/archive_flags.sql, which reuses the
    Collection attribution admission rules). Everything else in the
    category, including listings with no collection link at all, is the
    non-archive comparable set.

    One row per (category, price_basis) for every category holding at
    least one archive-era price observation, reporting both medians, both
    sample counts, both distinct listing counts, both distinct cohort
    counts and the premium as a ratio (archive median / non-archive
    median). The ratio guards its denominator and is None when there is no
    positive non-archive median, which includes an all-archive category
    where no comparison is possible. low_sample is set when either side
    has fewer than min_samples observations, so a two-sale category is
    never presented as a clean multiple.

    Point-in-time: prices are filtered to <= as_of and a non-exact link is
    admitted only when its evidence is available by as_of.
    """
    bases = _validate_bases(price_basis)
    if min_samples < 1:
        raise ValueError("min_samples must be at least 1")
    as_of_at = as_of_timestamp(as_of)
    window_start = _window_start(as_of_at, window_days)

    flags = fetch_rows(
        conn,
        load_sql("archive_flags"),
        {
            "as_of": as_of_at.isoformat(),
            "archive_before_year": int(archive_before_year),
            "min_confidence": float(min_confidence),
        },
    )
    archive_years = {
        row["listing_key"]: row["earliest_collection_year"] for row in flags
    }

    out: list[dict[str, Any]] = []
    for basis in bases:
        rows = _price_rows(conn, as_of_at, window_start, basis, base_currency)
        buckets: dict[tuple[str, bool], dict[str, Any]] = {}
        for row in rows:
            category = row.get("category")
            price = row.get("price")
            if category is None or price is None:
                continue
            listing_key = f"{row['source']}:{row['listing_id']}"
            is_archive = listing_key in archive_years
            bucket = buckets.setdefault(
                (category, is_archive),
                {"prices": [], "listings": set(), "clusters": set(), "years": []},
            )
            bucket["prices"].append(float(price))
            bucket["listings"].add(listing_key)
            bucket["clusters"].add(cluster_key_for_row(row))
            if is_archive and archive_years[listing_key] is not None:
                bucket["years"].append(int(archive_years[listing_key]))

        categories = sorted(
            {category for (category, is_archive) in buckets if is_archive}
        )
        for category in categories:
            archive = buckets.get((category, True))
            comparable = buckets.get(
                (category, False),
                {"prices": [], "listings": set(), "clusters": set(), "years": []},
            )
            archive_prices = sorted(archive["prices"])
            comparable_prices = sorted(comparable["prices"])
            archive_median = quantile(archive_prices, 0.5) if archive_prices else None
            comparable_median = (
                quantile(comparable_prices, 0.5) if comparable_prices else None
            )
            ratio = None
            if (
                archive_median is not None
                and comparable_median is not None
                and comparable_median > 0
            ):
                ratio = archive_median / comparable_median
            out.append(
                {
                    "category": category,
                    "price_basis": basis,
                    "as_of_at": as_of_at,
                    "window_start": window_start,
                    "archive_before_year": int(archive_before_year),
                    "archive_earliest_year": min(archive["years"])
                    if archive["years"]
                    else None,
                    "archive_median": archive_median,
                    "archive_sample_count": len(archive_prices),
                    "archive_listing_count": len(archive["listings"]),
                    "archive_cluster_count": len(archive["clusters"]),
                    "non_archive_median": comparable_median,
                    "non_archive_sample_count": len(comparable_prices),
                    "non_archive_listing_count": len(comparable["listings"]),
                    "non_archive_cluster_count": len(comparable["clusters"]),
                    "archive_premium_ratio": ratio,
                    "archive_premium_pct": None if ratio is None else (ratio - 1.0) * 100.0,
                    "low_sample": len(archive_prices) < min_samples
                    or len(comparable_prices) < min_samples,
                }
            )
    out.sort(key=lambda r: (r["price_basis"], r["category"]))
    return out
