# LiveRetail — brand-direct retail prices, from live sources

`source = 'LiveRetail'`

## What this is, and why it replaced the archive

A retail reference has to be live to be useful. The earlier retail reference
was read from Internet Archive captures of a retailer's product pages; the
stored rows were a median 378 days old when measured (2026-08-05), and
there is no automated origin route for that retailer. That archive route is
retired. This source is its
replacement, and it is brand-direct and live.

Shopify publishes a storefront product endpoint at `/products.json` on every
shop that has not switched it off. It is the same document the shop serves to
any visitor: JSON rather than HTML, no browser, no credential, no rendering.

**Why this beats the archive for the product**

| Signal | Archive (SSENSE/Wayback) | LiveRetail |
|---|---|---|
| Price age | archive-capture time | current at fetch |
| Markdown | not observable | `compare_at_price` |
| Stock / velocity | not observable | `available` per variant |
| New arrivals | not observable | `published_at` |
| Fibre + country of origin | rarely present | in `body_html` |
| Coverage | luxury e-tail | independent brand-direct labels |

`body_html` carries marketing prose **and** fibre composition **and** country of
origin in one field — e.g. Corridor's *"82% Cotton 17% Polyamide 1% Elastane …
Made in Portugal"*. That single field is what lets a brand's manufacturing
claim and its marketing claim be read against each other at product grain.

## What one row means

**One row is ONE PRODUCT observed live at fetch time**, not one variant.

- `asking_price` — the **current retail ask** in the shop's own currency: the
  lowest price among variants that are actually purchasable, because a price
  attached to a sold-out size is not a price anyone can pay.
- `original_price` — set **only** when the shop itself marks the product down
  (`compare_at_price` above the ask). Never backfilled with the ask, so a
  markdown cannot be manufactured by the parser.
- `sold_price` — **always NULL**, and there is no `sold_at`. This source
  observes what a brand *asks*, never what anyone *paid*. Retail asks, resale
  asks and realized sale prices are three different quantities and this source
  never lets one stand in for another.
- `status` — `active` while any variant is purchasable, `unavailable` when none
  is. **Never `sold`**: a stock-out is an inventory fact; `sold` in this corpus
  means a transaction happened, and none is observable here.
- `brand` — the **registry name**, never the payload's `vendor`. See below.
- `brand_raw` — the payload's `vendor`, kept as a manufacturing signal.
- `description` — `body_html` verbatim, so composition and country of origin are
  queryable today (see the known gap below).

### `vendor` is the mill, not the brand

Measured 2026-08-05: one shop's 250 products carry **20 distinct `vendor`
values** — the four most common account for 42, 36, 34 and 25 products — and
only 25 products name the shop itself. A second shop ships maker names
alongside its own.

Keying `brand` on `vendor` would shatter one catalogue into twenty brands that
do not exist and make every brand-level aggregate wrong. `vendor` goes to
`brand_raw`, where "which mill made which garment" is genuinely useful.

### Products priced at zero are skipped

Measured 2026-08-05: 174 of 10,860 products price at `0.00`. They are not
garments. Left Field NYC's are store utilities — `Shipping`, `Vegan Patch`,
`darn jeans` (a repair service), `ecxchange`. Paloma Wool's 154 are **lookbook
slides** (`SS26 - Look 119`, no `product_type`, zero variants available).

Storing those as a $0 ask would put a price nobody charges into a reference
price table, so they are skipped and counted (`skipped_no_price`).

> **Data caveat.** The harvest that produced the measurements below predates
> this rule, so the production table holds 174 rows with `asking_price = 0`
> from that run. Filter `asking_price > 0` when reading it. The parser has
> refused such rows since.

## Currency is measured, never inferred

`/products.json` **does not state a currency.** `https://{host}/meta.json` does,
and it is fetched once per brand per run.

This matters more than it looks. The original probe order recorded Norse
Projects at a median variant price of "1300"; read as dollars that would have
put a ~EUR190 sweater into the corpus as a $1,300 one. Measured, Norse Projects
is **DKK**. Guessing currency from a TLD is exactly the conflation the house
rule forbids.

Measured spread over the 2026-08-05 corpus: USD 5,628 rows · GBP 4,315 ·
EUR 638 · DKK 279. **Never aggregate `asking_price` across this source without
grouping by `currency`.**

If a shop's live currency ever disagrees with the registry, the run records
`currency_drift` and the flow logs it at ERROR with the `WATCHDOG:` token.

## Measured brand roster (2026-08-05)

27 of 33 probed brands answer. `products` is from the `--max-pages 2` run;
`comp%` is the share of products stating fibre **percentages**, `made%` the
share stating "Made in X", `mkdn%` the share the shop currently marks down.

