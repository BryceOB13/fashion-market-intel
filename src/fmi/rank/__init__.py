"""Hotness ranking and the high-level query surface.

Two layers:

- fmi.rank.hotness scores every entity at a grain (brand, price cohort or
  category) as of a date and materializes hotness_daily. Six components,
  each standardized against that entity's own trailing baseline over
  equal-length windows that all end at or before the cutoff, each degrading
  to a neutral zero contribution when its inputs are missing rather than
  dropping the entity or nulling the score.
- fmi.rank.rollups turns those scores into the four answers a human or an
  API actually asks for: which brands are hot, which categories are hot,
  which cohorts are hot, and what moved.

Both layers compose with the engines that already exist rather than
restating them: the equal-length trailing window rule and the
standardize-against-your-own-baseline shape come from the Metrics sheet
definitions in fmi.metrics.definitions, cohort keys come from
fmi.analytics.clusters, and price tiers come from fmi.analytics.pricing.

Facts stay separate throughout: hotness reads asks, listing supply and
engagement only. No sale is derived from an ask, a status label or a
delisting, and no score claims a transaction.
"""

from fmi.rank.hotness import (
    COMPONENT_NAMES,
    DEFAULT_BASELINE_WINDOWS,
    DEFAULT_WEIGHTS,
    DEFAULT_WINDOW_DAYS,
    GRAINS,
    HOTNESS_DAILY_DDL,
    HUB_SUPPLY_CENSUS_DDL,
    NEUTRAL_HOTNESS,
    WEIGHTS_VERSION,
    duplicate_exclusions,
    hotness_score,
    resolve_weights,
)
from fmi.rank.rollups import (
    DEFAULT_DIRECTION_LOOKBACK_DAYS,
    DEFAULT_MIN_HOTNESS_DELTA,
    brand_summary,
    category_summary,
    cluster_summary,
    movers,
)

__all__ = [
    "COMPONENT_NAMES",
    "DEFAULT_BASELINE_WINDOWS",
    "DEFAULT_DIRECTION_LOOKBACK_DAYS",
    "DEFAULT_MIN_HOTNESS_DELTA",
    "DEFAULT_WEIGHTS",
    "DEFAULT_WINDOW_DAYS",
    "GRAINS",
    "HOTNESS_DAILY_DDL",
    "HUB_SUPPLY_CENSUS_DDL",
    "NEUTRAL_HOTNESS",
    "WEIGHTS_VERSION",
    "brand_summary",
    "category_summary",
    "cluster_summary",
    "duplicate_exclusions",
    "hotness_score",
    "movers",
    "resolve_weights",
]
