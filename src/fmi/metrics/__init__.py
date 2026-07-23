"""Point-in-time metrics engine (Metrics sheet).

This package implements the 18 point-in-time metric definitions from the
workbook Metrics sheet. Every metric is a DuckDB SQL template with named
parameters; every template takes $as_of and restricts every event-time
input to observations available on or before $as_of. The daily feature
builder materializes signals_daily rows (Table Model: signals_daily) and
the mart builders materialize reusable rollups.
"""

from fmi.metrics.definitions import (
    DEFAULT_PARAM_VALUES,
    REGISTRY,
    MetricDef,
    default_params,
)
from fmi.metrics.marts import build_mart_collection_daily, build_mart_cross_channel_lag
from fmi.metrics.signals import build_signals_daily

__all__ = [
    "DEFAULT_PARAM_VALUES",
    "REGISTRY",
    "MetricDef",
    "default_params",
    "build_mart_collection_daily",
    "build_mart_cross_channel_lag",
    "build_signals_daily",
]
