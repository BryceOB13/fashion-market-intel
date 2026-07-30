# Streetwear Trend Early-Warning System

> **Monorepo note:** This detector is a contributing engine inside
> `fashion-market-intel`. Run `fmi detector-status --strict` from the repository
> root to verify the shared code/data boundary. FMI's Collection Standard and
> event-time model are authoritative for integrated market intelligence; this
> package retains the Reddit/Google Trends methodology and notebook workflow.

Detects streetwear trends (looks, cuts, brands) before they go mainstream. Leading signal:
the real Arctic Shift Reddit archive (`hf://datasets/open-index/arctic`, 12.1B items, 1.1 TB
of Parquet on Hugging Face), queried in place with DuckDB. Mainstream-adoption label: Google
Trends. Validated by backtesting with no lookahead.

## Archive coverage (as of 2026-07-09)

When this project started the Hugging Face mirror did not carry 2021-05 to 2023-11. The
local dataset is continuous: that range was filled from the Arctic Shift API
(`gap_fill.py`) and per-subreddit Academic Torrents dumps
(`torrent_fill.py`), merged into the same schema as the mirror months.

| kind | local coverage | rows |
|---|---|---|
| comments | 2013-01 to 2026-02, all 158 months | 67.5M |
| submissions | 2013-01 to 2026-02, all 158 months | 9.0M |

`created_at` is already a TIMESTAMP. One caveat: `subreddit` preserves display case, so all
filters use `lower(subreddit)`.

## Layout

| file | purpose |
|---|---|
| `pipeline.py` | single source of truth: connection, subreddit list, lexicon, subset builder, mentions/features/watchlist SQL |
| `seed.py` | incremental seeder: diffs the archive manifest (stats.csv) against local months and pulls what is missing, priority-ordered, back to 2013; re-run any time to pick up newly uploaded archive months |
| `build_subset.py` | manual range pull (`kind start end`); seed.py supersedes it for routine use |
| `pull_gtrends.py` | cached Google Trends puller (pytrends rate-limits; safe to re-run) |
| `test_detector_fixture.py` | detector logic validation on planted synthetic trajectories (passes) |
| `streetwear_trend_detector.ipynb` | the full methodology notebook; regenerate with `make_notebook.py` |
| `trend_tour.ipynb` | a walkthrough notebook: load the database and explore it with DuckDB; regenerate with `make_tour.py` |
| `reference/` | a DuckDB-versus-SQLite efficiency demo and the synthetic fixture generator used by the logic test |

## Run it

```bash
uv sync
uv run python seed.py                                   # pulls everything missing back to 2013; hours, resumable
uv run python pull_gtrends.py                           # slow, rate-limited, cached
uv run python test_detector_fixture.py                  # fast logic check
uv run jupyter execute streetwear_trend_detector.ipynb  # or open interactively
uv run streamlit run app.py                             # interactive experimentation
```

Seeding priority (edit `PRIORITIES` in seed.py to change): live submissions window first,
then comments 2018 onward (backtest core), then comments back to 2013, then 2013-2021
submissions. Hugging Face rate-limits aggressive scanning, so the seeder runs one month at
a time with backoff; expect the full backfill to take several hours in the background.

The notebook degrades gracefully: every section reports which local coverage it used.

## Regional lens

Reddit posts have no geo fields, so region comes from two cross-checked proxies:

1. **Region-specific fashion subreddits**, verified live (about.json / archive activity):
   Japan, India, Philippines, Korea, Australia, Canada are strong; UK thin; Brazil moderate;
   continental Europe, Mexico, NZ inactive; China not covered (neither Reddit nor Google
   Trends has usable data there).
   See `REGIONAL_SUBS` in pipeline.py. Regional subs are excluded from the core mention
   series (per-region false positives, e.g. "samba" in Portuguese) and analyzed separately:
   `regional_mentions` and `region_first_seen` give per-region series and lead/lag vs core.
2. **Google Trends by region** (`pull_gtrends_regions.py`): country-level interest snapshot
   per entity plus monthly series for ten key markets (US, GB, JP, KR, PH, DE, FR, AU, CA, IN).

## Method

1. Filter pushdown over remote Parquet to the fashion subreddits; land a small local subset.
2. Tiered CATEGORY taxonomy (footwear types, silhouettes, denim treatments, colors/palettes,
   patterns, aesthetics; brands only as backtest benchmarks) applied as word-boundary regex
   over `title + selftext` (submissions) or `body` (comments), with cheap LIKE prefilters,
   aggregated to monthly per-entity series in one SQL pass. The taxonomy applies at query
   time; editing it never requires re-downloading data.
3. Window-function features on the volume-normalized rate: MoM delta, 3-month acceleration,
   trailing 12-month z-score, subreddit diffusion. All windows look backward only.
4. Google Trends breakout label (interest >= 50 and >= 3x trailing-12m median), ASOF-joined.
5. Backtest: first alert month per entity vs breakout month; report lead times.
6. Live watchlist: high early signal, still below the mainstream volume band.

## Maker signal

r/streetwearstartup is where indie brand owners post designs, samples, and production
questions: a supply-side signal of what founders consider sellable. The taxonomy's
technique tier (screen print, DTG, DTF, puff print, embroidery, garment dye, washes, cut
and sew, drop shoulder, heavyweight/gsm), blank tier (Shaka Wear, LA Apparel, AS Colour,
Comfort Colors, Gildan, Bella Canvas), and product tier (hoodie, crewneck, chore jacket,
beanie, trucker hat) are read through `maker_mentions` (mindshare mix per month) and
`maker_lead` (who was on an entity first, makers or consumers).

## Discovery layer

`discover.py` finds trends that have no name yet: embed post text (sentence-transformers,
all-MiniLM-L6-v2, runs locally), cluster with HDBSCAN, score clusters in
DuckDB (volume-normalized growth slope, subreddit diffusion, coherence), keep the small,
accelerating, coherent ones that the lexicon does NOT already cover, and name them:
c-TF-IDF top terms always, plus an LLM naming prompt through the Claude API when
credentials resolve. Output lands in data/discovery/candidates.json and surfaces in the
notebook and app. Confirmed candidates graduate into the lexicon as new entities.

## Interfaces (continuous, not one-time)

1. **trends.duckdb**: the standing SQL surface. `build_db.py` materializes the whole model
   (mentions, feats, watchlist, maker/regional signals, Google Trends, breakouts, plus raw
   post views) into one database file. Open it from anything that speaks DuckDB:
   `duckdb -ui trends.duckdb` (browser notebook UI), `duckdb trends.duckdb` (CLI), Python,
   or any BI tool. FlockMTL (`INSTALL flockmtl FROM community`) adds llm_complete/llm_filter
   in SQL against an Ollama or OpenAI-compatible endpoint when you want LLM calls inside
   queries.
2. **Streamlit app** (`uv run streamlit run app.py`): Trend Explorer, Watchlist, Maker
   Signal, Regions, and a raw SQL console, with sidebar controls for subs/entities/thresholds.
3. **The notebook**: the narrative analysis with the backtest and case studies.

`./refresh.sh` brings everything current (new archive months, Trends, database, discovery)
and is safe to run on a schedule.
