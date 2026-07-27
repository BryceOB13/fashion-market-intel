-- Metrics sheet: the price inputs behind "Median sold price" and
-- "Ask-sale spread", exposed at listing grain so the pricing-tier engine
-- can build cohort distributions.
--
-- One row per priced listing observation, carrying the resale_listings
-- identity attributes that define a price cohort.
--
-- Placeholders are qmark with /*name*/ markers (see fmi.db.qmark): qmark
-- is the one placeholder style DuckDB and the Postgres adapter both
-- accept, and the marker names keep the binds mechanical.
--
-- Fact separation (Unified Schema sheet, Table Model sheet: asks, quotes
-- and sales are separate facts). price_basis selects exactly one of two
-- structurally separate CTEs:
--   'ask'  reads listing_snapshots.asking_price only, from the latest
--          in-window snapshot per listing, and only when that snapshot
--          says status = 'active'. listing_snapshots.sold_price is never
--          read here.
--   'sold' reads sale_events.sold_price only, the explicit
--          evidence-backed transaction fact.
-- A sale is never inferred from an ask, and a 'sold' status on a snapshot
-- is not a sale: without a sale_events row it contributes no sold price.
--
-- Point-in-time rule: every event-time input is filtered to <= as_of
-- (snapshot observed_at for asks, sold_at for sales). window_start is
-- optional; when supplied only observations strictly after it are used,
-- which gives the rolling windows the tier-migration comparison needs.
-- Currency is not converted here: only rows already denominated in
-- base_currency are admitted, matching the metrics templates.
--
-- Non-positive prices are dropped: a zero or negative price is not a
-- market price, and admitting one would corrupt every ratio and log
-- transform downstream. The drop is a filter, never a substitution.
WITH ask_obs AS (
    SELECT
        t.source,
        t.listing_id,
        CAST(t.asking_price AS DOUBLE PRECISION) AS price,
        t.observed_at AS priced_at
    FROM (
        -- ROW_NUMBER in a subquery rather than QUALIFY so the same
        -- statement parses on DuckDB and PostgreSQL (merger.py precedent).
        SELECT
            s.source,
            s.listing_id,
            s.observed_at,
            s.status,
            s.asking_price,
            s.currency,
            row_number() OVER (
                PARTITION BY s.source, s.listing_id
                ORDER BY s.observed_at DESC
            ) AS rank_desc
        FROM listing_snapshots AS s
        WHERE s.observed_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
          AND (CAST(? /*window_start*/ AS TIMESTAMPTZ) IS NULL
               OR s.observed_at > CAST(? /*window_start*/ AS TIMESTAMPTZ))
    ) AS t
    WHERE t.rank_desc = 1
      AND ? /*price_basis*/ = 'ask'
      AND t.status = 'active'
      AND t.asking_price IS NOT NULL
      AND t.currency = ? /*base_currency*/
),
sold_obs AS (
    SELECT
        e.source,
        e.listing_id,
        CAST(e.sold_price AS DOUBLE PRECISION) AS price,
        e.sold_at AS priced_at
    FROM sale_events AS e
    WHERE ? /*price_basis*/ = 'sold'
      AND e.listing_id IS NOT NULL
      AND e.sold_price IS NOT NULL
      AND e.currency = ? /*base_currency*/
      AND e.sold_at <= CAST(? /*as_of*/ AS TIMESTAMPTZ)
      AND (CAST(? /*window_start*/ AS TIMESTAMPTZ) IS NULL
           OR e.sold_at > CAST(? /*window_start*/ AS TIMESTAMPTZ))
),
priced AS (
    SELECT * FROM ask_obs
    UNION ALL
    SELECT * FROM sold_obs
)
SELECT
    p.source,
    p.listing_id,
    l.brand,
    l.category,
    l.subcategory,
    l.size_normalized,
    l.condition_norm,
    p.price,
    p.priced_at
FROM priced AS p
JOIN resale_listings AS l
    ON l.source = p.source
   AND l.listing_id = p.listing_id
WHERE p.price > 0
ORDER BY l.category, p.price, p.source, p.listing_id;
