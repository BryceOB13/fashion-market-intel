-- Metrics sheet: Median sold price.
-- MEDIAN(sold_price) in the base currency from explicit sale events only.
-- Rows priced in another currency are excluded, never guessed: currency
-- conversion happens upstream (fmi.normalize.currency) with rates dated
-- <= as_of, and this template only trusts already-base-currency rows.
-- Point-in-time rule: stratify by condition and size where sample
-- permits. GROUPING SETS emits both an overall row per entity
-- (cohort_level = 3, cohort columns NULL) and condition x size cohort
-- rows (cohort_level = 0).
WITH sales AS (
    SELECT
        el.entity_id,
        l.condition_norm,
        l.size_normalized,
        e.sold_price
    FROM sale_events AS e
    JOIN entity_links AS el
        ON el.source_object_type IN ('listing', 'product', 'variant')
       AND el.source_object_id = e.source || ':' || coalesce(e.listing_id, e.product_id, e.variant_id)
    LEFT JOIN resale_listings AS l
        ON l.source = e.source AND l.listing_id = e.listing_id
    WHERE e.sold_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
      AND e.sold_at > CAST(? /*as_of*/ AS TIMESTAMPTZ)
          - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day')
      AND e.currency = ? /*base_currency*/
      AND (? /*region*/ = 'global' OR l.region = ? /*region*/)
)
SELECT
    entity_id,
    condition_norm,
    size_normalized,
    GROUPING(condition_norm, size_normalized) AS cohort_level,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY sold_price) AS median_sold_price,
    COUNT(*) AS sample_count
FROM sales
GROUP BY GROUPING SETS (
    (entity_id),
    (entity_id, condition_norm, size_normalized)
)
ORDER BY entity_id, cohort_level DESC, condition_norm, size_normalized;
