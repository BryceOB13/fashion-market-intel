"""Daily point-in-time feature builder (Table Model: signals_daily).

build_signals_daily materializes one signals_daily row per entity for a
given signal_date, region and grain. It runs the component metric
templates as of the end of signal_date, so every event-time input is an
observation available by that date, packs the full component vector and
sample counts into features_json, and then computes the composite
breakout and resurgence scores from the just-written rows through their
own SQL templates. Writes are idempotent: an existing batch for the same
region, signal_date and grain is replaced.

Point-in-time correctness (Metrics sheet, every row): as_of_at is the end
of signal_date, and no metric reads an observation after it. The composite
scores read only signals rows whose own as_of_at is at or before this
cutoff, so a later recomputation never leaks backward.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timezone
from typing import Any

from fmi.db import qmark
from fmi.metrics.definitions import REGISTRY, default_params

# Component metrics whose single per-entity row feeds a flat signals
# column. Cohorted metrics (median sold price, ask-sale spread) are read
# at their overall grouping level separately below.
_SINGLE_ROW_METRICS = {
    "Active supply": ("active_supply", "active_supply"),
    "Sold volume": ("sold_volume", "sold_volume"),
    "Sell-through": ("sell_through", "sell_through"),
    "Price velocity": ("price_velocity", "price_velocity"),
    "Volatility": ("volatility", "volatility"),
    "Inventory age": ("inventory_age_days", "inventory_age_days"),
    "Volume acceleration": ("volume_acceleration", "volume_acceleration"),
    "Price acceleration": ("price_acceleration", "price_acceleration"),
    "Influence centrality": ("influence_centrality", "influence_centrality"),
    "Term diffusion": ("diffusion_share", "term_diffusion"),
}

# The flat signals_daily columns, in schema order after the key columns.
_FEATURE_COLUMNS = (
    "active_supply",
    "sold_volume",
    "sell_through",
    "median_sold_price",
    "price_velocity",
    "ask_sale_spread",
    "volatility",
    "term_momentum",
    "chatter_momentum",
    "breakout_score",
    "resurgence_score",
)


def _rows(conn: Any, sql: str, binds: dict[str, Any]) -> list[dict[str, Any]]:
    # qmark.fetch_rows threads the name-keyed binds into the template's
    # positional qmark placeholders, which is what runs on both engines.
    return qmark.fetch_rows(conn, sql, binds)


def _run_metric(
    conn: Any, name: str, as_of: str, region: str, **overrides: Any
) -> list[dict[str, Any]]:
    metric = REGISTRY[name]
    binds = default_params(metric, as_of=as_of, region=region, **overrides)
    return _rows(conn, metric.sql_template, binds)


def _as_of_timestamp(signal_date: date) -> datetime:
    """End of signal_date in UTC: the latest permissible source timestamp."""
    return datetime.combine(signal_date, time(23, 59, 59), tzinfo=timezone.utc)


def build_signals_daily(
    conn: Any,
    signal_date: date,
    grain: str,
    region_id: str = "global",
    feature_version: str = "v1",
    window_days: int = 30,
) -> int:
    """Compute and upsert signals_daily rows for one date, grain and region.

    Returns the number of rows written. The connection must have the
    canonical schema applied. signal_date is the historical cutoff; the
    function never reads an observation after the end of that day.
    """
    if isinstance(signal_date, datetime):
        signal_date = signal_date.date()
    as_of_at = _as_of_timestamp(signal_date)
    as_of = as_of_at.isoformat()
    prior_as_of = _as_of_timestamp(
        date.fromordinal(signal_date.toordinal() - window_days)
    ).isoformat()

    # Accumulate a feature dict per entity.
    features: dict[str, dict[str, Any]] = {}

    def slot(entity_id: str) -> dict[str, Any]:
        return features.setdefault(entity_id, {})

    for metric_name, (result_col, feature_key) in _SINGLE_ROW_METRICS.items():
        for row in _run_metric(
            conn, metric_name, as_of, region_id, window_days=window_days
        ):
            entity_id = row.get("entity_id")
            if entity_id is None:
                continue
            slot(str(entity_id))[feature_key] = row.get(result_col)

    # Cohorted metrics: take the overall row (cohort_level = 3).
    for row in _run_metric(
        conn, "Median sold price", as_of, region_id, window_days=window_days
    ):
        if row.get("cohort_level") == 3 and row.get("entity_id") is not None:
            slot(str(row["entity_id"]))["median_sold_price"] = row.get(
                "median_sold_price"
            )
    for row in _run_metric(
        conn, "Ask–sale spread", as_of, region_id, window_days=window_days
    ):
        if row.get("cohort_level") == 3 and row.get("entity_id") is not None:
            slot(str(row["entity_id"]))["ask_sale_spread"] = row.get(
                "ask_sale_spread"
            )

    # Term momentum: fused per-entity value (channel_level = 1) plus the
    # social channel value as chatter momentum (channel matching reddit).
    for row in _run_metric(conn, "Term momentum", as_of, region_id):
        entity_id = row.get("entity_id")
        if entity_id is None:
            continue
        entity_id = str(entity_id)
        if row.get("channel_level") == 1:
            slot(entity_id)["term_momentum"] = row.get("term_momentum")
        else:
            channel = (row.get("channel") or "").lower()
            if channel.startswith("reddit"):
                slot(entity_id)["chatter_momentum"] = row.get("term_momentum")

    # Prior-window deltas needed by the breakout composite.
    prior_sell_through: dict[str, Any] = {}
    for row in _run_metric(
        conn, "Sell-through", prior_as_of, region_id, window_days=window_days
    ):
        if row.get("entity_id") is not None:
            prior_sell_through[str(row["entity_id"])] = row.get("sell_through")
    prior_chatter: dict[str, Any] = {}
    for row in _run_metric(conn, "Term momentum", prior_as_of, region_id):
        entity_id = row.get("entity_id")
        if entity_id is None or row.get("channel_level") == 1:
            continue
        channel = (row.get("channel") or "").lower()
        if channel.startswith("reddit"):
            prior_chatter[str(entity_id)] = row.get("term_momentum")

    for entity_id, feat in features.items():
        cur_st = feat.get("sell_through")
        prev_st = prior_sell_through.get(entity_id)
        if cur_st is not None and prev_st is not None:
            feat["sell_through_delta"] = float(cur_st) - float(prev_st)
        cur_ch = feat.get("chatter_momentum")
        prev_ch = prior_chatter.get(entity_id)
        if cur_ch is not None and prev_ch is not None:
            feat["chatter_acceleration"] = float(cur_ch) - float(prev_ch)

    written = _upsert(
        conn, features, signal_date, grain, region_id, as_of_at, feature_version
    )
    _apply_composites(conn, signal_date, region_id, as_of, window_days)
    return written


def _coerce(value: Any) -> Any:
    """Cast Decimal to float for JSON and DuckDB binding; pass others."""
    from decimal import Decimal

    if isinstance(value, Decimal):
        return float(value)
    return value


def _upsert(
    conn: Any,
    features: dict[str, dict[str, Any]],
    signal_date: date,
    grain: str,
    region_id: str,
    as_of_at: datetime,
    feature_version: str,
) -> int:
    conn.execute(
        "DELETE FROM signals_daily WHERE region_id = ? AND signal_date = ? "
        "AND grain = ?",
        [region_id, signal_date, grain],
    )
    columns = [
        "entity_id",
        "region_id",
        "signal_date",
        "as_of_at",
        "grain",
        *_FEATURE_COLUMNS,
        "features_json",
        "feature_version",
    ]
    placeholders = ", ".join("?" for _ in columns)
    insert = f"INSERT INTO signals_daily ({', '.join(columns)}) VALUES ({placeholders})"
    # Batched via executemany: per-row execute is one network round trip
    # per entity against Postgres, and the adapter pipelines the batch.
    batch: list[list[Any]] = []
    for entity_id, feat in features.items():
        clean = {k: _coerce(v) for k, v in feat.items()}
        batch.append([
            entity_id,
            region_id,
            signal_date,
            as_of_at,
            grain,
            *[clean.get(col) for col in _FEATURE_COLUMNS],
            json.dumps(clean, sort_keys=True, default=str),
            feature_version,
        ])
    if batch:
        conn.executemany(insert, batch)
    return len(batch)


def _apply_composites(
    conn: Any,
    signal_date: date,
    region_id: str,
    as_of: str,
    window_days: int,
) -> None:
    """Fill breakout_score and resurgence_score from their SQL templates.

    Both templates read the signals rows just written (features_json holds
    the acceleration components), so this runs after the component upsert.
    """
    for name, column in (
        ("Breakout score", "breakout_score"),
        ("Resurgence score", "resurgence_score"),
    ):
        for row in _run_metric(conn, name, as_of, region_id, window_days=window_days):
            entity_id = row.get("entity_id")
            score = row.get(column)
            if entity_id is None or score is None:
                continue
            conn.execute(
                f"UPDATE signals_daily SET {column} = ? "
                "WHERE entity_id = ? AND region_id = ? AND signal_date = ?",
                [_coerce(score), str(entity_id), region_id, signal_date],
            )
