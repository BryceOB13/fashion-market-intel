-- Metrics sheet: Volume acceleration.
-- Current log-volume growth minus prior-window log-volume growth over
-- EQUAL-length trailing windows of window_days each:
--   w0 = (as_of - 1W, as_of], w1 = (as_of - 2W, as_of - 1W],
--   w2 = (as_of - 3W, as_of - 2W]
--   acceleration = (ln1p(v0) - ln1p(v1)) - (ln1p(v1) - ln1p(v2))
-- Volumes are SUM(quantity) from explicit sale events only.
-- Point-in-time: sold_at <= as_of everywhere; no expanding windows.
WITH bounds AS (
    SELECT
        CAST(? /*as_of*/ AS TIMESTAMPTZ) AS t0,
        CAST(? /*as_of*/ AS TIMESTAMPTZ)
            - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day') AS t1,
        CAST(? /*as_of*/ AS TIMESTAMPTZ)
            - (2 * CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day') AS t2,
        CAST(? /*as_of*/ AS TIMESTAMPTZ)
            - (3 * CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day') AS t3
),
sales AS (
    SELECT
        el.entity_id,
        e.quantity,
        e.sold_at
    FROM sale_events AS e
    CROSS JOIN bounds AS b
    JOIN entity_links AS el
        ON el.source_object_type IN ('listing', 'product', 'variant')
       AND el.source_object_id = e.source || ':' || coalesce(e.listing_id, e.product_id, e.variant_id)
    LEFT JOIN resale_listings AS l
        ON l.source = e.source AND l.listing_id = e.listing_id
    WHERE e.sold_at <= b.t0
      AND e.sold_at > b.t3
      AND (? /*region*/ = 'global' OR l.region = ? /*region*/)
),
windows AS (
    SELECT
        s.entity_id,
        COALESCE(SUM(s.quantity)
            FILTER (WHERE s.sold_at > b.t1 AND s.sold_at <= b.t0), 0) AS v0,
        COALESCE(SUM(s.quantity)
            FILTER (WHERE s.sold_at > b.t2 AND s.sold_at <= b.t1), 0) AS v1,
        COALESCE(SUM(s.quantity)
            FILTER (WHERE s.sold_at > b.t3 AND s.sold_at <= b.t2), 0) AS v2,
        COUNT(*) AS sample_count
    FROM sales AS s
    CROSS JOIN bounds AS b
    GROUP BY s.entity_id
)
SELECT
    entity_id,
    (ln(1.0 + v0) - ln(1.0 + v1)) - (ln(1.0 + v1) - ln(1.0 + v2))
        AS volume_acceleration,
    ln(1.0 + v0) - ln(1.0 + v1) AS current_growth,
    ln(1.0 + v1) - ln(1.0 + v2) AS prior_growth,
    v0 AS current_volume,
    v1 AS prior_volume,
    v2 AS prior2_volume,
    sample_count
FROM windows
WHERE sample_count > 0
ORDER BY entity_id;
