# Auditing an MCP tool surface: twelve tools down to four

**Audited 2026-08-06.** Counts about this project's surface are measured;
figures about the benefit are other people's benchmarks, and the last section
says so.

The market-intelligence MCP server in `src/fmi/mcp_server.py` registered
**12 tools** before this audit and registers **4** after it. That is the
result this document records, with the method that produced it. The audit
also counted a second server that is not part of this repository; where a
figure below spans both (50 tools, roughly 3,400 tokens of description
prose before any JSON schema), it is an aggregate and says so.

The framing: *ambiguity is the enemy of automation.* This document
establishes that the surface was past a published threshold, and specifies
the replacement that now ships.

---

## What the research actually says

### Anthropic names the number, and it is 20

> "An agent with too many tools (**often 20+**) struggles to select the
> appropriate one."
> — [When to use multi-agent systems](https://claude.com/blog/building-multi-agent-systems-when-and-how-to-use-them)

The same source gives three diagnostic signals. **All three are present
here:**

| signal | state at audit time |
|---|---|
| **Quantity** — 20+ tools | **50 registered** across the two servers, 2.5× the threshold |
| **Domain confusion** — tools spanning unrelated domains | static reference lookup, rendering, market pricing, title-language analytics, Reddit discourse — unrelated domains behind similar-looking names |
| **Degraded performance** — new tools hurt old tasks | tools had been added with no removals, and the test on the registered set was a subset check, so additions went unnoticed |

### The measured cost of getting it wrong

- **Tool Search Tool**, which defers loading instead of pruning:
  **Opus 4 improved 49% → 74%**; Opus 4.5 **79.5% → 88.1%**; ~85% token
  reduction. ([advanced tool use](https://www.anthropic.com/engineering/advanced-tool-use))
- **Selection accuracy under a shorter list**: Claude Sonnet 4.6 at
  **93.1% vs 87.1%**, widening to **76.8% vs 60.9%** on harder queries.
  An RL policy matched the coverage of a 50-tool shortlist while showing
  **7 tools on average**.
  ([arXiv 2605.24660](https://arxiv.org/html/2605.24660v2))
- **Code-execution-with-MCP**: 150,000 → 2,000 tokens, a 98.7% cut, by
  presenting tools as code rather than definitions.
  ([code execution with MCP](https://www.anthropic.com/engineering/code-execution-with-mcp))

### The test that settles every individual case

> "If a human engineer can't definitively say which tool should be used
> in a given situation, an AI agent can't be expected to do better."
> — [Effective context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)

**Applied to the market server, it fails on the first question.** Which tool
answers "what does this brand actually sell for" — `market_price_distribution`,
`market_brand_leaderboard` or `market_sold_summary`? Two of those read asks
and one reads realized sales, and nothing in the names says which. Three
separate tools (`list_greats`, `find_greats`, `consult_great`) served one
concept.

---

## The market server's twelve, grouped by what they are

**The greats (3).** `list_greats`, `find_greats`, `consult_great`.
*One concept, three names.*

**Prices (5).** `market_price_distribution`, `market_brand_leaderboard`,
`market_seller_concentration`, `market_condition_premium`,
`market_sold_summary`. *Four read asks, one reads realized sales, and the
names do not separate them.*

**Title language (2).** `language_term_value`, `language_term_trajectory`.

**Discourse (2).** `reddit_term_trajectory`, `reddit_entity_stage`.

## The replacement: four tools

| tool | replaces | notes |
|---|---|---|
| `market_prices(view, currency, brand?)` | **5** | distribution · leaderboard · concentration · condition · sold. **Currency required** — mixed-currency blending closed by signature |
| `market_language(view, term?)` | 2 | value · trajectory |
| `market_discourse(view, name)` | 2 | term · entity |
| `greats(mode, query?)` | 3 | list · find · consult |

Every remaining tool passes the human test: one question, one tool, and the
`view` or `mode` enum says which fact comes back. The per-question functions
remain importable; only what is registered changed. The reference for the
shipped surface is [MCP_TOOLS.md](MCP_TOOLS.md).

---

## Why consolidation beats deferred loading here

Tool Search is the right answer for a *library* — hundreds of tools where
most are irrelevant to any given task. It is the wrong first move for
**50 tools that overlap each other**, because deferring an ambiguous tool
does not make it unambiguous. It hides the ambiguity until retrieval
surfaces three near-identical candidates and the model picks one.

Anthropic's own guidance orders these correctly: consolidate first
("tools can consolidate functionality, handling potentially multiple
discrete operations under the hood"), then defer what remains, keeping
**3–5 most-used tools always loaded.**

At four tools, deferral is unnecessary.

---

## The parameter discipline that makes this safe

Collapsing several tools into one is only a win if the selector parameter is
**closed and enumerated**. An open string parameter reintroduces the
ambiguity a layer down, and does it invisibly.

- Every consolidated tool takes a **literal enum**, never free text
- Invalid values return the **valid set**, per Anthropic's guidance that
  error responses should communicate actionable improvements
- Parameters named unambiguously, and `currency` required and ISO 4217, so
  a mixed-currency median cannot be requested by omission

---

## What consolidation did not prove

Consolidating changed what an agent *sees*. It proved nothing about what
happens when a route is called. Walking every enum member of every selector
afterwards found a route that took 145 seconds and two that returned 30+ KB
to answer an index question; those findings and their fixes are in
[MCP_TOOLS.md](MCP_TOOLS.md), and `tests/test_tool_routes.py` pins them.

## The honest caveat

**Every number above about this project's surface is measured; every number
about the benefit is somebody else's benchmark.** Anthropic's 49% → 74% was on
their MCP evaluations, and the arXiv figures are on BFCL and ToolBench.

The structural argument stands on its own — a surface where the author cannot
say which tool answers a question is broken regardless of what any benchmark
says. But the claim "this made the agent better" is unproven here: this
repository carries no tool-selection evaluation for the four-tool surface.
The substrate for one exists (`src/fmi/evals/harness.py`, `run_eval`, the
`evaluation_results` table); a before-and-after selection eval of roughly
thirty items is the way to know rather than believe.

---

## Sources

- [Anthropic — When to use multi-agent systems](https://claude.com/blog/building-multi-agent-systems-when-and-how-to-use-them) (the 20+ threshold and three signals)
- [Anthropic — Writing effective tools for AI agents](https://www.anthropic.com/engineering/writing-tools-for-agents) (consolidation, namespacing, description engineering)
- [Anthropic — Effective context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) (the human test; bloated tool sets as a top failure mode)
- [Anthropic — Advanced tool use](https://www.anthropic.com/engineering/advanced-tool-use) (Tool Search results; keep 3–5 loaded)
- [Anthropic — Code execution with MCP](https://www.anthropic.com/engineering/code-execution-with-mcp) (150k → 2k tokens)
- [How Many Tools Should an LLM Agent See?](https://arxiv.org/html/2605.24660v2) (chance-corrected shortlist depth; Sonnet 4.6 selection accuracy)
