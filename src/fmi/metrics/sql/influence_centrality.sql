-- Metrics sheet: Influence centrality.
-- Evidence-weighted degree over time-valid relationships (a PageRank-like
-- score is a documented future extension; the portable relational form is
-- evidence-weighted degree). Edge confidence and temporal validity affect
-- the weights: only relationships valid at as_of contribute, and each
-- edge contributes its confidence.
-- Point-in-time: a relationship is valid when valid_from <= as_of (or is
-- open) and valid_to is NULL or strictly after as_of, so an edge that
-- only becomes valid later never inflates an earlier score.
WITH valid_edges AS (
    SELECT
        subject_entity_id,
        object_entity_id,
        CAST(confidence AS DOUBLE PRECISION) AS confidence
    FROM fashion_relationships
    WHERE (valid_from IS NULL OR valid_from <= CAST(? /*as_of*/ AS TIMESTAMPTZ))
      AND (valid_to IS NULL OR valid_to > CAST(? /*as_of*/ AS TIMESTAMPTZ))
),
degree AS (
    SELECT subject_entity_id AS entity_id, confidence, 1 AS is_out, 0 AS is_in
    FROM valid_edges
    UNION ALL
    SELECT object_entity_id AS entity_id, confidence, 0 AS is_out, 1 AS is_in
    FROM valid_edges
)
SELECT
    entity_id,
    SUM(confidence) AS influence_centrality,
    SUM(is_out) AS out_degree,
    SUM(is_in) AS in_degree,
    COUNT(*) AS sample_count
FROM degree
GROUP BY entity_id
ORDER BY influence_centrality DESC, entity_id;
