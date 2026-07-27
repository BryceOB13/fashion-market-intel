-- Metrics sheet: "Collection attribution" reused as an archive-era flag,
-- plus the Unified Schema sheet collections.year field.
--
-- Returns one row per listing that carries an archive-era association:
-- the listing is linked (entity_links, source_object_type = 'listing') to
-- a fashion_entities row of entity_type = 'collection' whose collections
-- record has year < archive_before_year. The collections bridge follows
-- the convention already used by metrics/sql/collection_attribution.sql,
-- where a collection link's entity_id IS the collection_id.
--
-- Point-in-time rule (identical to collection_attribution.sql): exact-id
-- and alias links need no evidence and are always admitted. Any other
-- link method is admitted only when its supporting evidence is provably
-- available by as_of, resolved through evidence_spans to either a
-- cultural_document (published_at) or a raw_observation (observed_at). An
-- attribution that depends on later coverage, or whose evidence time
-- cannot be established, does not appear in an earlier as-of view.
--
-- min_confidence lets a caller require a minimum stored link confidence;
-- 0.0 admits every stored link and drops nothing silently.
WITH admitted_links AS (
    SELECT DISTINCT
        el.source_object_id AS listing_key,
        el.entity_id AS collection_entity_id
    FROM entity_links AS el
    JOIN fashion_entities AS ent
        ON ent.entity_id = el.entity_id
       AND ent.entity_type = 'collection'
    LEFT JOIN evidence_spans AS ev
        ON ev.evidence_id = el.evidence_id
    LEFT JOIN cultural_documents AS d
        ON d.document_id = ev.observation_or_document_id
    LEFT JOIN raw_observations AS o
        ON o.observation_id = ev.observation_or_document_id
    WHERE el.source_object_type = 'listing'
      AND el.confidence >= CAST(? /*min_confidence*/ AS DOUBLE PRECISION)
      AND (el.link_method IN ('exact_id', 'alias')
           OR (d.published_at IS NOT NULL
               AND d.published_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ))
           OR (o.observed_at IS NOT NULL
               AND o.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)))
)
SELECT
    al.listing_key,
    min(c.year) AS earliest_collection_year,
    count(DISTINCT c.collection_id) AS archive_collection_count
FROM admitted_links AS al
JOIN collections AS c
    ON c.collection_id = CAST(al.collection_entity_id AS VARCHAR)
WHERE c.year IS NOT NULL
  AND c.year < CAST(? /*archive_before_year*/ AS INTEGER)
GROUP BY al.listing_key
ORDER BY al.listing_key;
