# Refresh cadence for the human-in-the-loop panel

Measured 2026-07-24. Every number here was verified, not estimated. This
document covers the page-level, human-in-the-loop capture path
([`HARVEST_RUNBOOK.md`](HARVEST_RUNBOOK.md)); corpus-scale Grailed coverage
runs separately through the read-only search route in
[`GRAILED_ENGINE.md`](GRAILED_ENGINE.md). Read this before planning panel
coverage, because it determines what questions a panel can and cannot answer.

## The hard constraints

1. **Listing pages on Grailed and Depop are loaded by a person in this
   path; nothing here fetches them automatically.**
2. **A Grailed hub page renders a hard maximum of 40 listing cards.**
   Verified on `/designers/palace` (9.6k total listings): `?page=2`
   returns byte-identical content, scrolling to the bottom six times
   loads nothing further, and the visible "Show More" control does not
   extend the listing grid.
3. **A logged-out session hits an auth modal** that intercepts clicks
   after a few listing views, so clicking through from a hub to each item
   is not a workable loop. A person may save pages from their own signed-in
   session instead; `fmi hitl-ingest --authenticated` records that on the
   run, and the tool itself never signs in.

## The throughput unlock: hub pages, not item pages

One item page costs one page load and yields one listing. One hub page
costs one page load and yields **40 listings plus a supply census**.
Verified field coverage across all 40 cards on the real Palace hub:

| Field | Cards carrying it |
|---|---|
| listing id, brand, size, title, current ask, posted time | 40 of 40 |
| original ask and percent off | 23 of 40 (the discounted ones) |
| `ListingsCount` for the whole hub ("9.6k Listings") | 1 per page |

That is a **40x** improvement per human page load, and it carries exactly
the fields the trend metrics need: active supply, ask distribution, price
tiers, cluster keys (brand + size + title), and day-over-day movement.

What a grid card does **not** carry: condition, seller, location, exact
timestamps, description, materials. Those stay NULL and are never guessed.
Item-page capture enriches only the listings worth the extra cost.

## Coverage comes from breadth, not pagination

Since a hub caps at 40 cards, coverage scales by visiting many narrow
hubs. Available hub families, all verified present:

- `/designers/<slug>` for thousands of designers
- `/categories/<slug>` for 40+ categories (tops, denim, outerwear,
  bombers, sweaters-knitwear, and so on)
- `/designers/<slug>/<category>` crossed hubs, which narrow the cohort
  and sharpen the price distribution

`fmi.capture.adapters.grailed_grid.hub_urls(designers, categories)` builds
this catalog for the fetch queue.

## The arithmetic

Two separate signals, with very different costs:

**Tier 1, supply census (cheapest).** One hub page load gives that
cohort's total active listing count. 100 hub loads = 100 authoritative
per-cohort supply numbers per day. This alone supports supply trend,
supply acceleration, and relative-scarcity ranking.

**Tier 2, price panel (40 rows per load).**

| Hub loads per day | Listing observations per day | Rough human time |
|---|---|---|
| 20 | 800 | 5 to 8 minutes |
| 50 | 2,000 | 12 to 20 minutes |
| 100 | 4,000 | 25 to 40 minutes |

At 50 hub loads a day you get a 2,000-observation daily panel spanning 50
cohorts, refreshed every 24 hours. That is a real daily trend signal.

**What this is not.** Palace alone has 9.6k listings; the whole site is in
the millions. A daily full-site census by page loads is impossible. This
is a **panel**, sampled repeatedly, which is how CPI,
Case-Shiller and Nielsen all work. The workbook's metrics are all defined
on cohorts, not on the full population, so a panel is the correct shape.
Do not report panel counts as if they were site-wide totals.

## What runs unattended, as surveyed

| Source | Cadence | Human needed | Status |
|---|---|---|---|
| Reddit archive (local, 67.5M comments) | any | no | connector built and verified |
| eBay Browse API | daily or better | no | client built and tested, needs credentials |
| StockX API | daily | no | client built, needs developer approval |
| Grailed hub panel | daily | yes, the page loads | grid parser built and verified |
| Depop | none | yes | adapter not live-calibrated; seller-CSV import instead |

The split at survey time: **eBay plus the Reddit archive are the
unattended sources**, and the Grailed hub panel is human-assisted. (The
Grailed search route and the other bulk routes in
[`SOURCE_STATUS.md`](SOURCE_STATUS.md) were added after this survey.)

## The daily loop

```bash
# 1. Seed or refresh the hub catalog (once, or when adding cohorts)
fmi queue-seed-grailed --designer palace --designer rick-owens

# 2. See what to open, in priority order
fmi queue-next --source Grailed --limit 50

# 3. Open those hubs in your normal browser, save each page, then:
fmi hitl-ingest --path ./data/inbox --profile my-chrome

# 4. Optionally enqueue item pages for the listings worth enriching
fmi hitl-discover --path ./data/inbox/palace.html

# 5. Build signals and read the market
fmi signals-build $(date +%F)
fmi clusters-build --as-of $(date +%F)
fmi pricing-tiers --as-of $(date +%F)
fmi pricing-migration --as-of $(date +%F) --lookback-days 90
fmi pricing-archive --as-of $(date +%F)
```

Steps 1, 2, 4 and 5 are automated. Only step 3 needs a human, and the
queue's priority ordering plus adaptive refresh (a hub whose contents keep
coming back unchanged backs off geometrically) keeps that human's 15
minutes pointed at the cohorts that are actually moving.

## Access policy

Public, read-only search routes may be collected when they are exposed to
ordinary unauthenticated page sessions and registered by the scope gate.
Private and credential-protected routes remain out of scope. A challenge
page is recorded as a failed observation in `capture_runs` and is never
parsed.
