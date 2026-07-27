"""Term-level value intelligence over realized sales.

Which words in listing titles are associated with money actually paid --
not asked. Every statistic here is computed from sold_price on snapshots
whose status is 'sold', which is what makes the answers honest: an ask
proves a hope, a sale proves a market.

The lifecycle classifier reads each term's yearly sold-volume curve:

- ``emerging``  first seen recently, still rising
- ``spiking``   most of its lifetime volume packed into the recent peak
- ``holding``   sustained volume across years (the durable vocabulary)
- ``faded``     peaked two or more years ago and has lost most volume

These labels answer the working questions directly: "which terms hold
value" -> holding with premium >= 1; "which spike and peak quickly" ->
spiking; "which are no longer consistent with expensive items" -> faded,
or holding with premium < 1.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from statistics import median
from typing import Any

from fmi.linking.product_clusters import tokenize

# Words that describe the transaction or the platform, not the product.
_NOISE = frozenset(
    {
        "size", "sz", "new", "used", "worn", "authentic", "rare", "vintage",
        "og", "free", "shipping", "fast", "sale", "price", "firm", "obo",
        "nwt", "nwot", "ds", "vnds", "brand",
    }
)


@dataclass(frozen=True)
class TermValue:
    term: str
    n_sold: int
    median_sold: Decimal
    premium: Decimal  # median_sold / scope median; >1 earns above its scope
    first_year: int
    peak_year: int
    latest_share: Decimal  # latest-year volume / peak-year volume
    lifecycle: str


@dataclass(frozen=True)
class YearPoint:
    year: int
    n_sold: int
    median_sold: Decimal


def classify_lifecycle(
    yearly: dict[int, int], latest_year: int
) -> str:
    """Read a term's yearly sold-volume curve into a lifecycle label."""
    if not yearly:
        return "emerging"
    first = min(yearly)
    peak = max(yearly, key=lambda year: (yearly[year], year))
    total = sum(yearly.values())
    latest_volume = yearly.get(latest_year, 0)
    peak_volume = yearly[peak]

    if first >= latest_year - 1:
        # Young terms split on burst shape: a 10x jump over the debut year
        # is a spike; steady early volume is genuinely emerging.
        if peak != first and peak_volume >= 10 * yearly[first]:
            return "spiking"
        return "emerging"
    # A spike packs most of its lifetime volume into a short recent burst.
    if peak >= latest_year - 1 and peak_volume >= 0.5 * total and first >= latest_year - 3:
        return "spiking"
    if peak <= latest_year - 2 and latest_volume < 0.3 * peak_volume:
        return "faded"
    return "holding"


def _sold_rows(
    conn: Any,
    brand: str | None,
    category: str | None,
) -> list[tuple[str, Decimal, int, str | None]]:
    clauses = ["lower(s.source) = 'grailed'", "s.status = 'sold'", "s.sold_price > 0"]
    params: list[Any] = []
    if brand is not None:
        clauses.append("lower(COALESCE(l.brand, l.brand_raw)) = lower(?)")
        params.append(brand)
    if category is not None:
        clauses.append("lower(l.category) = lower(?)")
        params.append(category)
    rows = conn.execute(
        f"""
        SELECT l.item_name, s.sold_price,
               CAST(EXTRACT(YEAR FROM s.observed_at) AS INTEGER) AS sold_year,
               COALESCE(l.brand, l.brand_raw)
        FROM listing_snapshots AS s
        JOIN resale_listings AS l
          ON lower(l.source) = lower(s.source)
         AND l.listing_id = s.listing_id
        WHERE {' AND '.join(clauses)}
          AND l.item_name IS NOT NULL
        """,
        params,
    ).fetchall()
    return [
        (str(name), Decimal(str(price)), int(year), row_brand)
        for name, price, year, row_brand in rows
    ]


def term_value(
    conn: Any,
    *,
    brand: str | None = None,
    category: str | None = None,
    min_n: int = 25,
    limit: int = 40,
) -> list[TermValue]:
    """Rank title terms by realized median price within a scope.

    Scope by brand and/or category: term premiums only mean something
    against comparable goods ("box" earns nothing against Chrome Hearts;
    against Supreme it is the logo that pays).
    """
    rows = _sold_rows(conn, brand, category)
    if not rows:
        return []
    scope_median = median(price for _, price, _, _ in rows)
    latest_year = max(year for _, _, year, _ in rows)

    prices: dict[str, list[Decimal]] = defaultdict(list)
    years: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for name, price, year, row_brand in rows:
        seen: set[str] = set()
        for term in tokenize(name, row_brand if brand is not None else None):
            if term in _NOISE or len(term) < 3 or term in seen:
                continue
            seen.add(term)
            prices[term].append(price)
            years[term][year] += 1

    out: list[TermValue] = []
    for term, term_prices in prices.items():
        if len(term_prices) < min_n:
            continue
        term_median = median(term_prices)
        yearly = dict(years[term])
        peak = max(yearly, key=lambda year: (yearly[year], year))
        out.append(
            TermValue(
                term=term,
                n_sold=len(term_prices),
                median_sold=term_median,
                premium=(
                    term_median / scope_median if scope_median > 0 else Decimal(0)
                ),
                first_year=min(yearly),
                peak_year=peak,
                latest_share=(
                    Decimal(yearly.get(latest_year, 0)) / Decimal(yearly[peak])
                ),
                lifecycle=classify_lifecycle(yearly, latest_year),
            )
        )
    out.sort(key=lambda tv: (-tv.premium, -tv.n_sold, tv.term))
    return out[: max(0, int(limit))]


def term_trajectory(
    conn: Any,
    term: str,
    *,
    brand: str | None = None,
) -> list[YearPoint]:
    """Yearly sold volume and median price for one term."""
    wanted = term.strip().lower()
    if not wanted:
        return []
    rows = _sold_rows(conn, brand, None)
    by_year: dict[int, list[Decimal]] = defaultdict(list)
    for name, price, year, row_brand in rows:
        if wanted in tokenize(name, row_brand if brand is not None else None):
            by_year[year].append(price)
    return [
        YearPoint(year=year, n_sold=len(values), median_sold=median(values))
        for year, values in sorted(by_year.items())
    ]


__all__ = ["TermValue", "YearPoint", "classify_lifecycle", "term_value", "term_trajectory"]
