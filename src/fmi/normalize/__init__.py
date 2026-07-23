"""Normalization layer for source-observed values.

Implements the normalization rules of the Unified Schema sheet: normalized
fields are derived with versioned mappings and always sit beside the exact
raw source values, which are preserved verbatim. Missing inputs normalize to
explicit unknowns, never to guesses.
"""

from fmi.normalize.conditions import (
    CONDITION_MAPPING_VERSION,
    ConditionResult,
    normalize_condition,
)
from fmi.normalize.currency import (
    FxRate,
    LookaheadError,
    ParsedMoney,
    convert,
    parse_money,
    validate_currency,
)
from fmi.normalize.depop_taxonomy import (
    DepopTaxonomy,
    normalize_depop_taxonomy,
)
from fmi.normalize.dates import (
    IntervalBounds,
    derive_sold_interval,
    parse_source_time,
)
from fmi.normalize.regions import RegionResult, normalize_region
from fmi.normalize.sizes import (
    SIZE_MAPPING_VERSION,
    SizeNormalization,
    normalize_size,
)

__all__ = [
    "CONDITION_MAPPING_VERSION",
    "ConditionResult",
    "DepopTaxonomy",
    "normalize_condition",
    "normalize_depop_taxonomy",
    "FxRate",
    "LookaheadError",
    "ParsedMoney",
    "convert",
    "parse_money",
    "validate_currency",
    "IntervalBounds",
    "derive_sold_interval",
    "parse_source_time",
    "RegionResult",
    "normalize_region",
    "SIZE_MAPPING_VERSION",
    "SizeNormalization",
    "normalize_size",
]
