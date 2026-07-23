-- Metrics sheet: Sell-through.
-- sold units / (opening active inventory + new listings), on listing
-- cohorts scoped per entity. Sold units come from sale_events ONLY.
-- Opening active inventory: latest snapshot per listing at the window
-- start, status = 'active'. New listings: listings first observed inside
-- the window (first snapshot time, never observation time as listed_at).
-- Point-in-time: every observed_at and sold_at input is <= as_of.
--
-- ROW_NUMBER in a subquery rather than QUALIFY so the same statement runs
-- on DuckDB in tests and PostgreSQL in production (merger.py precedent).
WITH bounds AS (
    SELECT
        CAST(? /*as_of*/ AS TIMESTAMPTZ) AS as_of_ts,
        CAST(? /*as_of*/ AS TIMESTAMPTZ)
            - (CAST(? /*window_days*/ AS INTEGER) * INTERVAL '1 day') AS window_start
),
links AS (
    -- Supply side: opening inventory and new listings are listing-grain by
    -- definition, so this stays restricted to listing links.
    SELECT el.source_object_id, el.entity_id
    FROM entity_links AS el
    WHERE el.source_object_type = 'listing'
),
sale_links AS (
    -- Sale side: the Unified Schema makes sale_events.listing_id nullable
    -- "for aggregate-only sources" and product_id the key "used for
    -- product-grained data". A product-grain source (StockX, GOAT, an
    -- aggregate API) therefore has no listing_id at all, and joining it on
    -- listing identity silently matches nothing, which reads as zero sales
    -- rather than as an unsupported grain.
    SELECT el.source_object_id, el.entity_id
    FROM entity_links AS el
    WHERE el.source_object_type IN ('listing', 'product', 'variant')
),
opening AS (
    SELECT
        lk.entity_id,
        COUNT(DISTINCT t.source || ':' || t.listing_id) AS opening_active
    FROM (
        SELECT source, listing_id, status
        FROM (
            SELECT
                s.source,
                s.listing_id,
                s.status,
                row_number() OVER (
                    PARTITION BY s.source, s.listing_id
                    ORDER BY s.observed_at DESC
                ) AS rank_desc
            FROM listing_snapshots AS s
            CROSS JOIN bounds AS b
            WHERE s.observed_at <= b.window_start
        ) AS ranked
        WHERE rank_desc = 1
    ) AS t
    JOIN resale_listings AS l
        ON l.source = t.source AND l.listing_id = t.listing_id
    JOIN links AS lk
        ON lk.source_object_id = t.source || ':' || t.listing_id
    WHERE t.status = 'active'
      AND (? /*region*/ = 'global' OR l.region = ? /*region*/)
    GROUP BY lk.entity_id
),
new_listings AS (
    SELECT
        lk.entity_id,
        COUNT(*) AS new_listings
    FROM (
        SELECT s.source, s.listing_id, MIN(s.observed_at) AS first_seen
        FROM listing_snapshots AS s
        CROSS JOIN bounds AS b
        WHERE s.observed_at <= b.as_of_ts
        GROUP BY s.source, s.listing_id
    ) AS f
    CROSS JOIN bounds AS b
    JOIN resale_listings AS l
        ON l.source = f.source AND l.listing_id = f.listing_id
    JOIN links AS lk
        ON lk.source_object_id = f.source || ':' || f.listing_id
    WHERE f.first_seen > b.window_start
      AND (? /*region*/ = 'global' OR l.region = ? /*region*/)
    GROUP BY lk.entity_id
),
sold AS (
    SELECT
        lk.entity_id,
        SUM(e.quantity) AS sold_units
    FROM sale_events AS e
    CROSS JOIN bounds AS b
    JOIN sale_links AS lk
        ON lk.source_object_id = e.source || ':' || coalesce(e.listing_id, e.product_id, e.variant_id)
    LEFT JOIN resale_listings AS l
        ON l.source = e.source AND l.listing_id = e.listing_id
    WHERE e.sold_at <= b.as_of_ts
      AND e.sold_at > b.window_start
      AND (? /*region*/ = 'global' OR l.region = ? /*region*/)
    GROUP BY lk.entity_id
)
SELECT
    COALESCE(o.entity_id, n.entity_id, s.entity_id) AS entity_id,
    COALESCE(s.sold_units, 0) AS sold_units,
    COALESCE(o.opening_active, 0) AS opening_active,
    COALESCE(n.new_listings, 0) AS new_listings,
    CAST(COALESCE(s.sold_units, 0) AS DOUBLE PRECISION)
        / NULLIF(COALESCE(o.opening_active, 0) + COALESCE(n.new_listings, 0), 0)
        AS sell_through
FROM opening AS o
FULL OUTER JOIN new_listings AS n
    ON n.entity_id = o.entity_id
FULL OUTER JOIN sold AS s
    ON s.entity_id = COALESCE(o.entity_id, n.entity_id)
ORDER BY entity_id;
