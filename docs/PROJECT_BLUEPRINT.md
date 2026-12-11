# Project Blueprint — Fashion Market Intelligence

Full architecture description as of the first cloud deployment (2026-07-30): layers, data flow,
cloud infrastructure, and code layout. Companion documents:
[ARCHITECTURE.md](ARCHITECTURE.md) (workbook layer rationale),
[GRAILED_ENGINE.md](GRAILED_ENGINE.md) (capture engine internals),
[INFRASTRUCTURE.md](INFRASTRUCTURE.md) (services and deployment),
[CAPTURE_STANDARD.md](CAPTURE_STANDARD.md) (collection policy).

## What the system is

FMI connects the language of fashion collections (named inspirations, eras,
references, construction details, critical reception) to what later happens in
resale markets (listing supply, realized demand, regional movement, cultural
resurgence). The design contract is a workbook extracted to `spec/*.json`:
16 canonical tables, 199 fields, 18 point-in-time metrics, 18 capture
controls, and a 14-step research-agent workflow. Code reads the contract
through `fmi.spec`; `scripts/fidelity_check.py` fails the build if code and
spec drift.

The repo is also the canonical home of the Streetwear Trend Detector
(`packages/streetwear-trend-detector/`), whose Reddit/Google Trends
early-warning engine feeds the same event-time schema.

## Layers

| Layer | Technology | State |
|---|---|---|
| Capture | httpx Algolia client + Playwright browser route | Working; optional proxy egress |
| Raw artifacts | Zstd Parquet partitions + immutable artifact bundles | Working; S3-compatible object storage |
| System of record | Managed PostgreSQL — 16-table schema | Deployed |
| Analytical engine | DuckDB over partitioned Parquet | Working; lake on object storage |
| Normalization / linking | Pure-function normalizers, entity resolution | Working |
| Metrics / signals | 18 point-in-time metric definitions, event-time, as-of dated | Working |
| Retrieval | LanceDB hybrid search (`embeddings` keeps DuckDB IDs authoritative) | Scaffold |
| Agent | Deterministic 14-step path; SQLGlot policy gate; LangGraph/DSPy behind extras | Deterministic path working |
| Service | FastAPI + Streamlit application modules | Working modules behind extras |
| Orchestration | Prefect Cloud (deployed) · Dagster assets (partial) | Deployed |

## Data flow (Grailed engine, end to end)

1. **Discover** — `CredentialResolver` reads Grailed's public `__NEXT_DATA__`
   payload from `grailed.com/shop`, extracts the Algolia application ID,
   search-only key, and index names; cached one hour.
2. **Plan** — `GrailedPartitionPlanner` issues count-only requests and
   recursively splits the index into disjoint half-open price ranges, ≤900
   expected hits per leaf. Manifests are JSON arrays keyed by
   `sha256(filter_string)`.
3. **Fetch** — `GrailedAlgoliaClient` pages through each partition (bounded
   retry, one refresh of the page-derived configuration). When the search
   client raises `AccessBlockedError`, the flow selects, per partition,
   `BrowserFallbackCollector` (Playwright; optional proxy egress), which
   classifies every rendered page and never parses a non-content page.
4. **Write raw** — `write_partition` atomically publishes Zstd Parquet under
   `raw/grailed/index=<idx>/scrape_date=<date>/run_id=<uuid>/partition-<sha256>.parquet`.
5. **Merge** — `merge_incremental` normalizes hits (NULL-preserving),
   upserts listing identity, appends changed snapshots to
   `listing_snapshots`, records lineage in `raw_observations`.
6. **Validate** — `validate_run` checks partition completeness, active/sold
   price separation, and monotonic watermarks; only then is the
   `capture_runs` row marked `success` and the watermark advanced.
7. **Downstream** — metrics/signals computed in event time with as-of dates;
   a Dagster sensor can request downstream asset materialization.

Every capture run lands in `capture_runs` with
`source='Grailed'`, `capture_method='algolia_direct'` (or the browser route
method), `access_basis='public_page_permitted'`, and a result status.

## The 16 canonical tables

`capture_runs`, `collections`, `cultural_documents`, `embeddings`,
`entity_links`, `evaluation_results`, `evidence_spans`, `fashion_entities`,
`fashion_relationships`, `fashion_terms`, `listing_snapshots`,
`query_traces`, `raw_observations`, `resale_listings`, `sale_events`,
`signals_daily`.

