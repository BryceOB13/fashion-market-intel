-- Metrics sheet: Volatility.
-- Robust dispersion (MAD) of LN(sold_price) from explicit sale events
-- only, with a sample-size flag: sample_count is always reported and
-- entities under min_samples are suppressed.
-- Point-in-time: sold_at <= as_of, window (as_of - window_days, as_of].
WITH sales AS (
    SELECT
        el.entity_id,
        ln(CAST(e.sold_price AS DOUBLE PRECISION)) AS ln_price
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
med AS (
    SELECT entity_id, percentile_cont(0.5) WITHIN GROUP (ORDER BY ln_price) AS m
    FROM sales
    GROUP BY entity_id
)
SELECT
    s.entity_id,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY ABS(s.ln_price - med.m)) AS volatility,
    COUNT(*) AS sample_count
FROM sales AS s
JOIN med
    ON med.entity_id = s.entity_id
GROUP BY s.entity_id
HAVING COUNT(*) >= CAST(? /*min_samples*/ AS INTEGER)
ORDER BY s.entity_id;
