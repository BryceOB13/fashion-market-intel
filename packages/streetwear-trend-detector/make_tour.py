#!/usr/bin/env python3
"""Generate trend_tour.ipynb: the maintained public walkthrough.

Regenerate and re-execute after any pipeline or chart change:
  uv run python make_tour.py
  uv run jupyter nbconvert --to notebook --execute --inplace trend_tour.ipynb
"""
import nbformat as nbf

nb = nbf.v4.new_notebook()
cells = []
md = lambda s: cells.append(nbf.v4.new_markdown_cell(s))
code = lambda s: cells.append(nbf.v4.new_code_cell(s))

md("""# Inside a DuckDB trend detector: 13 years of Reddit fashion talk on a laptop

![the flip](charts/slides/baggy_flip.png)

In 2019 the words for tight fits (skinny, slim fit, cigarette, spray-on,
skin-tight) and the words for roomy fits split Reddit's fashion conversation
about 50/50. Today roomy holds 73%. The crossover is visible in the data
years before the trade press called it, and the system that watches it is
**1.1 TB of the public Reddit archive (12.1 billion items), queried in place
with DuckDB on a laptop** and distilled into one database file.

This notebook is the investigation, end to end:

1. Load the database (three lines)
2. The archive: 158 continuous months, and how the gap got filled
3. The flip, reproduced in one query
4. Ask your own question of 67.5M comments, in seconds
5. The momentum model behind every finding
6. The findings: the slim comeback, longer shorts, jorts, workwear, aesthetics
7. The false positive that almost shipped (a language lesson)
8. The watchlist, correlations, and the maker signal
9. Why DuckDB is the trick: in-place terabyte scans, pushdown, ASOF joins

Run `./refresh.sh` any time to bring everything current.""")

code("""import duckdb

con = duckdb.connect("trends.duckdb", read_only=True)
con.sql("SHOW TABLES")""")

md("""Everything the pipeline computes lives here: raw posts stay in Parquet
behind the `submissions` and `comments` views, and every derived table
(mentions, momentum features, watchlist, correlations, Google Trends labels)
is materialized and ready to query.

## 1. The archive

The Hugging Face mirror of the Arctic Shift archive was missing 2021-05 to
2023-11 when this project started. The gap was filled with real data, never
annotated away: the Arctic Shift API for the missing months, per-subreddit
dumps from Academic Torrents for depth, all merged into one schema. The
result is a continuous monthly record.""")

code("""con.sql(\"\"\"
    SELECT 'comments' AS kind, min(mo) AS first_month, max(mo) AS last_month,
           count(DISTINCT mo) AS months, count(*) AS rows
    FROM comments
    UNION ALL
    SELECT 'submissions', min(mo), max(mo), count(DISTINCT mo), count(*)
    FROM submissions
\"\"\")""")

md("""## 2. The flip, in one query

No pipeline, no pandas gymnastics: one aggregate over 13 years of posts.
Skinny's share of the skinny-vs-baggy conversation was steady near 50% for
years, then handed over.""")

code("""con.sql(\"\"\"
    SELECT year(mo) AS year,
           round(100.0 * sum(n) FILTER (WHERE entity = 'skinny jeans')
                 / sum(n) FILTER (WHERE entity IN ('skinny jeans', 'baggy')), 1)
             AS skinny_share_pct
    FROM mentions_comments
    WHERE entity IN ('skinny jeans', 'baggy')
    GROUP BY 1 ORDER BY 1
\"\"\")""")

md("""## 3. Ask your own question

`trend()` plots any phrase against 67.5M comments. It scans raw text live,
and DuckDB's vectorized engine makes it a seconds-scale operation. Change
the term and rerun: this is the whole point of having the archive on tap.

(The two Portuguese-language subreddits are excluded from English-term math
throughout; section 6 shows why the hard way.)""")

code("""import time
import matplotlib.pyplot as plt

NONENGLISH = "('modamasculina','modabrasil')"


def trend(term, roll=6):
    t0 = time.time()
    df = con.sql(f\"\"\"
        SELECT mo, 100000.0 * count(*) FILTER (WHERE txt LIKE '%{term}%')
               / count(*) AS per_100k
        FROM comments WHERE sub NOT IN {NONENGLISH}
        GROUP BY 1 ORDER BY 1
    \"\"\").df().set_index("mo").rolling(roll, min_periods=1).mean()
    df.plot(figsize=(10, 3), legend=False, lw=2, color="#2a78d6",
            title=f"'{term}' per 100k comments  "
                  f"(67.5M rows scanned in {time.time()-t0:.1f}s)")
    plt.tight_layout()


trend("leather jacket")""")

