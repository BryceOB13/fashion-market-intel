#!/usr/bin/env python3
"""Generate streetwear_trend_detector.ipynb. Re-run after editing."""
import nbformat as nbf

nb = nbf.v4.new_notebook()
cells = []
md = lambda s: cells.append(nbf.v4.new_markdown_cell(s))
code = lambda s: cells.append(nbf.v4.new_code_cell(s))

md("""# Streetwear Trend Early-Warning System

**Goal:** detect streetwear trends (looks, cuts, brands) *before* they go mainstream, using
DuckDB over the real Arctic Shift Reddit archive as the leading signal and Google Trends as
the mainstream-adoption label, validated by backtesting with no lookahead.

**The thesis:** Pushshift's API is dead and the corpus is 1.1 TB of Parquet on Hugging Face.
The efficient move is to query it in place: DuckDB pushes subreddit and date filters down to
the file, reads megabytes out of terabytes on a laptop, does the regex and window math in one
SQL pass, and ASOF-joins the leading signal to Google Trends. SQLite cannot read Parquet or
remote files at all, and Postgres would need a server plus a multi-hour terabyte load first.

**Verified archive reality (checked live, 2026-07-08):** the `open-index/arctic` upload
pipeline is still running. Coverage right now:

| kind | coverage | role here |
|---|---|---|
| comments | 2005-12 to 2021-04 | deep history backtest |
| submissions | 2005 to 2021, then 2023-12 to 2026-02 | recent trends + live watchlist |

All heavy compute lives in `pipeline.py`, shared with the Streamlit app.""")

code("""import os, time, duckdb, pandas as pd, matplotlib.pyplot as plt
import pipeline as pl

con = pl.connect()
print('duckdb', duckdb.__version__)""")

md("""## 1. Connectivity and scale proof

One month of Reddit submissions is ~93 zstd Parquet shards. Count it remotely, then let
`EXPLAIN ANALYZE` show how little of the file DuckDB actually reads when we filter and
project. (Network required; skip if offline.)""")

code("""t = time.time()
n = con.sql(\"\"\"
  SELECT count(*) FROM read_parquet('hf://datasets/open-index/arctic/data/submissions/2026/01/*.parquet')
\"\"\").fetchone()[0]
print(f'2026-01 submissions: {n:,} rows counted remotely in {time.time()-t:.1f}s')""")

code("""t = time.time()
plan = con.execute(\"\"\"
  EXPLAIN ANALYZE
  SELECT count(*) FROM read_parquet('hf://datasets/open-index/arctic/data/submissions/2026/01/000.parquet')
  WHERE lower(subreddit) = 'streetwear' AND lower(title) LIKE '%samba%'
\"\"\").fetchall()[0][1]
print(f'({time.time()-t:.1f}s, one shard)')
for line in plan.splitlines():
    s = line.strip()
    if any(k in s for k in ('READ_PARQUET','Rows','Filter','Total','rows')) and len(s) < 110:
        print(s)""")

md("""## 2. Schema (verified against the live archive)""")

code("""for kind, path in [('submissions', 'hf://datasets/open-index/arctic/data/submissions/2026/01/000.parquet'),
                   ('comments',    'hf://datasets/open-index/arctic/data/comments/2021/01/000.parquet')]:
    df = con.sql(f"DESCRIBE SELECT * FROM read_parquet('{path}')").df()
    print(f'== {kind} ==')
    print(df[['column_name','column_type']].to_string(index=False), '\\n')""")

md("""## 3. The local subset

Iterating over the network is wasteful, so `seed.py` streams the fashion-subreddit slice
once (filter pushed down to the remote Parquet) and lands one small local file per month,
working back to 2013 in priority order. Everything below runs against this few-hundred-MB
subset, never the 1.1 TB.""")

