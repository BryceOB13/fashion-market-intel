-- Metrics sheet: Collection attribution.
-- Calibrated probability that a listing or document belongs to a
-- collection. This is an entity-resolution rollup, not an event-time
-- computation: it surfaces the stored entity_links confidence for links
-- whose target entity is a collection, combining exact codes, text
-- evidence, source metadata and optional image similarity that the
-- linking layer (fmi.linking.collection_attribution) already fused into
-- the link confidence. Multiple candidate collections per object are
-- retained; the caller never silently collapses them.
-- Point-in-time: a non-exact link is admitted only when its supporting
-- evidence is provably available by as_of. Evidence can point at either a
-- cultural_document (publication time) or a raw_observation (capture time),
-- so BOTH are resolved and gated; an attribution that depends on later
-- coverage, or whose evidence time cannot be established, does not appear
-- in an earlier as-of view. Exact-id and alias links need no evidence and
-- are always included.
SELECT
    el.source_object_type,
    el.source_object_id,
    el.entity_id AS collection_id,
    ent.canonical_name AS collection_name,
    el.link_method,
    el.confidence,
    el.evidence_id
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
WHERE el.link_method IN ('exact_id', 'alias')
   OR (d.published_at IS NOT NULL
       AND d.published_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ))
   OR (o.observed_at IS NOT NULL
       AND o.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ))
ORDER BY el.source_object_type, el.source_object_id, el.confidence DESC;
