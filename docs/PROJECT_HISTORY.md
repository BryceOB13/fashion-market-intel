# Building the capture engine: a technical retrospective (July 2026)

*A narrative and technical report on what was built and what was learned in
the first phase of the project: the Grailed capture engine, its cloud
deployment, and the first analytics layer. Written 2026-07-31, as the
sold-index backfill was landing; every count below is as of that date. Later
work (additional sources, the dual-dialect CI lane, backups, the MCP server)
is described in the other documents under `docs/`.*

---

## 1. What this project is

**fashion-market-intel (FMI)** is a resale-market intelligence pipeline built
on Grailed, the peer-to-peer marketplace for menswear, streetwear, and
designer fashion. It captures public listings and realized sales, normalizes
them into an event-sourced database, and builds analytics on top: pricing
power by brand and condition, market liquidity, seller concentration, and
product-level price history.

The corpus at the time of writing:

- **1,299,202 active listings** across **608 brands**, fully backfilled
- **~1.34M sold listings** being merged (804K+ already landed), drawn from a
  sold index that totals ~4.82M records platform-wide
- Every listing carries price, brand, condition, size, category path, seller
  identity, timestamps, and image URLs
- A snapshot table records every observed state change, so price history is
  an append-only event log, never an overwrite

The guiding principle throughout: **asks are not sales.** An asking price is
a seller's hope; a sold price is a market fact. The schema, the metrics, and
every analytical claim keep these separate.

---

## 2. Architecture

### 2.1 The stack

| Layer | Technology | Role |
|---|---|---|
| Capture | Python + httpx against Grailed's Algolia search API | Fetches listing data as JSON hits |
| Rate control | Shared `AggregateRateLimiter` | Paces request *starts* across all worker threads |
| Egress | Optional proxy pool, one address per worker | Fixed egress addresses for capture traffic |
| Raw storage | Cloudflare R2 (S3-compatible) | Immutable parquet artifacts of every capture |
| Database | Neon Postgres (serverless) | Canonical listings, snapshots, sellers, provenance |
| Local/test DB | DuckDB | Same SQL, hermetic tests, no cloud dependency |
| Orchestration | Prefect Cloud Serverless (`prefect:managed`) | Scheduled and manual flow runs, no VM required |
| Code delivery | GitHub (public repository) | Serverless runners git-clone `main` per run |

There is deliberately **no server to operate**. Execution happens on Prefect's
managed infrastructure, storage is serverless Postgres and R2, and a
workstation's only jobs are development and occasionally launching runs.

### 2.2 The data model

Three tables carry the core intelligence:

- **`resale_listings`** — current identity: one row per listing, latest known
  state. Who sells it, what brand, what category, where it points.
- **`listing_snapshots`** — history: one row per *observed state* of a
  listing. A listing that dropped its price three times has four snapshots.
  Every metric that claims to be "as of" a date reads this table, filtered by
  `observed_at`, because the whole schema is event-time.
- **`listing_observations`** — raw provenance: content-hashed records tying
  every snapshot back to the exact capture artifact (parquet file in R2) it
  came from.

### 2.3 Dual-dialect SQL

Every query must run identically on DuckDB (tests) and Postgres (production).
This forbids convenient dialect features: `DISTINCT ON` is banned in favor of
`ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...)`, parameter style is
translated through a connection wrapper, and money is `Decimal` end-to-end.

---

## 3. The central technical problem: the 1,000-hit ceiling

Grailed's search runs on Algolia, and Algolia enforces a hard cap: **no
query, however paginated, returns more than ~1,000 results.** Ask for a
filter matching 20,359 listings at 1,000 hits per page and the response
politely reports `nbPages: 1`. Larger page sizes don't raise the ceiling —
they *hide the truncation better*.

With 1.3M active listings and one query capped at 1,000, the index is
unreachable by naive pagination. The solution is **multi-dimensional
partition planning** (`partition_planner.py`):

1. Send one count-only request per candidate split. A single Algolia response
   returns both `nbHits` and the full facet distribution for every dimension
   (category, size, condition, color, department, location, price strata...).