code("""# try anything: a fabric, a cut, a technique, an aesthetic
trend("double knee")""")

md("""## 4. The momentum model

Every finding below uses the same yardstick: the last 12 months of chatter
vs the 12 months before, per 100k posts, on the 2019+ window the published
charts use. One scan computes a whole family of terms.""")

code("""def momentum(terms, view="comments"):
    cols = ", ".join(
        f"100000.0 * count(*) FILTER (WHERE txt LIKE '%{t}%') / count(*)"
        f" AS \\"{t}\\"" for t in terms)
    unpivot = ", ".join(f"('{t}', \\"{t}\\")" for t in terms)
    return con.sql(f\"\"\"
        WITH m AS (
          SELECT mo, {cols}
          FROM {view}
          WHERE sub NOT IN {NONENGLISH} AND mo >= '2019-01-01'
          GROUP BY 1),
        mx AS (SELECT max(mo) AS m FROM m),
        long AS (
          SELECT mo, term, rate
          FROM m, LATERAL (VALUES {unpivot}) v(term, rate))
        SELECT term,
               round(avg(rate) FILTER (WHERE mo <  mx.m - INTERVAL 12 MONTH), 1) AS prior12,
               round(avg(rate) FILTER (WHERE mo >= mx.m - INTERVAL 12 MONTH), 1) AS last12,
               round(avg(rate) FILTER (WHERE mo >= mx.m - INTERVAL 12 MONTH)
                     / avg(rate) FILTER (WHERE mo <  mx.m - INTERVAL 12 MONTH), 2) AS trend
        FROM long, mx
        GROUP BY term ORDER BY trend DESC
    \"\"\").df()


momentum(["straight leg", "slim fit", "tapered", "skinny"],
         view="submissions")""")

md("""## 5. The findings

![comeback](charts/slides/comeback_watch.png)

**The shift back toward slim has started.** Each slim-cut term slid for
years, bottomed out, and is climbing again: straight leg first (x9.0 off its
bottom), then slim fit, then tapered. Baggy is still growing too, so this is
the early shift back rather than the takeover.

![shorts](charts/slides/shorts_length.png)

**Shorts are getting longer.** Baggy shorts run x4.6 vs last year, long
shorts x2.5, board shorts x2.2, while the 5-inch inseam grows slowest of
the four.""")

md("""![jorts](charts/slides/jorts_comeback.png)

**Jorts became a staple.** Every spike is a summer, and since the 2023
comeback every summer has topped the last.

![workwear](charts/slides/workwear_field.png)

**Workwear became streetwear.** Double knee x5.9 since 2019, fatigue pants
x2.9, carpenter x2.7, chore jacket x1.8, with the umbrella term at its highs.

![aesthetics](charts/slides/aesthetics.png)

**The household-name aesthetics.** Y2K is still at its highs, preppy is the
quiet riser (x1.24), old money is cooling (x0.83).

![breakout](charts/slides/breakout_watch.png)

**What to make next.** Six cuts rising fast while still early, each one
verified by sampling its raw posts before it earned a panel: barrel-leg
jeans x12.3, knit polos x2.8, barn jackets x2.4, baby tees x1.9, pleated
trousers x1.8, crochet x1.6.

All slides regenerate from source (`uv run python slide_charts.py`)
into `charts/slides/`.""")

md("""## 6. The false positive that almost shipped

The first pure-momentum scan ranked "bermuda" the #1 rising silhouette at
x5.77. Sampling raw posts killed it: "bermuda" is simply the Portuguese word
for shorts, and two recently-added Brazilian subreddits were supplying the
growth. Same yardstick, with and without them:""")

code("""con.sql(\"\"\"
    WITH m AS (
      SELECT mo,
        100000.0 * count(*) FILTER (WHERE txt LIKE '%bermuda%')
          / count(*) AS all_subs,
        100000.0 * count(*) FILTER (WHERE txt LIKE '%bermuda%'
            AND sub NOT IN ('modamasculina','modabrasil'))
          / count(*) FILTER (WHERE sub NOT IN ('modamasculina','modabrasil'))
          AS english_subs
      FROM comments GROUP BY 1),
    mx AS (SELECT max(mo) AS m FROM m)
    SELECT round(avg(all_subs) FILTER (WHERE mo >= mx.m - INTERVAL 12 MONTH)
                 / avg(all_subs) FILTER (WHERE mo >= mx.m - INTERVAL 24 MONTH
                                           AND mo < mx.m - INTERVAL 12 MONTH), 2)
             AS bermuda_trend_all_subs,
           round(avg(english_subs) FILTER (WHERE mo >= mx.m - INTERVAL 12 MONTH)
                 / avg(english_subs) FILTER (WHERE mo >= mx.m - INTERVAL 24 MONTH
                                               AND mo < mx.m - INTERVAL 12 MONTH), 2)
             AS bermuda_trend_english_only
    FROM m, mx
\"\"\")""")

