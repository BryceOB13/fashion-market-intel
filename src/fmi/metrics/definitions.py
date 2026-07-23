"""Metric registry for the Metrics sheet (18 point-in-time metrics).

Each MetricDef carries the verbatim workbook definition, grain,
interpretation and point-in-time rule from spec/metrics.json, plus the
SQL template that implements it on both engines. Templates live under
fmi/metrics/sql/, one file per metric, and use qmark placeholders with
/*name*/ markers (fmi.db.qmark): qmark is the one placeholder style
DuckDB and the Postgres adapter both execute, and the markers keep the
positional threading mechanical. Every template takes as_of and filters
every event-time input to values at or before it; several also take
window and guard parameters listed in MetricDef.params.

The registry is keyed exactly by the "metric" names in spec/metrics.json,
loaded through fmi.spec so no metric name or definition text is hardcoded
here.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from fmi import spec
from fmi.db import qmark


def metric_slug(name: str) -> str:
    """File-safe slug for a metric name: lowercase, non-alphanumerics to _.

    This maps every spec spelling (hyphens, slashes and dash variants) onto
    a plain identifier, for example the spread metric becomes
    ask_sale_spread and "Lead/lag" becomes lead_lag.
    """
    chars = [ch if ch.isalnum() else "_" for ch in name.lower()]
    slug = "".join(chars)
    while "__" in slug:
        slug = slug.replace("__", "_")
    return slug.strip("_")


def _read_template(slug: str) -> str:
    """Read a SQL template from the packaged sql/ directory."""
    try:
        candidate = resources.files(__package__) / "sql" / f"{slug}.sql"
        return candidate.read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, TypeError):
        return (Path(__file__).parent / "sql" / f"{slug}.sql").read_text(encoding="utf-8")


@dataclass(frozen=True)
class MetricDef:
    """One Metrics sheet row bound to its executable SQL template."""

    name: str
    definition: str
    grain: str
    interpretation: str
    point_in_time_rule: str
    sql_template: str
    params: list[str]

    @property
    def slug(self) -> str:
        return metric_slug(self.name)


def _build_registry() -> dict[str, MetricDef]:
    registry: dict[str, MetricDef] = {}
    for row in spec.metrics():
        name = row["metric"]
        sql = _read_template(metric_slug(name))
        # bind_names refuses unnamed placeholders loudly, so building the
        # registry doubles as a lint pass over every packaged template.
        params = sorted(set(qmark.bind_names(sql)))
        registry[name] = MetricDef(
            name=name,
            definition=row["definition"],
            grain=row["grain"],
            interpretation=row["interpretation"],
            point_in_time_rule=row["point_in_time_rule"],
            sql_template=sql,
            params=params,
        )
    return registry


REGISTRY: dict[str, MetricDef] = _build_registry()

_SPEC_NAMES = {row["metric"] for row in spec.metrics()}
assert set(REGISTRY) == _SPEC_NAMES, (
    "metric registry keys must match spec/metrics.json exactly; "
    f"missing={sorted(_SPEC_NAMES - set(REGISTRY))} "
    f"extra={sorted(set(REGISTRY) - _SPEC_NAMES)}"
)
assert all("as_of" in d.params for d in REGISTRY.values()), (
    "every metric template must take as_of (point-in-time correctness)"
)


# Default values for every named parameter used across the templates.
# as_of never has a default; callers must always supply the cutoff.
DEFAULT_PARAM_VALUES: dict[str, Any] = {
    "window_days": 30,
    "region": "global",
    "base_currency": "USD",
    "min_sales": 3,
    "min_samples": 3,
    "winsor_lo": 0.05,
    "winsor_hi": 0.95,
    "alpha": 0.3,
    "baseline_days": 28,
    "max_lag_days": 7,
    "min_overlap": 5,
    "sustain_days": 7,
    "adoption_threshold": 3,
    "dormancy_days": 90,
    "dormancy_max_events": 2,
    "w_price": 0.25,
    "w_volume": 0.25,
    "w_sell_through": 0.25,
    "w_chatter": 0.25,
    "weights_version": "equal_v1",
    "signal_a": "sold_volume",
    "signal_b": "chatter_momentum",
}


def default_params(metric: str | MetricDef, as_of: Any, **overrides: Any) -> dict[str, Any]:
    """Build the bind dict for one metric template.

    Only parameters that actually appear in the template are returned,
    because the qmark threading (fmi.db.qmark.positional_binds) rejects
    unused binds. Overrides not used by the template are ignored silently
    so one shared override set can drive every metric.
    """
    d = REGISTRY[metric] if isinstance(metric, str) else metric
    binds: dict[str, Any] = {}
    for p in d.params:
        if p == "as_of":
            binds[p] = as_of
        elif p in overrides:
            binds[p] = overrides[p]
        elif p in DEFAULT_PARAM_VALUES:
            binds[p] = DEFAULT_PARAM_VALUES[p]
        else:
            raise KeyError(f"no value for template parameter {p!r} of metric {d.name!r}")
    return binds
