# Using the market engine

*A guide for someone who has never seen this codebase and wants to know what
the system can answer. Corpus figures are the 2026-08-05 snapshot recorded in
[SOURCE_STATUS.md](SOURCE_STATUS.md); the corpus itself is not distributed
with the repository.*

The market engine answers *what things are actually worth*. It is a
multi-source corpus of resale listings and retail references — 2.9M Grailed
snapshots with **1.27M realized sale prices** going back nine years, plus
Poshmark, GOAT, Vinted and archived-retail reference layers — with read-only
analytics on top. The sold-price history is the core asset: it is a record of
transactions, not asks, and it grows with every incremental run.

The engine is exposed three ways:

```bash
fmi-mcp               # MCP server: four read-only tools any agent can mount
fmi <command>         # Typer CLI: pricing reads, signals, capture queue, HITL loop
fmi serve             # FastAPI service (the `service` extra)
```

All three need a populated database. On a fresh clone they have nothing to
read; the test suite is the part that runs without data.

The epistemic hierarchy underneath everything, in one line: **realized sales
are truth (money actually paid); Reddit is opinion (what communities discuss);
both outrank taste.** Sold-side and ask-side numbers are never conflated
anywhere in the system.

---

## Walkthrough — price a new design

You have a design — say a satin midi skirt you believe belongs at a given
retail price — and you want the number to survive contact with evidence.

1. **Ask what the anchor brands actually clear.**
   `market_prices(view="sold", currency="USD", brand="Ganni")` — realized-sale
   volume and median SOLD price per year. Run it for two or three brands you
   think of as neighbours. These are transactions, not asks; if your mental
   map of a brand's level came from its asking prices, this is where it gets
   corrected. `currency` is required: the tool will not blend currencies.

2. **Ask which words in the design pay.**
   `market_language(view="value", category="bottoms", min_n=25)` — title terms
   ranked by realized median price within the category, each labelled
   emerging / spiking / holding / faded. Scope by category on purpose: a
   premium only means something against comparable goods. For one term's
   history: `market_language(view="trajectory", term="satin")`.

3. **Cross-check money against talk (optional but cheap).**
   `market_discourse(view="term", name="satin")` and
   `market_discourse(view="entity", name="...")` give the discourse side —
   67M fashion-community comments, served from a precomputed rollup. Talk
   rising while realized price falls is a saturation warning; price leading
   talk is the pattern you want. The tool labels itself opinion-tier; believe
   the label.

4. **Place the price on the retail ladder.**
   `scripts/price_ladder.py --collection my_line.json` reads a JSON list of
   `{"name", "price", "category"}` and reports, per macro-category, the
   clustered retail price ladder: each rung with its band, median, row count
   and the **cohort** of brands that live on it, plus where each of your
   styles lands and the headroom to the next rung. References are live-first
   (`live_retail` storefront prices plus `seller_declared` originals);
   archived MSRP is an explicit opt-in, and no median blends tiers without
   printing its composition. The logic is
   `fmi.analytics.price_ladder.place_collection`.

5. **Read the rung like an operator.** The cohort is the answer to "who does
   the customer compare me to at this price". Headroom to the next rung's
   median tells you whether a small price increase changes your cohort or
   just your margin.

6. **Borrow a frame, with attribution.** `greats(mode="find", query="...")`
   returns the most relevant documented thinkers for the problem;
   `greats(mode="consult", query="<name>")` returns one profile with exact
   sourced quotes. Present it as attributed material, never as the person
   speaking.

The session ends with a number you can defend three ways: what neighbours
clear (step 1), what the design's language earns (step 2), and which shelf it
sits on (steps 4–5).

---

## The MCP tool map

Four registered tools; full reference in [MCP_TOOLS.md](MCP_TOOLS.md).

| Tool | Reach for it when |
| --- | --- |
| `market_prices` | You want price facts in one currency: ask distribution, brand leaderboard, seller concentration, condition premium, or **realized** sales by year (`view`). |
| `market_language` | You want the title terms that money actually follows, with lifecycle labels, or one term's yearly sold volume and median. Sold prices only. |
| `market_discourse` | You want a tracked term's yearly mention counts, or an entity's lifecycle stage, z-score, acceleration and breakout month. Opinion tier. |
| `greats` | You want the roster of profiled thinkers, the most relevant voices for a problem, or one full profile with sourced quotes. |

## The CLI, briefly

| Command | What it does |
| --- | --- |
| `fmi init-db` | Create a local DuckDB with the full 16-table schema and read views. |
| `fmi pricing-tiers`, `pricing-migration`, `pricing-archive` | Point-in-time pricing reads (`--as-of`) over a database. |
| `fmi signals-build` | Compute the point-in-time metrics into `signals_daily`. |
| `fmi ask "<question>"` | The deterministic research path: typed intent, policy-gated SQL, cited answer. |
| `fmi queue-*`, `hitl-*` | The capture queue and the human-in-the-loop page workflow ([HARVEST_RUNBOOK.md](HARVEST_RUNBOOK.md)). |
| `fmi fidelity-check` | Verify the code against the `spec/*.json` contract. |

---

## The rules of the house

1. **Evidence before argument.** A pricing or vocabulary claim cites the
   corpus. *Why: a claim that cannot cite a realized price is taste.*

2. **Sold vs ask discipline.** Realized sale prices and asking prices are
   separate facts; a sale is never derived from an ask, and `sold_at` is never
   invented when a source publishes the amount but not the moment.
   *Why: one conflated column silently poisons every premium, spread and
   sell-through computed downstream.*

3. **Calibration lines.** No adapter or measured claim is complete until it
   names the URL it was calibrated against, the HTTP status, the byte size and
   the date — or says UNVERIFIED out loud (see the Mercari adapter).
   *Why: an unmeasured parser fails silently into empty rows that are
   indistinguishable from success.*

4. **One currency per statistic.** `market_prices` requires `currency`.
   *Why: a median over mixed currencies is a number about platform mix.*

5. **No silent fallbacks.** Unreachable databases return stated absences;
   unparseable pages say so; a page that is not content is recorded as a
   failed observation and never parsed.
   *Why: a loud refusal costs a retry; a quiet guess costs a wrong corpus.*

---

## Where to go next

- `README.md` — setup, architecture, what is implemented.
- [SOURCE_STATUS.md](SOURCE_STATUS.md) — per-source corpus snapshot with calibration lines.
- [ANALYSIS_SPEC.md](ANALYSIS_SPEC.md) — which source can answer which question.
- [GRAILED_STRUCTURAL_ANALYSIS.md](GRAILED_STRUCTURAL_ANALYSIS.md) — a worked analysis on the sold corpus.
- [INFRASTRUCTURE.md](INFRASTRUCTURE.md) — services and orchestration.
- [ARCHITECTURE.md](ARCHITECTURE.md) and [SHEET_MAP.md](SHEET_MAP.md) — how code maps to the workbook contract.
