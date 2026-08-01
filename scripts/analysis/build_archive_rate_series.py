"""Archive resurgence detection over 13 years of the Reddit fashion archive.

The question this answers is NOT "what is scarce and therefore expensive"
(new drops answer that trivially). It is: which garment concepts had real
attention, went QUIET for a sustained period, and are now being talked
about again. That is the workbook's Resurgence score, which requires an
earlier historical association plus a minimum dormancy before any recent
acceleration counts.

Method, per concept:
  1. Monthly mention count, divided by that month's total archive volume.
     Normalising matters: the archive grows and shrinks over 13 years, so
     raw counts would report platform growth as fashion trends.
  2. Split the timeline into three eras:
       early    - the concept's historical peak, anywhere before the lull
       lull     - a dormant stretch that must sit well below that peak
       recent   - the trailing window now
  3. A resurgence requires all three: a real early peak, a genuine lull,
     and a recent level meaningfully above the lull. Something that simply
     rose from nothing is a BREAKOUT, not a resurgence, and is labelled
     separately.
  4. Cluster confirmation: concepts are tagged by tier (silhouette, denim
     treatment, aesthetic, garment). A resurgence corroborated by siblings
     in the same tier is far stronger evidence for a manufacturer than one
     isolated term.

Everything is computed on rates per million tokens of archive volume so
the eras are comparable.
"""
from __future__ import annotations

import os
import pathlib
import sys

import duckdb

SW = pathlib.Path(os.environ.get(
    "FMI_STREETWEAR_DIR",
    pathlib.Path(__file__).resolve().parents[2] / "packages" / "streetwear-trend-detector",
))
sys.path.insert(0, str(SW))
from pipeline import LEXICON, SUBREDDITS  # noqa: E402

COMMENTS = str(SW / "data/subset/comments/*.parquet")

# Tiers that describe things a manufacturer can actually design and cut.
DESIGN_TIERS = {"silhouette", "denim", "aesthetic", "garment", "pattern",
                "technique", "color", "footwear-type"}
TERMS = {k: v for k, v in LEXICON.items() if v["tier"] in DESIGN_TIERS}

con = duckdb.connect()
con.execute("SET enable_progress_bar=false")
subs = ", ".join(f"'{s.lower()}'" for s in SUBREDDITS)

print(f"concepts: {len(TERMS)} across tiers {sorted({v['tier'] for v in TERMS.values()})}")
print("scanning the comment archive (one pass)...")

# Cheap prefilter gate: a row only reaches the regex stage if it contains at
# least one lexicon substring. This is what makes a single pass over 67.5M
# rows affordable.
prefilters = sorted({p.lower() for v in TERMS.values() for p in v["pre"]})
gate = " OR ".join(f"b LIKE '{p}'" for p in prefilters)

term_cols = ",\n    ".join(
    f"SUM(CASE WHEN regexp_matches(b, '{v['pat'].replace(chr(39), chr(39)*2)}') "
    f"THEN 1 ELSE 0 END) AS \"{k}\""
    for k, v in TERMS.items()
)

con.execute(f"""
CREATE TABLE monthly_totals AS
SELECT strftime(created_at, '%Y-%m') AS ym, count(*) AS total
FROM read_parquet('{COMMENTS}')
WHERE lower(subreddit) IN ({subs})
GROUP BY 1
""")

con.execute(f"""
CREATE TABLE gated AS
SELECT strftime(created_at, '%Y-%m') AS ym, lower(body) AS b
FROM read_parquet('{COMMENTS}')
WHERE lower(subreddit) IN ({subs}) AND body IS NOT NULL
  AND ({gate})
""")
gated_n = con.execute("SELECT count(*) FROM gated").fetchone()[0]
total_n = con.execute("SELECT sum(total) FROM monthly_totals").fetchone()[0]
print(f"  archive rows in scope : {total_n:,}")
print(f"  rows past prefilter   : {gated_n:,} ({100.0*gated_n/total_n:.1f}%)")

con.execute(f"CREATE TABLE mentions AS SELECT ym,\n    {term_cols}\nFROM gated GROUP BY ym")
con.execute("""
CREATE TABLE rates AS
SELECT m.ym, t.total, u.term, u.hits,
       1000000.0 * u.hits / t.total AS rate_per_million
FROM mentions m
JOIN monthly_totals t USING (ym)
, UNNEST([%s]) AS x(term)
, LATERAL (SELECT x.term AS term, 0 AS hits) u
LIMIT 0
""" % "''")  # placeholder, replaced below by the python unpivot

# UNPIVOT is cleaner than a hand-rolled lateral for this shape.
con.execute("DROP TABLE rates")
cols = ", ".join(f'"{k}"' for k in TERMS)
con.execute(f"""
CREATE TABLE rates AS
SELECT u.ym, t.total, u.term, u.hits,
       1000000.0 * u.hits / t.total AS rate
FROM (UNPIVOT mentions ON {cols} INTO NAME term VALUE hits) AS u
JOIN monthly_totals t ON t.ym = u.ym
""")
print("  monthly rate series built:",
      con.execute("SELECT count(*) FROM rates").fetchone()[0], "rows")
con.execute("COPY rates TO 'resurgence_rates.parquet' (FORMAT parquet)")
print("  wrote resurgence_rates.parquet")
