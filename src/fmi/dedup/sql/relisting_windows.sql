-- Duplicate class 4: RELISTING CHAIN. Per-listing active windows.
--
-- One row per listing carrying the facts a chain needs: who listed it, the
-- window over which it was observed ACTIVE, the last ask seen while it was
-- active, and the terminal state of the listing at the cutoff.
--
-- Two columns exist purely to keep the workbook's fact separation intact,
-- and the chain builder refuses to link a predecessor for which either is
-- non-zero:
--
--   sold_status_count  snapshots whose status was 'sold';
--   sale_event_count   explicit, evidence-backed rows in sale_events.
--
-- A listing that disappears and reappears is a supply-side identity fact.
-- It is NOT a sale. The workbook forbids deriving a sale from an ask, a
-- status label or a delisting, so a disappearance produces a relisting
-- link and nothing else; a listing that actually sold ends its chain
-- instead of continuing it.
--
-- Point-in-time: every window, terminal state, ask and sale count is
-- computed from rows at or before as_of.
--
-- ROW_NUMBER in subqueries rather than QUALIFY so the same statement runs
-- on DuckDB in tests and PostgreSQL in production (merger.py precedent).
WITH scoped AS (
    SELECT *
    FROM listing_snapshots
    WHERE observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
),
windows AS (
    SELECT
        source,
        listing_id,
        min(CASE WHEN status = 'active' THEN observed_at END) AS first_active_at,
        max(CASE WHEN status = 'active' THEN observed_at END) AS last_active_at,
        min(observed_at) AS first_observed_at,
        max(observed_at) AS last_observed_at,
        count(*) AS snapshot_count,
        count(*) FILTER (WHERE status = 'sold') AS sold_status_count
    FROM scoped
    GROUP BY source, listing_id
),
terminal AS (
    SELECT source, listing_id, terminal_status, terminal_observed_at
    FROM (
        SELECT
            source,
            listing_id,
            status AS terminal_status,
            observed_at AS terminal_observed_at,
            row_number() OVER (
                PARTITION BY source, listing_id
                ORDER BY observed_at DESC
            ) AS rank_desc
        FROM scoped
    ) AS ranked
    WHERE rank_desc = 1
),
active_ask AS (
    SELECT source, listing_id, active_asking_price, active_currency
    FROM (
        SELECT
            source,
            listing_id,
            CAST(asking_price AS DOUBLE PRECISION) AS active_asking_price,
            currency AS active_currency,
            row_number() OVER (
                PARTITION BY source, listing_id
                ORDER BY observed_at DESC
            ) AS rank_desc
        FROM scoped
        WHERE status = 'active'
          AND asking_price IS NOT NULL
    ) AS ranked
    WHERE rank_desc = 1
),
sales AS (
    SELECT
        source,
        listing_id,
        count(*) AS sale_event_count
    FROM sale_events
    WHERE listing_id IS NOT NULL
      AND sold_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
    GROUP BY source, listing_id
)
SELECT
    l.source,
    l.listing_id,
    l.seller_id,
    l.brand,
    l.category,
    l.subcategory,
    l.size_normalized,
    l.item_name,
    l.sku_style_code,
    w.first_active_at,
    w.last_active_at,
    w.first_observed_at,
    w.last_observed_at,
    w.snapshot_count,
    w.sold_status_count,
    t.terminal_status,
    t.terminal_observed_at,
    a.active_asking_price,
    a.active_currency,
    coalesce(s.sale_event_count, 0) AS sale_event_count
FROM resale_listings AS l
JOIN windows AS w
    ON w.source = l.source
   AND w.listing_id = l.listing_id
LEFT JOIN terminal AS t
    ON t.source = l.source
   AND t.listing_id = l.listing_id
LEFT JOIN active_ask AS a
    ON a.source = l.source
   AND a.listing_id = l.listing_id
LEFT JOIN sales AS s
    ON s.source = l.source
   AND s.listing_id = l.listing_id
WHERE w.first_active_at IS NOT NULL
ORDER BY l.source, l.seller_id, w.first_active_at, l.listing_id;
