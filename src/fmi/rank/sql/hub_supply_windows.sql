-- Hotness component input: the hub listing-count census, per window.
--
-- One hub page load reports that cohort's own total active listing count
-- ("9.6k Listings" on a Grailed designer hub, see docs/CADENCE.md and
-- fmi.capture.adapters.grailed_grid.parse_listings_count). That number is
-- the authoritative supply level for the cohort, far wider than the 40
-- cards the page renders, which makes it the right input for the supply
-- change component.
--
-- One row per (source, hub_url, bucket): the newest census reading for
-- that hub inside that window. Readings from several hubs are summed per
-- bucket by the caller, after the hub's brand and category have been folded
-- onto the entity key being ranked.
--
-- Window grid: identical to sql/entity_listing_windows.sql. Bucket k holds
-- ($as_of - (k + 1) * $window_days, $as_of - k * $window_days].
--
-- Point-in-time rule (hard): observed_at <= $as_of, and the per-bucket
-- "newest" is taken inside the bucket, so a later census reading can never
-- become an earlier window's supply level.
--
-- The census table is OPTIONAL. fmi.rank.hotness probes for it and for the
-- columns used here before running this template; when it is absent, empty
-- or shaped differently the supply component falls back to the observed
-- active-listing count and, failing that, contributes neutrally. See
-- HUB_SUPPLY_CENSUS_DDL in fmi/rank/hotness.py for the expected shape.
WITH bucketed AS (
    SELECT
        c.source,
        c.hub_url,
        c.brand,
        c.category,
        c.listings_count,
        c.observed_at,
        CAST(floor(
            date_diff('second', c.observed_at, CAST($as_of AS TIMESTAMPTZ))
            / (CAST($window_days AS DOUBLE) * 86400.0)
        ) AS BIGINT) AS bucket
    FROM hub_supply_census AS c
    WHERE c.observed_at <= CAST($as_of AS TIMESTAMPTZ)
      AND c.observed_at > CAST($as_of AS TIMESTAMPTZ)
          - to_days(CAST($window_days AS INTEGER) * CAST($window_count AS INTEGER))
      AND c.listings_count IS NOT NULL
)
SELECT
    source,
    hub_url,
    bucket,
    brand,
    category,
    CAST(listings_count AS BIGINT) AS listings_count,
    observed_at
FROM bucketed
QUALIFY row_number() OVER (
    PARTITION BY source, hub_url, bucket
    ORDER BY observed_at DESC
) = 1
ORDER BY bucket, source, hub_url;
