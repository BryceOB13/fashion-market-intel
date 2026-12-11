# Sources — corpus snapshot, 2026-08-05

Measured **2026-08-05** with a read-only query against the production
database. The corpus itself is not distributed with this repository; the
counts are a dated measurement, not a live figure. Other documents quote
different totals because they measured earlier snapshots or filtered
populations; each says which. Project rule: no source is "done" until its
adapter docstring carries a calibration line (URL, HTTP status, byte size,
date), and a source that cannot earn one says UNVERIFIED instead.

| Source | Listings | Snapshots | Sold rows | State |
|---|---:|---:|---:|---|
| Grailed | 2,902,796 | 2,913,041 | 1,277,758 | live; daily incremental |
| Poshmark | 84,341 | 110,061 | 54,863 | live; brand-hub bulk route |
| GOAT | 8,958 | 103,978 | 0 (variant `sold_price` without `sold_at`) | live at variant grain via buy-bar |
| Vinted | 3,957 | 4,344 | 0 (by design) | live; direct HTTP works |
| SSENSE | 556 | 556 | 0 (by design) | archived retail reference; route retired |
| Mercari | 0 | 0 | 0 | **retired** — no enumerable route |
| Depop | 0 | 0 | 0 | adapter + seller-CSV import; no rows yet |

---

## Grailed — the core corpus

**Calibration line:** adapter calibrated live 2026-07-23 against
grailed.com listing pages (`__NEXT_DATA__` payload); collection runs
through the public, read-only Algolia search configuration exposed by
Grailed's frontend.

2,913,041 snapshots over 2,902,796 listings, **1,277,758 realized sales**
reaching back nine years. Sold prices are transactions; ask-side numbers
never touch them.

The daily incremental (`grailed-daily-incremental` Prefect flow) is built
so a bad day cannot pass as a good one: an oversized partition is recorded
for replanning instead of aborting the run, a `WATCHDOG:` ERROR is logged
when the watermark is older than 48h or more than 20% of planned partitions
are lost, and zero completed partitions raises `NothingCapturedError` so the
run state is Failed, not Completed. The watermark only advances on a clean
run, because the matched ask-to-sold series compounds daily and a silent gap
is the one thing that breaks it.

## Poshmark — day-one bulk, and the retail-reference feed

**Calibration line:** calibrated live 2026-07-26 against
`https://poshmark.com/brand/Levi's` — one polite GET returns 48 fully
detailed listings (~1.75 MB); robots.txt (read 2026-07-26) allows
`/brand/*`.

110,061 snapshots on day one (84,341 listings, 54,863 sold). Discipline the
route enforces: availability comes from `inventory.status`, never the
top-level `status` (which still reads "published" on a sold listing); a
sold row's amount is `sold_price` and anything else is `asking_price`,
never both; **`sold_at` stays NULL with precision "unknown" on every sold
row** because Poshmark publishes no public sale time; `original_price`
`"0.0"` is a seller-left-it-blank sentinel and becomes NULL.

**42% of snapshots (46,717 / 110,061) carry a seller-declared
`original_price`** — the raw material of the retail price ladder
(`fmi.analytics.price_ladder`, `scripts/price_ladder.py`), always labeled
`quality_tier=seller_declared`: a noisy reference, never verified MSRP.

## GOAT — variant grain via the buy bar

**Calibration line:** buy-bar route measured 2026-08-05 on
`/web-api/v1/product_variants/buy_bar_data?productTemplateId=529535`:
HTTP 200, 160 variants, 77 carrying a live ask, 158 carrying a last-sold
price. Product-page adapter calibrated 2026-07-23 against the live site.

8,958 products, 103,978 variant-grain snapshots. The route is a plain,
direct httpx GET (HTTP 200); no browser and no proxy are involved, and the
client pins `trust_env=False` so ambient proxy variables cannot change it.
robots.txt (read 2026-08-05) disallows `/search` and faceted
queries but not `/sneakers/*` or brand hubs — the only paths enumerated.

Price semantics: `lowestPriceCents` is a live ask → `lowest_ask`;
`lastSoldPriceCents` is a realized sale → `sold_price`, but GOAT publishes
the amount and not the moment, so **`sold_at` stays NULL** (which is why
the sold-row count above shows 0: no snapshot carries `status='sold'`;
realized prices live on the variant rows). `specialDisplayPriceCents` is a
retail/reference benchmark, never an ask. Route:
`scripts/goat_variant_backfill.py`.

## Vinted — direct HTTP, European womenswear depth

**Calibration line:** measured 2026-08-05 against a live product page
(plain httpx GET, no proxy, no browser): HTTP 200, 1.89 MB, exactly one
JSON-LD `Product` block carrying every needed field.

3,957 listings, 4,344 snapshots, and growing via
`scripts/vinted_backfill.py`. Status comes from `offers.availability`
(schema.org controlled values): `InStock` → active, `SoldOut` → sold,
`OutOfStock`/`Discontinued` → unavailable, **not** sold. The displayed
amount on a sold listing is what the seller ASKED — Vinted supports
offers — so `sold_price` and `sold_at` are never written from this source.
The adapter's docstring records the failure mode the JSON-LD route
prevents: search-grid CSS classes do not exist on product pages, and a
parser keyed on them emits empty rows that are indistinguishable from
success.

## SSENSE — retail reference via the Internet Archive

**Calibration line:** there is no automated origin route for ssense.com
(measured 2026-08-05); the origin is not collected. The
adapter's parse path was calibrated the same day against archived product
pages: archive.org's CDX index holds SSENSE product pages through 2025–2026
with the full `window.INITIAL_STATE` payload intact.

The archive harvest stored 556 rows and is now retired: the rows were a
median 378 days old when measured, and a retail reference has to be live to
be useful. They remain in the corpus as quality tier `archived_msrp`,
excluded from the price ladder unless named explicitly; live retail
reference now comes from brand storefronts
([`LIVE_RETAIL.md`](LIVE_RETAIL.md)). Semantics: each row is a **designer retail
price reference observed at archive-capture time**. `observed_at` is when
the archive's crawler fetched the page — never a publication time, never a
transaction time; when the payload marks a price as a markdown, the regular
retail goes to `original_price` so MSRP is never conflated with a sale
price; **no sale and no `sold_at` can ever come from here**. Pacing honors
the nonprofit: one request at a time, under 2 req/s, Retry-After honored.

## Mercari — retired, and why that is the right answer

**Calibration line: none, by design — the adapter is marked UNVERIFIED.**
No enumerable public route was found (measured 2026-08-05): the search
pages that were read contained **zero `/item/` links**, no `__NEXT_DATA__`
and no JSON-LD, with or without browser rendering. Not collected.

The limit is enumeration, not parsing: nothing has produced a single
real Mercari item URL to calibrate against. The adapter's CSS classes are
assumed from Mercari's visible design pattern, not measured, so it raises
`AdapterContractError` on parse — retirement instead of a corpus of silent
empty rows. Reopening this source requires a real item page, captured and
fixture-tested, before any code changes.

## Depop — seller-export import

**Calibration line:** import path verified against the mixed-currency
fixture (21 tests passing); no live rows because the route needs no page at
all.

The route is **a seller's own sales-CSV export** — realized sale prices
from the seller's records, a better class of evidence than anything
scraped, with no access question. `import_sales_csv()` derives
`sold_at_precision` rather than assuming it, preserves per-row currency,
hashes buyer usernames, and returns unmappable rows as errors instead of
dropping them. To use it, export the CSV from the seller account and run
the import. Page capture is not used for this source.
