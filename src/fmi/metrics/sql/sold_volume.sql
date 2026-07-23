-- Metrics sheet: Sold volume.
-- SUM(quantity) from explicit sale events ONLY. sale_events is the only
-- input: sold-status snapshot rows without a supported sale event add
-- nothing, and asks are never converted into sales.
-- Point-in-time: sold_at <= as_of, window (as_of - window_days, as_of].
WITH sales AS (
    -- product_id and variant_id are carried through because a
    -- product-grain source has no listing_id at all, and the entity join
    -- below resolves identity across all three grains.
    SELECT e.source, e.listing_id, e.product_id, e.variant_id, e.quantity
    FROM sale_events AS e
    WHERE e.sold_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
      AND e.sold_at > CAST(? /*as_of*/ AS TIMESTAMPTZ)
          - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day')
)
SELECT
    el.entity_id,
    SUM(e.quantity) AS sold_volume,
    COUNT(*) AS sale_count
FROM sales AS e
JOIN entity_links AS el
    ON el.source_object_type IN ('listing', 'product', 'variant')
   AND el.source_object_id = e.source || ':' || coalesce(e.listing_id, e.product_id, e.variant_id)
LEFT JOIN resale_listings AS l
    ON l.source = e.source AND l.listing_id = e.listing_id
WHERE (? /*region*/ = 'global' OR l.region = ? /*region*/)
GROUP BY el.entity_id
ORDER BY el.entity_id;
