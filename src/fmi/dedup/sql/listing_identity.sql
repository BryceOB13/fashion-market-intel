-- Duplicate class 2: PLATFORM DUPLICATE, candidate rows.
--
-- One row per captured listing (Table Model sheet: resale_listings is the
-- identity grain, one row per source + listing_id) carrying everything the
-- deterministic grouping in fmi.dedup.exact needs:
--
--   canonical_url        the page URL, canonicalized in Python so tracking
--                        parameters, trailing slash, WWW or mobile host,
--                        host casing and http versus https collapse;
--   repost_id            the source's own statement that this listing
--                        replaces an earlier one (Grailed exposes
--                        repostId). The COALESCE over JSON paths below is
--                        generated from the module constant
--                        fmi.dedup.exact.REPOST_ID_JSON_PATHS and
--                        substituted into the placeholder in the repost
--                        CTE, so a new source's field is added in exactly
--                        one place;
--   payload_listing_id / url_listing_id
--                        recorded by fmi.capture.adapters.grailed when a
--                        listing page's payload id and URL id disagree,
--                        which is the same re-post fact seen from the URL;
--   first_observed_at    which member of a duplicate group survives (the
--                        earliest observed listing is the original).
--
-- The repost join folds case on source because capture_runs.source and
-- resale_listings.source can be spelled differently ("Grailed" versus
-- "grailed"); that spelling difference is itself one of the duplicate
-- edges this pass looks for.
--
-- Point-in-time: observation aggregates read only snapshots at or before
-- as_of, and with require_observation true a listing with no observation
-- by the cutoff is not a candidate at all.
WITH observed AS (
    SELECT
        s.source,
        s.listing_id,
        min(s.observed_at) AS first_observed_at,
        max(s.observed_at) AS last_observed_at,
        count(*) AS observation_count
    FROM listing_snapshots AS s
    WHERE s.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
    GROUP BY s.source, s.listing_id
),
repost AS (
    SELECT
        lower(coalesce(r.source, ? /*unknown_source*/)) AS source_folded,
        o.source_record_id AS listing_id,
        max({{repost_id_expr}}) AS repost_id,
        max(o.raw_json ->> 'listing_id_payload')
            AS payload_listing_id,
        max(o.raw_json ->> 'listing_id_from_url')
            AS url_listing_id
    FROM raw_observations AS o
    LEFT JOIN capture_runs AS r
        ON r.capture_id = o.capture_id
    WHERE o.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
      AND o.raw_json IS NOT NULL
    GROUP BY 1, 2
)
SELECT
    l.source,
    l.listing_id,
    l.canonical_url,
    l.seller_id,
    l.brand,
    l.item_name,
    l.sku_style_code,
    obs.first_observed_at,
    obs.last_observed_at,
    coalesce(obs.observation_count, 0) AS observation_count,
    rp.repost_id,
    rp.payload_listing_id,
    rp.url_listing_id
FROM resale_listings AS l
LEFT JOIN observed AS obs
    ON obs.source = l.source
   AND obs.listing_id = l.listing_id
LEFT JOIN repost AS rp
    ON rp.source_folded = lower(l.source)
   AND rp.listing_id = l.listing_id
WHERE NOT CAST(? /*require_observation*/ AS BOOLEAN)
   OR obs.first_observed_at IS NOT NULL
ORDER BY l.source, l.listing_id;
