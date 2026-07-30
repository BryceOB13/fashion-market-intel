#!/usr/bin/env python3
"""Materialize the whole analysis into a persistent trends.duckdb.

This is the standing query surface: open it from ANY DuckDB client and the
full model is there, no Python required:

  duckdb -ui trends.duckdb          # DuckDB's browser UI (notebook-style)
  duckdb trends.duckdb              # plain CLI
  duckdb.connect('trends.duckdb')   # Python

Raw posts stay in the parquet subset (exposed as views, so the .duckdb file
stays small); derived analytics (mentions, feats, signal groups, regional,
Google Trends, breakouts) are materialized tables snapshotted at build time.
Re-run this script after seeding new months to refresh everything.
"""
import os
import time

import pipeline as pl

DB = os.path.join(pl.BASE_DIR, "trends.duckdb")

t0 = time.time()
if os.path.exists(DB):
    os.replace(DB, DB + ".bak")
con = pl.connect(db_path=DB)

# Raw posts as views over the parquet subset (zero copy, always current)
for kind in ("submissions", "comments"):
    if os.path.isdir(os.path.join(pl.SUBSET_DIR, kind)):
        pl.subset_view(con, kind)
        n = con.sql(f"SELECT count(*) FROM {kind}").fetchone()[0]
        print(f"view {kind}: {n:,} rows", flush=True)

# Derived analytics, materialized (submissions era drives the live model)
pl.mentions(con, "submissions")
pl.features(con)
pl.maker_mentions(con, "submissions")
pl.regional_mentions(con, "submissions")
print("tables: lexicon, mentions, feats, maker_mentions, regional_mentions",
      flush=True)

# Comments-era mentions for the deep backtest, kept separate
if os.path.isdir(os.path.join(pl.SUBSET_DIR, "comments")):
    con.execute("CREATE OR REPLACE TABLE mentions_sub AS SELECT * FROM mentions")
    pl.mentions(con, "comments")
    con.execute("ALTER TABLE mentions RENAME TO mentions_comments")
    con.execute("ALTER TABLE mentions_sub RENAME TO mentions")
    print("table mentions_comments (deep history)", flush=True)

# Google Trends caches
gt = os.path.join(pl.CACHE_DIR, "gtrends", "*.parquet")
con.execute(f"""
    CREATE OR REPLACE TABLE gtrends AS
    SELECT entity, CAST(date AS TIMESTAMP) AS mo, search_interest
    FROM read_parquet('{gt}')""")
gtr = os.path.join(pl.CACHE_DIR, "gtrends_regions", "*__country.parquet")
con.execute(f"""
    CREATE OR REPLACE TABLE gtrends_country AS
    SELECT entity, country, interest FROM read_parquet('{gtr}')""")
con.execute("""
    CREATE OR REPLACE TABLE breakouts AS
    WITH g AS (
      SELECT *, median(search_interest) OVER (PARTITION BY entity ORDER BY mo
                ROWS BETWEEN 12 PRECEDING AND 1 PRECEDING) AS med12
      FROM gtrends)
    SELECT entity, min(mo) AS breakout_mo
    FROM g WHERE search_interest >= 50 AND search_interest >= 3 * med12
    GROUP BY 1""")
print("tables: gtrends, gtrends_country, breakouts", flush=True)

# Lifecycle staging and co-movement analytics
pl.lifecycle(con)
pl.correlations(con)
print("tables: lifecycle, entity_corr", flush=True)

# The watchlist as a standing view over feats
con.execute("""
    CREATE OR REPLACE VIEW watchlist AS
    WITH latest AS (
      SELECT f.*, l.tier,
             row_number() OVER (PARTITION BY f.entity ORDER BY f.mo DESC) rn
      FROM feats f JOIN lexicon l USING (entity)
      WHERE f.n >= 10 AND l.tier != 'brand-benchmark')
    SELECT entity, tier, mo, n, n_subs, rate, d1, accel, z_trailing,
           round(coalesce(z_trailing, 0)
                 + 2 * (accel > 0)::INT * least(coalesce(z_trailing,0), 2)
                 + (diffusion_d3 > 0)::INT, 2) AS early_signal
    FROM latest WHERE rn = 1 AND n <= 2000
    ORDER BY early_signal DESC NULLS LAST""")
print("view watchlist", flush=True)

con.close()
if os.path.exists(DB + ".bak"):
    os.remove(DB + ".bak")
print(f"built {DB} in {time.time()-t0:.0f}s", flush=True)