code("""cov = {}
for kind in ('submissions', 'comments'):
    d = os.path.join(pl.SUBSET_DIR, kind)
    if os.path.isdir(d):
        months = sorted(f[:-8] for f in os.listdir(d) if f.endswith('.parquet'))
        mb = sum(os.path.getsize(os.path.join(d, f)) for f in os.listdir(d)) / 1e6
        nrows = con.sql(f"SELECT count(*) FROM read_parquet('{d}/*.parquet')").fetchone()[0]
        cov[kind] = months
        print(f'{kind}: {len(months)} months ({months[0]} .. {months[-1]}), {nrows:,} rows, {mb:.0f} MB')
    else:
        cov[kind] = []
        print(f'{kind}: no local subset yet (run seed.py)')""")

md("""## 4. Taxonomy and monthly per-entity series

The lexicon is a tiered taxonomy of CATEGORY-level trends: footwear types (loafers, low
profile, chunky, foam), silhouettes (baggy, wide leg, skinny, jorts, low rise), denim
treatments (bedazzled, acid wash, raw), colors and palettes (earth tones, neutrals, all
black, burgundy), patterns, and aesthetics (workwear, western, grunge, quiet luxury). A
small brand-benchmark tier survives only because the backtest needs known breakouts with
Google Trends labels. Word-boundary regex per entity, cheap `LIKE` prefilters, one SQL pass.
The taxonomy applies at query time, so editing it never touches the downloaded subset.""")

code("""view = pl.subset_view(con, 'submissions')
m, secs = pl.mentions(con, view)
tiers = {e: d['tier'] for e, d in pl.LEXICON.items()}
m['tier'] = m.entity.map(tiers)
print(f'mentions built in {secs:.1f}s: {len(m):,} entity-months, {m.entity.nunique()} entities')
m.groupby('tier')['n'].sum().sort_values(ascending=False)""")

md("""## 5. Trend trajectories: the category field view

Small multiples of the highest-volume CATEGORY entities (brand benchmarks excluded), then
the succession benchmark (Samba vs Taekwondo) as a single panel.""")

code("""top = con.sql(\"\"\"
  SELECT entity FROM mentions m JOIN lexicon l USING (entity)
  WHERE l.tier != 'brand-benchmark'
  GROUP BY 1 ORDER BY sum(n) DESC LIMIT 16
\"\"\").df().entity.tolist()
piv, secs = pl.timed(con, \"\"\"
  SELECT strftime(mo, '%Y-%m') AS month, entity, sum(n) AS n
  FROM mentions GROUP BY 1, 2 ORDER BY 1
\"\"\")
print(f'query: {secs*1000:.0f} ms')
piv = piv.pivot(index='month', columns='entity', values='n').fillna(0)
fig, axes = plt.subplots(4, 4, figsize=(14, 9), sharex=True)
for ax, e in zip(axes.flat, top):
    ax.plot(range(len(piv)), piv[e], lw=1.2)
    ax.set_title(e, fontsize=9)
    ax.set_xticks([])
fig.suptitle('Monthly mentions, top 16 tracked entities (real data)')
plt.tight_layout(); plt.savefig('charts/lexicon_small_multiples.png', dpi=150)""")

code("""# The succession benchmark, as one panel: incumbent vs challenger
df, secs = pl.timed(con, \"\"\"
  SELECT strftime(mo, '%Y-%m') AS month,
         sum(n) FILTER (WHERE entity = 'adidas samba')     AS samba,
         sum(n) FILTER (WHERE entity = 'adidas taekwondo') AS taekwondo
  FROM mentions GROUP BY 1 ORDER BY 1
\"\"\")
print(f'query: {secs*1000:.0f} ms')
ax = df.set_index('month').plot(figsize=(10, 3.5), marker='o',
    title='Benchmark pair: incumbent (Samba) vs challenger (Taekwondo)')
ax.set_ylabel('mentions'); plt.tight_layout(); plt.savefig('charts/samba_vs_taekwondo.png', dpi=150)
df.tail(6)""")

md("""## 6. Features: momentum, acceleration, diffusion (DuckDB window functions)

Counts are normalized to a per-10k rate against each month's total subset volume so archive
gaps and subreddit growth do not masquerade as trends. All windows look backward only, which
is what makes the backtest lookahead-free.""")