2. Score each dimension by how much it reduces the largest resulting cell;
   split on the winner. Refuse multi-valued facets (where facet counts sum to
   more than `nbHits`) because they break disjointness.
3. Emit a **remainder partition** (`NOT dim:"v1" AND NOT dim:"v2" ...`) so
   listings matching none of the enumerated values are never silently lost.
4. Recurse until every leaf is under 900 expected hits (safety margin below
   1,000), to a maximum depth of 24.

The planner proves its own correctness two ways: partitions are verified
**disjoint** by intersecting returned listing-ID sets, and **exhaustive** by
comparing summed partition counts to the index total. The active index
planned to 5,455 partitions; the sold index to **6,060 partitions reaching
1,335,105 listings**, with exactly one unsplittable leaf (at 900, so even it
paginates fully).

A runtime guard (`PartitionOverflowError`) refuses to fetch any partition
whose live `nbHits` exceeds 1,000 — an oversized partition must fail loudly
and be replanned, never be recorded as complete while silently truncated.

---

## 4. The backfill story: 37.9 hours to 35 minutes

The first end-to-end backfill estimate was honest and ugly: **37.9 hours**.
Getting it to ~35 minutes took three separate optimizations, each found by
measuring rather than guessing:

1. **Page size 21 → 1 request per partition.** Early code paginated at small
   page sizes; since partitions are planned under 900 hits, a single
   1,000-hit page covers any partition entirely. Completeness is verified by
   the only test that means anything: `len(unique_ids) == nbHits`.
2. **Set-based merge, 8 → 677 records/second.** The original merger made
   per-record database round-trips. The replacement batches `IN` lookups (500
   IDs per batch), pipelines `executemany` inserts, collapses per-instant
   duplicates, and emits per-listing time-ordered snapshots that preserve
   every state transition. Counts are derived by re-reading landed IDs, never
   by trusting `len(window)`.
3. **A rolling six-task window** in the Prefect flow keeps fetch, persist,
   and merge overlapped instead of serialized.

Two measurement errors along the way, both caught by independent review of
the claims: an early "1.67-hour projection" divided serial
merge time by worker count (wrong), and a triumphant "1,405 rec/s" benchmark
turned out to be measuring duplicate skips (`newobs=0`) rather than new
writes. The lesson that stuck: **benchmark the write path on data that isn't
already there.**

### 4.1 Deduplication: three generations

Observation IDs went through three designs. Keying on `parquet_path`
produced 2.02× duplicate inflation; keying on `capture_id` made it *worse*
(2.56×). The correct key was content-derived:
`uuid5(listing_id + ":" + content_sha256)` — the same listing content
observed twice is the same observation, regardless of which capture saw it.

### 4.2 Surviving managed Postgres

Neon's pooled endpoint runs PgBouncer in transaction mode, which severs
long-running transactions. The merge commits every 2,000 records, and error
handling reports rather than swallows: a bare `except: ROLLBACK` is exactly
what hides this failure.

---

## 5. Cloud deployment: five managed-runtime quirks

Getting the first flow to run on Prefect Serverless took several attempts,
and the sequence is a compact education in managed-runtime behaviour:

1. Relative `PYTHONPATH` → import failure.
2. Absolute `PYTHONPATH` → still failed: the runner puts the **clone root**
   on `sys.path`, not `src/`, so `import fmi` can never resolve in a
   src-layout project via path manipulation.
3. `pip install fashion-market-intel-main` → pip read the bare directory
   name as a PyPI package name ("No matching distribution found").
4. Working directory drift between steps.
5. **The fix:** run the install step *from* the clone directory with
   `pip install --no-deps .` — hatchling maps `src/fmi` into site-packages
   properly, and `--no-deps` avoids re-resolving dependencies already
   installed via `pip_packages`.

### 5.1 Secret hygiene