DDL is generated at runtime from the spec by `fmi.db.ddl.build_ddl` in two
dialects (`duckdb`, `postgresql`) and applied idempotently
(`CREATE TABLE IF NOT EXISTS`, `CREATE OR REPLACE VIEW`, 14 read views).
Column comments carry the workbook field definitions.

## Cloud infrastructure

```
                 Prefect Cloud (<account>/<workspace>)
                 pool:        fmi-serverless (managed)
                 deployments: grailed-daily-incremental (cron 0 6 * * * UTC)
                              grailed-full-backfill     (manual)
                              nightly-corpus-export     (cron 30 7 * * * UTC)
                 secrets:     Secret blocks, resolved per run
                                 |
          +----------------------+----------------------+
          v                      v                      v
   optional egress        managed PostgreSQL     S3-compatible storage
   proxy (operator-       16 tables (system      s3://<bucket>/
   supplied)              of record)               artifacts/... (raw bundles)
                                                   lake/...      (Parquet lake)
```

- **Storage selection is environment-driven** (`fmi.config.Settings`):
  `DATABASE_URL` set → `fmi.db.connection.connect` returns a psycopg
  connection, else DuckDB. All four `R2_*` variables set →
  `use_cloud_storage` is true: `fmi.capture.artifacts` uploads bundles via
  boto3 and `fmi.lake.writer` writes Parquet through DuckDB httpfs, both
  with local-filesystem fallback.
- **Proxy**: `FMI_PROXY_URL` is passed explicitly to the Algolia client's
  httpx clients and to Playwright context options in the browser route
  (`FMI_PROXY_LIST` supplies a pool). It is optional.
- **Secrets**: real values live only in a gitignored `.env` locally and in
  Prefect Secret blocks for flow runs, resolved at run time by
  `fmi.orchestration.prefect_flows.load_runtime_secrets`; never stored in the
  deployment. See [INFRASTRUCTURE.md](INFRASTRUCTURE.md).
- Smoke test: `scripts/smoke_test.py` round-trips the database and object
  storage paths. It needs real credentials and is not part of the test suite.

## Code layout

```
spec/                        Extracted workbook contract (JSON) + source xlsx
prefect.yaml                 Deployment definitions (work pools, schedules)
scripts/
  extract_spec.py            Regenerate spec/*.json from the workbook
  fidelity_check.py          Spec-versus-code verifier (exit 1 on drift)
  init_db.py                 Create local DuckDB with full schema
  smoke_test.py              Cloud round-trip smoke test (PostgreSQL + object storage)
src/fmi/
  spec.py                    Typed access to spec/*.json
  config.py                  Settings: paths, credentials, cloud switches
  db/                        Runtime DDL (2 dialects), connections, 14 views
  models/                    Pydantic models, one per canonical table
  capture/
    apis/                    Algolia client, partition planner, eBay/StockX/Exa
    fallback/                Playwright browser collectors (optional proxy egress)
    ingestion/grailed/       writer, merger, validator, normalize
    artifacts.py             Immutable artifact bundles (R2 or local)
  lake/                      Parquet lake writer (R2 via DuckDB httpfs, or local)
  normalize/  dedup/  linking/   Canonicalization and entity resolution
  metrics/  analytics/  rank/    18 point-in-time metrics, signals, ranking
  census/  vocab/            Source census; generated controlled-value enums
  agent/  evals/             14-step research workflow, SQL policy gate, evals
  api/  ui/  cli.py          FastAPI, Streamlit, Typer CLI surfaces
  orchestration/
    prefect_flows.py         grailed_daily_incremental, grailed_full_backfill
    (dagster assets)         Streetwear detector source assets
packages/streetwear-trend-detector/   Embedded detector (code; runtime data external)
tests/                       Contract and behaviour tests (synthetic fixtures)
```

## Operational notes

- **Run environment**: flow runs start from a fresh clone; `prefect.yaml`
  installs the cloned tree (`pip install --no-deps .`) so `import fmi` never
  depends on path semantics or an editable install.
- **Schedules**: `grailed-daily-incremental` runs 06:00 UTC daily with a
  one-day watermark overlap; `grailed-full-backfill` is manual-trigger only
  (supports `single_partition=true` for bounded runs).
- **Access policy**: only public, unauthenticated resources are collected;
  private and credential-protected resources are out of scope by design. The
  scope registry (`fmi.capture.scope_gate`) is default-deny for the capture
  core. See [CAPTURE_STANDARD.md](CAPTURE_STANDARD.md).
