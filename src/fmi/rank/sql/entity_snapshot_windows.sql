-- Hotness component input: the latest snapshot per listing per window.
--
-- One row per (source, listing_id, bucket) carrying that bucket's newest
-- snapshot. Drives four components plus the sample count:
--   price momentum          - asking_price, admitted only when the bucket's
--                             newest snapshot says status = 'active'
--   discount pressure       - original_price against that same asking_price
--   engagement velocity     - likes_count / comments_count, which are
--                             SNAPSHOT levels, so the caller differences
--                             them across buckets rather than summing them
--   supply change fallback  - the count of active listings per bucket, used
--                             only when no hub listing-count census is
--                             available
--   sample_count            - distinct listings observed in the recent or
--                             prior window
--
-- Window grid: identical to sql/entity_listing_windows.sql. Bucket k holds
-- ($as_of - (k + 1) * $window_days, $as_of - k * $window_days]; every
-- bucket is exactly $window_days long and ends at or before $as_of, so the
-- recent and prior windows can never be unequal in length.
--
-- Point-in-time rule (hard): observed_at <= $as_of on every row, and the
-- per-bucket "latest" is taken inside the bucket, so a snapshot observed
-- after $as_of is invisible and a snapshot observed after a bucket's end
-- cannot become that bucket's representative value.
--
-- Fact separation (Unified Schema / Table Model sheets): this template
-- reads ASK and ENGAGEMENT facts only. asking_price is the ask; the same
-- admission rule as analytics/sql/listing_prices.sql applies (latest
-- in-window snapshot, and only when it says status = 'active', currency
-- already denominated in $base_currency, non-positive prices dropped).
-- listing_snapshots.sold_price is never read, no sale is derived from an
-- ask or from a status label, and a 'sold' status contributes no price at
-- all. Hotness is a demand-pressure signal over asks, supply and
-- engagement; it never claims a transaction.
--
-- $region = 'global' disables the region filter.
WITH bucketed AS (
    SELECT
        s.source,
        s.listing_id,
        s.observed_at,
        s.status,
        s.asking_price,
        s.original_price,
        s.currency,
        s.likes_count,
        s.comments_count,
        CAST(floor(
            date_diff('second', s.observed_at, CAST($as_of AS TIMESTAMPTZ))
            / (CAST($window_days AS DOUBLE) * 86400.0)
        ) AS BIGINT) AS bucket
    FROM listing_snapshots AS s
    WHERE s.observed_at <= CAST($as_of AS TIMESTAMPTZ)
      AND s.observed_at > CAST($as_of AS TIMESTAMPTZ)
          - to_days(CAST($window_days AS INTEGER) * CAST($window_count AS INTEGER))
),
latest_in_bucket AS (
    SELECT *
    FROM bucketed
    QUALIFY row_number() OVER (
        PARTITION BY source, listing_id, bucket
        ORDER BY observed_at DESC
    ) = 1
)
SELECT
    t.source,
    t.listing_id,
    t.bucket,
    t.observed_at,
    t.status,
    l.brand,
    l.brand_raw,
    l.category,
    l.subcategory,
    l.size_normalized,
    l.condition_norm,
    l.region,
    CASE
        WHEN t.status = 'active'
         AND t.asking_price IS NOT NULL
         AND t.currency = $base_currency
         AND CAST(t.asking_price AS DOUBLE) > 0
        THEN CAST(t.asking_price AS DOUBLE)
    END AS ask_price,
    CASE
        WHEN t.status = 'active'
         AND t.original_price IS NOT NULL
         AND t.currency = $base_currency
         AND CAST(t.original_price AS DOUBLE) > 0
        THEN CAST(t.original_price AS DOUBLE)
    END AS original_price,
    t.likes_count,
    t.comments_count
FROM latest_in_bucket AS t
JOIN resale_listings AS l
    ON l.source = t.source
   AND l.listing_id = t.listing_id
WHERE ($region = 'global' OR l.region = $region)
ORDER BY t.bucket, t.source, t.listing_id;