code("""f = pl.features(con)
f[f.entity == 'adidas taekwondo'].tail(6)[['entity','mo','n','rate','d1','accel','z_trailing','n_subs']]""")

md("""## 7. Mainstream-adoption label: Google Trends, ASOF-joined

`pull_gtrends.py` caches monthly search interest per entity. Breakout month = first month
where interest is at least 50 and at least 3x the trailing 12-month median. DuckDB's ASOF
JOIN aligns each Reddit month to the nearest prior Trends reading.""")

code("""gt_glob = os.path.join(pl.CACHE_DIR, 'gtrends', '*.parquet')
con.execute(f\"\"\"
  CREATE OR REPLACE TABLE gtrends AS
  SELECT entity, CAST(date AS TIMESTAMP) AS mo, search_interest
  FROM read_parquet('{gt_glob}')
\"\"\")
con.execute(\"\"\"
  CREATE OR REPLACE TABLE breakouts AS
  WITH g AS (
    SELECT *, median(search_interest) OVER (PARTITION BY entity ORDER BY mo
              ROWS BETWEEN 12 PRECEDING AND 1 PRECEDING) AS med12
    FROM gtrends
  )
  SELECT entity, min(mo) AS breakout_mo
  FROM g WHERE search_interest >= 50 AND search_interest >= 3 * med12
  GROUP BY 1
\"\"\")
joined = con.sql(\"\"\"
  SELECT f.entity, f.mo, f.rate, f.z_trailing, t.search_interest
  FROM feats f
  ASOF LEFT JOIN gtrends t ON f.entity = t.entity AND f.mo >= t.mo
\"\"\").df()
print(con.sql('SELECT * FROM breakouts ORDER BY breakout_mo').df().to_string(index=False))""")

md("""## 8. Backtest, no lookahead

For each entity whose Google Trends breakout falls inside a window where we also have Reddit
coverage, find the first month its early signal (trailing z-score of the volume-normalized
rate, positive acceleration, rising diffusion) crossed the alert threshold, using only data
up to that month. Lead time = breakout month minus alert month.

The recent submissions window (2023-12 onward) mostly starts *after* the 2022-2023 breakout
wave, so the definitive multi-year backtest belongs to the comments era (2013 to 2021-04),
seeded by `seed.py`. This cell runs against whatever coverage exists locally.""")

code("""alerts = con.sql(\"\"\"
  SELECT entity, min(mo) AS alert_mo
  FROM feats
  WHERE z_trailing >= 2 AND accel > 0 AND coalesce(diffusion_d3, 0) >= 0 AND n >= 10
  GROUP BY 1
\"\"\").df()
bt = con.sql(\"\"\"
  SELECT b.entity, b.breakout_mo, a.alert_mo,
         datediff('month', a.alert_mo, b.breakout_mo) AS lead_months
  FROM breakouts b
  LEFT JOIN (SELECT entity, min(mo) AS alert_mo FROM feats
             WHERE z_trailing >= 2 AND accel > 0
               AND coalesce(diffusion_d3,0) >= 0 AND n >= 10
             GROUP BY 1) a USING (entity)
  ORDER BY b.breakout_mo
\"\"\").df()
print(bt.to_string(index=False))
ok = bt.dropna(subset=['lead_months'])
if len(ok):
    print(f'\\nmedian lead time: {ok.lead_months.median():.0f} months over {len(ok)} breakouts')""")

md("""## 9. Live watchlist

Entities with high early signal right now but volume still below the mainstream band and
concentrated in niche subs: the things to buy, stock, or shoot *before* they peak.""")

code("""wl = pl.watchlist(con)
wl.head(12)""")

code("""top = wl.head(6).entity.tolist()
fig, axes = plt.subplots(2, 3, figsize=(13, 6), sharex=True)
for ax, e in zip(axes.flat, top):
    s = f[f.entity == e].set_index('mo')
    ax.plot(s.index, s['rate'], marker='.')
    ax.set_title(e, fontsize=10)
fig.suptitle('Watchlist: normalized mention rate per 10k subset posts')
plt.tight_layout(); plt.savefig('charts/watchlist_small_multiples.png', dpi=150)""")

