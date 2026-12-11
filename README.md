# Fashion Market Intelligence

An event-time market-intelligence engine for fashion resale. It captures
public marketplace listings and realized sales, keeps asks and sales as
separate facts with full lineage, computes point-in-time signals over them,
and exposes the result through a CLI, an HTTP API and a four-tool MCP server.

The production corpus behind the measured results in `docs/` held 2.9M Grailed
listing snapshots with about 1.28M realized sale prices across nine years, plus
smaller Poshmark, GOAT and Vinted layers and an archived retail reference
(snapshot of 2026-08-05, [`docs/SOURCE_STATUS.md`](docs/SOURCE_STATUS.md)).
The corpus is not distributed with this repository; the code, the schema
contract, the tests and the analysis write-ups are.

The repository also houses the Streetwear Trend Detector
(`packages/streetwear-trend-detector/`), a Reddit and Google Trends
early-warning engine whose output feeds the same event-time schema. Both serve
one goal: **find emerging fashion signals early, then verify them against
attributable cultural and market evidence without lookahead.**

## Architecture

```mermaid
flowchart LR
    subgraph sources [Sources]
        S1[Marketplace pages]
        S2[Official APIs]
        S3[Authorized exports]
        S4[Local Reddit archive]
        S5[Exa web evidence]
        S6[Google Trends cache]
    end
    subgraph capture [Capture and import]
        C1[Scope gate + pinned browser]
        C2[API clients]
        C3[Intake CSV validation]
    end
    R[(raw_observations + artifact bundles)]
    N[Normalize and link]
    F[(Facts and dimensions)]
    M[(Signals and marts)]
    subgraph consume [Consumption]
        A[Agent workflow]
        API[FastAPI]
        UI[Streamlit]
        MCP[MCP server]
    end
    EV[(evidence_spans + relationships)]
    EVAL[(evaluation_results)]

    S1 --> C1
    S2 --> C2
    S3 --> C3
    S4 --> C3
    S5 --> C2
    S6 --> C3
    C1 --> R
    C2 --> R
    C3 --> R
    R --> N
    N --> F
    F --> M
    M --> A
    A --> API
    API --> UI
    M --> MCP
    N -.-> EV
    EV -.-> A
    A -.-> EVAL
```

Evidence is a side channel that every semantic claim must pass through: terms, entity links and relationship edges each carry an `evidence_observation_id` or evidence span. Evaluation is the other side channel: extraction, linking, SQL generation, retrieval and answers are scored into `evaluation_results` before anything changes in production.

| Layer | Implementation |
| --- | --- |
| Contract | A design workbook extracted to `spec/*.json`: 16 canonical tables, 199 fields, 18 metrics, 18 capture controls, a 14-step research workflow. Code reads it through `fmi.spec`; `scripts/fidelity_check.py` fails on drift. |
| Capture | A public search-API client with a recursive partition planner (`fmi.capture.apis`), page adapters per source (`fmi.capture.adapters`), a Playwright browser route (`fmi.capture.fallback`), bulk and archive importers, and a human-in-the-loop page workflow. |
| Storage | PostgreSQL when `DATABASE_URL` is set, otherwise local DuckDB. One runtime DDL generator emits both dialects (`fmi.db.ddl`). Raw hits land as Zstandard Parquet; artifact bundles and the lake can live on S3-compatible object storage. |
| Analytics | Point-in-time metric SQL (`fmi.metrics`), pricing, language and supply analytics (`fmi.analytics`), dedup, entity resolution and product clustering (`fmi.dedup`, `fmi.linking`), ranking (`fmi.rank`). |
| Serving | Typer CLI (`fmi`), FastAPI (`fmi.api`), Streamlit (`fmi.ui`), and the MCP server (`fmi-mcp`, `fmi.mcp_server`). |
| Orchestration | Prefect flows and `prefect.yaml` (daily incremental, manual backfill, nightly corpus export); a partial Dagster asset graph. |

