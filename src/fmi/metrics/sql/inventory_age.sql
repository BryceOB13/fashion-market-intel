-- Metrics sheet: Inventory age.
-- MEDIAN(as_of - listed_at) in days for active inventory, using the
-- latest snapshot per listing inside the as-of window.
-- Point-in-time rule: carry timestamp precision and exclude unknown
-- listed dates. Rows with NULL listed_at, or listed_at_precision missing
-- or 'unknown', are excluded rather than guessed; observation time is
-- never substituted for listed_at.
--
-- ROW_NUMBER in a subquery rather than QUALIFY, percentile_cont rather
-- than MEDIAN, and DATE subtraction rather than date_diff('day', ...),
-- so the same statement runs on DuckDB in tests and PostgreSQL in
-- production (merger.py precedent). DATE subtraction counts the same
-- day boundaries date_diff counted, in the same session time zone.
WITH latest AS (
    SELECT source, listing_id, status, listed_at, listed_at_precision
    FROM (
        SELECT
            s.source,
            s.listing_id,
            s.status,
            s.listed_at,
            s.listed_at_precision,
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
    percentile_cont(0.5) WITHIN GROUP (
        ORDER BY (CAST(CAST(? /*as_of*/ AS TIMESTAMPTZ) AS DATE)
                  - CAST(t.listed_at AS DATE))
    ) AS inventory_age_days,
    COUNT(*) AS sample_count,
    COUNT(*) FILTER (
        WHERE t.listed_at_precision IN ('exact', 'date')
    ) AS precise_sample_count
FROM latest AS t
JOIN resale_listings AS l
    ON l.source = t.source AND l.listing_id = t.listing_id
JOIN entity_links AS el
    ON el.source_object_type = 'listing'
   AND el.source_object_id = t.source || ':' || t.listing_id
WHERE t.status = 'active'
  AND t.listed_at IS NOT NULL
  AND COALESCE(t.listed_at_precision, 'unknown') <> 'unknown'
  AND (? /*region*/ = 'global' OR l.region = ? /*region*/)
GROUP BY el.entity_id
ORDER BY el.entity_id;
