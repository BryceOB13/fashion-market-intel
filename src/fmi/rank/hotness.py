"""Hotness ranking: the hottest entities first, as of a date.

This is the answer to "what is hot right now" at three grains: a brand, a
price cohort (fmi.analytics.clusters) or a category. It composes with the
existing engines rather than restating them: the window grid follows the
Metrics sheet rule for acceleration metrics ("Use equal-length trailing
windows", fmi.metrics.definitions REGISTRY entries Volume acceleration and
Price acceleration), the standardize-against-your-own-trailing-baseline
shape follows the Term momentum definition, cohort keys come from
fmi.analytics.clusters, and the price tier a rollup shows comes from
fmi.analytics.pricing. Nothing here recomputes a tier or a metric.

Six components, each standardized against that entity's own trailing
baseline so a big brand and a small one are comparable:

  new_listing_velocity        listings FIRST observed in the recent window
                              against the prior window (a supply-side
                              demand proxy: sellers moving toward the name)
  price_momentum              change in median ASK
  discount_pressure_inverted  change in median discount depth, NEGATED
  supply_change               change in the hub listing-count census
  engagement_velocity         change in the flow of likes and comments
  chatter_momentum            change in local Reddit archive mentions

Three rules are structural, not conventional:

1. Point-in-time. Every window ends at or before as_of and every window is
   exactly window_days long, so the recent and prior windows can never be
   unequal in length. An observation planted after as_of changes no score;
   the first-seen aggregate is a minimum over observations at or before
   as_of, which later rows cannot lower.
2. Fact separation. Only ask, supply and engagement facts are read.
   asking_price is admitted only from a window's newest snapshot when that
   snapshot says status = 'active', exactly as
   analytics/sql/listing_prices.sql admits an ask. No sale is derived from
   an ask, a status label or a delisting, and hotness never claims a
   transaction.
3. Neutral degradation. A component whose inputs are missing contributes
   exactly zero, which is the neutral value on the standardized scale. It
   never drops the entity and never poisons the score with a null. Every
   entity therefore gets a score, and components_json records which
   components were actually available.

Sign of the discount component (the one non-obvious choice, stated
explicitly because a reader will want to check it): discount depth is
(original_price - asking_price) / original_price on active snapshots.
DEEPENING discounts are a COOLING signal, so the standardized change in
median depth is NEGATED before it enters the score. Sellers cutting
against list price are chasing a bid that is not there; sellers holding or
raising against list price are not. This is also what keeps the supply
component honest in the other direction: the workbook interprets Active
supply as "Supply/interest" (spec/metrics.json), so a rising listing count
is read as sellers moving toward the cohort and contributes positively,
and the glut reading of the same rise is what the discount component turns
negative.

Scores are on a 0..100 scale where 50.0 is neutral: hotness =
50 * (1 + weighted mean of the component values), each component value
bounded in (-1, 1) by a tanh squash so no single component can dominate.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from importlib import resources
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from fmi.analytics.clusters import (
    as_of_timestamp,
    cluster_key_for_row,
    fetch_rows,
    fold,
)
from fmi.analytics.pricing import DEFAULT_MIN_SAMPLES, quantile

__all__ = [
    "COMPONENT_NAMES",
    "DEFAULT_BASELINE_WINDOWS",
    "DEFAULT_WEIGHTS",
    "DEFAULT_WINDOW_DAYS",
    "GRAINS",
    "HOTNESS_DAILY_DDL",
    "HUB_SUPPLY_CENSUS_DDL",
    "NEUTRAL_HOTNESS",
    "WEIGHTS_VERSION",
    "duplicate_exclusions",
    "hotness_score",
    "load_sql",
    "resolve_weights",
]

# Grains a caller may rank at. 'cluster' is the deterministic price cohort
# from fmi.analytics.clusters, so a cluster entity_key IS a cluster_key and
# joins straight to item_clusters.cluster_key and price_tiers.group_label.
GRAINS = ("brand", "cluster", "category")

COMPONENT_NAMES = (
    "new_listing_velocity",
    "price_momentum",
    "discount_pressure_inverted",
    "supply_change",
    "engagement_velocity",
    "chatter_momentum",
)

# Default component weights. New listings and asks lead because they are
# the two components with the widest, most reliable coverage on the sources
# this project can actually reach; chatter and hub census are thinner and
# are weighted accordingly. Any change here must change WEIGHTS_VERSION,
# because a stored hotness row is only interpretable against its weights.
DEFAULT_WEIGHTS: dict[str, float] = {
    "new_listing_velocity": 0.25,
    "price_momentum": 0.25,
    "discount_pressure_inverted": 0.15,
    "supply_change": 0.10,
    "engagement_velocity": 0.15,
    "chatter_momentum": 0.10,
}
WEIGHTS_VERSION = "hotness_v1"

# Recent window length. Shorter than the metrics engine default of 30 days
# because hotness answers "right now"; the prior window and every baseline
# window are the same length, always.
DEFAULT_WINDOW_DAYS = 14
# Trailing windows kept beyond the recent and prior pair, used only to
# standardize each component against the entity's own history.
DEFAULT_BASELINE_WINDOWS = 4

# Neutral point and half-span of the reported scale.
NEUTRAL_HOTNESS = 50.0
_HOTNESS_HALF_SPAN = 50.0

# Fallback dispersion per component, used when an entity has too little
# trailing history to estimate its own. Chosen as "a change of this size is
# one unit of surprise": log-ratio components are scaled on 0.5 (about a
# 65 percent move), ratio components on 0.10 (a 10 percent move).
_DEFAULT_SCALES: dict[str, float] = {
    "new_listing_velocity": 0.5,
    "price_momentum": 0.10,
    "discount_pressure_inverted": 0.05,
    "supply_change": 0.10,
    "engagement_velocity": 0.5,
    "chatter_momentum": 0.5,
}

# Floor on an estimated dispersion, as a fraction of the component's
# default scale. See _robust_scale.
_MIN_SCALE_FRACTION = 0.25

# Smallest usable entity term for a chatter text match. Two-character
# tokens match far too much text to be evidence of anything.
_MIN_TERM_LENGTH = 3

HOTNESS_DAILY_DDL = """
CREATE TABLE IF NOT EXISTS hotness_daily (
    entity_key VARCHAR NOT NULL,
    grain VARCHAR NOT NULL,
    region VARCHAR NOT NULL,
    as_of_date DATE NOT NULL,
    hotness DOUBLE NOT NULL,
    components_json JSON NOT NULL,
    sample_count BIGINT NOT NULL,
    low_sample BOOLEAN NOT NULL,
    weights_version VARCHAR NOT NULL,
    entity_label VARCHAR,
    as_of_at TIMESTAMPTZ NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (as_of_date, grain, region, entity_key)
);
"""

# Optional supply-census table read by the supply component. Shaped after
# what one hub page load actually yields (see docs/CADENCE.md and
# fmi.capture.adapters.grailed_grid: listings_count plus the verbatim
# source string). fmi.rank never creates or writes it; the capture side
# owns it, and the component degrades when it is absent.
HUB_SUPPLY_CENSUS_DDL = """
CREATE TABLE IF NOT EXISTS hub_supply_census (
    source VARCHAR NOT NULL,
    hub_url VARCHAR NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    brand VARCHAR,
    category VARCHAR,
    listings_count BIGINT,
    listings_count_raw VARCHAR,
    capture_id UUID,
    PRIMARY KEY (source, hub_url, observed_at)
);
"""

_HUB_CENSUS_TABLE = "hub_supply_census"
_HUB_CENSUS_REQUIRED_COLUMNS = frozenset(
    {"source", "hub_url", "observed_at", "brand", "category", "listings_count"}
)

_DUPLICATES_TABLE = "listing_duplicates"
# Shapes fmi.dedup may publish listing_duplicates in, most explicit first.
# The first shape whose columns are all present decides which rows name a
# NON-CANONICAL listing, and those listings are excluded from every
# counting component. An unrecognized shape is reported as unavailable and
# excludes nothing, because guessing which side of a duplicate pair to drop
# would silently change every count.
_DUPLICATE_SHAPES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("source", "listing_id", "is_canonical"), "is_canonical IS NOT TRUE"),
    (
        ("source", "listing_id", "canonical_listing_id"),
        "canonical_listing_id IS NOT NULL AND canonical_listing_id <> listing_id",
    ),
    (
        ("source", "listing_id", "duplicate_of_listing_id"),
        "duplicate_of_listing_id IS NOT NULL AND duplicate_of_listing_id <> listing_id",
    ),
    (
        ("source", "listing_id", "duplicate_of"),
        "duplicate_of IS NOT NULL AND duplicate_of <> listing_id",
    ),
)


def load_sql(name: str) -> str:
    """Read one SQL template from the packaged rank sql/ directory.

    Templates use named parameters in the style of fmi/metrics/sql; every
    template takes $as_of.
    """
    try:
        candidate = resources.files(__package__) / "sql" / f"{name}.sql"
        return candidate.read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, TypeError):
        return (Path(__file__).parent / "sql" / f"{name}.sql").read_text(
            encoding="utf-8"
        )


# --------------------------------------------------------------------------
# Small numeric helpers. Every one guards its denominator.
# --------------------------------------------------------------------------


def _median(values: Sequence[float]) -> float | None:
    """Median of a sample, or None when the sample is empty.

    Delegates to fmi.analytics.pricing.quantile so a median means exactly
    the same thing here as in the pricing engine.
    """
    if not values:
        return None
    return quantile(sorted(float(v) for v in values), 0.5)


def _log_ratio(current: float | None, prior: float | None) -> float | None:
    """ln(1 + current) - ln(1 + prior) for non-negative counts.

    The log1p form is the workbook's own growth transform (Volume
    acceleration) and is defined when either side is zero, which is the
    normal case for a cohort that had no listings in one window. Returns
    None when either side is missing.
    """
    if current is None or prior is None:
        return None
    return math.log1p(max(float(current), 0.0)) - math.log1p(max(float(prior), 0.0))


def _pct_change(current: float | None, prior: float | None) -> float | None:
    """Relative change, or None when the base is missing or not positive."""
    if current is None or prior is None:
        return None
    prior = float(prior)
    if prior <= 0:
        return None
    return (float(current) - prior) / prior


def _difference(current: float | None, prior: float | None) -> float | None:
    """Plain difference, or None when either side is missing."""
    if current is None or prior is None:
        return None
    return float(current) - float(prior)


def _robust_scale(baseline: Sequence[float], default_scale: float) -> tuple[float, str]:
    """Dispersion of an entity's own trailing baseline, and how it was got.

    Median absolute deviation scaled to a standard deviation (x 1.4826) is
    preferred: a hotness baseline is short and a single burst would inflate
    a standard deviation and mute every later real move. A degenerate MAD
    (a baseline of identical values, which a quiet entity genuinely has)
    falls back to the sample standard deviation, then to the component's
    documented default scale.

    The result is floored at _MIN_SCALE_FRACTION of the component's default
    scale. Two reasons: the scale is a divisor and must never approach zero,
    and a baseline of near-identical values usually means the entity was
    barely captured in those windows rather than that its true dispersion is
    a thousandth of a percent. Without the floor a trivial move against an
    unnaturally flat baseline would saturate the component.
    """
    floor = float(default_scale) * _MIN_SCALE_FRACTION
    values = [float(v) for v in baseline]
    if len(values) >= 2:
        center = _median(values) or 0.0
        mad = _median([abs(v - center) for v in values])
        if mad and mad > 1e-12:
            return max(mad * 1.4826, floor), "mad"
        mean = sum(values) / len(values)
        variance = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
        if variance > 1e-24:
            return max(math.sqrt(variance), floor), "stddev"
    return float(default_scale), "default"


def _neutral_component(name: str, weight: float, note: str, **extra: Any) -> dict[str, Any]:
    """A component that contributes nothing because its inputs are absent."""
    component: dict[str, Any] = {
        "value": 0.0,
        "raw": None,
        "center": None,
        "scale": None,
        "scale_basis": "none",
        "weight": float(weight),
        "available": False,
        "note": note,
    }
    component.update(extra)
    return component


def _standardized_component(
    name: str,
    weight: float,
    raw: float | None,
    baseline: Sequence[float],
    *,
    invert: bool = False,
    note: str = "",
    **extra: Any,
) -> dict[str, Any]:
    """Standardize one raw signal against the entity's own trailing baseline.

    z = (raw - median(baseline)) / robust_scale(baseline), then squashed
    with tanh(z / 2) into (-1, 1) so one component can never dominate the
    composite. invert=True negates the result and is used by exactly one
    component, discount pressure, for the reason documented in the module
    docstring.

    raw None means the component's inputs are missing: the contribution is
    exactly 0.0, the neutral value, and available is False.
    """
    if raw is None:
        return _neutral_component(name, weight, note or "no admissible input", **extra)
    usable = [float(v) for v in baseline]
    scale, scale_basis = _robust_scale(usable, _DEFAULT_SCALES[name])
    center = _median(usable) if len(usable) >= 2 else 0.0
    z = (float(raw) - float(center or 0.0)) / scale
    value = math.tanh(z / 2.0)
    if invert:
        # Normalize the negation of an exact zero so a flat entity reports
        # 0.0 rather than -0.0.
        value = 0.0 if value == 0.0 else -value
    component: dict[str, Any] = {
        "value": value,
        "raw": float(raw),
        "center": float(center or 0.0),
        "scale": scale,
        "scale_basis": scale_basis,
        "baseline_n": len(usable),
        "weight": float(weight),
        "available": True,
        "note": note,
    }
    component.update(extra)
    return component


def _pair_signals(
    series: Sequence[float | None],
    transform: Any,
) -> tuple[float | None, list[float]]:
    """(recent signal, trailing baseline) over consecutive equal windows.

    series[k] is the value for window k, window 0 being the recent window.
    The recent signal is transform(series[0], series[1]); the baseline is
    the same transform over every older consecutive pair, which is the
    entity's own history of the identical quantity measured over windows of
    identical length. Pairs where either side is missing are dropped, never
    filled with a guess.
    """
    raw = transform(series[0], series[1]) if len(series) >= 2 else None
    baseline: list[float] = []
    for index in range(1, len(series) - 1):
        signal = transform(series[index], series[index + 1])
        if signal is not None:
            baseline.append(signal)
    return raw, baseline


# --------------------------------------------------------------------------
# Schema probing: optional tables degrade, they never raise.
# --------------------------------------------------------------------------


def _relation_columns(conn: Any, name: str) -> set[str]:
    """Column names of a table or view, empty when it does not exist."""
    try:
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = ?",
            [name],
        ).fetchall()
    except Exception:  # pragma: no cover - defensive, any backend error
        return set()
    return {str(row[0]) for row in rows}


def duplicate_exclusions(conn: Any) -> tuple[set[tuple[str, str]], str]:
    """(source, listing_id) pairs to exclude, plus the basis for excluding.

    Duplicate listings inflate every count: the same garment cross-posted
    or re-listed would otherwise read as new supply and as extra
    engagement. When fmi.dedup has published listing_duplicates, the
    non-canonical member of each duplicate group is dropped from every
    counting component and from sample_count.

    The table is optional and its shape is probed, not assumed: the first
    recognized shape in _DUPLICATE_SHAPES decides which rows name a
    non-canonical listing. Basis is 'absent' when there is no such table,
    'unrecognized' when it exists in a shape this reader cannot interpret
    (nothing is excluded, and the row says so rather than guessing), or the
    name of the column that identified the duplicate side.
    """
    columns = _relation_columns(conn, _DUPLICATES_TABLE)
    if not columns:
        return set(), "absent"
    for required, predicate in _DUPLICATE_SHAPES:
        if not set(required) <= columns:
            continue
        sql = (
            f"SELECT DISTINCT source, listing_id FROM {_DUPLICATES_TABLE} "
            f"WHERE {predicate}"
        )
        try:
            rows = conn.execute(sql).fetchall()
        except Exception:  # pragma: no cover - defensive
            return set(), "unrecognized"
        return {(str(r[0]), str(r[1])) for r in rows}, required[-1]
    return set(), "unrecognized"


def _census_available(conn: Any) -> bool:
    """True when a readable hub listing-count census is present."""
    columns = _relation_columns(conn, _HUB_CENSUS_TABLE)
    return bool(columns) and _HUB_CENSUS_REQUIRED_COLUMNS <= columns


# --------------------------------------------------------------------------
# Weights.
# --------------------------------------------------------------------------


def resolve_weights(weights: Mapping[str, float] | None) -> tuple[dict[str, float], str]:
    """Effective component weights and the version label to store with them.

    None means DEFAULT_WEIGHTS. A partial mapping overrides those
    components and leaves the rest at their defaults. Unknown component
    names raise rather than being ignored, because a silently dropped
    weight would produce a score nobody could reproduce. Negative weights
    and an all-zero weight set raise.

    A non-default weight set gets the version label
    'custom_<12 hex of sha256 of the sorted weights>', so two rows scored
    with different weights can never be compared by accident.
    """
    effective = dict(DEFAULT_WEIGHTS)
    if weights:
        unknown = sorted(set(weights) - set(COMPONENT_NAMES))
        if unknown:
            raise ValueError(
                f"unknown hotness component(s) {unknown!r}; "
                f"use {list(COMPONENT_NAMES)}"
            )
        for name, weight in weights.items():
            effective[name] = float(weight)
    if any(w < 0 for w in effective.values()):
        raise ValueError("component weights must not be negative")
    if sum(effective.values()) <= 0:
        raise ValueError("component weights must not sum to zero")
    if effective == DEFAULT_WEIGHTS:
        return effective, WEIGHTS_VERSION
    payload = json.dumps(
        {name: effective[name] for name in sorted(effective)}, sort_keys=True
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    return effective, f"custom_{digest}"


# --------------------------------------------------------------------------
# Entity accumulation.
# --------------------------------------------------------------------------


@dataclass
class _Entity:
    """Per-entity accumulator over the equal-length window grid."""

    key: str
    labels: Counter = field(default_factory=Counter)
    listings: set[tuple[str, str]] = field(default_factory=set)
    brand_category: set[tuple[str, str]] = field(default_factory=set)
    terms: set[str] = field(default_factory=set)
    new_counts: list[int] = field(default_factory=list)
    active_counts: list[int] = field(default_factory=list)
    asks: list[list[float]] = field(default_factory=list)
    discounts: list[list[float]] = field(default_factory=list)
    engagement: list[dict[tuple[str, str], float]] = field(default_factory=list)
    sample_listings: set[tuple[str, str]] = field(default_factory=set)

    @property
    def label(self) -> str:
        """Most frequent source spelling, ties broken lexicographically.

        The key is folded and lossy; the label is what a human reads, so it
        keeps the source's own spelling rather than a normalized one.
        """
        if not self.labels:
            return self.key
        top = max(self.labels.values())
        return sorted(name for name, count in self.labels.items() if count == top)[0]


def _entity_identity(row: Mapping[str, Any], grain: str) -> tuple[str, str] | None:
    """(entity_key, display label) for one row, or None when unkeyable.

    A row whose grain attribute is missing is skipped rather than pooled
    into an "unknown" entity: "the unknown brand is hot" is not an answer,
    and folding a missing attribute into a bucket would invent one.
    """
    if grain in ("brand", "category"):
        raw = (
            (row.get("brand") or row.get("brand_raw"))
            if grain == "brand"
            else row.get("category")
        )
        text = str(raw).strip() if raw is not None else ""
        if not text:
            return None
        key = fold(text)
        if key == "*":
            return None
        return key, text
    if grain == "cluster":
        if not (row.get("brand") or row.get("category")):
            return None
        key = cluster_key_for_row(row)
        return key, key
    raise ValueError(f"grain must be one of {list(GRAINS)}")


def _entity_terms(row: Mapping[str, Any], grain: str, label: str) -> set[str]:
    """Text terms that count as a mention of this entity in chatter.

    Brand and category grains use the source spelling. A cohort's term is
    its brand, because a cohort key ("brand=x|category=y|...") is never
    written in prose.
    """
    candidates: list[str] = []
    if grain in ("brand", "category"):
        candidates.append(label)
    else:
        brand = row.get("brand") or row.get("brand_raw")
        if brand:
            candidates.append(str(brand))
    terms = set()
    for candidate in candidates:
        text = " ".join(str(candidate).split()).strip().casefold()
        if len(text) >= _MIN_TERM_LENGTH:
            terms.add(text)
    return terms


def _bucket_bounds(
    as_of_at: datetime, window_days: int, window_count: int
) -> list[tuple[datetime, datetime]]:
    """(start, end] bounds per window, index 0 being the recent window.

    Every bound is derived by subtracting whole multiples of the same
    window length from as_of, so the windows are equal length by
    construction and all of them end at or before as_of.
    """
    width = timedelta(days=window_days)
    return [
        (as_of_at - width * (index + 1), as_of_at - width * index)
        for index in range(window_count)
    ]


def _accumulate(
    conn: Any,
    as_of_at: datetime,
    grain: str,
    region: str,
    window_days: int,
    window_count: int,
    base_currency: str,
    excluded: set[tuple[str, str]],
) -> dict[str, _Entity]:
    """Build one accumulator per entity from the two listing templates."""
    # DuckDB rejects named parameters a template does not use, so each
    # template gets exactly the binds it declares.
    listing_binds = {
        "as_of": as_of_at.isoformat(),
        "window_days": int(window_days),
        "region": region,
    }
    snapshot_binds = {
        **listing_binds,
        "window_count": int(window_count),
        "base_currency": base_currency,
    }
    entities: dict[str, _Entity] = {}

    def slot(row: Mapping[str, Any]) -> tuple[_Entity, str] | None:
        identity = _entity_identity(row, grain)
        if identity is None:
            return None
        key, label = identity
        entity = entities.get(key)
        if entity is None:
            entity = _Entity(key=key)
            entity.new_counts = [0] * window_count
            entity.active_counts = [0] * window_count
            entity.asks = [[] for _ in range(window_count)]
            entity.discounts = [[] for _ in range(window_count)]
            entity.engagement = [{} for _ in range(window_count)]
            entities[key] = entity
        entity.labels[label] += 1
        entity.terms |= _entity_terms(row, grain, label)
        brand = row.get("brand") or row.get("brand_raw")
        entity.brand_category.add((fold(brand), fold(row.get("category"))))
        return entity, label

    # New-listing velocity, the entity universe and the identity attributes.
    for row in fetch_rows(conn, load_sql("entity_listing_windows"), listing_binds):
        ident = (str(row["source"]), str(row["listing_id"]))
        if ident in excluded:
            continue
        target = slot(row)
        if target is None:
            continue
        entity, _ = target
        entity.listings.add(ident)
        bucket = row.get("first_seen_bucket")
        if bucket is None:
            continue
        bucket = int(bucket)
        if 0 <= bucket < window_count:
            entity.new_counts[bucket] += 1
            if bucket <= 1:
                entity.sample_listings.add(ident)

    # Asks, discount depth, engagement levels, observed active supply and
    # the sample count, all from one snapshot-per-window row set.
    for row in fetch_rows(conn, load_sql("entity_snapshot_windows"), snapshot_binds):
        ident = (str(row["source"]), str(row["listing_id"]))
        if ident in excluded:
            continue
        target = slot(row)
        if target is None:
            continue
        entity, _ = target
        entity.listings.add(ident)
        bucket = int(row["bucket"])
        if not 0 <= bucket < window_count:
            continue
        if bucket <= 1:
            entity.sample_listings.add(ident)
        if row.get("status") == "active":
            entity.active_counts[bucket] += 1
        ask = row.get("ask_price")
        if ask is not None:
            entity.asks[bucket].append(float(ask))
            original = row.get("original_price")
            if original is not None and float(original) > 0:
                entity.discounts[bucket].append(
                    (float(original) - float(ask)) / float(original)
                )
        likes = row.get("likes_count")
        comments = row.get("comments_count")
        if likes is not None or comments is not None:
            entity.engagement[bucket][ident] = float(likes or 0) + float(comments or 0)
    return entities


def _census_series(
    conn: Any,
    as_of_at: datetime,
    window_days: int,
    window_count: int,
    grain: str,
    entities: Mapping[str, _Entity],
) -> dict[str, list[float | None]]:
    """Per-entity hub listing-count series, summed across matching hubs.

    A census reading is matched onto an entity by folding the hub's brand
    and category the same way the entity key is folded: brand grain matches
    on brand, category grain on category, cluster grain on both. Several
    hubs covering one entity are summed inside a window after each hub's
    newest reading in that window has been taken.
    """
    rows = fetch_rows(
        conn,
        load_sql("hub_supply_windows"),
        {
            "as_of": as_of_at.isoformat(),
            "window_days": int(window_days),
            "window_count": int(window_count),
        },
    )
    if not rows:
        return {}
    totals: dict[str, list[float | None]] = {}
    for row in rows:
        bucket = int(row["bucket"])
        if not 0 <= bucket < window_count:
            continue
        hub_brand = fold(row.get("brand"))
        hub_category = fold(row.get("category"))
        count = float(row["listings_count"])
        for key, entity in entities.items():
            if grain == "brand":
                matched = hub_brand != "*" and hub_brand == key
            elif grain == "category":
                matched = hub_category != "*" and hub_category == key
            else:
                matched = any(
                    hub_brand == brand and hub_category == category
                    for brand, category in entity.brand_category
                    if brand != "*" and category != "*"
                )
            if not matched:
                continue
            series = totals.setdefault(key, [None] * window_count)
            series[bucket] = (series[bucket] or 0.0) + count
    return totals


def _chatter_series(
    archive: Any,
    as_of_at: datetime,
    bounds: Sequence[tuple[datetime, datetime]],
    entities: Mapping[str, _Entity],
) -> dict[str, list[float | None]]:
    """Per-entity mention counts per window from the local Reddit archive.

    Mentions are fetched once for the whole window span (event time
    bounded at as_of by the archive reader itself) and then bucketed and
    term-matched in memory. An entity with no usable term, or an archive
    with no rows, simply gets no series and the component degrades to
    neutral.
    """
    if archive is None:
        return {}
    span_start = bounds[-1][0]
    try:
        if not getattr(archive, "available", False):
            return {}
        mentions = archive.mentions(start=span_start, end=as_of_at)
    except Exception:  # pragma: no cover - a local archive read must never
        return {}  # break a ranking; the component degrades instead.
    if not mentions:
        return {}

    prepared: list[tuple[int, str]] = []
    for mention in mentions:
        created_at = mention.get("created_at")
        text = mention.get("text")
        if created_at is None or not text:
            continue
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if created_at > as_of_at:
            continue
        for index, (start, end) in enumerate(bounds):
            if start < created_at <= end:
                prepared.append((index, str(text).casefold()))
                break

    window_count = len(bounds)
    out: dict[str, list[float | None]] = {}
    for key, entity in entities.items():
        if not entity.terms:
            continue
        series: list[float | None] = [0.0] * window_count
        for index, text in prepared:
            if any(term in text for term in entity.terms):
                series[index] = (series[index] or 0.0) + 1.0
        out[key] = series
    return out


def _engagement_flows(
    levels: Sequence[Mapping[tuple[str, str], float]],
) -> list[float | None]:
    """Engagement added during each window, from snapshot levels.

    likes_count and comments_count are cumulative SNAPSHOT measures, so a
    level is not a rate and levels must never be summed across windows as
    if they were. The flow for window k is taken on the matched panel of
    listings observed in BOTH window k and window k + 1:
    sum(max(level_k - level_{k + 1}, 0)). Restricting to the matched panel
    is what stops a change in which listings were captured from being read
    as a change in engagement. A negative per-listing delta (a deleted
    comment, a withdrawn like) contributes zero rather than a negative
    flow, because it is not evidence of engagement moving elsewhere.
    An empty matched panel yields None, which degrades to neutral.
    """
    flows: list[float | None] = []
    for index in range(len(levels) - 1):
        current, prior = levels[index], levels[index + 1]
        shared = set(current) & set(prior)
        if not shared:
            flows.append(None)
            continue
        flows.append(sum(max(current[k] - prior[k], 0.0) for k in shared))
    return flows


def _components_for(
    entity: _Entity,
    weights: Mapping[str, float],
    census: Sequence[float | None] | None,
    chatter: Sequence[float | None] | None,
) -> dict[str, dict[str, Any]]:
    """The six standardized components for one entity."""
    components: dict[str, dict[str, Any]] = {}

    # 1. New-listing velocity: log-ratio of first-seen counts.
    counts: list[float | None] = [float(c) for c in entity.new_counts]
    raw, baseline = _pair_signals(counts, _log_ratio)
    components["new_listing_velocity"] = _standardized_component(
        "new_listing_velocity",
        weights["new_listing_velocity"],
        raw,
        baseline,
        series=[int(c) for c in entity.new_counts],
        basis="first_observed_listing_count",
    )

    # 2. Price momentum: relative change in median ask.
    medians: list[float | None] = [_median(bucket) for bucket in entity.asks]
    raw, baseline = _pair_signals(medians, _pct_change)
    components["price_momentum"] = _standardized_component(
        "price_momentum",
        weights["price_momentum"],
        raw,
        baseline,
        series=medians,
        basis="median_ask",
        note="" if raw is not None else "no active ask in the recent or prior window",
    )

    # 3. Discount pressure, INVERTED: deepening discounts cool a cohort.
    depths: list[float | None] = [_median(bucket) for bucket in entity.discounts]
    raw, baseline = _pair_signals(depths, _difference)
    components["discount_pressure_inverted"] = _standardized_component(
        "discount_pressure_inverted",
        weights["discount_pressure_inverted"],
        raw,
        baseline,
        invert=True,
        series=depths,
        basis="median_discount_depth",
        note="negated: a deepening discount is a cooling signal",
    )

    # 4. Supply change: hub census when available, observed active count
    #    otherwise, neutral when neither is present.
    if census is not None:
        supply_series: list[float | None] = list(census)
        supply_basis = "hub_listing_count_census"
    elif any(entity.active_counts):
        supply_series = [float(c) for c in entity.active_counts]
        supply_basis = "observed_active_listing_count"
    else:
        supply_series = [None] * len(entity.active_counts)
        supply_basis = "unavailable"
    raw, baseline = _pair_signals(supply_series, _pct_change)
    components["supply_change"] = _standardized_component(
        "supply_change",
        weights["supply_change"],
        raw,
        baseline,
        series=supply_series,
        basis=supply_basis,
        note=(
            "no hub census and no observed active listing"
            if supply_basis == "unavailable"
            else ""
        ),
    )

    # 5. Engagement velocity: log-ratio of matched-panel engagement flows.
    flows = _engagement_flows(entity.engagement)
    raw, baseline = _pair_signals(flows, _log_ratio)
    components["engagement_velocity"] = _standardized_component(
        "engagement_velocity",
        weights["engagement_velocity"],
        raw,
        baseline,
        series=flows,
        basis="matched_panel_like_and_comment_flow",
    )

    # 6. Chatter momentum: log-ratio of local-archive mention counts.
    if chatter is None:
        components["chatter_momentum"] = _neutral_component(
            "chatter_momentum",
            weights["chatter_momentum"],
            "no local archive match for this entity",
            series=None,
            basis="reddit_local_archive",
        )
    else:
        raw, baseline = _pair_signals(list(chatter), _log_ratio)
        components["chatter_momentum"] = _standardized_component(
            "chatter_momentum",
            weights["chatter_momentum"],
            raw,
            baseline,
            series=list(chatter),
            basis="reddit_local_archive",
        )
    return components


def _compose(components: Mapping[str, Mapping[str, Any]], weights: Mapping[str, float]) -> tuple[float, float]:
    """(hotness on 0..100, weighted mean of the component values).

    The denominator is the TOTAL weight, including components that were
    missing. That is what makes a missing component neutral rather than
    silently re-weighting the ones that survived: an entity with no ask
    history is pulled toward 50, not scored as if asks did not matter.
    """
    total_weight = sum(float(w) for w in weights.values())
    if total_weight <= 0:  # pragma: no cover - resolve_weights rejects this
        return NEUTRAL_HOTNESS, 0.0
    weighted = sum(
        float(weights[name]) * float(components[name]["value"]) for name in weights
    )
    mean = weighted / total_weight
    return NEUTRAL_HOTNESS + _HOTNESS_HALF_SPAN * mean, mean


def hotness_score(
    conn: Any,
    as_of: Any,
    grain: str = "brand",
    region: str = "global",
    weights: Mapping[str, float] | None = None,
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    baseline_windows: int = DEFAULT_BASELINE_WINDOWS,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    base_currency: str = "USD",
    chatter_archive: Any | None = None,
    use_chatter: bool = True,
    persist: bool = True,
) -> list[dict[str, Any]]:
    """Materialize hotness_daily for one date, grain and region; hottest first.

    Returns one row per entity, sorted by hotness descending, each row
    carrying entity_key, grain, region, as_of_date, hotness, its full
    components_json, sample_count, low_sample and weights_version.

    grain is 'brand', 'cluster' (a deterministic price cohort, so the
    entity_key IS a fmi.analytics.clusters cluster_key) or 'category'.
    region follows the metrics templates: 'global' disables the region
    filter, any other value restricts to resale_listings.region.

    Windows: window 0 is (as_of - window_days, as_of], window 1 is the
    equally long window before it, and baseline_windows further windows of
    the same length carry the entity's own trailing history for
    standardization. Total span is (2 + baseline_windows) * window_days.

    Point-in-time (hard): every window ends at or before as_of and every
    window has exactly the same length, so no score depends on an
    observation after as_of and no comparison is made between windows of
    different lengths. Re-running for the same (as_of date, grain, region)
    replaces that slice.

    sample_count is the number of distinct listings observed in the recent
    or prior window after duplicate exclusion, and low_sample is set when
    it is below min_samples. A low_sample row is still returned, flagged,
    never silently dropped and never presented as a trend by the rollups.

    weights is an optional partial override of DEFAULT_WEIGHTS; the stored
    weights_version changes with it. use_chatter=False skips the local
    Reddit archive entirely (that component then degrades to neutral);
    chatter_archive injects an archive reader instead of the default
    fmi.capture.imports.reddit_local one. persist=False computes and
    returns the ranking without writing hotness_daily.
    """
    if grain not in GRAINS:
        raise ValueError(f"grain must be one of {list(GRAINS)}")
    if window_days <= 0:
        raise ValueError("window_days must be positive")
    if baseline_windows < 0:
        raise ValueError("baseline_windows must not be negative")
    if min_samples < 1:
        raise ValueError("min_samples must be at least 1")
    effective_weights, weights_version = resolve_weights(weights)

    as_of_at = as_of_timestamp(as_of)
    as_of_date = as_of_at.date()
    window_count = 2 + int(baseline_windows)
    bounds = _bucket_bounds(as_of_at, window_days, window_count)

    excluded, duplicates_basis = duplicate_exclusions(conn)
    entities = _accumulate(
        conn,
        as_of_at,
        grain,
        region,
        window_days,
        window_count,
        base_currency,
        excluded,
    )

    census: dict[str, list[float | None]] = {}
    if entities and _census_available(conn):
        if region == "global":
            census = _census_series(
                conn, as_of_at, window_days, window_count, grain, entities
            )
        # A hub census is not region-scoped: a hub page reports one global
        # cohort total. Rather than pretend a regional slice of it exists,
        # a regional ranking falls back to the region-filtered observed
        # active count. The basis is recorded on every row.

    chatter: dict[str, list[float | None]] = {}
    if entities and use_chatter:
        archive = chatter_archive
        if archive is None:
            try:
                from fmi.capture.imports.reddit_local import RedditLocalArchive

                archive = RedditLocalArchive()
            except Exception:  # pragma: no cover - optional local dataset
                archive = None
        chatter = _chatter_series(archive, as_of_at, bounds, entities)

    computed_at = datetime.now(timezone.utc)
    rows: list[dict[str, Any]] = []
    for key in sorted(entities):
        entity = entities[key]
        components = _components_for(
            entity, effective_weights, census.get(key), chatter.get(key)
        )
        hotness, mean = _compose(components, effective_weights)
        sample_count = len(entity.sample_listings)
        payload = {
            "components": components,
            "weighted_mean": mean,
            "weights_version": weights_version,
            "weights": {name: float(w) for name, w in effective_weights.items()},
            "window_days": int(window_days),
            "baseline_windows": int(baseline_windows),
            "window_count": window_count,
            "recent_window": [bounds[0][0].isoformat(), bounds[0][1].isoformat()],
            "prior_window": [bounds[1][0].isoformat(), bounds[1][1].isoformat()],
            "span_start": bounds[-1][0].isoformat(),
            "available_components": sorted(
                name for name, c in components.items() if c["available"]
            ),
            "listing_count": len(entity.listings),
            "duplicates_basis": duplicates_basis,
            "duplicates_excluded": len(excluded),
            "base_currency": base_currency,
        }
        rows.append(
            {
                "entity_key": key,
                "entity_label": entity.label,
                "grain": grain,
                "region": region,
                "as_of_date": as_of_date,
                "as_of_at": as_of_at,
                "hotness": hotness,
                "components_json": json.dumps(payload, sort_keys=True, default=str),
                "components": components,
                "sample_count": sample_count,
                "low_sample": sample_count < min_samples,
                "weights_version": weights_version,
                "computed_at": computed_at,
            }
        )
    rows.sort(key=lambda r: (-r["hotness"], -r["sample_count"], r["entity_key"]))

    if persist:
        _persist(conn, rows, as_of_date, grain, region)
    return rows


_PERSIST_COLUMNS = (
    "entity_key",
    "grain",
    "region",
    "as_of_date",
    "hotness",
    "components_json",
    "sample_count",
    "low_sample",
    "weights_version",
    "entity_label",
    "as_of_at",
    "computed_at",
)


def _persist(
    conn: Any,
    rows: Iterable[Mapping[str, Any]],
    as_of_date: date,
    grain: str,
    region: str,
) -> int:
    """Replace the (as_of_date, grain, region) slice of hotness_daily."""
    conn.execute(HOTNESS_DAILY_DDL)
    conn.execute(
        "DELETE FROM hotness_daily WHERE as_of_date = ? AND grain = ? AND region = ?",
        [as_of_date, grain, region],
    )
    insert = (
        f"INSERT INTO hotness_daily ({', '.join(_PERSIST_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in _PERSIST_COLUMNS)})"
    )
    # One executemany, not a loop over execute: against Postgres each
    # execute is a network round trip, and the adapter's executemany
    # pipelines the whole batch (its stated purpose). DuckDB accepts the
    # same call.
    params = [[row[column] for column in _PERSIST_COLUMNS] for row in rows]
    if params:
        conn.executemany(insert, params)
    return len(params)
