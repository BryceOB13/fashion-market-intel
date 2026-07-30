#!/usr/bin/env python3
"""Build the Google Colab edition of the tour.

Produces:
  colab/trends_colab.duckdb   portable bundle: every materialized table
                              from trends.duckdb plus seeded uniform
                              samples of the raw text (per-100k rates are
                              ratios, so uniform sampling keeps them
                              unbiased) and a coverage table with the
                              TRUE full-archive numbers
  trend_tour_colab.ipynb      self-contained notebook: charts embedded as
                              attachments, no local paths, installs its
                              own deps, fetches or accepts an upload of
                              the bundle

Regenerate after any pipeline or chart change:
  uv run python make_colab.py
  uv run jupyter nbconvert --to notebook --execute --inplace trend_tour_colab.ipynb
(the local execution works because colab/trends_colab.duckdb is copied
next to the notebook as trends_colab.duckdb)
"""
import base64
import os
import shutil

import duckdb
import nbformat as nbf

SAMPLE_PCT = 10
SEED = 42
HERE = os.path.dirname(os.path.abspath(__file__))
BUNDLE_DIR = os.path.join(HERE, "colab")
BUNDLE = os.path.join(BUNDLE_DIR, "trends_colab.duckdb")
CHARTS = os.path.join(HERE, "charts", "slides")