A `{{ prefect.blocks.secret.* }}` template in `prefect.yaml` is resolved at
**deploy time**, writing the literal secret into the deployment record where
`prefect deployment inspect` prints it in clear text. Anyone who can read
the deployment can then read the credential, so the flows never template
secrets. `load_runtime_secrets()` stores only *block names* in the
deployment and resolves values per run — rotation takes effect on the next
run with no redeploy.

The loader is also **opt-in** (`FMI_LOAD_RUNTIME_SECRETS=1`): without the
gate, a local test run could pull the deployment's secret blocks and
silently repoint itself at the live database.

Related discipline: any credential that appears outside its secret store is
treated as compromised — revoked at the provider first, then reissued.

---

## 6. Data-quality defects that shaped the pipeline

Each of these was found by measuring, and each left a guard behind:

- **A watermark filter that silently matches nothing.** Incremental capture
  first filtered on `price_updated_at` — a *string* field. Algolia
  numeric-range filters on string fields return zero hits, with no error.
  The real field is `price_updated_at_i`; the sold index uses `sold_at_i`
  for the same purpose. A run that captures nothing now fails rather than
  finishing green.
- **`brand_name` doesn't exist.** The attribute is `designers.name`. Caught
  before launch by count-testing the filter (Supreme: 69,829 hits).
- **The seller who wasn't there.** `seller_id` was NULL on 1,299,180 of
  1,299,202 backfilled listings — the normalizer looked for a `seller`
  object, but Algolia nests it under `user`. One fix recovered
  the seller identifiers from data already sitting in `raw_json`. Numeric ID is
  preferred over username, because usernames are mutable and would split one
  seller's history into two identities.
- **Validator invariants vs backfill reality.** The run validator originally
  counted records per-capture (rejecting 44% of chunks) and enforced
  watermark monotonicity (rejecting 60% of backfill runs, which legitimately
  fetch old data). Both became parameters: `records_seen` for scoped counts,
  `check_watermark=False` for backfills.
- **Never fabricate a sale from an ask.** A test fixture once asserted an
  active→sold transition inside the *active* index. The normalizer correctly
  refuses: hits from `listings_active` are pinned `active`; sold status
  comes only from the sold index or explicit sold flags.

---

## 7. Product identity: 959,973 titles, one hard problem

Grailed titles are seller-written free text. 1.3M listings produce 959,973
distinct titles — so "group by title" is analytically meaningless. The
product-identity layer (`src/fmi/linking/product_clusters.py`) attacks this
**non-destructively**: cluster assignments are written alongside the data,
never collapsing or overwriting it.

The approach:

1. **Style-code extraction.** A data-learned regex finds manufacturer codes
   (`o1loc1c0726`, `AR4237`) in titles. The first, hand-guessed pattern found
   1.6% of listings; learning the shape from actual data raised it to 12.1%.
   Style codes are resolved *above* category blocking, so one code unifies
   across categories (a code split 128+66 across two blocks became one
   291-listing cluster).
2. **Blocking + weighted token similarity.** Within brand/category blocks,
   IDF-weighted token overlap proposes candidate pairs; union-find merges
   them; price-ratio compatibility (3×) guards against absurd merges.
3. **Confidence discipline.** Two discriminating tokens are required to link
   (a single shared token like "jacket" once produced a 1,592-listing
   mega-cluster at 0.21 confidence); clusters below 0.45 confidence dissolve
   back to singletons.

The headline discovery is that **style-code usage is brand-cultural**:

| Brand | Listings with style codes |
|---|---|
| Gucci | 12.4% |
| Louis Vuitton | 11.9% |
| Balenciaga | 11.5% |
| Adidas | 7.6% |
| Nike | 6.1% |
| Supreme | 1.2% |

Luxury buyers authenticate against SKUs; streetwear identity lives in model
names ("Box Logo", "Jordan 4 Bred"). One global clustering config cannot
serve both — per-brand strategies are the roadmap.

Known limitation: commodity categories over-cluster —
`wallets os women` groups 130 distinct wallets at 0.90 confidence because
the cohesion formula over-rewards price agreement on items that all cost
about the same.

Current coverage: ~11–17% of listings in high-confidence clusters, varying
by brand. This is the layer external research (see §11) most directly
levels up.