More detail: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) (layer rationale),
[`docs/PROJECT_BLUEPRINT.md`](docs/PROJECT_BLUEPRINT.md) (data flow end to
end), [`docs/GRAILED_ENGINE.md`](docs/GRAILED_ENGINE.md) (capture engine),
[`docs/INFRASTRUCTURE.md`](docs/INFRASTRUCTURE.md) (deployment).

## What is technically interesting

- **Exhaustive capture through a capped search API.** The search index returns
  a bounded number of hits per query, so `GrailedPartitionPlanner` issues
  count-only requests and recursively splits the index into disjoint cells
  until every leaf fits. `plan` splits on half-open price ranges chosen from
  the facet histogram; `plan_intelligently` also splits on categorical facets
  (with a remainder cell so coverage stays exhaustive), because a single dense
  price point cannot be divided by price alone. A cell that cannot be split is
  recorded as truncated, with the reachable count, rather than dropped
  silently.
  `src/fmi/capture/apis/partition_planner.py`
- **A scheduled run that cannot finish green on a dead day.** Zero completed
  partitions raises; losing more than 20% of planned partitions or a stale
  watermark logs a greppable `WATCHDOG:` error; the watermark advances only
  after validation. `src/fmi/orchestration/prefect_flows.py`,
  `tests/test_flow_watchdog.py`
- **One SQL layer, two engines, proven on both.** Every packaged SQL template
  is held to golden rows on DuckDB and, in CI, to the same rows on a real
  PostgreSQL. The dialect tests refuse to run against a fake.
  `tests/test_sql_dual_engine.py`, `tests/test_pg_dialect.py`,
  `src/fmi/db/qmark.py`
- **Point-in-time correctness as a test property.** Every metric is computed
  as of a cutoff with later observations planted after it; each assertion
  fails if the as-of filter is removed. `src/fmi/metrics/`,
  `tests/test_metrics_pit.py`
- **Spec-driven schema.** DDL, pydantic models and controlled-value enums are
  all generated from or checked against the extracted workbook, including
  column comments. `src/fmi/db/ddl.py`, `src/fmi/models/`,
  `scripts/fidelity_check.py`
- **A policy gate in front of generated SQL.** A single SELECT over allowlisted
  views only, writes rejected even inside CTEs, time bounds required on
  event-time views, LIMIT injected, AST hash recorded.
  `src/fmi/agent/sql_policy.py`
- **An agent tool surface cut from twelve tools to four, then walked route by
  route.** Closed enums, a required currency, and a refusal where the only
  honest answer is a 145-second scan.
  [`docs/TOOL_SURFACE_AUDIT.md`](docs/TOOL_SURFACE_AUDIT.md),
  [`docs/MCP_TOOLS.md`](docs/MCP_TOOLS.md), `tests/test_tool_routes.py`
- **Secrets resolved per run, never at deploy time.** The deployment stores
  block names only; `load_runtime_secrets()` is opt-in so a local run or a
  test cannot pick up production settings by accident.
  `src/fmi/orchestration/prefect_flows.py`, [`docs/INFRASTRUCTURE.md`](docs/INFRASTRUCTURE.md)
- **Language analytics on realized sales only, with a correction for
  concentration.** Title-term value and a lifecycle classifier (emerging /
  spiking / holding / faded) are computed from sold prices
  (`src/fmi/analytics/language.py`). The written analysis goes further and
  normalises within brand, because 68% of realized sales sit in eight brands
  and a naive premium is a proxy for who uses the word.
  [`docs/GRAILED_STRUCTURAL_ANALYSIS.md`](docs/GRAILED_STRUCTURAL_ANALYSIS.md)
- **Backup with a restore drill, and a privacy-preserving data share.**
  `src/fmi/orchestration/backup_flows.py`, `scripts/restore_drill.py`,
  `src/fmi/lake/publish.py` (salted listing keys, seller columns withheld),
  [`docs/BACKUP.md`](docs/BACKUP.md)

How the suite is put together is in [`docs/TESTING.md`](docs/TESTING.md).

