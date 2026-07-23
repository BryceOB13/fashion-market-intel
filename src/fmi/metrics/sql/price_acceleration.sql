-- Metrics sheet: Price acceleration.
-- Change in price velocity versus the prior trailing window, on
-- EQUAL-length windows of window_days each:
--   current = (as_of - 1W, as_of], prior = (as_of - 2W, as_of - 1W]
-- Condition controls: slopes are fit within (entity, condition_norm)
-- cohorts and combined as a sample-weighted mean, and each cohort must
-- reach min_sales in BOTH windows (stable sample requirement).
-- Sale events only; sold_at <= as_of everywhere.
WITH bounds AS (
    SELECT
        CAST(? /*as_of*/ AS TIMESTAMPTZ) AS t0,
        CAST(? /*as_of*/ AS TIMESTAMPTZ)
            - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day') AS t1,
        CAST(? /*as_of*/ AS TIMESTAMPTZ)
            - (2 * CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day') AS t2
),
sales AS (
    SELECT
        el.entity_id,
        l.condition_norm,
        ln(CAST(e.sold_price AS DOUBLE PRECISION)) AS ln_price,
        extract(epoch FROM e.sold_at) / 86400.0 AS t_days,
        e.sold_at
    FROM sale_events AS e
    CROSS JOIN bounds AS b
    JOIN entity_links AS el
        ON el.source_object_type IN ('listing', 'product', 'variant')
       AND el.source_object_id = e.source || ':' || coalesce(e.listing_id, e.product_id, e.variant_id)
    LEFT JOIN resale_listings AS l
        ON l.source = e.source AND l.listing_id = e.listing_id
    WHERE e.sold_at <= b.t0
      AND e.sold_at > b.t2
      AND e.currency = ? /*base_currency*/
      AND e.sold_price > 0
),
cohorts AS (
    SELECT
        s.entity_id,
        s.condition_norm,
        regr_slope(s.ln_price, s.t_days)
            FILTER (WHERE s.sold_at > b.t1) AS slope_current,
        COUNT(*) FILTER (WHERE s.sold_at > b.t1) AS n_current,
        regr_slope(s.ln_price, s.t_days)
            FILTER (WHERE s.sold_at <= b.t1) AS slope_prior,
        COUNT(*) FILTER (WHERE s.sold_at <= b.t1) AS n_prior
    FROM sales AS s
    CROSS JOIN bounds AS b
    GROUP BY s.entity_id, s.condition_norm
)
SELECT
    entity_id,
    SUM((slope_current - slope_prior) * (n_current + n_prior))
        / SUM(n_current + n_prior) AS price_acceleration,
    SUM(n_current) AS current_sample_count,
    SUM(n_prior) AS prior_sample_count,
    COUNT(*) AS cohort_count
FROM cohorts
WHERE n_current >= CAST(? /*min_sales*/ AS INTEGER)
  AND n_prior >= CAST(? /*min_sales*/ AS INTEGER)
  AND slope_current IS NOT NULL
  AND slope_prior IS NOT NULL
GROUP BY entity_id
ORDER BY entity_id;