---

## 8. The sold index: from 14 snapshots to a real second side of the market

Before the sold backfill the database was one-sided: 1,299,750 snapshots of which
99.999% were active asks, 14 sold snapshots, zero sale events. Every
"pricing" claim was really an *asking-price* claim.

The sold backfill changes that. Planning covered the top 20 brands of the
~4.82M-record sold index: **6,060 partitions, 1,335,105 reachable sold
listings.** The flow selects `sold_at_i` as its watermark field, the
normalizer maps `soldPrice → sold_price` and nulls `asking_price` on sold
hits, and the run (on Prefect Serverless) merged its first 800K+ sold
snapshots within half an hour of starting.

Even before ingestion, planning counts exposed market structure —
**sold/active velocity ratios** per brand:

| Brand | Sold | Active | Ratio |
|---|---|---|---|
| Supreme | 277,930 | 72,425 | 3.8 : 1 sold-heavy |

The same count requests put Yeezy at about 4.2 : 1 sold-heavy and Gucci at
about 1 : 5 active-heavy; the underlying counts for those two were not kept
in this write-up, so only the ratios are quoted.

Supreme *turns over*; Gucci *accumulates*. That asymmetry — inventory
velocity as a brand signature — is the first genuinely two-sided insight,
and it fell out of the planner's count requests before a single sold row
was stored.

With sold data landing, the highest-value analyses unlock: ask-vs-sold
discount distributions, days-to-sell, sell-through rates, and price-drop
elasticity (does a markdown actually accelerate a sale?).

---

## 9. The analytics layer

Built as an isolated layer with hard boundaries — read-only against the
database, confined to `src/fmi/analytics/`, and no edits to capture,
orchestration or spec files (section 10 explains why the boundaries were
that strict). The layer delivers
pure functions over a connection, no side effects:

