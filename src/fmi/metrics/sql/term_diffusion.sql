-- Metrics sheet: Term diffusion.
-- Share of channels/sources using a term plus the adoption-rate change.
-- Diffusion is the fraction of the observed channel universe that mentions
-- the entity in the current window; the adoption-rate change compares that
-- share against the prior equal-length window. Exact phrase and normalized
-- concept series are preserved upstream in fashion_terms; this template
-- aggregates entity-linked document mentions by channel.
-- Point-in-time: every published_at input is <= as_of, and the two
-- windows are equal-length trailing windows so no future coverage leaks.
WITH bounds AS (
    SELECT
        CAST(? /*as_of*/ AS TIMESTAMPTZ) AS t0,
        CAST(? /*as_of*/ AS TIMESTAMPTZ)
            - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day') AS t1,
        CAST(? /*as_of*/ AS TIMESTAMPTZ)
            - (2 * CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day') AS t2
),
mentions AS (
    SELECT
        el.entity_id,
        d.source AS channel,
        d.published_at
    FROM entity_links AS el
    JOIN cultural_documents AS d
        ON CAST(d.document_id AS VARCHAR) = el.source_object_id
    CROSS JOIN bounds AS b
    WHERE el.source_object_type = 'document'
      AND d.published_at IS NOT NULL
      AND d.published_at <= b.t0
      AND d.published_at > b.t2
),
-- The channel universe is every channel that published anything in either
-- window, so diffusion is a share of active channels, not of all history.
universe AS (
    SELECT COUNT(DISTINCT source) AS total_channels
    FROM cultural_documents AS d
    CROSS JOIN bounds AS b
    WHERE d.published_at IS NOT NULL
      AND d.published_at <= b.t0
      AND d.published_at > b.t2
),
per_entity AS (
    SELECT
        m.entity_id,
        COUNT(DISTINCT m.channel)
            FILTER (WHERE m.published_at > b.t1) AS channels_current,
        COUNT(DISTINCT m.channel)
            FILTER (WHERE m.published_at <= b.t1) AS channels_prior,
        COUNT(*) AS sample_count
    FROM mentions AS m
    CROSS JOIN bounds AS b
    GROUP BY m.entity_id
)
SELECT
    p.entity_id,
    p.channels_current,
    p.channels_prior,
    u.total_channels,
    CAST(p.channels_current AS DOUBLE PRECISION)
        / NULLIF(u.total_channels, 0) AS diffusion_share,
    CAST(p.channels_prior AS DOUBLE PRECISION)
        / NULLIF(u.total_channels, 0) AS prior_share,
    CAST(p.channels_current - p.channels_prior AS DOUBLE PRECISION)
        / NULLIF(u.total_channels, 0) AS adoption_rate_change,
    p.sample_count
FROM per_entity AS p
CROSS JOIN universe AS u
ORDER BY p.entity_id;