md("""## 10. Case study: what did Yeezy change?

Yeezy's aesthetic legacy is bigger than the shoes: muted earth-tone palettes, oversized
silhouettes, and foam footwear all rode the wave. Tracking the brand benchmark against its
descendant categories shows what survived the brand's 2022 collapse. The full arc needs the
comments era (2013-2021) plus the recent submissions window; the gap between them is the
archive's still-uploading 2021-2023 stretch, so each era is normalized within its own
source.""")

code("""yz = ['yeezy', 'earth tones', 'oversized fit', 'foam runners', 'slides', 'neutrals']
have = [e for e in yz if e in set(f.entity)]
fig, ax = plt.subplots(figsize=(11, 4.5))
for e in have:
    s = f[f.entity == e].sort_values('mo')
    ax.plot(s.mo, s.rate, marker='.', label=e, lw=1.3)
ax.legend(); ax.set_ylabel('mentions per 10k subset posts')
ax.set_title('The Yeezy effect: brand vs the aesthetics it pushed')
plt.tight_layout(); plt.savefig('charts/yeezy_effect.png', dpi=150)
print('entities missing from current coverage:', sorted(set(yz) - set(have)) or 'none')""")

md("""## 11. Market signals: founders, production shops, resale sellers

Consumer subs show demand. Three other scenes each leak a different market signal, and all
are kept out of the core detector so they can be compared against it:

- **founder** (r/streetwearstartup, r/ClothingStartups, r/printondemand): the cuts, blanks,
  and techniques brand owners bet real money on = what they consider sellable.
- **production** (r/screenprinting, r/Embroidery, r/machineembroidery, r/sublimation,
  r/heatpress, r/myog): technique adoption by the shops that print and sew, before product.
- **resale** (r/Depop, r/Vinted, r/poshmark, r/Mercari, r/Flipping, r/ThriftStoreHauls,
  r/VintageFashion, r/sneakermarket): sellers reporting what actually moves = realized
  demand, the closest thing Reddit has to sell-through data.""")

code("""mm, secs = pl.maker_mentions(con, 'submissions')
print(f'signal-group mentions in {secs:.1f}s')
con.sql(\"\"\"
  SELECT grp, count(DISTINCT entity) entities, sum(n)::INT mentions
  FROM maker_mentions GROUP BY 1 ORDER BY mentions DESC
\"\"\").df()""")

code("""# Founder mindshare: techniques and blanks the startup scene is betting on
top_tech = con.sql(\"\"\"
  SELECT entity FROM maker_mentions
  WHERE grp = 'founder' AND tier IN ('technique', 'blank')
  GROUP BY 1 ORDER BY sum(n) DESC LIMIT 9
\"\"\").df().entity.tolist()
tech = con.sql(\"\"\"
  SELECT strftime(mo, '%Y-%m') AS month, entity, sum(share_of_grp) AS share
  FROM maker_mentions WHERE grp = 'founder' GROUP BY 1, 2 ORDER BY 1
\"\"\").df().pivot(index='month', columns='entity', values='share').fillna(0)
fig, axes = plt.subplots(3, 3, figsize=(13, 7), sharex=True)
for ax, e in zip(axes.flat, top_tech):
    ax.plot(range(len(tech)), 100 * tech[e], lw=1.3)
    ax.set_title(e, fontsize=9); ax.set_xticks([])
fig.suptitle('Founder mindshare: techniques and blanks, % of founder-sub lexicon mentions')
plt.tight_layout(); plt.savefig('charts/maker_techniques.png', dpi=150)""")

