"""Read-only, point-in-time coverage metrics partitioned by marketplace."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any

from fmi.linking.product_clusters import tokenize


@dataclass(frozen=True)
class DepartmentCoverage:
    source: str
    department: str | None
    listing_count: int
    sold_status_count: int
    distinct_brands: int
    first_observation_date: date
    last_observation_date: date


@dataclass(frozen=True)
class CrossoverFloor:
    source: str
    term: str
    universe: str
    term_listing_count: int
    term_womenswear_count: int
    term_womenswear_share: Decimal | None
    baseline_listing_count: int
    baseline_womenswear_count: int
    baseline_womenswear_share: Decimal
    estimate_kind: str = "floor"


@dataclass(frozen=True)
class AskSideSummary:
    source: str
    currency: str
    listing_count: int
    minimum: Decimal
    p25: Decimal
    median: Decimal
    p75: Decimal
    p95: Decimal
    maximum: Decimal
    price_basis: str = "asking_price"


_UNIVERSES = frozenset({"all", "active", "sold"})


def _as_of(value: date | datetime | str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return (
            value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
        )
    if isinstance(value, date):
        return datetime.combine(value, time.max, tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _latest_cte() -> str:
    return """
    WITH ranked AS (
        SELECT s.*,
               ROW_NUMBER() OVER (
                   PARTITION BY s.source, s.listing_id
                   ORDER BY s.observed_at DESC
               ) AS rank_desc
        FROM listing_snapshots AS s
        WHERE s.observed_at <= CAST(? AS TIMESTAMPTZ)
    ), latest AS (
        SELECT * FROM ranked WHERE rank_desc = 1
    )
    """


def department_coverage(
    conn: Any, *, as_of: date | datetime | str | None = None
) -> list[DepartmentCoverage]:
    """Latest-listing coverage by source and stated department.

    ``sold_status_count`` counts latest rows marked sold. It is deliberately
    not named sales or realized volume because source status is not transaction
    truth, especially for Depop public pages.
    """
    rows = conn.execute(
        _latest_cte()
        + """
        SELECT latest.source, l.department, count(*) AS listing_count,
               sum(CASE WHEN lower(latest.status) = 'sold' THEN 1 ELSE 0 END)
                   AS sold_status_count,
               count(DISTINCT COALESCE(l.brand, l.brand_raw)) AS distinct_brands,
               min(CAST(latest.observed_at AT TIME ZONE 'UTC' AS DATE))
                   AS first_observation_date,
               max(CAST(latest.observed_at AT TIME ZONE 'UTC' AS DATE))
                   AS last_observation_date
        FROM latest
        JOIN resale_listings AS l
          ON l.source = latest.source
         AND l.listing_id = latest.listing_id
        GROUP BY latest.source, l.department
        ORDER BY latest.source, l.department NULLS LAST
        """,
        [_as_of(as_of)],
    ).fetchall()
    return [
        DepartmentCoverage(
            source=str(source),
            department=department,
            listing_count=int(count),
            sold_status_count=int(sold_count),
            distinct_brands=int(brands),
            first_observation_date=_date(first_date),
            last_observation_date=_date(last_date),
        )
        for source, department, count, sold_count, brands, first_date, last_date in rows
    ]


def _validate_universe(universe: str) -> str:
    normalized = universe.strip().lower()
    if normalized not in _UNIVERSES:
        allowed = ", ".join(sorted(_UNIVERSES))
        raise ValueError(
            f"universe must be one of {allowed}; pooled or SQL universes are forbidden"
        )
    return normalized


def crossover_floor(
    conn: Any,
    term: str,
    universe: str,
    *,
    as_of: date | datetime | str | None = None,
) -> list[CrossoverFloor]:
    """Return a title-term womenswear-share floor separately for each source.

    ``universe`` is exactly ``all``, ``active``, or ``sold``. The sold
    universe means latest source status only and does not imply a realized
    sale. Matching uses the same title tokenizer as language analytics.
    """
    normalized_universe = _validate_universe(universe)
    term_tokens = tokenize(term)
    if len(term_tokens) != 1:
        raise ValueError("term must normalize to exactly one title token")
    wanted = term_tokens[0]

    rows = conn.execute(
        _latest_cte()
        + """
        SELECT latest.source, l.item_name, l.department, latest.status
        FROM latest
        JOIN resale_listings AS l
          ON l.source = latest.source
         AND l.listing_id = latest.listing_id
        WHERE l.item_name IS NOT NULL
        ORDER BY latest.source, latest.listing_id
        """,
        [_as_of(as_of)],
    ).fetchall()

    counts: dict[str, dict[str, int]] = {}
    for source, item_name, department, status in rows:
        status_value = str(status).lower() if status is not None else ""
        if normalized_universe != "all" and status_value != normalized_universe:
            continue
        source_counts = counts.setdefault(
            str(source), {"baseline": 0, "baseline_women": 0, "term": 0, "term_women": 0}
        )
        source_counts["baseline"] += 1
        is_womenswear = (
            str(department).strip().lower() == "womenswear" if department is not None else False
        )
        if is_womenswear:
            source_counts["baseline_women"] += 1
        if wanted in tokenize(str(item_name)):
            source_counts["term"] += 1
            if is_womenswear:
                source_counts["term_women"] += 1

    output: list[CrossoverFloor] = []
    for source in sorted(counts):
        values = counts[source]
        term_count = values["term"]
        term_share = Decimal(values["term_women"]) / Decimal(term_count) if term_count else None
        output.append(
            CrossoverFloor(
                source=source,
                term=wanted,
                universe=normalized_universe,
                term_listing_count=term_count,
                term_womenswear_count=values["term_women"],
                term_womenswear_share=term_share,
                baseline_listing_count=values["baseline"],
                baseline_womenswear_count=values["baseline_women"],
                baseline_womenswear_share=(
                    Decimal(values["baseline_women"]) / Decimal(values["baseline"])
                ),
            )
        )
    return output


def ask_side_summary(
    conn: Any,
    source: str,
    *,
    brand: str | None = None,
    department: str | None = None,
    category: str | None = None,
    currency: str | None = None,
    as_of: date | datetime | str | None = None,
) -> list[AskSideSummary]:
    """Latest active asking-price distributions, partitioned by currency.

    The query intentionally does not select or reference ``sold_price``.
    Without a currency filter, separate rows are returned per currency rather
    than creating a mixed-currency distribution.
    """
    clauses = [
        "lower(latest.source) = lower(?)",
        "lower(latest.status) = 'active'",
        "latest.asking_price IS NOT NULL",
        "latest.currency IS NOT NULL",
    ]
    params: list[Any] = [_as_of(as_of), source]
    if brand is not None:
        clauses.append("lower(COALESCE(l.brand, l.brand_raw)) = lower(?)")
        params.append(brand)
    if department is not None:
        clauses.append("lower(l.department) = lower(?)")
        params.append(department)
    if category is not None:
        clauses.append("lower(l.category) = lower(?)")
        params.append(category)
    if currency is not None:
        clauses.append("upper(latest.currency) = upper(?)")
        params.append(currency)

    rows = conn.execute(
        _latest_cte()
        + f"""
        SELECT latest.source, upper(latest.currency) AS currency, count(*),
               min(latest.asking_price),
               percentile_cont(0.25) WITHIN GROUP (ORDER BY latest.asking_price),
               percentile_cont(0.50) WITHIN GROUP (ORDER BY latest.asking_price),
               percentile_cont(0.75) WITHIN GROUP (ORDER BY latest.asking_price),
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latest.asking_price),
               max(latest.asking_price)
        FROM latest
        JOIN resale_listings AS l
          ON l.source = latest.source
         AND l.listing_id = latest.listing_id
        WHERE {" AND ".join(clauses)}
        GROUP BY latest.source, upper(latest.currency)
        ORDER BY latest.source, currency
        """,
        params,
    ).fetchall()
    return [
        AskSideSummary(
            source=str(row_source),
            currency=str(row_currency),
            listing_count=int(count),
            minimum=_decimal(minimum),
            p25=_decimal(p25),
            median=_decimal(median),
            p75=_decimal(p75),
            p95=_decimal(p95),
            maximum=_decimal(maximum),
        )
        for (
            row_source,
            row_currency,
            count,
            minimum,
            p25,
            median,
            p75,
            p95,
            maximum,
        ) in rows
    ]


__all__ = [
    "AskSideSummary",
    "CrossoverFloor",
    "DepartmentCoverage",
    "ask_side_summary",
    "crossover_floor",
    "department_coverage",
]