## Install and run the tests

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-extras
uv run pytest -q
uv run ruff check . --select E9,F63,F7,F82
```

The tests need no credentials, no network and no `.env`. A few skip with a
stated reason when something a fresh clone lacks is absent: the PostgreSQL
dialect lane needs `DATABASE_URL` pointing at a real PostgreSQL, the discourse
routes need the local trends database, two browser tests need a Chromium
binary (`uv run playwright install chromium`), one clustering test needs
scikit-learn, and one scanner test needs an operator-supplied denylist.

Other entry points:

```bash
uv run fmi --help                       # CLI
uv run fmi init-db                      # create a local DuckDB with the full schema
uv run python scripts/fidelity_check.py # verify code against spec/
uv run fmi-mcp                          # MCP server (stdio)
```

`fmi-mcp` and the analytics commands read a populated database. `fmi-mcp`
also probes the trends database (`FMI_TRENDS_DB`) at startup and exits with a
message when it is not readable, so on a fresh clone without data it will not
start. `.env.example` lists every optional setting; nothing in it is required
for the tests.

If your checkout lives in a cloud-synced folder on macOS, keep the virtualenv
outside it (`export UV_PROJECT_ENVIRONMENT="$HOME/.venvs/fashion-market-intel"`):
sync clients can mark `.pth` files hidden, which CPython 3.13 skips, breaking
the editable install.

## Repository layout

```
spec/                        Extracted workbook contract (JSON) plus the source xlsx
src/fmi/
  spec.py  config.py         Typed access to spec/*.json; settings
  db/                        Runtime DDL (DuckDB + PostgreSQL), views, connections, qmark binds
  models/  vocab/            Pydantic models per canonical table; generated enums
  capture/
    apis/                    Search-API client, partition planner, eBay/StockX/Exa clients
    adapters/                One page adapter per source, each with a calibration line
    fallback/                Browser collectors (Playwright)
    ingestion/grailed/       Parquet writer, merger, validator, normalizer
    brands/  bulk/  imports/ Brand storefronts, bulk/archive harvests, CSV and local-archive importers
    scope_gate.py  rate_limit.py  browser.py  artifacts.py  envelope.py  queue.py  hitl.py
  lake/                      Parquet lake writer/reader, compaction, share publishing
  normalize/  dedup/  linking/   Canonicalization, duplicate detection, entity resolution, clustering
  metrics/  analytics/  rank/    Point-in-time metrics, pricing/language/supply analytics, ranking
  census/                    Listing lifecycle and panel tracking
  agent/  evals/  research/  Research workflow, SQL policy gate, eval harness, Exa client
  api/  ui/  cli.py          FastAPI, Streamlit, Typer CLI
  mcp_server.py  vision/     MCP server; the reference library of documented fashion thinkers
  orchestration/             Prefect flows (capture, backup, share, live retail); Dagster definitions
  integrations/              Boundary to the embedded trend detector
scripts/                     Spec extraction, fidelity check, harvest and analysis scripts
tests/                       Contract and behaviour tests (synthetic fixtures), golden SQL rows
docs/                        Architecture, engine, infrastructure, testing, analysis write-ups
charts/                      Charts referenced by the analysis write-ups
data/manifests/grailed/      One synthetic example partition manifest (the planner regenerates real ones)
packages/streetwear-trend-detector/
                             Reddit + Google Trends detector, notebooks, taxonomy,
                             and a single-listing saved-page extractor
prefect.yaml                 Deployment definitions
```

[`docs/README.md`](docs/README.md) indexes the documentation.

## The eight design decisions

These come from the workbook's START HERE sheet, restated plainly:

1. **Collections are temporal hubs, not just season labels.** A collection connects exact source language, named inspirations, eras, materials, treatments, silhouettes, reception and the items that later appear in markets. Season is one attribute of a collection, never the endpoint of analysis, so archive-to-current comparisons work across decades.
2. **The entity model is brand-neutral.** Designer, streetwear, luxury and commercial brands all enter through the same alias, relationship and evidence rules. The ontology is never weighted toward a preselected designer, era or aesthetic; whatever the evidence supports is what the graph contains.
3. **Every signal is computed in event time and carries an as-of date.** A signal computed "as of" a date may only use observations that were available by that date. Later evidence can never leak into an earlier signal or backtest. History is append-only.
4. **Asks, market quotes, listing supply and explicit sales are separate facts.** A sale is never derived from an ask; `sale_events` requires an explicit, source-supported transaction with evidence lineage. This separation is what makes spread, sell-through, liquidity and realized value interpretable.
5. **Exact language is preserved beside normalized terms.** Raw source fields (brand text, condition text, date text, phrases) sit next to their normalized forms, so the system can search a phrase as written and also aggregate its aliases and related concepts. Missing fields stay NULL, never guessed.
6. **LanceDB supplies multimodal retrieval; relationship tables supply the graph.** Hybrid full-text and vector search finds conceptually similar items, looks and reviews, while the same evidence feeds a time-valid knowledge graph stored as portable relational edge tables.
7. **LLM extraction is measurable.** DSPy (and optionally FlockMTL) produce typed outputs that are scored against curated test sets. Model version, prompt version, cost and latency land in `evaluation_results`, and no production prompt or model changes without an eval.
8. **Exa fills evidence gaps with provenance.** Web research is date- and domain-bounded, and every answer retains original URLs, publication dates, the final DuckDB SQL and a confidence statement. Query manifests and request IDs are persisted so research is repeatable.

## Hard rules

These come from the workbook and are enforced in code and in tests:

| Rule | Meaning | Enforced in |
| --- | --- | --- |
| Separate facts | Asks, market quotes, listing supply and explicit sales are distinct facts. Never derive a sale or sold_price from an ask. `sale_events` requires an explicit source-supported transaction plus `evidence_observation_id` lineage. | `fmi.models.market`, `fmi.db.views` (v_sales reads only sale_events), intake validation |
| Precision-carrying timestamps | Every timestamp that can be imprecise carries a precision field: exact, date, month, interval, relative, unknown. Never invent exact timestamps; never use observation time as listed_at. | `fmi.normalize.dates`, `fmi.vocab.controlled_values.TimestampPrecision`, adapters |
| Point-in-time only | Any signal computed as of a date uses only observations available by that date. No lookahead, ever. | `fmi.metrics` ($as_of in every template), `fmi.agent.sql_policy` time-bound requirement |
| Evidence lineage | Every semantic claim (term, relationship, link) carries evidence and confidence. | `fmi.models.semantics`, `fmi.linking` |
| Exact language preserved | Raw source fields stay verbatim beside normalized fields. Missing fields stay NULL, never guessed. | Unified Schema raw/normalized column pairs, adapters, intake validation |
| Access rules | Automated collectors use no account credentials and read only public resources. Official APIs, documented exports and public read-only endpoints are the systems of record. The capture core is default-deny by source registry, honours Retry-After and per-domain limits, and its HTTP clients raise on an access-denied response instead of retrying it. Every captured page is classified, and a page that is not content is recorded as a failed observation and never parsed. Grailed collection has two routes to the same public pages; the paragraph below says which controls apply to each. Pages a person saves by hand may come from that person's signed-in session and are flagged as such. | `fmi.capture.scope_gate`, `fmi.capture.rate_limit`, `fmi.capture.apis`, `fmi.capture.browser.classify_page` |

**Two routes to Grailed's public pages.** The Grailed flow can read the same
public listing pages by either of two routes:

- **Search route** (`fmi.capture.apis.grailed_algolia`): the public, read-only
  search configuration that Grailed's own frontend exposes. Requests are paced
  (a per-client delay, or one limiter shared across workers), 429 responses
  are retried with backoff that honours Retry-After, and the partition
  planner bounds every query. This route sends a fixed browser-style
  User-Agent that ends with the client name.
- **Browser route** (`fmi.capture.fallback`): Chromium driven by Playwright
  renders a public hub page and then each listing page in sequence with a
  fixed delay. Every rendered page is classified, and a page that is not
  content becomes an error record and is never parsed. This route does not
  pass through the scope registry or the per-domain rate limiter; its hosts
  are fixed by the flow.

Both routes accept optional operator-configured proxy egress (`FMI_PROXY_URL`
/ `FMI_PROXY_LIST`). The flow uses the search route by default and selects the
browser route for a partition when the search client raises
`AccessBlockedError`. Workbook control 12 (rate and concurrency) is
implemented by `fmi.capture.rate_limit` and describes the collectors that use
that limiter; the browser route has its own pacing and is not covered by that
implementation. No automated path signs in to an account. No deployment in
`prefect.yaml` runs the browser route (the managed runner carries no
browser); it runs only where an operator runs the flow on a worker with
Chromium installed. The browser context's configuration is listed in
[`docs/GRAILED_ENGINE.md`](docs/GRAILED_ENGINE.md); the control-by-control
mapping is in [`docs/CAPTURE_STANDARD.md`](docs/CAPTURE_STANDARD.md).

## Status and limitations

Working and tested against the spec and synthetic fixtures:

- Spec extraction and typed access, generated enums, runtime DDL for all 16
  tables and 14 allowlisted read views in two dialects, pydantic models for
  every table, and the fidelity checker.
- The capture core: scope registry, capture-run envelope, deterministic
  browser profile, per-domain rate limiting with Retry-After, atomic artifact
  bundles with SHA-256 hashes; the Grailed engine (planner, client, writer,
  merger, validator) and its Prefect flows.
- Intake validation, the metric registry with point-in-time SQL, pricing and
  language analytics, dedup and clustering, the SQL policy gate, and the
  deterministic research path behind `fmi ask` and the API.
- The FastAPI service, Streamlit UI, CLI, eval harness and MCP server.
- The trend-detector integration boundary and `fmi detector-status`.

Limitations:

- **No data ships with the repository.** Measured figures in `docs/` are dated
  snapshots of a private corpus and cannot be reproduced from a clone alone.
- **Source coverage is uneven.** Grailed is the only source with sale times and
  history; other sources are reference layers with different strengths
  ([`docs/ANALYSIS_SPEC.md`](docs/ANALYSIS_SPEC.md)). Adapter calibration
  varies by source and is dated; a marketplace can change its pages at any
  time. Mercari has no enumerable public route; its adapter is unverified
  and retired, and raises rather than emit unverified rows. The SSENSE and
  Mercari browser collectors are not wired into any flow.
- **API clients need credentials.** eBay, StockX and Exa clients are tested
  against canned JSON; live calls need the operator's own keys, and StockX
  additionally requires developer-program approval.
- **The LLM paths are optional and unevaluated here.** DSPy and LangGraph are
  wired behind extras and need a configured language model; without one the
  agent runs its deterministic path only. No curated evaluation set ships in
  this repository.
- **Retrieval is a scaffold.** The embeddings table and locator contract
  exist; no vector index is populated.
- **Dagster is partial.** The asset graph is declared and the detector's
  source assets are wired; downstream asset bodies are stubs. Scheduled work
  runs on Prefect.

## Licence

This repository is public for reading and review. No open-source licence has
been granted yet; all rights reserved.

## Responsible use

This project is not affiliated with, endorsed by or sponsored by any
marketplace or brand it names. Its automated collectors read only public
pages and endpoints and use no account credentials; the human-in-the-loop
workflow ingests pages a person saved from their own browser session. Anyone
operating the capture code is responsible for complying with
the terms of the sites they access and with applicable law, including rate
limits, robots directives and data-protection rules. The scope registry is
default-deny for that reason: adding a source is a deliberate, reviewed act.

## Security

See [`SECURITY.md`](SECURITY.md) for how to report a vulnerability.

## History

This repository is a curated public release of a privately developed project;
the commit history was reorganised for publication.
