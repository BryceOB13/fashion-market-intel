-- Metrics sheet: Resurgence score.
-- Joint standardized price, sales, sell-through, term and chatter
-- acceleration after a dormant baseline. Requires an earlier historical
-- association and a minimum dormancy, so a first-time breakout is not
-- mislabeled as a revival.
-- Gates (all evaluated at or before as_of, no lookahead):
--   1. Historical association: at least one 'resurges_as' relationship
--      involving the entity with valid_from <= as_of, OR entity-linked
--      document mentions before the dormancy window (a prior life).
--   2. Dormancy: total sold volume plus mentions inside the dormancy
--      window (as_of - dormancy_days, as_of - window_days] is at or
--      below dormancy_max_events.
-- The score itself is the mean of the standardized acceleration
-- components read from the latest signals_daily feature row.
--
-- ROW_NUMBER in a subquery rather than QUALIFY (merger.py precedent); an
-- explicit five-term mean rather than list_avg (every term is COALESCEd,
-- so the mean over five is exact); SIMILAR TO guard + CAST rather than
-- TRY_CAST (same read-junk-as-NULL semantics, both engines parse it).
WITH latest AS (
    SELECT entity_id, region_id, signal_date, features_json
    FROM (
        SELECT
            entity_id,
            region_id,
            signal_date,
            features_json,
            row_number() OVER (
                PARTITION BY entity_id, region_id
                ORDER BY signal_date DESC
            ) AS rank_desc
        FROM signals_daily
        WHERE signal_date <= CAST(? /*as_of*/ AS DATE)
          AND as_of_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
    ) AS ranked
    WHERE rank_desc = 1
),
components AS (
    SELECT
        entity_id,
        region_id,
        signal_date,
        (
            COALESCE(CASE WHEN (features_json ->> 'price_acceleration')
                         SIMILAR TO '(NaN|-?Infinity|-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?)'
                    THEN CAST(features_json ->> 'price_acceleration' AS DOUBLE PRECISION)
                END, 0.0)
            + COALESCE(CASE WHEN (features_json ->> 'volume_acceleration')
                         SIMILAR TO '(NaN|-?Infinity|-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?)'
                    THEN CAST(features_json ->> 'volume_acceleration' AS DOUBLE PRECISION)
                END, 0.0)
            + COALESCE(CASE WHEN (features_json ->> 'sell_through_delta')
                         SIMILAR TO '(NaN|-?Infinity|-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?)'
                    THEN CAST(features_json ->> 'sell_through_delta' AS DOUBLE PRECISION)
                END, 0.0)
            + COALESCE(CASE WHEN (features_json ->> 'term_momentum')
                         SIMILAR TO '(NaN|-?Infinity|-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?)'
                    THEN CAST(features_json ->> 'term_momentum' AS DOUBLE PRECISION)
                END, 0.0)
            + COALESCE(CASE WHEN (features_json ->> 'chatter_acceleration')
                         SIMILAR TO '(NaN|-?Infinity|-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?)'
                    THEN CAST(features_json ->> 'chatter_acceleration' AS DOUBLE PRECISION)
                END, 0.0)
        ) / 5.0 AS resurgence_score
    FROM latest
),
historical_association AS (
    SELECT DISTINCT subject_entity_id AS entity_id
    FROM fashion_relationships
    WHERE predicate = 'resurges_as'
      AND (valid_from IS NULL OR valid_from <= CAST(? /*as_of*/ AS TIMESTAMPTZ))
    UNION
    SELECT DISTINCT object_entity_id AS entity_id
    FROM fashion_relationships
    WHERE predicate = 'resurges_as'
      AND (valid_from IS NULL OR valid_from <= CAST(? /*as_of*/ AS TIMESTAMPTZ))
    UNION
    SELECT DISTINCT el.entity_id
    FROM entity_links AS el
    JOIN cultural_documents AS d
        ON CAST(d.document_id AS VARCHAR) = el.source_object_id
    WHERE el.source_object_type = 'document'
      AND d.published_at IS NOT NULL
      AND d.published_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
          - (CAST(? /*dormancy_days*/ AS INTEGER) * INTERVAL '1 day')
),
dormancy AS (
    SELECT entity_id, SUM(events) AS baseline_events
    FROM (
        SELECT el.entity_id, COUNT(*) AS events
        FROM entity_links AS el
        JOIN cultural_documents AS d
            ON CAST(d.document_id AS VARCHAR) = el.source_object_id
        WHERE el.source_object_type = 'document'
          AND d.published_at > CAST(? /*as_of*/ AS TIMESTAMPTZ)
              - (CAST(? /*dormancy_days*/ AS INTEGER) * INTERVAL '1 day')
          AND d.published_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
              - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day')
        GROUP BY el.entity_id
        UNION ALL
        SELECT el.entity_id, COUNT(*) AS events
        FROM sale_events AS e
        JOIN entity_links AS el
            ON el.source_object_type IN ('listing', 'product', 'variant')
           AND el.source_object_id = e.source || ':' || coalesce(e.listing_id, e.product_id, e.variant_id)
        WHERE e.sold_at > CAST(? /*as_of*/ AS TIMESTAMPTZ)
              - (CAST(? /*dormancy_days*/ AS INTEGER) * INTERVAL '1 day')
          AND e.sold_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
              - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day')
        GROUP BY el.entity_id
    ) AS parts
    GROUP BY entity_id
)
SELECT
    c.entity_id,
    c.region_id,
    c.signal_date,
    c.resurgence_score,
    COALESCE(dm.baseline_events, 0) AS baseline_events
FROM components AS c
JOIN historical_association AS h
    ON h.entity_id = c.entity_id
LEFT JOIN dormancy AS dm
    ON dm.entity_id = c.entity_id
WHERE COALESCE(dm.baseline_events, 0) <= CAST(? /*dormancy_max_events*/ AS INTEGER)
ORDER BY c.resurgence_score DESC, c.entity_id;
