-- Active listing supply, naive versus duplicate-excluded.
--
-- Metrics sheet, Active supply: COUNT(DISTINCT listing_id) where status is
-- 'active', taken from the latest snapshot per listing at or before the
-- cutoff. This template adds the deduplication anti-join the sheet's
-- definition implies once one platform listing can be held under several
-- identities: a duplicate group must contribute one unit of supply, not
-- one per identity.
--
-- The anti-join reads flags, never deletions, so both numbers are
-- available from the same evidence:
--
--   naive_active_listings    every active source + listing_id;
--   deduped_active_listings  minus listings carrying a duplicate flag in
--                            exclude_classes;
--   excluded_listings        the difference.
--
-- require_decided true (the default) counts a listing that is only an
-- unreviewed same-garment CANDIDATE, because an undecided candidate is not
-- yet a reason to drop supply. The surviving member of every group is
-- absent from listing_duplicates by construction, so a group is never
-- excluded to zero.
--
-- Point-in-time: the latest snapshot per listing is taken at or before
-- as_of and nothing later is read.
--
-- ROW_NUMBER in a subquery rather than QUALIFY, and = ANY(array) rather
-- than list_contains, so the same statement runs on DuckDB in tests and
-- PostgreSQL in production (merger.py precedent).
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
    ) AS ranked
    WHERE rank_desc = 1
),
active AS (
    SELECT source, listing_id
    FROM latest
    WHERE status = 'active'
),
flagged AS (
    SELECT DISTINCT d.source, d.listing_id
    FROM listing_duplicates AS d
    WHERE d.dup_class = ANY(CAST(? /*exclude_classes*/ AS VARCHAR[]))
      AND (NOT CAST(? /*require_decided*/ AS BOOLEAN) OR d.decided_by IS NOT NULL)
)
SELECT
    count(*) AS naive_active_listings,
    count(*) FILTER (WHERE f.listing_id IS NULL) AS deduped_active_listings,
    count(*) FILTER (WHERE f.listing_id IS NOT NULL) AS excluded_listings
FROM active AS a
LEFT JOIN flagged AS f
    ON f.source = a.source
   AND f.listing_id = a.listing_id;
