"""Read-only analytical views, the NL2SQL allowlist surface.

Implements the Table Model and Product Model sheets: agent-generated SQL
may only read from these v_* views, never from base tables directly.
Every view selects only from the 16 canonical tables.

Fact separation is preserved in the view layer. v_sales reads only
sale_events (explicit, evidence-backed transactions); v_market_quotes
exposes lowest_ask/highest_bid quote rows; v_active_supply exposes
currently listed supply. No view derives a sale from an ask.

Point-in-time queries filter v_listing_snapshots (the raw, as_of
filterable history) on observed_at. v_listing_snapshots_latest collapses
all history to the newest snapshot per source + listing_id and is only
correct for "now" questions, never for backtests.
"""

from __future__ import annotations

# Ordered so that dependent views are created after the views they read.
# Keys are the view names; values are idempotent CREATE OR REPLACE VIEW
# statements that reference canonical tables (or earlier views) only.
VIEW_DDL: dict[str, str] = {
    # Raw snapshot history. As-of filterable: point-in-time consumers
    # add WHERE observed_at <= <as_of> so no later observation leaks in.
    "v_listing_snapshots": """
CREATE OR REPLACE VIEW v_listing_snapshots AS
SELECT *
FROM listing_snapshots;
""",
    # Latest snapshot per source + listing_id over all history.
    "v_listing_snapshots_latest": """
CREATE OR REPLACE VIEW v_listing_snapshots_latest AS
SELECT *
FROM listing_snapshots
QUALIFY row_number() OVER (
    PARTITION BY source, listing_id
    ORDER BY observed_at DESC
) = 1;
""",
    # Listing identity attributes (slow-changing, one row per listing).
    "v_listings": """
CREATE OR REPLACE VIEW v_listings AS
SELECT *
FROM resale_listings;
""",
    # Currently listed supply: identity attributes joined to the latest
    # snapshot, restricted to status = 'active'.
    "v_active_supply": """
CREATE OR REPLACE VIEW v_active_supply AS
SELECT
    l.source,
    l.listing_id,
    l.product_id,
    l.variant_id,
    l.brand,
    l.item_name,
    l.department,
    l.category,
    l.subcategory,
    l.size_normalized,
    l.condition_norm,
    l.seller_id,
    l.seller_type,
    l.region,
    l.country_code,
    l.canonical_url,
    s.observed_at,
    s.status,
    s.listed_at,
    s.listed_at_precision,
    s.asking_price,
    s.original_price,
    s.shipping_price,
    s.currency,
    s.likes_count,
    s.comments_count
FROM resale_listings AS l
JOIN v_listing_snapshots_latest AS s
    ON s.source = l.source AND s.listing_id = l.listing_id
WHERE s.status = 'active';
""",
    # Explicit sold transactions only. sale_events rows already carry
    # evidence_observation_id lineage; asks are never converted here.
    "v_sales": """
CREATE OR REPLACE VIEW v_sales AS
SELECT
    e.sale_event_id,
    e.source,
    e.listing_id,
    e.product_id,
    e.variant_id,
    e.sold_at,
    e.sold_at_precision,
    e.sold_price,
    e.currency,
    e.quantity,
    e.evidence_observation_id,
    l.brand,
    l.item_name,
    l.department,
    l.category,
    l.subcategory,
    l.size_normalized,
    l.condition_norm,
    l.canonical_url
FROM sale_events AS e
LEFT JOIN resale_listings AS l
    ON l.source = e.source AND l.listing_id = e.listing_id;
""",
    # Market quote snapshots: rows that carry a lowest_ask or a
    # highest_bid. Quotes are a separate fact from asks and sales.
    "v_market_quotes": """
CREATE OR REPLACE VIEW v_market_quotes AS
SELECT
    source,
    listing_id,
    observed_at,
    status,
    lowest_ask,
    highest_bid,
    currency
FROM listing_snapshots
WHERE lowest_ask IS NOT NULL OR highest_bid IS NOT NULL;
""",
    # Editorial, campaign, interview, forum and archive documents.
    "v_documents": """
CREATE OR REPLACE VIEW v_documents AS
SELECT *
FROM cultural_documents;
""",
    # Placeholder over Reddit-shaped raw observation rows until a
    # dedicated social table exists. The canonical source name lives on
    # the capture run, so the view joins capture_runs for it.
    "v_social_mentions": """
CREATE OR REPLACE VIEW v_social_mentions AS
SELECT
    o.observation_id,
    o.capture_id,
    r.source,
    o.source_record_id,
    o.source_record_type,
    o.canonical_url,
    o.observed_at,
    o.raw_json
FROM raw_observations AS o
JOIN capture_runs AS r
    ON r.capture_id = o.capture_id
WHERE lower(r.source) LIKE 'reddit%'
   OR lower(o.source_record_type) IN
      ('post', 'comment', 'reddit_post', 'reddit_comment');
""",
    # Point-in-time daily feature rows.
    "v_signals": """
CREATE OR REPLACE VIEW v_signals AS
SELECT *
FROM signals_daily;
""",
    "v_collections": """
CREATE OR REPLACE VIEW v_collections AS
SELECT *
FROM collections;
""",
    "v_entities": """
CREATE OR REPLACE VIEW v_entities AS
SELECT *
FROM fashion_entities;
""",
    "v_terms": """
CREATE OR REPLACE VIEW v_terms AS
SELECT *
FROM fashion_terms;
""",
    "v_relationships": """
CREATE OR REPLACE VIEW v_relationships AS
SELECT *
FROM fashion_relationships;
""",
    "v_evidence": """
CREATE OR REPLACE VIEW v_evidence AS
SELECT *
FROM evidence_spans;
""",
}

# The set of view names agent-generated SQL is allowed to read.
ALLOWLISTED_VIEWS: set[str] = set(VIEW_DDL)


def views_ddl() -> str:
    """Full CREATE OR REPLACE VIEW script, in dependency order."""
    return "\n".join(stmt.strip() for stmt in VIEW_DDL.values()) + "\n"
