-- Table Model sheet: resale_listings (identity grain, one row per
-- source + listing_id) joined to the observation history that proves the
-- listing existed by the cutoff.
--
-- Candidate members for price-cohort clustering as of as_of. The Metrics
-- sheet computes every price statistic at "cohort x region x period"
-- grain, so a listing may only join a cohort once it has been observed.
--
-- Point-in-time rule: a listing is a candidate only if it carries at
-- least one observation at or before as_of. Observation time is taken
-- from listing_snapshots.observed_at (page evidence) or, for sales-only
-- imports that never produced a snapshot, from sale_events.sold_at.
-- Nothing observed after as_of contributes, so cluster membership and
-- member_count recomputed at an earlier cutoff can never see later rows.
WITH observed AS (
    SELECT s.source, s.listing_id, s.observed_at AS observed_at
    FROM listing_snapshots AS s
    WHERE s.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
    UNION ALL
    SELECT e.source, e.listing_id, e.sold_at AS observed_at
    FROM sale_events AS e
    WHERE e.listing_id IS NOT NULL
      AND e.sold_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
)
SELECT
    l.source,
    l.listing_id,
    l.brand,
    l.category,
    l.subcategory,
    l.size_normalized,
    l.condition_norm,
    min(o.observed_at) AS first_observed_at,
    max(o.observed_at) AS last_observed_at,
    count(*) AS observation_count
FROM resale_listings AS l
JOIN observed AS o
    ON o.source = l.source
   AND o.listing_id = l.listing_id
GROUP BY
    l.source,
    l.listing_id,
    l.brand,
    l.category,
    l.subcategory,
    l.size_normalized,
    l.condition_norm
ORDER BY l.source, l.listing_id;
