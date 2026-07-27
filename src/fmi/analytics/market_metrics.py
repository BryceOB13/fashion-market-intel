"""Read-only point-in-time market metrics over Grailed listing snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class PriceDistribution:
    count: int
    minimum: Decimal | None
    p25: Decimal | None
    median: Decimal | None
    p75: Decimal | None
    p95: Decimal | None
    maximum: Decimal | None
    currency: str | None = None


@dataclass(frozen=True)
class ConditionPremium:
    condition_raw: str | None
    listing_count: int
    median_ask: Decimal
    overall_median: Decimal
    premium_ratio: Decimal | None
    currency: str | None = None


@dataclass(frozen=True)
class BrandLeaderboardRow:
    brand: str
    listing_count: int
    median_ask: Decimal | None
    price_dispersion: Decimal | None
    distinct_sellers: int
    currency: str | None = None


@dataclass(frozen=True)
class SellerConcentration:
    brand: str | None
    listing_count: int
    distinct_sellers: int
    gini: Decimal | None
    top_1_share: Decimal | None
    top_5_share: Decimal | None
    top_10_share: Decimal | None


@dataclass(frozen=True)
class CategorySpreadRow:
    category_path: str
    listing_count: int
    median_ask: Decimal


def _as_of(value: date | datetime | str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, time.max, tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _columns(conn: Any, table: str) -> set[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE lower(table_name) = lower(?)",
        [table],
    ).fetchall()
    return {str(row[0]) for row in rows}


def _identity_expressions(conn: Any) -> tuple[str, str, str]:
    columns = _columns(conn, "resale_listings")
    brand = "COALESCE(l.brand, l.brand_raw)" if "brand_raw" in columns else "l.brand"
    condition = "l.condition_raw" if "condition_raw" in columns else "l.condition_norm"
    if "category_path" in columns:
        category = "CAST(l.category_path AS VARCHAR)"
    elif "source_category_path" in columns:
        category = "CAST(l.source_category_path AS VARCHAR)"
    elif "subcategory" in columns:
        category = (
            "CASE WHEN l.subcategory IS NULL OR l.subcategory = '' THEN l.category "
            "ELSE concat(l.category, ' > ', l.subcategory) END"
        )
    else:
        category = "l.category"
    return brand, condition, category


def _latest_cte(brand_prefilter: str | None = None) -> str:
    """Latest-snapshot CTE, optionally restricted to one brand's listings.

    ``brand_prefilter`` is a brand SQL expression (over alias ``l``); passing it
    adds one ``?`` immediately after the ``as_of`` parameter. The prefilter
    exists purely for cost: ranking every Grailed snapshot to answer a
    single-brand question re-sorts millions of rows to discard 99% of them.
    Restricting to the brand's listings BEFORE ranking is safe because
    ROW_NUMBER partitions by listing_id, so dropping whole listings cannot
    change any surviving listing's rank.

    Status is deliberately NOT filtered here. Filtering ``status`` before
    ranking would resurrect a sold listing's older active snapshot as rank 1;
    callers must test ``latest.status`` after ranking instead.
    """
    # source is a controlled vocabulary written by the adapters (each
    # declares SOURCE = "Grailed" etc.), so the match is exact: wrapping
    # the column in lower() would defeat the
    # idx_listing_snapshots_source_status_observed index. Calibration
    # 2026-08-05, live Neon: distinct sources are exactly {'Grailed',
    # 'Poshmark', 'GOAT', 'Vinted', 'SSENSE'} -- one spelling each.
    # brand, by contrast, is seller-typed free text and keeps lower().
    prefilter = ""
    if brand_prefilter is not None:
        prefilter = f"""
          AND s.listing_id IN (
              SELECT l.listing_id FROM resale_listings AS l
              WHERE l.source = 'Grailed'
                AND lower({brand_prefilter}) = lower(?)
          )"""
    return f"""
    WITH ranked AS (
        SELECT s.*,
               ROW_NUMBER() OVER (
                   PARTITION BY s.listing_id ORDER BY s.observed_at DESC
               ) AS rank_desc
        FROM listing_snapshots AS s
        WHERE s.source = 'Grailed'
          AND s.observed_at <= CAST(? AS TIMESTAMPTZ){prefilter}
    ), latest AS (
        SELECT * FROM ranked WHERE rank_desc = 1
    )
    """


# Every metric below reads ACTIVE supply: the sold-index backfill writes
# status='sold' snapshots into the same table, and without this test a brand
# "leaderboard" would count listings that left the market months ago. NULL
# status is excluded too -- unknown status is not evidence of active supply.
_ACTIVE = "lower(latest.status) = 'active'"


def _filters(brand: str | None, category: str | None, currency: str | None,
             brand_expr: str, category_expr: str) -> tuple[str, list[Any]]:
    clauses = ["latest.asking_price IS NOT NULL", _ACTIVE]
    params: list[Any] = []
    if brand is not None:
        clauses.append(f"lower({brand_expr}) = lower(?)")
        params.append(brand)
    if category is not None:
        clauses.append(f"lower({category_expr}) = lower(?)")
        params.append(category)
    if currency is not None:
        clauses.append("upper(latest.currency) = upper(?)")
        params.append(currency)
    return " AND ".join(clauses), params


def price_distribution(
    conn: Any,
    brand: str | None = None,
    category: str | None = None,
    *,
    currency: str | None = None,
    as_of: date | datetime | str | None = None,
) -> PriceDistribution:
    """Ask-price quantiles from each listing's latest Grailed snapshot.

    Pass ``currency`` for any decision-facing output. ``None`` remains
    available for legacy coverage counts, but must not be described as a
    monetary distribution when the source contains more than one currency.
    """
    brand_expr, _condition_expr, category_expr = _identity_expressions(conn)
    if currency is not None and "currency" not in _columns(conn, "listing_snapshots"):
        raise ValueError("currency filter requested but listing_snapshots has no currency column")
    where, params = _filters(brand, category, currency, brand_expr, category_expr)
    cte_params: list[Any] = [_as_of(as_of)]
    if brand is not None:
        cte_params.append(brand)
    row = conn.execute(
        _latest_cte(brand_expr if brand is not None else None)
        + f"""
        SELECT count(*), min(latest.asking_price),
               percentile_cont(0.25) WITHIN GROUP (ORDER BY latest.asking_price),
               percentile_cont(0.50) WITHIN GROUP (ORDER BY latest.asking_price),
               percentile_cont(0.75) WITHIN GROUP (ORDER BY latest.asking_price),
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latest.asking_price),
               max(latest.asking_price)
        FROM latest
        JOIN resale_listings AS l
          ON l.source = latest.source
         AND l.listing_id = latest.listing_id
        WHERE {where}
        """,
        [*cte_params, *params],
    ).fetchone()
    return PriceDistribution(
        int(row[0]), *(_decimal(value) for value in row[1:]),
        currency=currency.upper() if currency else None,
    )


def condition_premium(
    conn: Any,
    brand: str,
    *,
    currency: str | None = None,
    as_of: date | datetime | str | None = None,
) -> list[ConditionPremium]:
    """Median ask by source condition and its ratio to the brand median."""
    brand_expr, condition_expr, _category_expr = _identity_expressions(conn)
    if currency is not None and "currency" not in _columns(conn, "listing_snapshots"):
        raise ValueError("currency filter requested but listing_snapshots has no currency column")
    currency_clause = "AND upper(latest.currency) = upper(?)" if currency else ""
    rows = conn.execute(
        _latest_cte(brand_expr)
        + f"""
        SELECT {condition_expr} AS condition_raw,
               count(*) AS listing_count,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY latest.asking_price) AS median_ask
        FROM latest
        JOIN resale_listings AS l
          ON l.source = latest.source
         AND l.listing_id = latest.listing_id
        WHERE latest.asking_price IS NOT NULL
          AND {_ACTIVE}
          AND lower({brand_expr}) = lower(?)
          {currency_clause}
        GROUP BY {condition_expr}
        ORDER BY condition_raw NULLS LAST
        """,
        [_as_of(as_of), brand, brand, *([currency] if currency else [])],
    ).fetchall()
    if not rows:
        return []
    overall = price_distribution(
        conn, brand=brand, currency=currency, as_of=as_of
    ).median
    assert overall is not None
    result: list[ConditionPremium] = []
    for condition, count, median in rows:
        median_ask = _decimal(median)
        assert median_ask is not None
        ratio = median_ask / overall if overall > 0 else None
        result.append(ConditionPremium(
            condition, int(count), median_ask, overall, ratio,
            currency.upper() if currency else None,
        ))
    return result


def brand_leaderboard(
    conn: Any,
    limit: int = 50,
    *,
    currency: str | None = None,
    as_of: date | datetime | str | None = None,
) -> list[BrandLeaderboardRow]:
    """Rank brands by latest-snapshot listing count, then median ask."""
    if limit < 0:
        raise ValueError("limit must not be negative")
    if currency is not None and "currency" not in _columns(conn, "listing_snapshots"):
        raise ValueError("currency filter requested but listing_snapshots has no currency column")
    brand_expr, _condition_expr, _category_expr = _identity_expressions(conn)
    currency_clause = "AND upper(latest.currency) = upper(?)" if currency else ""
    rows = conn.execute(
        _latest_cte()
        + f"""
        SELECT {brand_expr} AS brand,
               count(*) AS listing_count,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY latest.asking_price)
                   FILTER (WHERE latest.asking_price IS NOT NULL) AS median_ask,
               percentile_cont(0.25) WITHIN GROUP (ORDER BY latest.asking_price)
                   FILTER (WHERE latest.asking_price IS NOT NULL) AS p25,
               percentile_cont(0.75) WITHIN GROUP (ORDER BY latest.asking_price)
                   FILTER (WHERE latest.asking_price IS NOT NULL) AS p75,
               count(DISTINCT l.seller_id) AS distinct_sellers
        FROM latest
        JOIN resale_listings AS l
          ON l.source = latest.source
         AND l.listing_id = latest.listing_id
        WHERE {brand_expr} IS NOT NULL
          AND {_ACTIVE}
          {currency_clause}
        GROUP BY {brand_expr}
        ORDER BY listing_count DESC, median_ask DESC NULLS LAST, brand
        LIMIT ?
        """,
        [_as_of(as_of), *([currency] if currency else []), int(limit)],
    ).fetchall()
    out: list[BrandLeaderboardRow] = []
    for brand, count, median, p25, p75, sellers in rows:
        p25_decimal, p75_decimal = _decimal(p25), _decimal(p75)
        dispersion = (
            p75_decimal / p25_decimal
            if p25_decimal is not None and p25_decimal > 0 and p75_decimal is not None
            else None
        )
        out.append(
            BrandLeaderboardRow(
                str(brand), int(count), _decimal(median), dispersion, int(sellers),
                currency.upper() if currency else None,
            )
        )
    return out


def _share(counts: list[int], top_n: int) -> Decimal | None:
    total = sum(counts)
    return Decimal(sum(counts[:top_n])) / Decimal(total) if total else None


def _gini(counts: list[int]) -> Decimal | None:
    if not counts:
        return None
    ascending = sorted(counts)
    total = sum(ascending)
    if total == 0:
        return None
    n = len(ascending)
    weighted = sum((index + 1) * value for index, value in enumerate(ascending))
    return (Decimal(2 * weighted) / Decimal(n * total)) - (
        Decimal(n + 1) / Decimal(n)
    )


def seller_concentration(
    conn: Any,
    brand: str | None = None,
    *,
    as_of: date | datetime | str | None = None,
) -> SellerConcentration:
    """Gini and top-seller shares over latest listings with a known seller."""
    brand_expr, _condition_expr, _category_expr = _identity_expressions(conn)
    brand_clause, cte_params, params = "", [_as_of(as_of)], []
    if brand is not None:
        brand_clause = f"AND lower({brand_expr}) = lower(?)"
        cte_params.append(brand)
        params.append(brand)
    rows = conn.execute(
        _latest_cte(brand_expr if brand is not None else None)
        + f"""
        SELECT l.seller_id, count(*) AS listing_count
        FROM latest
        JOIN resale_listings AS l
          ON l.source = latest.source
         AND l.listing_id = latest.listing_id
        WHERE l.seller_id IS NOT NULL AND {_ACTIVE} {brand_clause}
        GROUP BY l.seller_id
        ORDER BY listing_count DESC, l.seller_id
        """,
        [*cte_params, *params],
    ).fetchall()
    counts = [int(row[1]) for row in rows]
    return SellerConcentration(
        brand=brand,
        listing_count=sum(counts),
        distinct_sellers=len(counts),
        gini=_gini(counts),
        top_1_share=_share(counts, 1),
        top_5_share=_share(counts, 5),
        top_10_share=_share(counts, 10),
    )


def category_spread(
    conn: Any,
    brand: str,
    *,
    as_of: date | datetime | str | None = None,
) -> list[CategorySpreadRow]:
    """Median latest ask by source category path for one brand."""
    brand_expr, _condition_expr, category_expr = _identity_expressions(conn)
    rows = conn.execute(
        _latest_cte(brand_expr)
        + f"""
        SELECT {category_expr} AS category_path,
               count(*) AS listing_count,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY latest.asking_price)
                   AS median_ask
        FROM latest
        JOIN resale_listings AS l
          ON l.source = latest.source
         AND l.listing_id = latest.listing_id
        WHERE latest.asking_price IS NOT NULL
          AND {_ACTIVE}
          AND {category_expr} IS NOT NULL
          AND lower({brand_expr}) = lower(?)
        GROUP BY {category_expr}
        ORDER BY median_ask DESC, category_path
        """,
        [_as_of(as_of), brand, brand],
    ).fetchall()
    return [
        CategorySpreadRow(str(category), int(count), _decimal(median))
        for category, count, median in rows
    ]


__all__ = [
    "BrandLeaderboardRow",
    "CategorySpreadRow",
    "ConditionPremium",
    "PriceDistribution",
    "SellerConcentration",
    "brand_leaderboard",
    "category_spread",
    "condition_premium",
    "price_distribution",
    "seller_concentration",
]