| Brand | Cur | Products | comp% | made% | mkdn% | skipped |
|---|---|---:|---:|---:|---:|---:|
| Aime Leon Dore | USD | 500 | 90.2 | 92.6 | 63.6 | 0 |
| Wax London | GBP | 500 | 41.0 | 0.0 | 56.2 | 0 |
| Stussy | USD | 500 | 99.0 | 0.0 | 0.0 | 0 |
| Bode | USD | 500 | 90.2 | 96.8 | 0.0 | 0 |
| Drakes | GBP | 500 | 88.2 | 84.8 | 0.0 | 0 |
| Taylor Stitch | USD | 500 | 87.2 | 97.6 | 41.8 | 0 |
| Rowing Blazers | USD | 500 | 38.0 | 8.4 | 56.0 | 0 |
| Percival | GBP | 500 | 75.0 | 61.0 | 23.2 | 0 |
| Universal Works | GBP | 500 | 71.4 | 0.4 | 57.2 | 0 |
| Oliver Spencer | GBP | 500 | 27.4 | 1.4 | 54.4 | 0 |
| Folk | GBP | 500 | 90.6 | 77.8 | 43.4 | 0 |
| YMC | GBP | 500 | 0.0 | 9.8 | 47.6 | 0 |
| Iron Heart | GBP | 500 | 21.2 | 4.0 | 4.6 | 1 |
| Freenote Cloth | USD | 500 | 64.0 | 23.4 | 12.6 | 0 |
| Paloma Wool | EUR | 500 | 0.2 | 69.2 | 0.0 | 154 |
| Noah | USD | 499 | 93.4 | 92.8 | 37.5 | 3 |
| Corridor NYC | USD | 445 | 92.4 | 23.4 | 67.4 | 0 |
| 3sixteen | USD | 363 | 71.6 | 75.8 | 14.0 | 2 |
| 18 East | USD | 332 | 34.6 | 3.3 | 0.0 | 0 |
| Story mfg | GBP | 315 | 80.0 | 0.0 | 32.7 | 0 |
| Dehen 1920 | USD | 280 | 93.2 | 96.8 | 0.0 | 0 |
| Norse Projects | DKK | 279 | 2.9 | 1.4 | 0.0 | 0 |
| Alex Mill | USD | 249 | 87.6 | 4.0 | 0.4 | 0 |
| Lisa Says Gah | USD | 242 | 86.0 | 73.6 | 36.0 | 0 |
| Left Field NYC | USD | 202 | 21.8 | 3.5 | 5.0 | 13 |
| Nomasei | EUR | 138 | 83.3 | 2.2 | 24.6 | 1 |
| Ginew | USD | 16 | 81.2 | 43.8 | 31.2 | 0 |

**Overall: 10,860 products fetched · 10,686 stored · composition 62.5% ·
made-in 41.2% · marked down 28.4%.**

Six probed hosts have no storefront JSON route at the probed host. They are
recorded in the registry with their probe status rather than dropped, and are
not collected.

### Reading the coverage columns honestly

`comp%` counts products stating fibre **percentages**. Fibre named *without* a
percentage is deliberately **not** counted — YMC writes "Merino wool yarn" and
"Portuguese wool and cotton", which is a weaker claim than "82% Cotton", and
folding it in would quietly redefine the metric. YMC's 0.0% is a real finding
about label transparency, not a parser miss.

`made%` counts **only** "Made in X". Norse Projects writes "Designed in Denmark,
and meticulously assembled in Europe" — a design origin and a continent, neither
of which is a country of manufacture. Widening the pattern to catch that would
put marketing geography into a manufacturing field, which is the exact
conflation this source exists to let an analyst *detect* rather than commit.

## Pacing rules

- **≥ 1 second between requests to the same host.** `--delay` is refused below
  1.0.
- **One request at a time per host.** Brands are walked by a bounded pool
  (`--workers`, default 4), but `DomainRateLimiter` holds one lock per host, so
  a shop never sees two concurrent requests.
- **`Retry-After` is honored** on 429.
- **A 403 or a surviving 429 stops that brand for the run.** It is recorded
  with status `blocked` and is not fetched again in that run.
- **Pagination** walks `?page=N&limit=250` until a short page or `--max-pages`.
  250 is the endpoint's hard cap; the endpoint publishes no page count, so a
  short page is the only end-of-catalogue signal.
- A courtesy contact rides in the User-Agent so a shop owner who wants this to
  stop has an address to write to. The address is read from
  `FMI_OPERATOR_CONTACT`; the harvest refuses to start when it is unset.

## Storage path