- `price_distribution` — quantiles (p25/median/p75/p95) of latest asks
- `condition_premium` — median ask per condition vs brand median ("what does
  deadstock actually earn?")
- `brand_leaderboard` — supply, median ask, dispersion (p75/p25), seller
  counts per brand
- `seller_concentration` — Gini coefficient and top-N shares of listings per
  seller; the bulk-operation detector
- `category_spread`, `active_supply` (point-in-time), `price_movement`
  (per-listing snapshot series)
- A read-only Typer CLI: `brands`, `distribution`, `sellers`, `conditions`

Two hardening passes were applied on review:

1. **Sold-aware supply metrics.** Every metric now requires the *latest*
   snapshot's status to be `active` — filtered **after** ranking, never
   before. Filter status inside the ranking CTE and a sold listing's older
   active snapshot becomes rank 1 again: a zombie returning to the
   leaderboard at a stale ask. This mattered the very day it was written,
   because the sold backfill was pouring 1.34M non-active snapshots into the
   same table the metrics read.
2. **Brand prefiltering before ranking.** Ranking every Grailed snapshot to
   answer a one-brand question re-sorts millions of rows to discard 99%.
   Brand-scoped queries now restrict to the brand's listings *before*
   `ROW_NUMBER` — safe because ranking partitions by listing, so removing
   whole listings can't change any survivor's rank.

Tests: hermetic DuckDB fixtures covering empty tables, median ties,
future-leakage prevention (`as_of` respects `observed_at`), NULL prices
excluded rather than zeroed, sold-exclusion, and the zombie-resurrection
trap. Suite total at the time: **1,223 passing**.

---

## 10. How the work was organized

Development used AI coding agents working in parallel lanes, coordinated by
written briefs and explicit file-ownership rules:

- **Engine lane:** capture, partition planning, backfill execution, cloud
  deployment, merge performance, product identity, and integration of the
  other lanes' work.
- **Review lane:** feature branches (language and narrative intelligence,
  schema expansion) and, critically, **adversarial review of performance
  claims** — it caught the wrong 1.67-hour projection, a wrong completeness
  conclusion about page size, and a wrong residual accounting. Independent
  verification of optimistic numbers repeatedly paid for itself.
- **Analytics lane:** the analytics query layer, built from a self-contained
  brief with hard rules (read-only, path-confined, schema untouched) so it
  could proceed with zero synchronization.

Two operational lessons recur: keep the virtualenv outside any cloud-synced
folder, and resolve every path from the repository root rather than from the
working directory.

---

## 11. Five external resources framing the analysis

Selected from a 25-candidate, five-lens research sweep (academic pricing,
industry reports, liquidity methodology, entity resolution, comparable
landscape), each verified by fetching the actual source:

1. **"Assessing Sale Strategies in Online Markets Using Matched Listings"
   — Einav, Kuchler, Levin & Sundaresan, AEJ: Microeconomics 2015.**
   The canonical method for turning listing data into price-vs-sale-
   probability demand curves: exploit sellers relisting the same item at
   varied prices, then fixed-effects regressions within (seller, item)
   matched sets. FMI's snapshot table plus seller IDs plus product clusters
   reproduce this design almost exactly. Also benchmarks price dispersion
   for *identical* items (~10–15% CV) — an honesty floor for any "market
   price" claim.
   *(pages.stern.nyu.edu/~tkuchler/PDF/EinavKuchlerLevinSundaresan_AEJMicro.pdf)*

2. **WatchCharts Market Index Methodology.** A working, publicly documented
   recipe from the strongest vertical analog (watch resale): indices
   weighted by transaction value with annual rebalancing; market price as a
   weighted 30-day window preferring sold prices with last-ask fallback; and
   a documented lesson that index construction had to move from model level
   to *variant* level to stop mix-shift masquerading as price movement —
   independent validation that style-code-cluster-level pricing is the right
   unit. *(watchcharts.com/watches/index_methodology)*

3. **"Clustering Billions of Products for Agentic Commerce" — Shopify
   Engineering, 2026.** The modern production blueprint for FMI's product-
   identity problem: LLM extraction of model-defining attributes from
   seller-written titles, a cheap singleton detector to skip items that
   never need matching, staged intra-seller-then-cross-seller clustering,
   and a precision-first merge policy (hard precision floor, maximize recall
   subject to it). The direct upgrade path for `product_clusters.py`.
   *(shopify.engineering/catalog-clustering)*

4. **ThredUp 2026 Resale Report (14th annual, with GlobalData).** The
   canonical market sizing: US resale grew 19% in 2025 against 3.6% for
   retail clothing; global secondhand headed to ~$393B by 2030. Its 2026
   thesis — *supply is the new constraint* — makes FMI's sell-through and
   days-to-sell metrics the industry's headline question, and provides the
   growth benchmarks Grailed trends should be compared against.
   *(thredup.com/resale — 2026 PDF)*

5. **Flipper Vantage's published cross-marketplace analysis.** A published
   analysis of sold listings across several resale marketplaces. Two of its
   figures are useful external benchmarks for this corpus: Grailed pays
   about 2× Poshmark for menswear, and median days-to-sell on Grailed is
   about 22 days. *(channelx.world, July 2026 feature)*

Runners-up worth knowing exist: the NBER public eBay Best Offer dataset (98M
listings; the definitive ask-vs-final-price study for offer-based markets
like Grailed), the WDC Products benchmark + Ditto matcher (measurable F1 for
the clusterer), and Jiang/Kotova/Zhang on liquidity (days-to-sell and price
dispersion must be read jointly, never alone).

---

## 12. Where this retrospective stops

At the time of writing the sold backfill was still merging (804K+ sold
snapshots landed). The work planned next:
verification of the completed sold backfill (counts, `sold_price`
population, watermark); per-brand clustering strategies (style codes for
luxury, model-name extraction for streetwear) and a fix for the
commodity-item cohesion limitation in §7; and the ask-versus-sold gap,
days-to-sell and demand-curve estimates that the matched-listings design in
§11 describes.

The arc of this phase: a marketplace index that caps every query at 1,000
results was enumerated completely, into an event-sourced corpus
approaching three million listing records, on managed infrastructure with no
server to operate.
