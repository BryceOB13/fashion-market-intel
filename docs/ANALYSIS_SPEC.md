# Analysis spec: four instruments, one routing discipline

**Prepared:** 2026-08-05 · **Empirical half:** `scripts/analysis_battery.py`
(run it; numbers below are the 2026-08-05 snapshot and go stale by design)

## The finding this spec is built on

The four sources are not four samples of one market. They are four
instruments measuring nearly disjoint things, and almost no capability
exists twice:

| capability | Grailed | Poshmark | GOAT | Vinted |
|---|---|---|---|---|
| the question it answers | **when** | **who wants it** | **what it's worth** | **where the floor is** |
| sold price | 1.26M (sold rows with a positive sold price) | ~10k | ~11k | none |
| sold **time** | **1.26M** | none | none | none |
| seller's original price | none | **41.6%** | none | none |
| engagement (likes/comments) | none | **100%** | none | none |
| SKU identity + bid/ask same row | none | none | **100%** | none |
| market structure | one-of-one | one-of-one | **fungible SKU** | one-of-one |
| skew | menswear 85% | **womenswear 95%+** | sneakers | EU mass |

**Routing rule: a question goes to the instrument that can answer it,
and a question no instrument can answer gets refused, not approximated.**

## Standing refusals (each is a test, not a guideline)

1. **Never pool sources into one statistic.** Median ask runs $16
   (Vinted) to $409 (Grailed) — a pooled number measures platform mix.
2. **Never compare ask and sold distributions as a "spread"** unless
   matched on the same listing. Only GOAT carries both on one row;
   Grailed needs a self-join over `observed_at`; on Poshmark it is
   impossible in principle (active and sold are different listings).
3. **No time-series on any source but Grailed.** Nobody else publishes
   a sale time, and an invented `sold_at` is worse than none.
4. **Latest snapshot per listing** wherever status matters — repeat
   observations otherwise weight listings by how often they were observed.

## The 2026-08-05 snapshot (battery output, quoted not paraphrased)

**Term premiums, project method, Poshmark womenswear** (per-brand
median with/without on sold, ≥8 both sides — same method as the
Grailed priors, so the comparison is real):

| term | Poshmark (womenswear) | Grailed prior (menswear) |
|---|---|---|
| satin | **1.188x** (6 brands) | — |
| linen | **1.132x** (10 brands, 616 sold) | — |
| mesh | 1.063x (2 brands — thin) | — |
| lace | 1.014x (7 brands) | — |
| sleeveless | 0.910x | 0.836x |
| ribbed | 0.842x | 0.938x |
| crop | 0.835x (14 brands) | — |
| tank (prior) | — | 0.764x |

Read: **on the womenswear platform, fabric words carry premiums and
cut words carry discounts.** Satin and linen are paid for; crop and
ribbed are discount markers at the $30 median. The sleeveless penalty
is *smaller* where women shop (0.910 vs 0.836) — the menswear corpus
was overstating it.

**Engagement → conversion, first fitted weight (Poshmark, PROVISIONAL
— likes accumulate over lifetime; actives are right-censored):**

| likes | n | sold |
|---|---|---|
| 0 | 13,561 | 15.0% |
| 1–2 | 8,181 | 54.4% |
| 3–5 | 4,577 | 71.1% |
| 6–10 | 3,116 | 77.8% |
| 11+ | 2,908 | 81.1% |

The first like is the signal: 0 → 1–2 is **+39 points** of conversion;
everything after is diminishing. Any demand score built on this uses
these buckets, refit per the protocol below — not asserted constants.

**Markdown clearing (Poshmark):** Women's sold clears at **0.338x** the
seller's stated original (n=5,983); Men at 0.393x. A pricing prior for
anything sold into that channel.

**Condition ladder (GOAT, matched product+size, refreshed):**
used = **0.698x** new (292 pairs — stable, was 0.701 at half the data);
new_with_defects = **0.955x** (236 pairs — the earlier 0.826 was a thin
read; with data, box/defect damage barely prices. Condition premium is
about *wear*, not packaging.)

**Liquidity by price band (Grailed, n=1.26M):** median days-to-sell is
**17–22 days across every band** — $150–400 is actually the *fastest*
(17d). Price does not buy illiquidity here; the market clears grails
about as fast as basics. p90 ~120–180 days everywhere.

## Weight-fitting protocol

1. **Every weight traces to a battery section and a fit date.** No
   constant enters a composite score without naming the query that
   produced it.
2. **Refit triggers:** backfill completion, then weekly on
   the daily incremental. Rerun the battery; diff the fits; a weight
   that moved >10% relative gets a note in the log.
3. **Censoring discipline:** the engagement fit stays PROVISIONAL until
   a repeat-observation cohort exists (12k+ Poshmark listings already
   carry repeats; ~2 weeks of daily revisits makes a proper
   observed-then-sold cohort). At that point fit conversion *per unit
   time*, which removes the lifetime-accumulation bias.
4. **Cluster-scoped expertise:** analytical framing follows the
   cluster. Hype/scarcity mechanics (Fujiwara, Nigo) are GOAT-scoped;
   archive-value patience (Simons, Margiela) is Grailed-scoped;
   emulation/trickle-down (Veblen, Simmel) is Poshmark-scoped;
   saturation/circularity (Westwood, Edelkoort) is Vinted-scoped.
   W. David Marx spans clusters — diffusion *between* platforms is his
   lane, and the Grailed→Poshmark lag test (both have `listed_at`) is
   the first measurable diffusion question.

## Open questions the corpus can now answer (queue)

- **Sell-through rate** — needs repeat observations; forming now
  (12,489 Poshmark, 2,124 GOAT listings with repeats). The single most
  commercially important number; no source can answer it today.
- **Grailed→Poshmark diffusion lag** on a term/silhouette — both carry
  `listed_at`; run once Poshmark has 90+ days of history.
- **Platform premium, brand held constant** — battery section C runs
  it (Levi's/Nike/Adidas/Carhartt); becomes decisive once the overlap
  set is deliberately collected.
- **Size-scarcity curves beyond sneakers** — GOAT-only until another
  variant-grain source exists.
