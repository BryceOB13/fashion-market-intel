-- The high-level answer to "what is hot right now", hottest first.
--
-- Reads the materialized hotness_daily slice for one grain and region as of
-- one date. This is the queryable surface behind fmi.rank.rollups; it does
-- no arithmetic of its own so the ranking a caller sees is exactly the
-- ranking that was computed and stored point-in-time.
--
-- Point-in-time rule: as_of_date is an equality filter, never a range, so
-- a row written for a later date cannot appear in an earlier answer. Each
-- stored row was itself computed only from observations at or before its
-- own cutoff (see fmi.rank.hotness).
--
-- $region = 'global' is a stored value, not a wildcard: the global slice is
-- computed separately from any regional slice, so it is selected by
-- equality like any other region.
SELECT
    entity_key,
    entity_label,
    grain,
    region,
    as_of_date,
    hotness,
    sample_count,
    low_sample,
    weights_version,
    components_json
FROM hotness_daily
WHERE as_of_date = CAST($as_of AS DATE)
  AND grain = $grain
  AND region = $region
ORDER BY hotness DESC, sample_count DESC, entity_key;
