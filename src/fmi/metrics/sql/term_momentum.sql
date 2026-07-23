-- Metrics sheet: Term momentum.
-- EWMA(term mentions) standardized against its own trailing baseline,
-- computed SEPARATELY BY CHANNEL before fusion (point-in-time rule).
-- Mentions are entity_links from a cultural document to an entity; the
-- channel is the document's source. Event time is the document
-- publication time, filtered to published_at <= as_of so no later
-- coverage leaks into an earlier signal.
--
-- Two output levels via GROUPING SETS: per (entity_id, channel) rows
-- (channel_level = 0) and a fused per-entity row (channel_level = 1,
-- channel NULL) whose value is the mean of the channel momenta.
WITH mentions AS (
    SELECT
        el.entity_id,
        d.source AS channel,
        CAST(d.published_at AS DATE) AS event_day
    FROM entity_links AS el
    JOIN cultural_documents AS d
        ON CAST(d.document_id AS VARCHAR) = el.source_object_id
    WHERE el.source_object_type = 'document'
      AND d.published_at IS NOT NULL
      AND d.published_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
      AND d.published_at > CAST(? /*as_of*/ AS TIMESTAMPTZ)
          - (CAST(? /*baseline_days*/ AS INTEGER) * INTERVAL '1 day')
),
daily AS (
    SELECT entity_id, channel, event_day, COUNT(*) AS mentions
    FROM mentions
    GROUP BY entity_id, channel, event_day
),
-- Exponentially weighted recent level versus the trailing baseline mean
-- and dispersion, per (entity, channel). Weight decays with age in days
-- from as_of at rate alpha.
weighted AS (
    SELECT
        entity_id,
        channel,
        SUM(
            mentions * power(
                1.0 - CAST(? /*alpha*/ AS DOUBLE PRECISION),
                (CAST(? /*as_of*/ AS DATE) - event_day)
            )
        ) AS ewma_level,
        AVG(CAST(mentions AS DOUBLE PRECISION)) AS baseline_mean,
        COALESCE(stddev_samp(CAST(mentions AS DOUBLE PRECISION)), 0.0) AS baseline_sd,
        SUM(mentions) AS sample_count
    FROM daily
    GROUP BY entity_id, channel
),
scored AS (
    SELECT
        entity_id,
        channel,
        (ewma_level - baseline_mean) / NULLIF(baseline_sd, 0.0) AS term_momentum,
        sample_count
    FROM weighted
)
SELECT
    entity_id,
    channel,
    GROUPING(channel) AS channel_level,
    CASE WHEN GROUPING(channel) = 1
        THEN AVG(term_momentum)
        ELSE MAX(term_momentum)
    END AS term_momentum,
    SUM(sample_count) AS sample_count
FROM scored
GROUP BY GROUPING SETS ((entity_id, channel), (entity_id))
ORDER BY entity_id, channel_level, channel;
