#!/usr/bin/env python3
"""The question battery: every question the corpus can answer, asked live.

    WHY A BATTERY AND NOT A REPORT

A report states what was true when someone last looked. Three backfills
are writing while this sentence is read, so any static number is stale
by construction. This script IS the analysis spec's empirical half: run
it, and every routed question is re-asked against the corpus as it
stands. The numbers move as data lands; the QUESTIONS and their routing
are the stable part, and they live here as code.

    ROUTING DISCIPLINE (docs/ANALYSIS_SPEC.md is the contract)

Each section names the ONLY source(s) that can answer it and why.
Nothing here pools sources into one statistic. Where a fit is produced
(engagement -> conversion), it is labelled provisional with its known
bias, because a weight fitted on censored data and presented without
the censoring is a lie with error bars.

    METHOD NOTES THAT KEEP NUMBERS COMPARABLE

- "Latest snapshot per listing" wherever status matters: Poshmark
  listings now carry repeat observations, and counting every snapshot
  would weight listings by how often we happened to look at them.
- The term-premium method replicates the Grailed house metric exactly:
  per-brand median(sold WITH term) / median(sold WITHOUT), brands with
  >= 8 sold on both sides, then the mean of per-brand ratios. Same
  method, different platform, so the pair of numbers is a real
  comparison instead of a method artifact.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import psycopg
from dotenv import load_dotenv

# Latest snapshot per listing -- the denominator discipline.
LATEST = """
SELECT DISTINCT ON (source, listing_id) *
FROM listing_snapshots
ORDER BY source, listing_id, observed_at DESC
"""


def q(c, sql, args=None):
    return list(c.execute(sql, args or []))


def section(title):
    print(f"\n{'=' * 68}\n{title}\n{'=' * 68}")


def main() -> int:
    # Run time, not import time: importing a script must not publish .env
    # into os.environ (tests import scripts/; see tests/conftest.py).
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    c = psycopg.connect(os.environ["DATABASE_URL"])
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"ANALYSIS BATTERY — run {now}")

    section("A. CENSUS (the live denominator every number below sits on)")
    for r in q(c, """SELECT source, count(*) snaps, count(DISTINCT listing_id) listings
                     FROM listing_snapshots GROUP BY 1 ORDER BY 2 DESC"""):
        print(f"  {r[0]:9s} snapshots={r[1]:>10,d}  listings={r[2]:>10,d}")

    section("B. PLATFORM POSITION — ask/sold medians per source [all sources, "
            "NEVER pooled]")
    for r in q(c, f"""WITH t AS ({LATEST})
        SELECT source, count(*) n,
          round(percentile_cont(0.5) WITHIN GROUP (ORDER BY asking_price)
                FILTER (WHERE asking_price>0)::numeric,0) ask,
          round(percentile_cont(0.5) WITHIN GROUP (ORDER BY sold_price)
                FILTER (WHERE sold_price>0)::numeric,0) sold
        FROM t GROUP BY 1 ORDER BY 3 DESC NULLS LAST"""):
        print(f"  {r[0]:9s} n={r[1]:>10,d}  median ask=${r[2] or '—':>6}  "
              f"median sold=${r[3] or '—':>6}")

    section("C. BRAND HELD CONSTANT, PLATFORM VARYING — the honest "
            "cross-platform read")
    for brand_pat, label in [("levi%", "Levi's"), ("nike", "Nike"),
                             ("adidas", "Adidas"), ("carhartt", "Carhartt")]:
        rows = q(c, f"""WITH t AS ({LATEST})
            SELECT t.source, count(*) n,
              round(percentile_cont(0.5) WITHIN GROUP (ORDER BY t.asking_price)
                    FILTER (WHERE t.asking_price>0)::numeric,0) ask,
              round(percentile_cont(0.5) WITHIN GROUP (ORDER BY t.sold_price)
                    FILTER (WHERE t.sold_price>0)::numeric,0) sold
            FROM t JOIN resale_listings l USING (source, listing_id)
            WHERE lower(l.brand) LIKE %s GROUP BY 1 ORDER BY 3 DESC NULLS LAST""",
            [brand_pat])
        print(f"  {label}:")
        for r in rows:
            print(f"     {r[0]:9s} n={r[1]:>7,d}  ask=${r[2] or '—':>6}  "
                  f"sold=${r[3] or '—':>6}")

    section("D. TERM PREMIUMS, HOUSE METHOD, ON POSHMARK WOMENSWEAR "
            "[Poshmark only — sold prices, no sold time]")
    print("  per-brand median(with)/median(without), sold rows, >=8 both sides")
    print("  Grailed priors (same method, menswear corpus): "
          "tank|camisole 0.764x · sleeveless 0.836x · ribbed 0.938x")
    for term in ("tank", "ribbed", "lace", "crop", "satin",
                 "sleeveless", "linen", "mesh"):
        rows = q(c, f"""WITH t AS ({LATEST}),
          s AS (SELECT l.brand, t.sold_price,
                       position(%s in lower(l.item_name)) > 0 AS hit
                FROM t JOIN resale_listings l USING (source, listing_id)
                WHERE t.source='Poshmark' AND t.sold_price>0),
          b AS (SELECT brand,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY sold_price)
                    FILTER (WHERE hit) w,
                  count(*) FILTER (WHERE hit) nw,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY sold_price)
                    FILTER (WHERE NOT hit) wo,
                  count(*) FILTER (WHERE NOT hit) nwo
                FROM s GROUP BY 1)
          SELECT round(avg(w/wo)::numeric,3), count(*), sum(nw)
          FROM b WHERE nw>=8 AND nwo>=8 AND wo>0""", [term])
        r = rows[0]
        if r[0] is not None:
            print(f"    {term:11s} {r[0]}x   ({r[1]} brands, {r[2]:,} sold with term)")
        else:
            print(f"    {term:11s} —      (no brand clears >=8 both sides yet)")

    section("E. ENGAGEMENT -> CONVERSION — the first fitted weight "
            "[Poshmark only — nobody else records desire]")
    print("  PROVISIONAL FIT. Bias declared: likes accumulate over listing")
    print("  lifetime and active listings are right-censored (may still sell).")
    print("  Refit on repeat observations once the daily cadence has run.")
    for r in q(c, f"""WITH t AS ({LATEST})
        SELECT CASE WHEN likes_count=0 THEN 'a. 0'
                    WHEN likes_count<=2 THEN 'b. 1-2'
                    WHEN likes_count<=5 THEN 'c. 3-5'
                    WHEN likes_count<=10 THEN 'd. 6-10'
                    ELSE 'e. 11+' END bucket,
          count(*) n,
          round(100.0*avg((status='sold')::int),1) sold_pct,
          round(percentile_cont(0.5) WITHIN GROUP (ORDER BY sold_price)
                FILTER (WHERE sold_price>0)::numeric,0) med_sold
        FROM t WHERE source='Poshmark' AND status IN ('active','sold')
          AND likes_count IS NOT NULL
        GROUP BY 1 ORDER BY 1"""):
        print(f"    likes {r[0][3:]:6s} n={r[1]:>6,d}  sold={r[2]:>5}%  "
              f"median sold=${r[3] or '—'}")

    section("F. MARKDOWN CLEARING BY DEPARTMENT [Poshmark only — nobody "
            "else records the seller's original price]")
    for r in q(c, f"""WITH t AS ({LATEST})
        SELECT l.department, count(*) n,
          round(percentile_cont(0.5) WITHIN GROUP
                (ORDER BY t.sold_price/t.original_price)::numeric,3) clears_at
        FROM t JOIN resale_listings l USING (source, listing_id)
        WHERE t.source='Poshmark' AND t.original_price>0 AND t.sold_price>0
        GROUP BY 1 ORDER BY 2 DESC"""):
        print(f"    {str(r[0]):8s} n={r[1]:>6,d}  clears at {r[2]}x of original")

    section("G. CONDITION LADDER, MATCHED AT PRODUCT+SIZE [GOAT only — the "
            "only fungible-SKU source]")
    r = q(c, """WITH v AS (SELECT l.product_id, l.size_label, l.condition_raw,
                  max(s.sold_price) p
                FROM listing_snapshots s
                JOIN resale_listings l USING (source, listing_id)
                WHERE s.source='GOAT' AND s.sold_price>0 GROUP BY 1,2,3),
        m AS (SELECT product_id, size_label,
                max(p) FILTER (WHERE condition_raw='new_no_defects') new_p,
                max(p) FILTER (WHERE condition_raw='used') used_p,
                max(p) FILTER (WHERE condition_raw='new_with_defects') def_p
              FROM v GROUP BY 1,2)
        SELECT round(avg(used_p/new_p) FILTER (WHERE new_p>0)::numeric,3),
               count(*) FILTER (WHERE new_p IS NOT NULL AND used_p IS NOT NULL),
               round(avg(def_p/new_p) FILTER (WHERE new_p>0)::numeric,3),
               count(*) FILTER (WHERE new_p IS NOT NULL AND def_p IS NOT NULL)
        FROM m""")[0]
    print(f"    used             = {r[0]}x new   ({r[1]:,} matched pairs)")
    print(f"    new_with_defects = {r[2]}x new   ({r[3]:,} matched pairs)")

    section("H. LIQUIDITY BY PRICE BAND [Grailed only — the only source "
            "that knows WHEN]")
    for r in q(c, """SELECT CASE WHEN sold_price<50 THEN 'a. <$50'
                       WHEN sold_price<150 THEN 'b. $50-150'
                       WHEN sold_price<400 THEN 'c. $150-400'
                       WHEN sold_price<1000 THEN 'd. $400-1k'
                       ELSE 'e. $1k+' END band,
          count(*) n,
          round(percentile_cont(0.5) WITHIN GROUP (ORDER BY
            EXTRACT(epoch FROM sold_at-listed_at)/86400)::numeric,0) med_days,
          round(percentile_cont(0.9) WITHIN GROUP (ORDER BY
            EXTRACT(epoch FROM sold_at-listed_at)/86400)::numeric,0) p90_days
        FROM listing_snapshots
        WHERE source='Grailed' AND sold_at>listed_at AND sold_price>0
        GROUP BY 1 ORDER BY 1"""):
        print(f"    {r[0][3:]:10s} n={r[1]:>9,d}  median {r[2]:>4} days   "
              f"p90 {r[3]:>5} days")

    section("I. THE BLIND-SPOT CORRECTION — womenswear share by source")
    for r in q(c, """SELECT source, department, count(*)
        FROM resale_listings WHERE department IS NOT NULL
        GROUP BY 1,2 ORDER BY 1, 3 DESC"""):
        print(f"    {r[0]:9s} {str(r[1]):12s} {r[2]:>10,d}")

    section("J. CATEGORY COVERAGE — what the corpus contains, per source "
            "(feeds the production coverage gap)")
    for r in q(c, """SELECT source, category, count(*) FROM resale_listings
        WHERE category IS NOT NULL GROUP BY 1,2
        HAVING count(*) > 20 ORDER BY 1, 3 DESC"""):
        print(f"    {r[0]:9s} {str(r[1])[:34]:36s} {r[2]:>10,d}")

    c.close()
    print(f"\nBattery complete — {now}. Rerun as data lands; "
          f"routing is stable, numbers are not.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
