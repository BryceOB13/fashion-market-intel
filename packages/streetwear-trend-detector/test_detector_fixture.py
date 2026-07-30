#!/usr/bin/env python3
"""Unit-test the detector logic on the synthetic fixture in reference/.

Generates planted trajectories (winner / fad / staple / emerging), runs the
SAME feature + watchlist SQL from pipeline.py over them, and checks that the
watchlist at the end of the window ranks the planted 'emerging' entities
above staples and dead fads. Synthetic data, logic test only, not findings.
"""
import os
import subprocess
import sys

import pipeline as pl

FIX = os.path.join(pl.CACHE_DIR, "fixture")
os.makedirs(FIX, exist_ok=True)

if not os.path.exists(os.path.join(FIX, "events")):
    print("generating fixture (SCALE=0.3, 2M noise rows)...", flush=True)
    subprocess.run(
        [sys.executable, os.path.join(pl.BASE_DIR, "reference", "offline_test_fixture.py"),
         "0.3", "2000000", os.path.join(FIX, "events")],
        check=True, cwd=FIX)

con = pl.connect(load_httpfs=False)

# Adapt fixture schema (ts, query, source, ...) to the mentions contract.
con.execute(f"""
    CREATE OR REPLACE VIEW fixture AS
    SELECT lower(query) AS txt, source AS sub,
           date_trunc('month', ts) AS mo, city AS author, engagement AS score
    FROM read_parquet('{FIX}/events/**/*.parquet')
""")

truth = con.sql(f"""
    SELECT entity, kind FROM read_parquet('{FIX}/ground_truth_entities.parquet')
""").df().set_index("entity")["kind"].to_dict()

# Lexicon = exact entity substrings, matching how the fixture embeds them.
# Superset of the pipeline's (entity, pat, tier) so watchlist's tier join works.
con.execute("CREATE OR REPLACE TABLE lexicon "
            "(entity VARCHAR, pat VARCHAR, pre VARCHAR, tier VARCHAR)")
con.executemany("INSERT INTO lexicon VALUES (?, ?, ?, ?)",
                [(e, rf"\b{e}\b", f"%{e}%", "fixture") for e in truth])

con.execute("""
    CREATE OR REPLACE TABLE mentions AS
    SELECT l.entity, f.mo, count(*) AS n,
           count(DISTINCT f.author) AS n_authors,
           count(DISTINCT f.sub) AS n_subs,
           count(DISTINCT CASE WHEN f.sub LIKE 'r/%' THEN f.sub END) AS n_niche,
           avg(f.score) AS avg_score
    FROM fixture f JOIN lexicon l ON f.txt LIKE l.pre
    GROUP BY 1, 2
""")

pl.features(con)
wl = pl.watchlist(con, min_n=5, max_n=10**9, exclude_tiers=())
wl["kind"] = wl["entity"].map(truth)
print(wl[["entity", "kind", "n", "rate", "accel", "z_trailing",
          "early_signal"]].head(12).to_string(index=False))

top5 = set(wl.head(5)["entity"])
emerging = {e for e, k in truth.items() if k == "emerging"}
hits = top5 & emerging
fad_or_staple_in_top5 = {e for e in top5 if truth[e] in ("fad", "staple")}

print(f"\nplanted emerging in top 5: {len(hits)}/5 -> {sorted(hits)}")
print(f"fads/staples in top 5 (should be none): {sorted(fad_or_staple_in_top5)}")
assert len(hits) >= 3, "detector missed the planted emerging entities"
assert not fad_or_staple_in_top5, "detector ranked a fad/staple as emerging"
print("PASS: detector logic validated on fixture")
