-- Hotness component input: when each listing was FIRST observed, placed on
-- the equal-length window grid that ends at $as_of.
--
-- Drives the new-listing velocity component and supplies the identity
-- attributes the ranker keys entities on (brand, category, cohort).
--
-- Window grid (Metrics sheet point-in-time rule for acceleration metrics:
-- "Use equal-length trailing windows"): bucket k holds event times in
--   ($as_of - (k + 1) * $window_days, $as_of - k * $window_days]
-- so bucket 0 is the recent window, bucket 1 the prior window and higher
-- buckets are the entity's own trailing baseline. Every bucket is exactly
-- $window_days long and every bucket ends at or before $as_of.
--
-- Point-in-time rule (hard): first_seen_at is the minimum observation time
-- over observations at or before $as_of ONLY. Because the aggregate is a
-- minimum over a set that can only grow forward in time, planting an
-- observation after $as_of cannot change any first_seen_at computed here,
-- and cannot make an already-known listing look new.
--
-- The first_seen scan is deliberately NOT restricted to the window span:
-- a listing first observed long before the span must not be counted as new
-- just because it was observed again inside the span. Callers filter on
-- first_seen_bucket instead.
--
-- Observation time is listing_snapshots.observed_at (page evidence) or,
-- for sales-only imports that never produced a snapshot,
-- sale_events.sold_at, matching analytics/sql/cluster_members.sql. No sale
-- is inferred anywhere here: sold_at is read only as proof that the
-- listing was known by that time.
--
-- $region = 'global' disables the region filter (metrics template style).
WITH observed AS (
    SELECT s.source, s.listing_id, s.observed_at AS observed_at
    FROM listing_snapshots AS s
    WHERE s.observed_at <= CAST($as_of AS TIMESTAMPTZ)
    UNION ALL
    SELECT e.source, e.listing_id, e.sold_at AS observed_at
    FROM sale_events AS e
    WHERE e.listing_id IS NOT NULL
      AND e.sold_at <= CAST($as_of AS TIMESTAMPTZ)
),
first_seen AS (
    SELECT
        source,
        listing_id,
        min(observed_at) AS first_seen_at,
        max(observed_at) AS last_seen_at,
        count(*) AS observation_count
    FROM observed
    GROUP BY source, listing_id
)
SELECT
    l.source,
    l.listing_id,
    l.brand,
    l.brand_raw,
    l.category,
    l.subcategory,
    l.size_normalized,
    l.condition_norm,
    l.region,
    f.first_seen_at,
    f.last_seen_at,
    f.observation_count,
    CAST(floor(
        date_diff('second', f.first_seen_at, CAST($as_of AS TIMESTAMPTZ))
        / (CAST($window_days AS DOUBLE) * 86400.0)
    ) AS BIGINT) AS first_seen_bucket
FROM resale_listings AS l
JOIN first_seen AS f
    ON f.source = l.source
   AND f.listing_id = l.listing_id
WHERE ($region = 'global' OR l.region = $region)
ORDER BY l.source, l.listing_id;
