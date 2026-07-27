-- Duplicate flag census, one row per dup_class.
--
-- Reads only the derived listing_duplicates table. decided_rows are flags
-- a decider (machine pass or human reviewer) has accepted;
-- pending_review_rows are candidates still waiting on human QA
-- (Collection Standard step 16) and are never excluded from a supply count
-- while they wait.
SELECT
    dup_class,
    count(*) AS flagged_rows,
    count(DISTINCT group_id) AS groups,
    count(DISTINCT source || ':' || listing_id) AS listings,
    count(*) FILTER (WHERE decided_by IS NOT NULL) AS decided_rows,
    count(*) FILTER (WHERE decided_by IS NULL) AS pending_review_rows,
    min(confidence) AS min_confidence,
    max(confidence) AS max_confidence
FROM listing_duplicates
GROUP BY dup_class
ORDER BY dup_class;