Documents go to Parquet, then through **`fmi.capture.ingestion.merge_core`** via
the `LIVE_RETAIL` `MergeSource` — never hand-written INSERTs. That buys the four
properties a private write path does not inherit: evidence in `raw_observations`
before anything is parsed, a snapshot written only when
`(asking_price, status, sold_price)` actually changed, an enrich-only identity
upsert, and a constant number of statements per window.

`capture_method` is `http_get`, already in `fmi.vocab.controlled_values.CaptureMethod`
and honest here: a plain GET of a public endpoint, parsed as sent, no browser and
no script execution. **No vocabulary deviation is required.**

The capture run is opened **before** any fetching and the connection is then
closed for the duration of the walk. A connection held across a multi-minute
crawl can lose its socket and leave the run row open. The run is closed on a **fresh** connection so the close never
rides on a socket the merge may have lost.

`run_id` **is** the `capture_id`, so `merge_core` finds the run row already open
and updates it instead of inserting a second row for the same run.

### Verified idempotent

A re-run merged `resale_listings: 0`, `listing_snapshots: 1` — zero duplicate
identity rows, and one genuine price move caught by the change gate. That is the
gate working exactly as designed.

## Known limitations

**1. `raw_observations` churn from `updated_at`.**

Measured 2026-08-05 over 45 seconds, page 1 of six brands:

| Brand | products | document changed | changed **only** in `updated_at` | price/availability changed |
|---|---:|---:|---:|---:|
| Bode | 100 | 100 | 100 | 0 |
| Corridor NYC | 100 | 100 | 100 | 0 |
| Stussy | 100 | 100 | 99 | 1 |
| Taylor Stitch | 100 | 100 | 100 | 0 |
| Folk | 100 | 0 | 0 | 0 |
| Ginew | 16 | 16 | 16 | 0 |

Five of six shops rewrite `product.updated_at` on essentially every product on
every fetch with **no substantive change**. `merge_core` derives
`observation_id` from `sha256(raw_json)`, so every one of those looks new: a
full run re-inserted **8,877 raw observations while writing 1 snapshot**. Left
alone that is roughly 3.5M rows a year of timestamp noise, against a
`raw_observations` table currently holding ~3.2M rows in total.

The harvest deliberately does not paper over this. Stripping a timestamp *we*
generated (`_observed_at`) from the hashed document is correct and is done.
Stripping the *platform's own field* would mean storing a document that is not
what the shop served, which is precisely what the `raw_observations` doctrine
forbids.

The fix belongs in `merge_core`: give
`MergeSource` an optional `identity_excludes: tuple[str, ...]` applied when
computing `content_sha256` **only**, leaving the stored `raw_json` verbatim.
`LiveRetail` would then pass `("product.updated_at", "product.variants[].updated_at")`.

**2. `merge_core` writes a fixed listing column set.** It omits `materials`,
`colors`, `product_id`, `size_system`, `sku_style_code` and `country_code`,
although `resale_listings` has all six. The intake row populates them anyway, so
the day that column list widens this source needs no change. Meanwhile nothing
is lost: `body_html` is stored verbatim in `raw_observations.raw_json` **and**
written to `resale_listings.description`, so composition and country of origin
are queryable today (measured: 6,797 descriptions carry a composition, 5,262
carry "Made in").

**3. The adapter binding is not wired.**

The registry (`fmi.capture.brands.live_retail`) **is** bound and is the
authority on hosts and currencies. The adapter is **not**:
`src/fmi/capture/adapters/shopify_storefront.py` exposes a different surface
than the one the harvest probes for. It offers

```
ShopifyStorefrontAdapter(brand: LiveRetailBrand | None)
    .parse(payload, url, observed_at) -> ParsedObservation   # SourceAdapter contract
    .parse_all(...)                                          # many products
parse_body_html(body_html) -> BodyFacts                      # fibres + origin
```

— no `parse_product(product, brand=, observed_at=)`, which is the single named
entry point the harvest probes for. The harvest therefore **refused to guess**,
logged the deviation to stderr, recorded
`"parser": "inline:adapter_present_without_parse_product"` in the capture-run
manifest, and used its own `normalize_product`. No run is ambiguous about which
parser produced it.

The adapter's `parse_body_html` is a
materially better composition parser than the harvest's regex — it returns
structured `FiberShare` records, a `materials_percent_total` sanity check, and
proper country matching, where the inline version returns strings. **Expect the
coverage percentages in the table above to move once it is wired.**

Either side can close it: add `parse_product` to the adapter, or repoint
`_resolve_parser()` in the harvest at `parse`/`parse_all`. The table above
is the calibration and has to be re-measured (`--dry-run` across the roster)
when that happens.