md("""The rule that came out of it: every surprise leader gets its raw posts
sampled before anything ships, and non-English communities stay out of
English-term math.

## 7. The watchlist: what is accelerating right now

The detector normalizes every tracked entity's mentions to a monthly rate,
computes momentum with window functions (all backward-looking, so the
backtest has no lookahead), and flags what is accelerating while still below
the mainstream volume band. This is the buy-list view.""")

code("""con.sql(\"\"\"
    SELECT entity, tier, n, round(rate, 1) AS rate,
           round(z_trailing, 2) AS z, early_signal
    FROM watchlist LIMIT 15
\"\"\")""")

md("""## 8. What moves together, and what leads what

Correlating month-over-month *changes* (levels would fake it) finds trends
that travel as one story: and lagged correlation finds leaders. A positive
`best_lag` means the first column moved first.""")

code("""con.sql(\"\"\"
    SELECT a, b, corr, best_lag, months
    FROM entity_corr
    WHERE abs(corr) >= 0.6 AND months >= 12
    ORDER BY abs(corr) DESC LIMIT 12
\"\"\")""")

md("""## 9. Supply vs demand

r/streetwearstartup is where independent brand owners decide what to make;
resale subs show what actually sells. Comparing each scene's mindshare with
consumer chatter tells you who was on a trend first.""")

code("""con.sql(\"\"\"
    SELECT entity, tier,
           sum(n) FILTER (WHERE grp = 'founder')::INT AS founder_mentions,
           sum(n) FILTER (WHERE grp = 'consumer')::INT AS consumer_mentions,
           sum(n) FILTER (WHERE grp = 'resale')::INT AS resale_mentions
    FROM maker_mentions
    WHERE tier IN ('technique', 'silhouette', 'denim')
    GROUP BY 1, 2 ORDER BY founder_mentions DESC NULLS LAST LIMIT 12
\"\"\")""")

md("""## 10. Why DuckDB is the trick

The Reddit archive is 1.1 TB of Parquet on Hugging Face. Nothing here
downloaded it. DuckDB reads remote Parquet **in place**, pushing filters and
column selection down into the files, so building this project's local
subset read megabytes out of terabytes:

```sql
INSTALL httpfs; LOAD httpfs;
SELECT created_at, subreddit, title
FROM read_parquet('hf://datasets/open-index/arctic/data/submissions/2026/01/*.parquet')
WHERE lower(subreddit) = 'streetwear';   -- pushed down to the remote file
```

It is an in-process analytical engine: no server, no cluster, one file you
can hand to anyone. The same engine then does analytics no other embedded
database manages in one pass. Two showcases below: an `EXPLAIN` proving
projection pushdown on the local subset, and the `ASOF JOIN` that aligns
Reddit's leading signal to Google Trends, the feature that makes the
backtest one query.""")

code("""# Projection pushdown: DuckDB reads 2 of 9 columns off disk here
print(con.sql(
    "EXPLAIN SELECT sub, count(*) FROM submissions GROUP BY 1"
).fetchall()[0][1][:400])""")

code("""# ASOF JOIN: each Reddit month matches the nearest prior Trends reading
con.sql(\"\"\"
    SELECT f.entity, f.mo, round(f.rate, 1) AS reddit_rate,
           t.search_interest AS google_trends
    FROM feats f
    ASOF LEFT JOIN gtrends t ON f.entity = t.entity AND f.mo >= t.mo
    WHERE f.entity = 'jorts' AND f.mo >= '2025-06-01'
    ORDER BY f.mo LIMIT 6
\"\"\")""")

md("""## Where to go from here

- **`uv run streamlit run app.py`**: the interactive Trend Radar (explorer,
  watchlist, maker signal, regions, SQL console, and the collection advisor).
- **`uv run python advisor.py "your collection direction"`**: natural-language
  recommendations grounded in everything you just queried.
- **`duckdb -ui trends.duckdb`**: DuckDB's own browser notebook over this file.
- **`./refresh.sh`**: pull newly uploaded archive months, refresh Trends,
  rebuild this database, and re-run discovery and the vocabulary scout.

The archive keeps uploading, the lexicon keeps learning, and every chart in
`charts/slides/` regenerates from source. Fork accordingly.""")

nb["cells"] = cells
nbf.write(nb, "trend_tour.ipynb")
print(f"wrote trend_tour.ipynb ({len(cells)} cells)")
