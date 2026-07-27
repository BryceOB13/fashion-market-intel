-- Duplicate class 1: REDUNDANT OBSERVATION.
--
-- Unified Schema sheet, raw_observations: content_sha256 is the "hash of
-- normalized raw payload", and Collection Standard step 8 makes that hash
-- the payload identity written before an observation may be marked
-- successful. Step 15 then requires recapturing at least 5% of pages in
-- the same pinned profile, whose expected outcome is an identical hash.
-- So a repeated hash is a normal, expected event and must add nothing to
-- any count.
--
-- Returns every member of every group of two or more observations that
-- share a content hash, ranked oldest first. rn = 1 is the survivor; the
-- caller flags rn > 1. Ties on observed_at break on observation_id so the
-- survivor is deterministic across runs and machines.
--
-- require_same_record_id (default true) keeps the grouping inside one
-- source record: two different records that happen to hash alike (an
-- empty page, a shared placeholder body) are a capture-quality problem,
-- not one listing seen twice. Passing false groups on the hash alone.
--
-- Point-in-time: only observations at or before as_of are considered, so
-- replaying an earlier cutoff cannot let a later observation become the
-- survivor. unknown_source fills source when the capture run is missing,
-- so a NOT NULL flag row can still carry the evidence.
WITH scoped AS (
    SELECT
        CAST(o.observation_id AS VARCHAR) AS observation_id,
        coalesce(r.source, ? /*unknown_source*/) AS source,
        o.source_record_id,
        o.source_record_type,
        o.content_sha256,
        o.observed_at,
        coalesce(o.canonical_url, o.final_url, o.requested_url) AS url
    FROM raw_observations AS o
    LEFT JOIN capture_runs AS r
        ON r.capture_id = o.capture_id
    WHERE o.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
),
scoped_keyed AS (
    SELECT
        s.*,
        CASE
            WHEN CAST(? /*require_same_record_id*/ AS BOOLEAN) THEN s.source_record_id
            ELSE ''
        END AS record_scope
    FROM scoped AS s
),
ranked AS (
    SELECT
        k.*,
        row_number() OVER w AS rn,
        count(*) OVER w AS group_size,
        first_value(k.observation_id) OVER w AS kept_observation_id,
        first_value(k.observed_at) OVER w AS kept_observed_at
    FROM scoped_keyed AS k
    WINDOW w AS (
        PARTITION BY k.content_sha256, k.record_scope
        ORDER BY k.observed_at, k.observation_id
        RANGE BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
    )
)
SELECT
    observation_id,
    source,
    source_record_id,
    source_record_type,
    content_sha256,
    record_scope,
    observed_at,
    url,
    rn,
    group_size,
    kept_observation_id,
    kept_observed_at
FROM ranked
WHERE group_size > 1
ORDER BY content_sha256, record_scope, rn;
