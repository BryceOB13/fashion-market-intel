-- Metrics sheet: Controversy-to-adoption lag.
-- Time from the first supported controversy evidence to a sustained
-- adoption threshold. Controversy onset is the earliest valid_from of a
-- 'controversial_for' relationship involving the entity. Adoption onset
-- is the earliest day on which the trailing count of entity-linked
-- document mentions reaches adoption_threshold. Negative, positive and
-- neutral stance series are kept separate upstream (evidence_spans.stance);
-- this template measures the controversy-to-adoption interval only.
-- Point-in-time: relationship validity and document publication are both
-- filtered to <= as_of, so neither onset can be set by later evidence.
WITH controversy AS (
    SELECT
        subject_entity_id AS entity_id,
        MIN(valid_from) AS first_controversy_at
    FROM fashion_relationships
    WHERE predicate = 'controversial_for'
      AND valid_from IS NOT NULL
      AND valid_from <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
    GROUP BY subject_entity_id
),
mentions AS (
    SELECT
        el.entity_id,
        CAST(d.published_at AS DATE) AS event_day
    FROM entity_links AS el
    JOIN cultural_documents AS d
        ON CAST(d.document_id AS VARCHAR) = el.source_object_id
    WHERE el.source_object_type = 'document'
      AND d.published_at IS NOT NULL
      AND d.published_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
),
daily AS (
    SELECT entity_id, event_day, COUNT(*) AS mentions
    FROM mentions
    GROUP BY entity_id, event_day
),
-- Trailing count over the sustain window ending on each observed day.
sustained AS (
    SELECT
        entity_id,
        event_day,
        SUM(mentions) OVER (
            PARTITION BY entity_id
            ORDER BY event_day
            RANGE BETWEEN (CAST(? /*sustain_days*/ AS INTEGER) * INTERVAL '1 day') PRECEDING
                      AND CURRENT ROW
        ) AS trailing_mentions
    FROM daily
),
adoption AS (
    SELECT entity_id, MIN(event_day) AS adoption_at
    FROM sustained
    WHERE trailing_mentions >= CAST(? /*adoption_threshold*/ AS INTEGER)
    GROUP BY entity_id
)
SELECT
    c.entity_id,
    c.first_controversy_at,
    a.adoption_at,
    (a.adoption_at - CAST(c.first_controversy_at AS DATE))
        AS controversy_to_adoption_lag_days
FROM controversy AS c
JOIN adoption AS a
    ON a.entity_id = c.entity_id
   AND a.adoption_at >= CAST(c.first_controversy_at AS DATE)
ORDER BY c.entity_id;
