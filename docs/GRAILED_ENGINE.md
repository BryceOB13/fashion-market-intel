# Grailed market intelligence engine

## Purpose and access basis

The engine collects public Grailed market-search results through the read-only
Algolia route whose search configuration is embedded in Grailed's public
`__NEXT_DATA__` page payload. Both `grailed.com` and `algolia.net` are registered
as `public_page_permitted` in the scope registry (`fmi.capture.scope_gate`).
Private, authenticated, and credential-protected resources remain outside the
collection scope.

Every successful direct run is recorded in `capture_runs` with:

- `source = 'Grailed'`
- `capture_method = 'algolia_direct'`
- `access_basis = 'public_page_permitted'`
- `result_status = 'success'`

## Data path

1. `CredentialResolver` reads the `__NEXT_DATA__` script from
   `https://www.grailed.com/shop`, extracts the Algolia application ID,
   search-only key, and index names, and caches them for one hour.
2. `GrailedAlgoliaClient` sends synchronous search requests with a maximum of
   three attempts. A 401 or 403 may refresh the public page configuration once;
   after that the client raises `AccessBlockedError`.
3. `PartitionPlanner` issues count-only requests and recursively divides an
   oversized result set into disjoint cells: price intervals (`plan`) or
   categorical facets plus price (`plan_intelligently`, see "Multi-dimensional
   planning"). Every leaf contains at most 900 expected hits.
4. `write_partition` atomically publishes the raw hits as Zstandard-compressed
   Parquet.
5. `merge_incremental` normalizes the raw hits, upserts listing identity,
   appends changed snapshots, records raw lineage, and marks the capture run
   partial pending validation.
6. `validate_run` checks partition completeness, active/sold price separation,
   and monotonic run watermarks, then marks the run successful.
7. The Prefect flow advances the watermark only after validation succeeds.
8. The Dagster sensor detects successful direct runs and requests downstream
   asset materialization.

Raw files use this layout:

```text
data/raw/grailed/
  index=<logical-index>/
    scrape_date=<YYYY-MM-DD>/
      run_id=<UUID>/
        partition-<SHA256>.parquet
```

Each raw row contains `listing_id`, the complete `raw_json` object, and the UTC
write time. The Parquet path is retained on `raw_observations`, so every
normalized row can be traced back to its immutable partition.

## Partition guarantees

Partitions are identified by `sha256(filter_string)`. A price split always
uses half-open ranges:

```text
price >= lower AND price < split
price >= split AND price < upper
```

This makes boundaries non-overlapping. The planner chooses the available price
boundary whose cumulative facet count is closest to half of the parent. If an
oversized result set has only one price value and therefore cannot be divided
safely, planning raises `PartitionPlanningError` by default. The flows plan
with `allow_truncation=True` instead: such a partition is recorded with
`status = "truncated"` and the reachable count, so a completeness check reads
the shortfall as a known truncation rather than as a silent miss.

## Multi-dimensional planning

Price alone cannot divide every cell: prices are integers, so a single dense
price point is terminal. `PartitionPlanner.plan_intelligently` therefore
chooses, per node, the dimension that most reduces the largest resulting cell.
One count-only request returns `nbHits` and every candidate facet
distribution, so choosing a dimension costs the request that measuring the
node already required. A categorical split emits one child per kept value
plus a remainder child that excludes them all, which keeps coverage
exhaustive; multi-valued facets are refused because they break disjointness.
`tests/test_partition_planner_multidim.py` pins those properties.

At fetch time the flows raise `PartitionOverflowError` for any partition
whose live `nbHits` exceeds what can be paged, so an oversized partition is
recorded for replanning instead of being stored as complete.

Manifests are generated, not shipped. The repository carries one small
synthetic example, `data/manifests/grailed/partitions.example.json` (three
partitions over invented brand names), so the schema has a worked instance
and a test can load it. The planner regenerates the real ones:

| Manifest (generated) | Planner | Used by |
| --- | --- | --- |
| `partitions.json` | `plan` (price intervals); written by the flow itself when the manifest it is given does not exist | default path in `prefect_flows.py` and the CLI |
| `partitions_live.json` | `plan` per brand, via `scripts/build_live_manifest.py` | `grailed-daily-incremental` |
| `partitions_multidim.json` | `plan_intelligently`, then `save_manifest` | `grailed-full-backfill` |

Planning issues count-only requests against the live search index, so it
needs network access and is not run by the test suite. A deployment on an
ephemeral runner reads a manifest only if it is committed to the copy being
deployed.

Manifests are JSON arrays of:

```json
{
  "partition_id": "<sha256>",
  "filter_string": "price >= 0 AND price < 250",
  "expected_count": 612,
  "status": "planned"
}
```

Planning manifests describe the full index. Each run also writes a run-specific
manifest whose completed partitions carry the number of hits actually fetched;
this keeps incremental validation aligned with watermark-filtered captures.

## Normalization and deduplication

`normalize_hit` is a pure function. It preserves missing source fields as
`NULL`. Important mappings include:

| Raw field | Canonical field |
| --- | --- |
| `listingID` / `id` / `objectID` | `listing_id` |
| `title` | `item_name` |
| `designers[0]` | `brand` and `designer_names` |
| `price_updated_at` / `priceUpdatedAt` | active `observed_at` |
| `sold_at` / `soldAt` | sold `observed_at` |
| `price` | active `asking_price` |
| `soldPrice` | sold `sold_price` |
| `user.id` (fallbacks: `user.username`; `seller.*` on rendered pages) | `seller_id` |

An active hit always has `sold_price = NULL`; a sold hit always has
`asking_price = NULL`.

The merger compares `md5(asking_price || status || sold_price)` with the most
recent snapshot for the same Grailed listing. It appends a snapshot only when
that market state changes. Raw observations are keyed separately: the
observation id is `uuid5(listing_id, sha256(raw hit))`, so the same content
seen twice is one observation whichever capture saw it, while changed content
records new raw lineage even when the normalized snapshot is unchanged.

## Incremental and backfill flows

`grailed_daily_incremental`:

- loads the saved partition plan or creates it;
- reads the last index watermark;
- applies a one-day overlap to the search timestamp filter;
- stops paging when a returned page has no records newer than the overlap;
- merges and validates the run;
- advances the watermark after validation.

The deployment helper assigns cron `0 6 * * *`:

```python
from fmi.orchestration.prefect_flows import grailed_daily_deployment

deployment = grailed_daily_deployment()
```

`grailed_full_backfill` fetches every page in every selected partition and
performs one merge after all partition files have been written.

Both flows accept `single_partition=True` for a bounded dry run.

## Browser route

The flow has a second route to the same public pages: a Playwright collector
(`fmi.capture.fallback`). The flow uses the search route by default and
selects the browser route for a partition when the search client, after
refreshing its page-derived configuration, raises `AccessBlockedError`. The
browser route:

- launches Chromium with the launch arguments in
  `BrowserFallbackCollector._get_launch_args` (the `AutomationControlled`
  Blink feature is disabled) and a fixed context (viewport, locale, time
  zone), and adds an init script that sets `navigator.webdriver`, plugin and
  language properties; with `enable_stealth=True` (what the flow passes) it
  also applies the optional `playwright-stealth` package when that package is
  installed;
- supports proxy egress (`FMI_PROXY_URL` / `FMI_PROXY_LIST`), moving to the
  next proxy every 50 requests when a list is configured;
- performs bounded scrolling on a public hub;
- visits listing URLs sequentially with a fixed delay;
- reads each listing's rendered `__NEXT_DATA__` payload;
- classifies every rendered page (`classify_page`) and returns a structured
  error for anything that is not content. A challenge or error page is never
  parsed.

Hits from this route are written through `write_partition`, so normalization
and merging are source-path independent. The browser collectors do not
consult the scope registry or `robots.txt` themselves; the hosts they are
pointed at are fixed by the flow. None of the deployments in `prefect.yaml`
can run this route, because the managed runner has no browser: it runs only
when an operator runs the flow on a worker with Chromium installed. See
"Responsible use" in the README.

## User-Agent by route

| Route | User-Agent sent |
| --- | --- |
| Grailed search route, and the page fetch that discovers its configuration | fixed browser-style string ending in `fashion-market-intel/0.1` (`FIXED_USER_AGENT`) |
| Browser route | Chromium's own |
| `scripts/vinted_backfill.py`, `scripts/goat_variant_backfill.py`, `scripts/fetch_specs.py` | fixed browser-style string |
| Poshmark bulk harvester | declared research-client string (`poshmark_bulk.USER_AGENT`) |
| Live-retail harvest | declared client string carrying the operator contact from `FMI_OPERATOR_CONTACT` |
| Wayback and editorial-review harvesters | the HTTP library's default |

## Installation and verification

Install both optional runtime groups and the Chromium build:

```bash
uv sync --extra capture --extra orchestration
uv run playwright install chromium
```

Run the focused engine tests:

```bash
uv run pytest -q tests/test_grailed_engine.py
```

The focused suite includes a mocked one-partition incremental flow from search
response through watermark advancement. Run the complete repository gate with:

```bash
uv run pytest
uv run ruff check .
```
