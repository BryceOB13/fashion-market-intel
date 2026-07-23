-- Metrics sheet: Active supply.
-- COUNT(DISTINCT listing_id) where status = 'active'.
-- Point-in-time rule: use the latest snapshot per listing inside the
-- as-of period (as_of - window_days, as_of]. Every event-time input
-- is filtered to observed_at <= as_of, so no later observation leaks in.
-- Entity scoping goes through entity_links rows of type 'listing' whose
-- source_object_id is source || ':' || listing_id.
-- region = 'global' disables the region filter.
--
-- ROW_NUMBER in a subquery rather than QUALIFY so the same statement runs
-- on DuckDB in tests and PostgreSQL in production (merger.py precedent).
WITH latest AS (
    SELECT source, listing_id, status
    FROM (
        SELECT
            s.source,
            s.listing_id,
            s.status,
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
)
SELECT
    el.entity_id,
    COUNT(DISTINCT t.source || ':' || t.listing_id) AS active_supply,
    COUNT(*) AS sample_count
FROM latest AS t
JOIN resale_listings AS l
    ON l.source = t.source AND l.listing_id = t.listing_id
JOIN entity_links AS el
    ON el.source_object_type = 'listing'
   AND el.source_object_id = t.source || ':' || t.listing_id
WHERE t.status = 'active'
  AND (? /*region*/ = 'global' OR l.region = ? /*region*/)
GROUP BY el.entity_id
ORDER BY el.entity_id;
