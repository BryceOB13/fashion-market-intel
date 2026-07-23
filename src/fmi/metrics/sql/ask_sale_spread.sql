-- Metrics sheet: Ask-sale spread.
-- (median current ask - median recent sale) / median recent sale.
-- Asks: latest active snapshot per listing observed at or before as_of
-- inside the window; asks stay asks and are never treated as sales.
-- Sales: explicit sale events strictly before as_of (never future or
-- same-instant sales). Cohorts are matched on condition x size at the
-- same GROUPING level (cohort_level 3 = overall row, 0 = stratified),
-- joined NULL-safely so only like-for-like medians are compared.
--
-- ROW_NUMBER in a subquery rather than QUALIFY, and percentile_cont
-- rather than MEDIAN, so the same statement runs on DuckDB in tests and
-- PostgreSQL in production (merger.py precedent).
WITH asks AS (
    SELECT
        el.entity_id,
        l.condition_norm,
        l.size_normalized,
        CAST(t.asking_price AS DOUBLE PRECISION) AS ask_price
    FROM (
        SELECT source, listing_id, status, asking_price, currency
        FROM (
            SELECT
                s.source,
                s.listing_id,
                s.status,
                s.asking_price,
                s.currency,
                row_number() OVER (
                    PARTITION BY s.source, s.listing_id
                    ORDER BY s.observed_at DESC
                ) AS rank_desc
            FROM listing_snapshots AS s
            WHERE s.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
              AND s.observed_at > CAST(? /*as_of*/ AS TIMESTAMPTZ)
                  - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day')
        ) AS ranked
        WHERE rank_desc = 1
    ) AS t
    JOIN resale_listings AS l
        ON l.source = t.source AND l.listing_id = t.listing_id
    JOIN entity_links AS el
        ON el.source_object_type = 'listing'
       AND el.source_object_id = t.source || ':' || t.listing_id
    WHERE t.status = 'active'
      AND t.asking_price IS NOT NULL
      AND t.currency = ? /*base_currency*/
      AND (? /*region*/ = 'global' OR l.region = ? /*region*/)
),
sales AS (
    SELECT
        el.entity_id,
        l.condition_norm,
        l.size_normalized,
        CAST(e.sold_price AS DOUBLE PRECISION) AS sold_price
    FROM sale_events AS e
    JOIN entity_links AS el
        ON el.source_object_type IN ('listing', 'product', 'variant')
       AND el.source_object_id = e.source || ':' || coalesce(e.listing_id, e.product_id, e.variant_id)
    LEFT JOIN resale_listings AS l
        ON l.source = e.source AND l.listing_id = e.listing_id
    WHERE e.sold_at < CAST(? /*as_of*/ AS TIMESTAMPTZ)
      AND e.sold_at > CAST(? /*as_of*/ AS TIMESTAMPTZ)
          - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day')
      AND e.currency = ? /*base_currency*/
      AND (? /*region*/ = 'global' OR l.region = ? /*region*/)
),
ask_cohorts AS (
    SELECT
        entity_id,
        condition_norm,
        size_normalized,
        GROUPING(condition_norm, size_normalized) AS cohort_level,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY ask_price) AS median_ask,
        COUNT(*) AS ask_count
    FROM asks
    GROUP BY GROUPING SETS (
        (entity_id),
        (entity_id, condition_norm, size_normalized)
    )
),
sale_cohorts AS (
    SELECT
        entity_id,
        condition_norm,
        size_normalized,
        GROUPING(condition_norm, size_normalized) AS cohort_level,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY sold_price) AS median_sale,
        COUNT(*) AS sale_count
    FROM sales
    GROUP BY GROUPING SETS (
        (entity_id),
        (entity_id, condition_norm, size_normalized)
    )
)
SELECT
    a.entity_id,
    a.condition_norm,
    a.size_normalized,
    a.cohort_level,
    a.median_ask,
    s.median_sale,
    a.ask_count,
    s.sale_count,
    (a.median_ask - s.median_sale) / s.median_sale AS ask_sale_spread
FROM ask_cohorts AS a
JOIN sale_cohorts AS s
    ON s.entity_id = a.entity_id
   AND s.cohort_level = a.cohort_level
   AND s.condition_norm IS NOT DISTINCT FROM a.condition_norm
   AND s.size_normalized IS NOT DISTINCT FROM a.size_normalized
WHERE s.median_sale > 0
ORDER BY a.entity_id, a.cohort_level DESC, a.condition_norm, a.size_normalized;
