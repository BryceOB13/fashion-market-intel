-- Duplicate class 3: SAME GARMENT, DIFFERENT LISTING. Candidate rows.
--
-- One row per listing worth comparing, carrying only the fields the
-- blocking key and the scorer read: the normalized identity attributes
-- from resale_listings (Unified Schema sheet) plus the latest ask and
-- status from listing_snapshots.
--
-- The price is the ASK on the latest snapshot, with its currency. It is
-- used as a similarity signal only. It is never a sale, and the scorer
-- refuses to compare two prices in different currencies rather than
-- pretending they are comparable.
--
-- statuses limits the candidate set; the default is ('active') because a
-- duplicate-flagged supply census is about listings that are currently
-- offered. exclude_platform_duplicates drops listings already flagged as
-- class 2 (same platform listing under another identity) so this pass
-- reports genuinely distinct listings rather than rediscovering an
-- identity collision as a similarity match.
--
-- Point-in-time: the latest snapshot per listing is taken at or before
-- as_of, first_observed_at is the earliest snapshot by then, and nothing
-- later is read. A listing with no snapshot by the cutoff is absent.
--
-- ROW_NUMBER in a subquery rather than QUALIFY, and = ANY(array) rather
-- than list_contains, so the same statement runs on DuckDB in tests and
-- PostgreSQL in production (merger.py precedent).
WITH latest AS (
    SELECT
        source, listing_id, status, asking_price, original_price,
        currency, observed_at
    FROM (
        SELECT
            s.source,
            s.listing_id,
            s.status,
            s.asking_price,
            s.original_price,
            s.currency,
            s.observed_at,
            row_number() OVER (
                PARTITION BY s.source, s.listing_id
                ORDER BY s.observed_at DESC
            ) AS rank_desc
        FROM listing_snapshots AS s
        WHERE s.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
    ) AS ranked
    WHERE rank_desc = 1
),
firsts AS (
    SELECT
        s.source,
        s.listing_id,
        min(s.observed_at) AS first_observed_at
    FROM listing_snapshots AS s
    WHERE s.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
    GROUP BY s.source, s.listing_id
),
flagged AS (
    SELECT DISTINCT d.source, d.listing_id
    FROM listing_duplicates AS d
    WHERE d.dup_class = 'platform_duplicate'
      AND d.decided_by IS NOT NULL
)
SELECT
    l.source,
    l.listing_id,
    l.brand,
    l.brand_raw,
    l.category,
    l.subcategory,
    l.size_normalized,
    l.size_label,
    l.condition_norm,
    l.item_name,
    l.sku_style_code,
    l.product_id,
    l.seller_id,
    l.canonical_url,
    t.status,
    CAST(t.asking_price AS DOUBLE PRECISION) AS asking_price,
    t.currency,
    t.observed_at AS last_observed_at,
    f.first_observed_at
FROM resale_listings AS l
JOIN latest AS t
    ON t.source = l.source
   AND t.listing_id = l.listing_id
JOIN firsts AS f
    ON f.source = l.source
   AND f.listing_id = l.listing_id
LEFT JOIN flagged AS d
    ON d.source = l.source
   AND d.listing_id = l.listing_id
WHERE t.status = ANY(CAST(? /*statuses*/ AS VARCHAR[]))
  AND (NOT CAST(? /*exclude_platform_duplicates*/ AS BOOLEAN) OR d.listing_id IS NULL)
ORDER BY l.source, l.listing_id;
