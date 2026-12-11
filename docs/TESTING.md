# How this codebase is tested

Most of the suite is not testing code paths for their own sake. It tests
whether **things that must agree do agree**: the schema contract and the
models, DuckDB and PostgreSQL, a metric and its as-of date, a run's state and
what the run actually captured. That is closer to data-quality testing than to
classic unit testing, even though all of it is pytest.

This document names the kinds of gate in the tree, where each lives, and the
reasoning behind it.

## Running

```bash
uv sync --all-extras
uv run pytest -q
```

The suite needs no credentials and no network. It runs in parallel by default
(`addopts = "-n auto"` in `pyproject.toml`; use `-n 0` when debugging, because
parallel workers interleave output). Tests that need something a fresh clone
does not have **skip with a stated reason** rather than being deselected,
because a skip is visible in every run summary:

| Needs | Tests | Marker / condition |
| --- | --- | --- |
| A real PostgreSQL (`DATABASE_URL`) | `tests/test_pg_dialect.py`, the Postgres half of `tests/test_sql_dual_engine.py` | `pg_dialect` marker; CI provides a `postgres:16` service container |
| A Chromium binary (`playwright install chromium`) | `tests/test_capture_browser.py` | the two tests that launch a browser skip with that reason when the binary is absent; CI installs it |
| The local trends database (`FMI_TRENDS_DB`) | discourse routes in `tests/test_tool_routes.py` | `tests/envmarks.py::requires_local_corpus` |
| An operator denylist (`FMI_PRIVATE_DENYLIST`) | the last test in `tests/test_context_leakage.py` | skips when unset |

CI (`.github/workflows/ci.yml`) runs two lanes: the DuckDB suite, and the
`pg_dialect` lane against PostgreSQL.

## The kinds of gate

### 1. Contract tests: the spec and the code may not drift

The design contract is the workbook extracted to `spec/*.json`.
`tests/test_models_contract.py` asserts every canonical table has a pydantic
model declaring exactly the sheet's fields, in order, with the sheet's
requiredness. `tests/test_db_schema.py` does the same for the runtime DDL, and
`scripts/fidelity_check.py` (run by `tests/test_fidelity.py`) walks the whole
system: DDL, enums, metrics, intake, models, agent stages, adapters and API
clients. A failure names the table or field that drifted.

### 2. Point-in-time tests: later evidence must not leak backward

`tests/test_metrics_pit.py` computes every metric as of a historical cutoff
and plants observations after it. Each assertion is written so that it would
**fail if the as-of filter were removed**, not merely pass on happy data.

### 3. Dual-engine tests: DuckDB green says nothing about PostgreSQL

The suite runs on DuckDB for speed and hermeticity; production runs on
PostgreSQL. Two classes of SQL pass on one and fail on the other: a
bare-column `ON CONFLICT DO UPDATE SET` (ambiguous in PostgreSQL, accepted by
DuckDB), and transpiled view definitions. So:

- `tests/test_sql_dual_engine.py` holds every packaged SQL template to golden
  rows (`tests/golden_sql/`) on DuckDB, and to the same rows on PostgreSQL
  when one is available. The comparison is unordered and float-tolerant where
  the engines legitimately differ (NULL ordering, the last ulp of an
  aggregate, NaN versus NULL from `corr()`).
- `tests/test_pg_dialect.py` refuses to fake the engine: it runs only against
  a real PostgreSQL, inside a uniquely named throwaway schema.

### 4. Positive-property tests: never assert the absence of errors

A flow run that captured nothing and raised nothing looks exactly like
success. `tests/test_flow_watchdog.py` pins the opposite: zero completed
partitions raises `NothingCapturedError`, losing more than 20% of planned
partitions logs a `WATCHDOG:` token at ERROR, a stale watermark alerts, and a
clean day stays quiet so the token keeps meaning something.

The same idea appears in the adapters: a parser that cannot find its payload
raises or returns flagged rows; it never emits empty rows that are
indistinguishable from a successful parse.

### 5. Fact-separation tests: an ask is never a sale

Asks, market quotes, listing supply and realized sales are separate facts in
the schema. Tests such as `tests/test_goat_price_semantics.py` and the
adapter tests pin the consequences: a reference price never lands in an ask
column, a sold amount with no published sale time leaves `sold_at` NULL, and
a listing from an active index can never be recorded as sold.

### 6. Fixture-calibrated adapter tests

Adapter tests parse fixtures shaped like the real payloads. The fixtures in
this repository are synthetic stand-ins (invented brands and products) that
keep the structure the adapter depends on, so the tests still fail when a
parse path is wrong.

### 7. Route tests for the agent-facing surface

`tests/test_mcp_server.py` pins the registered MCP tool names as an exact
set. `tests/test_tool_routes.py` walks every enum member of every selector,
reading the members from the module, so a value added without a branch fails.
See [MCP_TOOLS.md](MCP_TOOLS.md) for what that walk found.

### 8. Denylist scanner

`src/fmi/context_leakage.py` is a generic denylist scanner: it scans a named
tree for a list of patterns and reports per-pattern counts. The test proves
the scanner on a planted synthetic repository; an operator can point
`FMI_PRIVATE_DENYLIST` at their own list to hold `src/` at zero hits. The
design point is that the count is over one narrow, meaningful population, so
"zero" stays a gate rather than a number that drifts.

## What the suite does not tell you

A test suite measures what somebody thought to check. Specifically, this one
does not exercise live sources (no test contacts a marketplace), does not
prove that a calibrated parse path still matches a site that has since
changed, and does not evaluate agent behaviour on the MCP surface. The
evaluation harness in `src/fmi/evals/harness.py` writes scored rows to
`evaluation_results`, and is covered by `tests/test_service_layer.py`, but no
curated evaluation set ships in this repository.

## Five rules worth taking somewhere else

1. **Assert a positive property, never the absence of errors.** Zero failures
   over a system doing nothing looks identical to success.
2. **Test on the engine you run on.** A dialect difference is invisible to a
   suite that only ever sees the other dialect.
3. **Write point-in-time assertions that fail when the filter is removed.**
4. **Skip visibly, with a reason.** A hidden deselect is a test nobody knows
   is not running.
5. **Gate on narrow populations, not broad aggregates.**
