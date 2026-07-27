"""Pricing-tier and cohort-clustering analytics.

Implements the cohort grain the workbook Metrics sheet requires for every
price statistic ("cohort x region x period") and the Product Model sheet
data products built on it: the Market Microstructure Panel level view, the
Market shift question and the Archive resurgence question.

Two layers:

- fmi.analytics.clusters groups comparable listings into price cohorts
  with a deterministic, explainable key over the normalized identity
  attributes on resale_listings. No embeddings and no scikit-learn are
  needed; scikit-learn is used only by the optional
  refine_clusters_kmeans pass, imported lazily.
- fmi.analytics.pricing turns those cohorts into premium/mid/value tiers
  that are relative to comparable garments in the same category, tracks
  tier migration between windows, and prices the archive premium.

Every function is point-in-time bounded at an as-of cutoff, keeps asks
(listing_snapshots.asking_price) strictly apart from explicit sales
(sale_events.sold_price), guards every denominator and reports
sample_count with a low_sample flag on every row.
"""

from fmi.analytics.clusters import (
    CLUSTER_KEY_FIELDS,
    ITEM_CLUSTER_REFINEMENTS_DDL,
    ITEM_CLUSTERS_DDL,
    MISSING,
    as_of_timestamp,
    assign_clusters,
    cluster_key,
    cluster_key_for_row,
    refine_clusters_kmeans,
    stable_group_id,
)
from fmi.analytics.pricing import (
    DEFAULT_MIN_SAMPLES,
    PRICE_BASES,
    PRICE_TIERS_DDL,
    TIER_LABELS,
    archive_premium,
    price_tiers,
    quantile,
    tier_migration,
)
from fmi.analytics.coverage import (
    AskSideSummary,
    CrossoverFloor,
    DepartmentCoverage,
    ask_side_summary,
    crossover_floor,
    department_coverage,
)
from fmi.analytics.market_metrics import (
    BrandLeaderboardRow,
    CategorySpreadRow,
    ConditionPremium,
    PriceDistribution,
    SellerConcentration,
    brand_leaderboard,
    category_spread,
    condition_premium,
    price_distribution,
    seller_concentration,
)
from fmi.analytics.supply import (
    ActiveListing,
    PriceMovementPoint,
    active_supply,
    price_movement,
)

__all__ = [
    "ActiveListing",
    "AskSideSummary",
    "BrandLeaderboardRow",
    "CLUSTER_KEY_FIELDS",
    "CrossoverFloor",
    "CategorySpreadRow",
    "ConditionPremium",
    "DEFAULT_MIN_SAMPLES",
    "DepartmentCoverage",
    "ITEM_CLUSTERS_DDL",
    "ITEM_CLUSTER_REFINEMENTS_DDL",
    "MISSING",
    "PRICE_BASES",
    "PRICE_TIERS_DDL",
    "PriceDistribution",
    "PriceMovementPoint",
    "SellerConcentration",
    "TIER_LABELS",
    "active_supply",
    "archive_premium",
    "ask_side_summary",
    "as_of_timestamp",
    "assign_clusters",
    "brand_leaderboard",
    "category_spread",
    "cluster_key",
    "cluster_key_for_row",
    "condition_premium",
    "crossover_floor",
    "department_coverage",
    "price_distribution",
    "price_movement",
    "price_tiers",
    "quantile",
    "refine_clusters_kmeans",
    "seller_concentration",
    "stable_group_id",
    "tier_migration",
]
