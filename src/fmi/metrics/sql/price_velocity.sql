-- Metrics sheet: Price velocity.
-- Robust slope of LN(sold_price) over event time (days), from explicit
-- sale events only. Winsorized at the winsor_lo / winsor_hi percent
-- ranks per entity before the regression, with a minimum-sample guard.
-- Point-in-time: sold_at <= as_of, window (as_of - window_days, as_of].
WITH sales AS (
    SELECT
        el.entity_id,
        ln(CAST(e.sold_price AS DOUBLE PRECISION)) AS ln_price,
        extract(epoch FROM e.sold_at) / 86400.0 AS t_days
    FROM sale_events AS e
    JOIN entity_links AS el
        ON el.source_object_type IN ('listing', 'product', 'variant')
       AND el.source_object_id = e.source || ':' || coalesce(e.listing_id, e.product_id, e.variant_id)
    WHERE e.sold_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
      AND e.sold_at > CAST(? /*as_of*/ AS TIMESTAMPTZ)
          - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day')
      AND e.currency = ? /*base_currency*/
      AND e.sold_price > 0
),
ranked AS (
    SELECT
        entity_id,
        ln_price,
        t_days,
        percent_rank() OVER (
            PARTITION BY entity_id ORDER BY ln_price
        ) AS pr
    FROM sales
),
winsor_bounds AS (
    SELECT
        entity_id,
        MIN(ln_price) FILTER (WHERE pr >= CAST(? /*winsor_lo*/ AS DOUBLE PRECISION)) AS lo,
        MAX(ln_price) FILTER (WHERE pr <= CAST(? /*winsor_hi*/ AS DOUBLE PRECISION)) AS hi
    FROM ranked
    GROUP BY entity_id
)
SELECT
    r.entity_id,
    regr_slope(
        LEAST(GREATEST(r.ln_price, b.lo), b.hi),
        r.t_days
    ) AS price_velocity,
    COUNT(*) AS sample_count
FROM ranked AS r
JOIN winsor_bounds AS b
    ON b.entity_id = r.entity_id
GROUP BY r.entity_id
HAVING COUNT(*) >= CAST(? /*min_sales*/ AS INTEGER)
ORDER BY r.entity_id;
