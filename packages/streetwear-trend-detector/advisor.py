#!/usr/bin/env python3
"""Collection advisor: natural-language interface for clothing manufacturers.

Give it your collection direction; it answers with the specific cuts,
silhouettes, treatments, colors, and techniques the data supports, grounded
in the detector's metrics (lifecycle stage, acceleration, maker-scene lead,
resale movement, co-movement clusters, Google Trends confirmation) and
honest about what is declining or already saturated.

Footwear entities are provided as market context only: the assumption is a
manufacturer designs garments, not shoes.

Usage:
  uv run python advisor.py "spring drop, workwear-leaning heavyweight basics,
                            mid-price, denim-forward"

Requires ANTHROPIC_API_KEY (or any credential the anthropic SDK resolves).
Reads trends.duckdb when present (fast) or computes live from the subset.
"""
import json
import os
import sys

import pipeline as pl

DB = os.path.join(pl.BASE_DIR, "trends.duckdb")

# Tiers a garment manufacturer can actually act on
ACTIONABLE = ("silhouette", "denim", "technique", "color", "pattern",
              "garment", "product", "aesthetic")

SYSTEM = """You advise clothing manufacturers and independent brand owners on
what to include in an upcoming collection. You are given the current output
of a Reddit-archive trend detector (lifecycle stages, momentum z-scores,
acceleration, maker-scene adoption, resale movement, co-movement pairs, and
Google Trends mainstream labels) plus the designer's stated direction.

Rules:
- Ground every recommendation in the provided metrics; cite them inline in
  parentheses, e.g. (jorts: emerging, z 2.1, accel positive).
- Recommend concrete, makeable pieces matched to what the designer actually
  makes: cuts, silhouettes, fits, denim treatments, print/embellishment
  techniques, colors, fabrics. If the brief is about footwear, advise on
  footwear; otherwise treat footwear data as styling context.
- Use co-movement pairs to build a coherent capsule: pieces whose trends
  move together read as one story on a rack.
- Flag what to AVOID: declining or already-mainstream-saturated entities,
  especially if the designer's brief leans on them.
- If the data is thin for something in the brief, say so plainly.
- Structure: 1) read of their direction vs the data, 2) core pieces (5-8,
  each with cut + treatment + why now), 3) colors/materials, 4) avoid list,
  5) one wildcard from the discovery candidates if any fit.
- Under 500 words. No hype language."""


def connect_data():
    if os.path.exists(DB):
        con = pl.connect(db_path=DB, read_only=True)
        return con, "trends.duckdb"
    con = pl.connect()
    pl.subset_view(con, "submissions")
    pl.mentions(con, "submissions")
    pl.features(con)
    pl.maker_mentions(con, "submissions")
    gt = os.path.join(pl.CACHE_DIR, "gtrends", "*.parquet")
    con.execute(f"""CREATE OR REPLACE TABLE gtrends AS
        SELECT entity, CAST(date AS TIMESTAMP) AS mo, search_interest
        FROM read_parquet('{gt}')""")
    return con, "live compute"


def build_context(con):
    """Compact, grounded snapshot of the market for the prompt."""
    tiers = ",".join(f"'{t}'" for t in ACTIONABLE)

    def has(table):
        return con.sql("SELECT count(*) FROM information_schema.tables "
                       f"WHERE table_name='{table}'").fetchone()[0]
    if not has("lifecycle"):
        pl.lifecycle(con)
    if not has("entity_corr"):
        pl.correlations(con)

    ctx = {}
    ctx["lifecycle"] = con.sql(f"""
        SELECT entity, tier, stage, z, accel, n, gt_mainstream
        FROM lifecycle WHERE tier IN ({tiers})
        ORDER BY CASE stage WHEN 'emerging' THEN 0 WHEN 'accelerating' THEN 1
                 WHEN 'declining' THEN 2 ELSE 3 END, z DESC NULLS LAST
    """).df().to_dict("records")
    ctx["footwear_context"] = con.sql("""
        SELECT entity, stage, z FROM lifecycle
        WHERE tier IN ('footwear-type', 'brand-benchmark')
          AND stage IN ('emerging', 'accelerating', 'declining')
    """).df().to_dict("records")
    ctx["maker_scene"] = con.sql("""
        SELECT entity, tier, sum(n)::INT AS maker_mentions_6m
        FROM maker_mentions
        WHERE grp = 'founder' AND mo >= (SELECT max(mo) FROM maker_mentions) - INTERVAL 6 MONTH
        GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 25
    """).df().to_dict("records")
    ctx["resale_movers"] = con.sql("""
        WITH r AS (
          SELECT entity, mo, share_of_grp FROM maker_mentions WHERE grp = 'resale')
        SELECT entity,
               round(avg(share_of_grp) FILTER (WHERE mo >= (SELECT max(mo) FROM r) - INTERVAL 3 MONTH) /
                     nullif(avg(share_of_grp) FILTER (WHERE mo < (SELECT max(mo) FROM r) - INTERVAL 3 MONTH), 0), 2)
                 AS recent_vs_prior
        FROM r GROUP BY 1 HAVING recent_vs_prior IS NOT NULL
        ORDER BY recent_vs_prior DESC LIMIT 15
    """).df().to_dict("records")
    ctx["co_movement"] = con.sql("""
        SELECT a, b, corr, best_lag FROM entity_corr
        WHERE abs(corr) >= 0.5 ORDER BY abs(corr) DESC LIMIT 30
    """).df().to_dict("records")
    disc = os.path.join(pl.BASE_DIR, "data", "discovery", "candidates.json")
    if os.path.exists(disc):
        cands = json.load(open(disc))
        ctx["unnamed_candidates"] = [
            {"name": (c.get("p2") or {}).get("name") or c["heuristic_name"],
             "terms": c["top_terms"][:5], "slope": c["rate_slope"]}
            for c in cands]
    return ctx


def advise(brief, con=None):
    own = con is None
    if own:
        con, src = connect_data()
    ctx = build_context(con)
    if own:
        con.close()
    import anthropic
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model="claude-opus-4-8",
        max_tokens=4096,
        system=SYSTEM,
        thinking={"type": "adaptive"},
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content":
                   f"COLLECTION DIRECTION:\n{brief}\n\n"
                   f"DETECTOR DATA:\n{json.dumps(ctx, default=str)}"}],
    )
    if resp.stop_reason == "refusal" or not resp.content:
        return "The model declined this request; try rephrasing the brief."
    return "".join(b.text for b in resp.content if b.type == "text")


if __name__ == "__main__":
    brief = " ".join(sys.argv[1:]) or sys.stdin.read()
    if not brief.strip():
        sys.exit("usage: advisor.py '<collection direction>'")
    print(advise(brief))