code("""# Cuts through the founder lens: what brand owners think is sellable
cuts = con.sql(\"\"\"
  SELECT strftime(mo, '%Y-%m') AS month, entity, sum(share_of_grp) AS share
  FROM maker_mentions
  WHERE grp = 'founder' AND (tier = 'silhouette' OR entity IN ('heavyweight', 'drop shoulder'))
  GROUP BY 1, 2 ORDER BY 1
\"\"\").df()
top_cuts = cuts.groupby('entity')['share'].sum().nlargest(8).index.tolist()
piv = cuts[cuts.entity.isin(top_cuts)].pivot(index='month', columns='entity', values='share').fillna(0)
ax = (100 * piv).plot(figsize=(11, 4), marker='.', lw=1.2,
    title='Founder cut choices over time, % of founder mentions')
ax.set_ylabel('%'); plt.legend(ncol=4, fontsize=8); plt.tight_layout()
plt.savefig('charts/maker_cuts.png', dpi=150)""")

code("""# What sells: the resale scene's category mix over time
resale = con.sql(\"\"\"
  SELECT strftime(mo, '%Y-%m') AS month, entity, sum(share_of_grp) AS share
  FROM maker_mentions
  WHERE grp = 'resale' AND tier NOT IN ('brand-benchmark')
  GROUP BY 1, 2 ORDER BY 1
\"\"\").df()
top_r = resale.groupby('entity')['share'].sum().nlargest(10).index.tolist()
piv = resale[resale.entity.isin(top_r)].pivot(index='month', columns='entity', values='share').fillna(0)
ax = (100 * piv).plot(figsize=(11, 4), marker='.', lw=1.2,
    title='Resale mindshare: what sellers say is moving, % of resale-sub mentions')
ax.set_ylabel('%'); plt.legend(ncol=5, fontsize=8); plt.tight_layout()
plt.savefig('charts/resale_mix.png', dpi=150)""")

code("""# Who was on each entity first, supply or demand?
for grp in ('founder', 'production', 'resale'):
    ml = pl.maker_lead(con, grp=grp)
    both = ml[ml.lead_months.notna()]
    if len(both):
        led = (both.lead_months > 0).sum()
        print(f'{grp}: led consumers on {led}/{len(both)} shared entities')
        print(both.head(8).to_string(index=False), '\\n')""")

md("""## 12. Regional lens

Reddit posts carry no geo fields, so region comes from two proxies, cross-checked:

1. **Region-specific fashion subreddits** (verified live 2026-07-08). Strong communities:
   Japan, India, Philippines, Korea, Australia, Canada; UK is thin; Brazil is moderate
   (Portuguese, mind the samba homonym); continental Europe, Mexico, NZ are dead shells;
   China is a structural blind spot (Reddit and Google both blocked there).
2. **Google Trends by region**: country-level interest snapshot per entity plus monthly
   series for ten key markets (`pull_gtrends_regions.py`), which covers the geographies
   Reddit cannot.

Regional subs are deliberately excluded from the core mention series so per-region
false-positive risk never pollutes the main detector; they get their own dimension here.""")

code("""rm, secs = pl.regional_mentions(con, 'submissions')
print(f'regional mentions in {secs:.1f}s')
cover = con.sql(\"\"\"
  SELECT region, count(DISTINCT entity) entities, sum(n) mentions
  FROM regional_mentions GROUP BY 1 ORDER BY mentions DESC
\"\"\").df()
print(cover.to_string(index=False))""")

code("""# Which region talked about each entity first, and how far ahead of the core?
fs = pl.region_first_seen(con, min_n=3)
lead = fs[(fs.region != 'Core (US-centric)') & fs.months_vs_core.notna()]
print(lead.sort_values('months_vs_core').head(20).to_string(index=False))
print('\\nnegative months_vs_core = that region was discussing it before the core subs')""")

code("""# Google Trends country snapshot for a watchlist entity (where is it searched most?)
ent = wl.head(1).entity.iloc[0] if len(wl) else 'adidas taekwondo'
snap_path = os.path.join(pl.CACHE_DIR, 'gtrends_regions', ent.replace(' ', '_') + '__country.parquet')
if os.path.exists(snap_path):
    snap = pd.read_parquet(snap_path).nlargest(12, 'interest')
    ax = snap.set_index('country')['interest'].plot.barh(figsize=(8, 4),
        title=f'Google Trends interest by country: {ent}')
    plt.tight_layout(); plt.savefig('charts/region_snapshot.png', dpi=150)
else:
    print(f'no cached country snapshot yet for {ent}; run pull_gtrends_regions.py')""")

