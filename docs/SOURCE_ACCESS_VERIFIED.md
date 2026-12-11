# Source access survey, measured 2026-07-24

The first access survey, taken before any bulk route was built. Every line
was measured on 2026-07-24 with a plain HTTP client or an ordinary browser.
Nothing is estimated unless labeled ESTIMATE. Access posture changes, so
treat this as a dated measurement; the current per-source routes are in
[`SOURCE_STATUS.md`](SOURCE_STATUS.md).

## Route per source, as surveyed

| Host | Route the survey found | Used automatically |
|---|---|---|
| poshmark.com | robots-allowed `/brand/*` pages, plain HTTP (1.7MB) | **yes, primary bulk path** |
| vogue.com | plain HTTP article pages (2.3MB), within robots.txt | yes, cultural evidence |
| archive.org (Wayback) | public CDX and replay APIs | yes, archive snapshots |
| api.ebay.com | official API, needs OAuth | yes once credentials exist |
| grailed.com | public, read-only search configuration | yes, read-only search route |
| therealreal.com | no automated route | no |
| depop.com | no automated route | no; seller export or human-in-the-loop |
| goat.com | no automated page route at survey time | later: a public variant endpoint (see `SOURCE_STATUS.md`) |
| vestiairecollective.com | no automated route | no; human-in-the-loop only |

Where the survey found no automated route for a source, it recorded that
and built no page route for it. The Grailed flow, added later, has two routes
(see [`CAPTURE_STANDARD.md`](CAPTURE_STANDARD.md), "Access stance").

## Poshmark bulk path, the primary volume source

Verified with plain HTTP, no browser required.

- `GET https://poshmark.com/brand/<Brand-Slug>` returns 200 and embeds
  `window.__INITIAL_STATE__`.
- `$_brand.gridData.data` is an array of **48 fully detailed listings**.
- Pagination: `?max_id=N` behaves as a **page index**, not an opaque cursor.
  `max_id=2` and `max_id=3` each returned 48 listings with different ids.
  `?page=2` is NOT the pagination parameter (it returned page 1 content).
- `gridData.more.total` reported **5000** for Moschino-Women, Supreme-Men and
  Nike-Men. This is a search-index ceiling, not the brand's true inventory, so
  roughly 104 requests reach the maximum retrievable set per brand slug.

Per-listing fields verified present and real (Moschino-Women, first row):

| field | real value observed |
|---|---|
| id | 24-character hex string |
| title | seller-written title, brand repeated in the text |
| brand | `MOSCHINO` (all caps, needs case normalization) |
| price_amount | `{"val": "1310.0", "currency_code": "USD"}` |
| original_price_amount | `{"val": "1708.94", ...}` |
| created_at / first_published_at | `2026-07-14T17:55:50-07:00` (exact ISO, so precision 'exact' is correct) |
| status | `published` (all 48 rows) |
| inventory.status | `available`, with `status_changed_at` |
| inventory.size_quantities[] | `quantity_available`, `quantity_reserved`, `quantity_sold` |
| condition | `nwt` |
| size / size_obj | `OS` / structured |
| department / category / category_v2 | structured objects |
| colors | `[{"name": "Gray", "rgb": "#929292"}]` |
| comment_count / like_count / aggregates | engagement snapshot values |
| creator_username | seller handle |

Observed price spread in one request: n=48, min $20, median $255, max $2,500.

### Two traps that would have become bugs

1. **The visible "N listings" text is NOT a per-brand count.** It read
   `365 listings` identically for Moschino-Women, Supreme-Men, Nike-Men and
   Rick-Owens-Men, including for a slug that returned zero results. It is
   template text. Do not use it as a supply census the way the Grailed
   `ListingsCount` value legitimately is.
2. **`quantity_sold` is a cumulative count, not a sale event.** It carries no
   per-sale price and no per-sale time. It is a legitimate demand signal but
   must never be converted into `sale_events` rows, per the workbook rule that
   asks, supply and explicit sales stay separate facts.

### Other observed behavior

- Slug correctness matters: `Rick-Owens-Men` returned 0 listings and
  `nexus_total` 0, so the brand catalog cannot be guessed from display names
  alone and needs validation against real responses.
- `Chanel-Women` returned no parseable state during a burst of four requests
  spaced four seconds apart. Treat a missing state as a soft failure, back off,
  and never retry it as content.
- Poshmark robots.txt allows `/brand/*`. It disallows `/search`, `/listings`,
  `/api`, `/mapp`, `/canvas`, `/amp`, `/create-listing`, `/edit-listing/*`, and
  the `/listing/*/like|unlike|comment|buy|guest_buy|interaction/users` action
  paths. Individual `/listing/<slug>` pages are not disallowed. Enumeration via
  `/search` is therefore off limits, which is exactly why `/brand/*` is the
  path used.

## Volume arithmetic

MEASURED inputs: 48 listings per request, about 104 requests to exhaust one
brand slug's retrievable set.

| pacing | listings/hour | listings/day |
|---|---|---|
| 1 request / 2s | 86,400 | 2,073,600 |
| 1 request / 5s | 34,560 | 829,440 |
| 1 request / 10s | 17,280 | 414,720 |

ESTIMATE, depends on catalog size: 500 validated brand slugs at the 5,000-row
ceiling is about 2.5M listing observations for a full sweep, roughly 52,000
requests, roughly 29 hours at one request every two seconds or 72 hours at one
every five.

Practical daily shape: refresh the first few pages of every brand daily to
capture new inventory (500 brands x 3 pages = 1,500 requests, about 72,000
listings), and run the deep sweep weekly. That keeps active listings current
without refetching everything.

## What page-based capture cannot do

Whole-site collection by page loads. Measured: a Grailed hub page caps at 40
cards with no working pagination, so 2M listings would need about 50,000
human page loads, roughly 208 hours of human work. Page-based capture of
Grailed, Depop and Vestiaire therefore stays a human-in-the-loop panel of a
few thousand listings per day. Corpus-scale Grailed coverage came later,
from the read-only search route described in
[`GRAILED_ENGINE.md`](GRAILED_ENGINE.md).
