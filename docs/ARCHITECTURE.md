# Architecture

This document is the workbook's Architecture sheet (`spec/architecture.json`) as prose: each layer, its technology, the workbook's keep/add/prototype recommendation, its responsibility, and the cautions the workbook attaches. The final section states what this build ships as working code versus scaffold.

## Analytical core: DuckDB + partitioned Parquet (Keep)

In the workbook, DuckDB is the source of truth; the deployed corpus runs on PostgreSQL through the same DDL generator, with DuckDB as the local and test engine (see [TESTING.md](TESTING.md)). DuckDB is a fast in-process OLAP engine that queries partitioned Parquet directly with projection and filter pushdown, so all canonical facts, dimensions, marts and backtests live here. In this build, `fmi.db.ddl` generates the 16-table schema from the spec at runtime (column comments carry each field's workbook definition), `fmi.db.connection.connect` applies it idempotently, and `fmi.config.settings.parquet_dir` holds the partition layout from the Table Model sheet.

## Versioned lake metadata: DuckLake (Add selectively)

DuckLake adds snapshots and schema-version history while the data stays in open files, enabling reproducible as-of datasets, rebuilds and audits. The workbook's caution: it is optional until concurrent writers or dataset versioning become painful. This build does not enable it; the append-only table design and immutable artifact bundles cover reproducibility at the current scale.

## Multimodal retrieval: LanceDB + DuckDB-Lance (Recommended differentiator)

Hybrid full-text and vector search with multimodal embeddings, integrated directly with DuckDB. Its job is finding conceptually similar items, looks, reviews and listing language across text and images. The `embeddings` table keeps DuckDB IDs authoritative and stores a LanceDB locator per vector, so retrieval results always join back to canonical rows.

## LLM inside analytics: FlockMTL (Recommended research layer)

FlockMTL runs structured LLM extraction, filtering, embedding and reranking from DuckDB SQL, aimed at batch extraction of terms, relationships, stance and candidate collection links. The workbook's caution is explicit: **FlockMTL is experimental; pin versions and benchmark it against an external pipeline** before trusting its output. It is not enabled in this build.

## LLM program optimization: DSPy (Add)

DSPy defines typed LLM programs and optimizes them against explicit metrics, covering entity extraction, query rewriting, evidence grading and answer synthesis. The point is that prompts stay eval-driven rather than hand-tuned: every program change is scored into `evaluation_results` first. Build note: `import dspy` can block on network access at import time, so it is imported lazily behind explicit opt-in and never at module level.

## Agent runtime: LangGraph (Add)

LangGraph provides a durable, stateful workflow with checkpoints and human-review interrupts. It routes user questions through SQL, semantic retrieval, Exa research, validation and cited response generation, following the 14 steps of the LLM + Exa sheet. The workbook's guardrail is non-negotiable: **the agent never executes unrestricted SQL or arbitrary network calls.** Every candidate query passes through the SQLGlot policy gate, and web research only runs through the persisted Exa manifest. `fmi.agent.graph.STAGES` is importable without langgraph installed; `build_graph` raises a helpful ImportError when the extra is missing.

## Open-web evidence: Exa Search + Contents (Add)

Exa provides domain- and date-filtered search plus document contents and metadata. Its responsibility is finding contemporaneous reviews, first-party language, later retrospectives and influence evidence. The workbook requires persisting the query manifest, request ID, URLs and publication dates with every research run; `fmi.capture.apis.exa.QueryManifest` does this, and the six research modes from the LLM + Exa sheet are built by `build_mode_query`.

## Orchestration: Dagster (Add)

Dagster gives asset lineage, partitions, freshness checks, tests, backfills and observability, running capture, normalization, embeddings, entity linking, marts and evals as assets. The workbook prefers it over ad-hoc cron for the data-product story. In this build Dagster is partial; scheduled capture runs on Prefect (`prefect.yaml`).

The unified repository now wires the first real source boundary: the embedded
Streetwear Trend Detector, its locally owned Reddit archive and its global and
regional Google Trends caches are explicit source assets with materialization
metadata. The downstream normalization, linking, marts and eval asset bodies
remain scaffolds until their existing module functions are connected to Dagster
I/O managers.

## SQL safety: SQLGlot (Add)

SQLGlot parses DuckDB SQL into an inspectable AST. The policy layer allowlists tables and functions, injects row limits, rejects writes and logs the final query. The workbook marks this **required for natural-language-to-SQL**, and this build treats it that way: `fmi.agent.sql_policy.validate_sql` accepts a single SELECT over the 14 allowlisted `v_*` views only, rejects writes hidden in CTEs, rejects filesystem-touching table functions, requires time bounds on event-time views, injects a LIMIT and returns the AST hash for the query trace.

## Service layer: FastAPI (Keep/add)

A typed API surface for queries, evidence, signals and agent tools, forming a stable boundary for Streamlit, MCP or other clients. The workbook's instruction: expose task-specific endpoints, never raw database access. Implemented in `fmi.api` behind the `service` extra.

## Research interface: Streamlit (Keep)

The analyst UI for watchlists, cited evidence, query results and drill-downs: signal cards, collection timelines, term curves and SQL/evidence panels. The workbook asks that the existing watchlist experience be preserved. Implemented in `fmi.ui` behind the `service` extra.

## Graph analytics: DuckPGQ (Prototype only)

DuckPGQ offers SQL/PGQ paths and graph patterns over DuckDB relationship tables, for influence paths and repeated reference patterns. The workbook's caution: it is a **community extension under active development, so keep the relational edge tables as the portable source of truth** and treat any DuckPGQ usage as a prototype. This build stores all edges in `fashion_relationships` with evidence and temporal validity; influence centrality is computed with plain SQL.

## What ships as working code versus scaffold

Working, tested code in this build:

- DuckDB core: runtime DDL for all 16 tables with spec-derived NOT NULL and primary keys, 14 read views, idempotent schema application (`fmi.db`).
- SQLGlot policy gate with allowlist, write rejection, time-bound enforcement, LIMIT injection and AST hashing (`fmi.agent.sql_policy`).
- The deterministic agent path: typed intent, resolution, rule-based planning, answer composition with mandatory citations, query traces (`fmi.agent.*`).
- Collection Standard capture core and validation (`fmi.capture.*`), the metric registry with point-in-time SQL, normalization and linking modules.

Scaffolded or declared only:

- LangGraph execution and DSPy programs are wired but need a configured language model to do anything beyond the deterministic path.
- LanceDB retrieval and embedding generation are schema-level scaffolds; no index is populated.
- FlockMTL, DuckLake and DuckPGQ are architecture recommendations, not enabled code.
- Dagster source assets for the Streetwear Trend Detector are wired; the
  downstream asset bodies remain scaffolds. FastAPI and Streamlit are
  dependency extras with working application modules.
- API clients (eBay, StockX, Exa) are tested against canned responses and need real credentials for live use.