md("""## 13. Discovery layer: trends that have no name yet

The lexicon only finds what it already names; the harder problem is finding what nobody has named.
`discover.py` embeds post text (sentence-transformers, local), clusters it (HDBSCAN),
computes each cluster's growth and diffusion in DuckDB, filters to candidates that are
small, accelerating, coherent, spread across subs, and NOT already covered by the lexicon,
then names them: heuristically from c-TF-IDF terms, plus a naming prompt via the
Claude API when credentials are available. This cell displays the latest cached run; to
refresh, run `uv run python discover.py`.""")

code("""disc_path = os.path.join(pl.BASE_DIR, 'data', 'discovery', 'candidates.json')
if os.path.exists(disc_path):
    import json
    cands = json.load(open(disc_path))
    print(f'{len(cands)} unnamed candidates from the last discovery run:')
    for e in cands:
        name = (e.get('p2') or {}).get('name') or e['heuristic_name']
        nov = (e.get('p2') or {}).get('novelty', 'heuristic')
        print(f"  {name}  [{nov}] {e['total_posts']} posts, slope {e['rate_slope']}")
        print(f"    terms: {', '.join(e['top_terms'][:6])}")
else:
    print('no discovery run cached yet; run: uv run python discover.py')""")

md("""## 14. Why DuckDB (and not SQLite or Postgres)

| requirement | DuckDB | SQLite | Postgres |
|---|---|---|---|
| query 1.1 TB remote Parquet in place | yes, `read_parquet('hf://...')` | no Parquet, no remote | server + COPY-load TBs first |
| read only needed columns and months | pushdown + shard pruning | full row scans | only after full load |
| regex over billions of rows | vectorized | slow row store | heavy |
| momentum via window functions | yes | limited | yes |
| align two time series | ASOF JOIN | no | clumsy lateral |
| zero infra, reproducible notebook | in-process | in-process | no |

The head-to-head below is deliberately unfair in SQLite's favor: DuckDB had to *produce*
the input first, because SQLite cannot read the archive at all.""")

code("""import sqlite3
sample = con.sql("SELECT sub, txt, score FROM submissions USING SAMPLE 250000 ROWS").fetchall()
sq = sqlite3.connect(':memory:')
sq.execute('CREATE TABLE m(sub TEXT, txt TEXT, score INT)')
sq.executemany('INSERT INTO m VALUES (?,?,?)', sample)
con.execute("CREATE OR REPLACE TABLE m AS SELECT sub, txt, score FROM submissions USING SAMPLE 250000 ROWS")
q = "SELECT sub, count(*) FROM m WHERE txt LIKE '%samba%' GROUP BY sub"
t = time.time(); sq.execute(q).fetchall(); print(f'SQLite (row store)  : {1000*(time.time()-t):7.1f} ms')
t = time.time(); con.execute(q).fetchall(); print(f'DuckDB (vectorized) : {1000*(time.time()-t):7.1f} ms')""")

md("""## 15. Conclusions and extensions

- The archive is real, live, and queryable in place; the whole pipeline runs on a laptop
  against a few hundred MB of locally materialized subset.
- Detector logic is validated two ways: planted trajectories in the synthetic fixture
  (`test_detector_fixture.py`), and Google Trends breakouts where coverage allows.
- Comments 2021-05 onward and submissions 2022 to 2023-11 are still uploading; re-run
  `seed.py` as the archive grows and the backtest strengthens for free.
- Next: embeddings + clustering discovery layer for unnamed trends (P2 naming), FlockMTL
  or HF endpoint for grounded trend briefs (P4), Streamlit app.""")

nb["cells"] = cells
nbf.write(nb, "streetwear_trend_detector.ipynb")
print(f"wrote streetwear_trend_detector.ipynb ({len(cells)} cells)")
