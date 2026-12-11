# The MCP tool surface

The `fashion-market-intel` MCP server (`src/fmi/mcp_server.py`, console script
`fmi-mcp`) registers **four tools**. This document is the reference for all of
them; the docstrings an agent sees say the same things more briefly. Every
tool is read-only.

The design rule throughout, from
[TOOL_SURFACE_AUDIT.md](TOOL_SURFACE_AUDIT.md): every selector is a
**closed enum**, and an invalid value returns the **valid set** — never
a guess, never a fuzzy match.

Two data sources sit behind the tools:

- The market and language tools read the configured database (`DATABASE_URL`
  selects PostgreSQL, otherwise the local DuckDB file).
- The discourse tool reads a separate DuckDB built by
  `packages/streetwear-trend-detector` from a Reddit archive. Its location
  comes from `FMI_TRENDS_DB` (see `fmi.config.Settings.trends_db_path`). The
  server probes it at startup and exits with a plain message when it is not
  readable, rather than failing on the first discourse query.

---

## The four tools

#### `market_prices(view, currency, brand="", category="", limit=20)`
Price facts from the Grailed corpus, **in one currency — `currency` is
required by schema** (ISO 4217). Blending currencies silently corrupts every
median downstream; a required parameter makes that mistake unrepresentable.

| `view` | returns | needs |
|---|---|---|
| `distribution` | ask quantiles, latest ACTIVE listings | — |
| `leaderboard` | brands by live supply, median ask, dispersion | — |
| `concentration` | seller concentration (counts; currency unused) | — |
| `condition` | median ask per condition vs brand median | `brand` |
| `sold` | **realized** sales by year — transactions, not asks | `brand` |

*Asks are hope; sold is truth. Never mix them in one argument.*

#### `market_language(view, term="", brand="", category="", min_n=25, limit=30)`
What garment-title language is worth in **realized** sales.
`view=value`: terms ranked within a scope, lifecycle-labelled (emerging /
spiking / holding / faded) — scope it, because a premium only means something
against comparable goods. `view=trajectory`: one term's volume and median by
year (`term` required). This tool never reads asks.

#### `market_discourse(view, name, since_year=2020, scan_raw=False)`
The **opinion tier**, deliberately separate from prices. `view=term`: yearly
Reddit mention trajectory for a tracked entity, served from a precomputed
rollup. `view=entity`: lifecycle stage, z-score, acceleration and breakout
month for a tracked entity.

An untracked term is **refused by default**: the only way to answer it is a
leading-wildcard scan of 67M raw comments. The refusal names the cost and
returns the tracked entities; `scan_raw=True` opts in knowingly.

#### `greats(mode, query="", limit=3)`
The reference library of fashion's documented thinkers. `list` returns an
index (name, era span, tags) · `find` returns summaries of the most relevant
voices for a niche (`query` required) · `consult` returns one full profile
with exact sourced quotes (`query` = name). Present as attributed material —
*"as Abloh argued at Harvard GSD"* — never as the person speaking now.

---

## What sits behind them

The four tools are dispatchers over twelve per-question functions that predate
the consolidation (`market_price_distribution`, `market_brand_leaderboard`,
`market_seller_concentration`, `market_condition_premium`,
`market_sold_summary`, `language_term_value`, `language_term_trajectory`,
`reddit_term_trajectory`, `reddit_entity_stage`, `list_greats`, `find_greats`,
`consult_great`). Those functions still exist and are importable; tests call
them directly. Only the registration changed: consolidation is a rename, not a
reinterpretation.

## The tests that keep it this way

- `tests/test_mcp_server.py::test_tools_are_registered` pins the registered
  names.
- `tests/test_tool_routes.py` walks every enum member of every selector. The
  members are read from the module, so a value added without a branch fails
  there rather than passing silently. Routes that need the production corpus
  or the trends database skip with a stated reason when those are absent.

## What walking every route found

A tool list says what an agent sees. It says nothing about what happens when
a route is called. The first pass over every route (2026-08-06) changed three
things, each now pinned by a test:

| route | before | after |
|---|---|---|
| `market_discourse` / `term` ran a leading-wildcard `LIKE` over **67M raw comments** while the sibling `entity` view read a rollup | **145,000 ms** | **~15 ms** — reads the `mentions_comments` rollup; an untracked term is refused with the cost named and an explicit `scan_raw=True` opt-in |
| `greats` / `find` returned **full profiles** per hit | 37 KB | **3.2 KB** — summaries plus `consult_for_full_profile` |
| `greats` / `list` returned full summaries for all 37 profiles | 33 KB | **7.0 KB** — name, era span, filterable tags |

## What is not claimed

That four tools are *selected* more accurately than twelve is the expected
outcome per the research cited in the audit. It has not been measured in this
repository: the public tree carries no tool-selection evaluation.