**4. Catalogues include non-apparel.** `/products.json` serves the whole shop —
Corridor NYC sells books. `category` (from `product_type`) is stored, so filter
on it rather than assuming every row is a garment.

## Running it

```bash
# whole roster, 2 pages per brand
python scripts/live_retail_harvest.py --max-pages 2

# measure coverage without touching the database or the filesystem
python scripts/live_retail_harvest.py --dry-run --max-pages 1

# a few brands
python scripts/live_retail_harvest.py --brands corridor-nyc,wax-london
```

This contacts the live storefronts, so read "Responsible use" in the README
first. `DATABASE_URL` must be set (loaded from `.env` via dotenv). Without it
the script **refuses to run** rather than let `connect()` fall back to DuckDB,
which is not the corpus.

Wall time for the full `--max-pages 2` run: **59 seconds** for 27 brands / 10,860
products, at 1 request per second per host with 4 workers.

## Prefect deployment

The flow is `src/fmi/orchestration/live_retail_flows.py:live_retail_daily`,
designed to run daily at **08:00 UTC** — after the 06:00 Grailed incremental
and past the 07:30 nightly export, so the two capture engines never hit the
same database endpoint at the same minute.

The deployment is not part of `prefect.yaml` in this repository. To schedule
it, add this block to the `deployments:` list:

```yaml
- name: live-retail-daily
  entrypoint: src/fmi/orchestration/live_retail_flows.py:live_retail_daily
  work_pool:
    name: fmi-serverless
    job_variables: *fmi_env
  schedules:
  # 08:00 UTC: after the 06:00 Grailed incremental and the 07:30 export, so
  # the capture engines never share a minute on the database endpoint.
  - cron: "0 8 * * *"
    timezone: "UTC"
  parameters:
    max_pages: 4
    delay: 1.0
    workers: 4
    brands: ""
    db_path: "data/fmi.duckdb"
```

No new `pip_packages` are needed — the flow uses `httpx`, `psycopg` and
`pyarrow`, all already in the shared `*fmi_env` anchor.

> **Packaging note:** the flow imports the harvest engine
> from `scripts/`, which is **outside** the hatchling wheel
> (`packages = ["src/fmi"]`). The existing `git_clone` pull step clones the whole
> repository, so the engine is present and `_load_harvest()` finds it next to
> `src/`. If the pull step is ever narrowed to the installed package, this
> deployment breaks with an explicit `ModuleNotFoundError` naming every path it
> searched — it will not fail silently.

### Failure surfacing

Mirrors the failure discipline in `prefect_flows.py`: a run that captured
nothing must never finish green:

- **One brand failing does not kill the run.** Isolation lives in `fetch_brand`,
  which converts any per-shop exception into a recorded result.
- **Losing more than `WATCHDOG_FAILURE_RATIO` (20%) of planned brands** logs the
  literal `WATCHDOG:` token at ERROR. Currency drift and a failed merge log it
  too. The token and the ratio are **imported** from `prefect_flows`, not
  re-declared, so retuning the threshold moves both engines together.
- **Capturing zero brands raises `NothingCapturedError`**, so the flow run lands
  Failed rather than Completed. The raise happens last, after the capture run is
  closed and the report assembled, so it costs the green checkmark and nothing
  else.

A Prefect automation on "Flow run state entering Failed or Crashed" turns
that state into a notification; scope it to `live-retail-daily` alongside the
Grailed deployments.

## Adding a brand

1. **Probe it first.** `curl -s https://HOST/products.json?limit=1 | head -c 400`
   and `curl -s https://HOST/meta.json`. Anything other than a JSON answer means **stop** — record the
   brand with its probe status and do not collect it.
2. **Add a `LiveRetailBrand`** to `LIVE_RETAIL_BRANDS` in
   `src/fmi/capture/brands/live_retail.py` with the host that answered *after
   redirects*, the `currency` read from `/meta.json`, the `ProbeStatus`, and a
   dated one-line `probe_note`. Hosts without a route belong in the registry too, so
   the roster records what was probed.
3. **Check `vendor` before trusting it.**
   `curl -s '…/products.json?limit=250' | jq -r '.products[].vendor' | sort | uniq -c | sort -rn`.
   If it names mills rather than the label, that is expected; `brand` comes from
   the registry name regardless.
4. **Dry-run it.** `python scripts/live_retail_harvest.py --dry-run --brands NEW-SLUG`
   and read `composition_pct`, `made_in_pct` and `skipped_no_price` before
   scheduling it. A brand with a high skip count is publishing lookbook or
   service entries and is worth a look.

The partition slug is derived from the registry **name**, not the host, so a
shop that moves hosts keeps writing to the same partition.