def build_db():
    os.makedirs(BUNDLE_DIR, exist_ok=True)
    if os.path.exists(BUNDLE):
        os.remove(BUNDLE)
    con = duckdb.connect(BUNDLE)
    con.execute(f"ATTACH '{os.path.join(HERE, 'trends.duckdb')}' "
                "AS src (READ_ONLY)")
    tables = [r[0] for r in con.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_catalog = 'src' AND table_type = 'BASE TABLE'"
    ).fetchall()]
    for t in tables:
        con.execute(f'CREATE TABLE "{t}" AS SELECT * FROM src."{t}"')
        print("copied", t, flush=True)
    # materialize derived views (watchlist etc.); the raw-text views are
    # replaced by the parquet samples below
    views = [r[0] for r in con.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_catalog = 'src' AND table_type = 'VIEW' "
        "AND table_name NOT IN ('comments', 'submissions')").fetchall()]
    for v in views:
        con.execute(f'CREATE TABLE "{v}" AS SELECT * FROM src."{v}"')
        print("materialized view", v, flush=True)
    # TRUE full-archive coverage, stored so the notebook can state real
    # numbers while its live scans run on the sample
    con.execute("""
        CREATE TABLE coverage AS
        SELECT 'comments' AS kind, min(mo) AS first_month,
               max(mo) AS last_month, count(DISTINCT mo) AS months,
               count(*) AS rows
        FROM src.comments
        UNION ALL
        SELECT 'submissions', min(mo), max(mo), count(DISTINCT mo), count(*)
        FROM src.submissions""")
    print("built coverage", flush=True)
    # seeded uniform samples of the raw text as zstd Parquet sidecars
    # (Parquet compresses long text ~3x better than DuckDB table storage;
    # BR subs included on purpose: the bermuda demo needs them)
    for name, view in (("posts_sample", "src.comments"),
                       ("subs_sample", "src.submissions")):
        out = os.path.join(BUNDLE_DIR, f"{name}.parquet")
        con.execute(f"""
            COPY (SELECT mo, sub, txt FROM {view}
                  USING SAMPLE {SAMPLE_PCT} PERCENT (bernoulli, {SEED}))
            TO '{out}' (FORMAT PARQUET, COMPRESSION zstd)""")
        n = con.execute(
            f"SELECT count(*) FROM read_parquet('{out}')").fetchone()[0]
        print(f"{name}: {n:,} rows, {os.path.getsize(out)/1e6:.0f} MB",
              flush=True)
    con.close()
    print(f"db: {os.path.getsize(BUNDLE)/1e6:.0f} MB", flush=True)
    # one file to host: zip the db + both parquet sidecars
    import zipfile
    zpath = os.path.join(BUNDLE_DIR, "trend_tour_colab_bundle.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
        z.write(BUNDLE, "trends_colab.duckdb")
        for name in ("posts_sample", "subs_sample"):
            z.write(os.path.join(BUNDLE_DIR, f"{name}.parquet"),
                    f"{name}.parquet")
    print(f"zip: {os.path.getsize(zpath)/1e6:.0f} MB", flush=True)


def img(name):
    with open(os.path.join(CHARTS, name), "rb") as f:
        return base64.b64encode(f.read()).decode()


def build_nb():
    nb = nbf.v4.new_notebook()
    cells = []
    md = lambda s, **kw: cells.append(nbf.v4.new_markdown_cell(s, **kw))
    code = lambda s: cells.append(nbf.v4.new_code_cell(s))

    md("""# Inside a DuckDB trend detector: 13 years of Reddit fashion talk on a laptop

*Colab edition. The full 67.5M-comment archive lives in the repo; this
notebook carries every materialized analytics table at full fidelity plus
a seeded uniform 10% sample of the raw text for the live-scan cells.
Per-100k rates are ratios, so the sample keeps them unbiased, just
noisier on rare terms.*

![the flip](attachment:baggy_flip.png)

In 2019 the words for tight fits (skinny, slim fit, cigarette, spray-on,
skin-tight) and the words for roomy fits split Reddit's fashion conversation
about 50/50. Today roomy holds 73%. The crossover is visible in the data
years before the trade press called it, and the system that watches it is
**1.1 TB of the public Reddit archive (12.1 billion items), queried in place
with DuckDB on a laptop** and distilled into one database file.

This notebook is the investigation, end to end:

1. Setup (one small download)
2. The archive: 158 continuous months, and how the gap got filled
3. The flip, reproduced in one query
4. Ask your own question of the corpus, in seconds
5. The momentum model behind every finding
6. The findings: the flip, the slim comeback, jorts, workwear, aesthetics, and what to make next
7. The false positive that almost shipped (a language lesson)
8. The watchlist, correlations, and the maker signal
9. Why DuckDB is the trick: in-place terabyte scans, pushdown, ASOF joins""",
       attachments={"baggy_flip.png": {"image/png": img("baggy_flip.png")}})

    code('''import importlib.util
import os
import subprocess
import sys
import urllib.request
import zipfile

if importlib.util.find_spec("duckdb") is None:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q",
                           "duckdb"])

BUNDLE_URL = ""  # paste a hosted URL for trend_tour_colab_bundle.zip here

NEED = ["trends_colab.duckdb", "posts_sample.parquet", "subs_sample.parquet"]
if not all(os.path.exists(f) for f in NEED):
    if BUNDLE_URL:
        print("downloading bundle...")
        urllib.request.urlretrieve(BUNDLE_URL, "bundle.zip")
        zipfile.ZipFile("bundle.zip").extractall()
    else:
        from google.colab import files  # only exists on Colab
        print("Upload trend_tour_colab_bundle.zip "
              "(or set BUNDLE_URL above and rerun)")
        files.upload()
        for f in os.listdir():
            if f.endswith(".zip"):
                zipfile.ZipFile(f).extractall()
print("ready:", all(os.path.exists(f) for f in NEED))''')

    code('''import duckdb

con = duckdb.connect("trends_colab.duckdb", read_only=True)
# the raw-text samples stay in zstd Parquet; temp views keep the db read-only
con.execute("CREATE TEMP VIEW posts_sample AS "
            "SELECT * FROM read_parquet('posts_sample.parquet')")
con.execute("CREATE TEMP VIEW subs_sample AS "
            "SELECT * FROM read_parquet('subs_sample.parquet')")
con.sql("SHOW TABLES")''')

    md("""Every derived table the pipeline computes is here at full fidelity
(mentions, momentum features, watchlist, correlations, Google Trends
labels). `posts_sample` and `subs_sample` are the seeded 10% raw-text
samples behind the live-scan cells.

## 1. The archive

The Hugging Face mirror of the Arctic Shift archive was missing 2021-05 to
2023-11 when this project started. The gap was filled with real data, never
annotated away: the Arctic Shift API for the missing months, per-subreddit
dumps from Academic Torrents for depth, all merged into one schema. The
true full-archive coverage:""")

    code('con.sql("SELECT * FROM coverage")')

    md("""## 2. The flip, in one query

No pipeline, no pandas gymnastics: one aggregate over 13 years of posts
(full-fidelity table, no sampling here). Skinny's share of the
skinny-vs-baggy conversation was steady near 50% for years, then handed
over.""")

    code('''con.sql("""
    SELECT year(mo) AS year,
           round(100.0 * sum(n) FILTER (WHERE entity = 'skinny jeans')
                 / sum(n) FILTER (WHERE entity IN ('skinny jeans', 'baggy')), 1)
             AS skinny_share_pct
    FROM mentions_comments
    WHERE entity IN ('skinny jeans', 'baggy')
    GROUP BY 1 ORDER BY 1
""")''')

    md("""## 3. Ask your own question

`trend()` plots any phrase against the comment sample. DuckDB's vectorized
engine makes it near-instant. Change the term and rerun: this is the whole
point of having the archive on tap.

(The two Portuguese-language subreddits are excluded from English-term math
throughout; section 6 shows why the hard way.)""")

    code('''import time
import matplotlib.pyplot as plt

NONENGLISH = "('modamasculina','modabrasil')"


def trend(term, roll=6):
    t0 = time.time()
    df = con.sql(f"""
        SELECT mo, 100000.0 * count(*) FILTER (WHERE txt LIKE '%{term}%')
               / count(*) AS per_100k
        FROM posts_sample WHERE sub NOT IN {NONENGLISH}
        GROUP BY 1 ORDER BY 1
    """).df().set_index("mo").rolling(roll, min_periods=1).mean()
    df.plot(figsize=(10, 3), legend=False, lw=2, color="#2a78d6",
            title=f"'{term}' per 100k comments  "
                  f"(sample scanned in {time.time()-t0:.1f}s)")
    plt.tight_layout()


trend("leather jacket")''')

    code('''# try anything: a fabric, a cut, a technique, an aesthetic
trend("double knee")''')

    md("""## 4. The momentum model

Every finding below uses the same yardstick: the last 12 months of chatter
vs the 12 months before, per 100k posts, on the 2019+ window the published
charts use. One scan computes a whole family of terms.""")

    code('''def momentum(terms, view="posts_sample"):
    cols = ", ".join(
        f"100000.0 * count(*) FILTER (WHERE txt LIKE '%{t}%') / count(*)"
        f" AS \\"{t}\\"" for t in terms)
    unpivot = ", ".join(f"('{t}', \\"{t}\\")" for t in terms)
    return con.sql(f"""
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
    """).df()


momentum(["straight leg", "slim fit", "tapered", "skinny"],
         view="subs_sample")''')

    md("""## 5. The findings

![comeback](attachment:comeback_watch.png)

**The shift back toward slim has started.** Each slim-cut term slid for
years, bottomed out, and is climbing again: straight leg first (x9.0 off its
bottom), then slim fit, then tapered. Baggy is still growing too, so this is
the early shift back rather than the takeover.

![shorts](attachment:shorts_length.png)

**Shorts are getting longer.** Baggy shorts run x4.6 vs last year, long
shorts x2.5, board shorts x2.2, while the 5-inch inseam grows slowest of
the four.""",
       attachments={
           "comeback_watch.png": {"image/png": img("comeback_watch.png")},
           "shorts_length.png": {"image/png": img("shorts_length.png")}})

    md("""![jorts](attachment:jorts_comeback.png)

**Jorts became a staple.** Every spike is a summer, and since the 2023
comeback every summer has topped the last.

![workwear](attachment:workwear_field.png)

**Workwear became streetwear.** Double knee x5.9 since 2019, fatigue pants
x2.9, carpenter x2.7, chore jacket x1.8, with the umbrella term at its highs.

![aesthetics](attachment:aesthetics.png)

**The household-name aesthetics.** Y2K is still at its highs, preppy is the
quiet riser (x1.24), old money is cooling (x0.83).""",
       attachments={
           "jorts_comeback.png": {"image/png": img("jorts_comeback.png")},
           "workwear_field.png": {"image/png": img("workwear_field.png")},
           "aesthetics.png": {"image/png": img("aesthetics.png")}})

    md("""![breakout](attachment:breakout_watch.png)

**What to make next.** Six cuts rising fast while still early, each one
verified by sampling its raw posts before it earned a panel: barrel-leg
jeans x12.3, knit polos x2.8, barn jackets x2.4, baby tees x1.9, pleated
trousers x1.8, crochet x1.6.

All slides regenerate from source (`uv run python slide_charts.py`)
into `charts/slides/`.""",
       attachments={
           "breakout_watch.png": {"image/png": img("breakout_watch.png")}})

    md("""## 6. The false positive that almost shipped

The first pure-momentum scan ranked "bermuda" the #1 rising silhouette at
x5.77. Sampling raw posts killed it: "bermuda" is simply the Portuguese word
for shorts, and two recently-added Brazilian subreddits were supplying the
growth. Same yardstick, with and without them:""")

    code('''con.sql("""
    WITH m AS (
      SELECT mo,
        100000.0 * count(*) FILTER (WHERE txt LIKE '%bermuda%')
          / count(*) AS all_subs,
        100000.0 * count(*) FILTER (WHERE txt LIKE '%bermuda%'
            AND sub NOT IN ('modamasculina','modabrasil'))
          / count(*) FILTER (WHERE sub NOT IN ('modamasculina','modabrasil'))
          AS english_subs
      FROM posts_sample GROUP BY 1),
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
""")''')

    md("""The rule that came out of it: every surprise leader gets its raw posts
sampled before anything ships, and non-English communities stay out of
English-term math.

## 7. The watchlist: what is accelerating right now

The detector normalizes every tracked entity's mentions to a monthly rate,
computes momentum with window functions (all backward-looking, so the
backtest has no lookahead), and flags what is accelerating while still below
the mainstream volume band. This is the buy-list view.""")

    code('''con.sql("""
    SELECT entity, tier, n, round(rate, 1) AS rate,
           round(z_trailing, 2) AS z, early_signal
    FROM watchlist LIMIT 15
""")''')

    md("""## 8. What moves together, and what leads what

Correlating month-over-month *changes* (levels would fake it) finds trends
that travel as one story: and lagged correlation finds leaders. A positive
`best_lag` means the first column moved first.""")

    code('''con.sql("""
    SELECT a, b, corr, best_lag, months
    FROM entity_corr
    WHERE abs(corr) >= 0.6 AND months >= 12
    ORDER BY abs(corr) DESC LIMIT 12
""")''')

    md("""## 9. Supply vs demand

r/streetwearstartup is where independent brand owners decide what to make;
resale subs show what actually sells. Comparing each scene's mindshare with
consumer chatter tells you who was on a trend first.""")

    code('''con.sql("""
    SELECT entity, tier,
           sum(n) FILTER (WHERE grp = 'founder')::INT AS founder_mentions,
           sum(n) FILTER (WHERE grp = 'consumer')::INT AS consumer_mentions,
           sum(n) FILTER (WHERE grp = 'resale')::INT AS resale_mentions
    FROM maker_mentions
    WHERE tier IN ('technique', 'silhouette', 'denim')
    GROUP BY 1, 2 ORDER BY founder_mentions DESC NULLS LAST LIMIT 12
""")''')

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
can hand to anyone (this notebook's bundle is exactly that). Two showcases
below: an `EXPLAIN` proving projection pushdown, and the `ASOF JOIN` that
aligns Reddit's leading signal to Google Trends, the feature that makes the
backtest one query.""")

    code('''# Projection pushdown: DuckDB reads 1 of 3 columns out of the Parquet file
print(con.sql(
    "EXPLAIN SELECT sub, count(*) FROM subs_sample GROUP BY 1"
).fetchall()[0][1][:400])''')

    code('''# ASOF JOIN: each Reddit month matches the nearest prior Trends reading
con.sql("""
    SELECT f.entity, f.mo, round(f.rate, 1) AS reddit_rate,
           t.search_interest AS google_trends
    FROM feats f
    ASOF LEFT JOIN gtrends t ON f.entity = t.entity AND f.mo >= t.mo
    WHERE f.entity = 'jorts' AND f.mo >= '2025-06-01'
    ORDER BY f.mo LIMIT 6
""")''')

    md("""## Where to go from here

The full project (seeder, gap filler, chart suite, Streamlit app, advisor,
and the complete 67.5M-row archive build) lives in the repo. `./refresh.sh`
brings everything current: new archive months, Google Trends, this
database, discovery, and the vocabulary scout.

The archive keeps uploading, the lexicon keeps learning, and every chart
regenerates from source. Fork accordingly.""")

    nb["cells"] = cells
    nbf.write(nb, os.path.join(HERE, "trend_tour_colab.ipynb"))
    print(f"wrote trend_tour_colab.ipynb ({len(cells)} cells)")


if __name__ == "__main__":
    build_db()
    build_nb()
    # place the bundle parts next to the notebook so local execution works
    shutil.copyfile(BUNDLE, os.path.join(HERE, "trends_colab.duckdb"))
    for name in ("posts_sample", "subs_sample"):
        shutil.copyfile(os.path.join(BUNDLE_DIR, f"{name}.parquet"),
                        os.path.join(HERE, f"{name}.parquet"))
    print("copied bundle parts for local execution")
