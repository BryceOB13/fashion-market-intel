# Harvest runbook

This is the operating manual for collecting resale data with this system. It assumes you want to do this in about fifteen minutes a day, or one longer sitting a week, and that you do not want to think about the internals while you do it.

Read the first section once. After that, the daily loop and the weekly loop are the whole job.

## Where this loop fits

Several sources have calibrated automated routes, each with its calibration
recorded in [`SOURCE_STATUS.md`](SOURCE_STATUS.md). The human-in-the-loop
(HITL) loop in this document covers page-level capture for sources that have
no automated page route.

| Source | Route | Entry point |
| --- | --- | --- |
| Grailed | Public Algolia search config; daily incremental + backfill on Prefect | `grailed-daily-incremental` flow (`fmi.orchestration.prefect_flows`) |
| Poshmark | Brand-hub GET, 48 detailed listings per page (allowed by robots.txt) | `scripts/poshmark_backfill.py` |
| GOAT | Public variant endpoint, plain direct httpx GET | `scripts/goat_variant_backfill.py` |
| Vinted | Plain GET of product pages, JSON-LD parse | `scripts/vinted_backfill.py` |
| Brand storefronts | Shopify public product JSON | `scripts/live_retail_harvest.py` |
| Depop | Seller's own sales-CSV export, no page needed | `import_sales_csv()` |
| Mercari | None. Retired: no enumerable route. | none |

A Playwright browser collector family also exists (`src/fmi/capture/fallback/`).
It is the Grailed flow's second route to public pages; see [`GRAILED_ENGINE.md`](GRAILED_ENGINE.md) and
[`CAPTURE_STANDARD.md`](CAPTURE_STANDARD.md) for exactly what it does. It is
separate from the loop in this document and none of the rules below describe
it.

## Why the human-in-the-loop path exists

Surveyed 2026-07-24 ([`SOURCE_ACCESS_VERIFIED.md`](SOURCE_ACCESS_VERIFIED.md)):
the survey found no plain-HTTP page route for Grailed and Depop listing pages,
so in this loop a person loads them and nothing here fetches them
automatically.

So page-level capture is built this way: **you are the fetcher, and the tool is the planner and the librarian.**

- The tool decides which pages matter, in what order, and how often they should be revisited.
- You open those pages in your own ordinary browser, exactly as any visitor would. If you happen to be signed in to your own account, say so at ingest time (step 4) so the run records it.
- You save the page. The tool ingests the saved HTML, classifies it, parses it with the same adapters an automated path would use, writes the artifact bundle with hashes, and records the run.

Everything downstream (observations, listings, snapshots, clusters, price tiers) is identical whichever path produced the page. The only thing that differs is who performs the page load.

## One-time setup

```bash
cd fashion-market-intel
mkdir -p data/inbox
```

Use the project environment:

```bash
uv run fmi --help
```

Everywhere below, `fmi <command>` means `uv run fmi <command>`.

Seed the queue with the designers you actually care about. Hub pages only, on purpose:

```bash
fmi queue-seed-grailed --designer rick-owens --designer palace --designer raf-simons
```

## The daily loop

### 1. Ask what to open

```bash
fmi queue-next --limit 10
```

You get a numbered worklist. Each entry shows the URL, whether it is a hub or an item, its priority, the entity hint, when it was last captured successfully, and one line of why it is on the list.

### 2. Open those URLs in your own browser

Open them normally. Same browser you always use, same session, nothing special. Scroll a hub page far enough that its grid has actually rendered before you save it, because the grid loads as you scroll and an unscrolled save contains almost no listings.

### 3. Save each page into the inbox

In Chrome or Safari: `File > Save As`, choose **Web Page, Complete** (or **Page Source**, either works), and save into `data/inbox/`.

The tool needs to know which URL a saved file came from. It figures that out in this order:

1. A `--url` you pass on the command line (single file only).
2. A sidecar file next to the page with the same stem: `mypage.url` or `mypage.json` containing the URL.
3. The page's own `<link rel="canonical">` tag.

Most Grailed and GOAT pages carry a canonical link, so usually you save and you are done. When a file comes back refused for want of a URL, write the sidecar and ingest again:

```bash
echo "https://www.grailed.com/listings/94381164-palace-posh-knit-navy" > data/inbox/mypage.url
```

### 4. Ingest

```bash
fmi hitl-ingest --path data/inbox --profile my-daily-chrome --authenticated
```

`--profile` records which browser profile produced the pages, and `--authenticated` records that you were signed in. Both are provenance fields on the run, required by the capture standard's identity control. Omit `--authenticated` if you were not signed in. The tool itself never signs in anywhere and holds no account credentials; a signed-in save is still a page from an authenticated session, which is why the flag exists and why those runs stay distinguishable from anonymous ones.

You get one block per page: the outcome, the listing id if one was parsed, the content hash, and what happened to the matching queue row.

The outcomes mean:

| outcome | what it means | what to do |
| --- | --- | --- |
| `success` | Parsed and stored as a new observation. | Nothing. |
| `unchanged` | Byte-identical to a page already observed. No duplicate row written. | Nothing. The refresh interval for that URL widens automatically. |
| `challenge` | The page you saved was an access challenge, not content. | Stop that route. See below. |
| `error` | No usable source URL, or an unknown host. | Add a sidecar `.url` file, or drop the file. |
| `validation_failed` | The page parsed into a row that fails the schema contract. | Report it. This is a bug worth seeing. |

### 5. After a hub page, harvest its links

A hub page's value is the item URLs it shows. Feed a saved hub back in:

```bash
fmi hitl-discover --path data/inbox/processed/2026-07-26/rick-owens.html --entity rick-owens
```

This reads only the anchors already present in the HTML your browser rendered. It makes no request of its own and it never guesses listing ids. It reports how many URLs it found, how many were new, and how many were already queued.

Then loop back to step 1.

## The guided version of the same loop

If you would rather be walked through it:

```bash
uv run python scripts/hitl_session.py --watch
```

It prints the worklist, waits for you to save pages, ingests the inbox, closes the queue rows, reprints what is left, and finishes with cluster assignment and a pricing summary. Press `q` at the prompt to stop.

`fmi hitl-session --watch` runs the same thing through the CLI.

The script is safe to schedule, because with `--once` it never prompts and never waits:

```bash
uv run python scripts/hitl_session.py --once --inbox data/inbox --limit 10
```

Scheduled runs only ingest what you already saved. Nothing in this script fetches a page, so a cron entry cannot turn into automated fetching. In `--watch` mode without a terminal it polls the inbox every `--interval` seconds instead of prompting, for at most `--passes` passes; `--interval 0` makes it ingest once and finish.

Ingested and blocked pages are moved to `data/inbox/processed/<date>/` so the next pass does not re-observe them. A page that came back `error` stays in the inbox, because that usually means it needs a sidecar `.url` file before it can be ingested again. `--keep-files` turns the archiving off.

## The weekly loop

```bash
fmi queue-requeue-due                 # promote captured pages whose refresh time arrived
fmi queue-stats                       # where the frontier stands, and any open breaker
fmi queue-next --limit 20             # this week's worklist
# ... capture and ingest as above ...
fmi clusters-build --as-of 2026-07-26
fmi pricing-tiers --as-of 2026-07-26
fmi pricing-migration --as-of 2026-07-26 --lookback-days 90
fmi pricing-archive --as-of 2026-07-26 --archive-before-year 2010
```

## What the queue priorities mean

Priority is a plain number, high first. Two conventions carry all the meaning:

- **Hub pages are seeded at 100.** One hub capture yields many item URLs, so a hub is always worth your next click.
- **Items discovered from a hub start at 10.** They are the actual data, but each one is one row.

Anything you add by hand defaults to 0, so it sits under both unless you raise it:

```bash
fmi queue-add --source Grailed --kind item --priority 50 \
  --url https://www.grailed.com/listings/94381164-palace-posh-knit-navy
```

Re-seeding is safe. The queue is unique on URL, and re-enqueueing an existing URL only ever raises its priority; it never duplicates the row, resets its history, or disturbs a row in flight.

`queue-add --file urls.txt` reads one URL per line and ignores `#` comment lines.

### States

`pending` is claimable now. `in_flight` was handed out to you and is waiting for its page. `done` succeeded and has a next refresh time. `failed` hit a transient problem and is deferred on an exponential backoff. `blocked` was not content (a challenge or 403) and will not be handed out again by anything automatic. `skipped` was retired by policy, for instance because robots disallows it.

`queue-stats` prints the counts by state overall and per source, plus each source's circuit breaker. An **OPEN** breaker means that source's recent attempts failed repeatedly. Stop capturing it and come back later.

## What to do when a page comes back as a challenge

This is the important one.

A challenge page, an interstitial, or a 403 is a **stop condition for that route**. Concretely:

1. The page is recorded as a failed observation. Its evidence bundle is kept, because the outcome is a fact about the route, but it is never parsed as content.
2. The queue row moves to `blocked` and stops being offered.
3. **Do not save that same page again and re-ingest it.** Re-ingesting a challenge page just records another one.
4. **Do not re-attempt it in this loop.** Not with a different browser profile, not through another network path, not by completing the check on the tool's behalf. (The automated Grailed flow's browser route is a separate mechanism with its own documentation in [GRAILED_ENGINE.md](GRAILED_ENGINE.md); it is not part of this workflow.)
5. Move on to a different target. That is the whole remedy.

If the situation genuinely changes later, for example the site's stance changed, or you are now sitting in front of a session where the page loads normally for you as an ordinary visitor, reopening the route is an explicit human decision and it gets recorded as one:

```bash
fmi queue-unblock --url https://www.grailed.com/listings/111-alpha-tee \
  --reason "loads normally in my own session again on 2026-08-02"
```

That command changes nothing about how the page is fetched. You still open it yourself.

## How to read the pricing output

`fmi pricing-tiers` puts each entity into a price tier as of a date, computed from the listings and sales observed up to that date and nothing later. It is the snapshot: where things sit now.

`fmi pricing-migration` compares the tier as of your date against the tier a window earlier (`--lookback-days`, default 90). Upward movement is a brand whose asks and realized prices are climbing relative to the rest of the set; downward movement is the opposite. Migration is the signal you actually act on, because a tier by itself only tells you where something already was.

`fmi pricing-archive` measures the archive premium: what older production (before `--archive-before-year`, default 2010) commands against comparable current production. A large premium means the demand is for the specific old thing, not for the label.

All three are point in time. Passing `--as-of` a past date gives you the answer as it would have read on that date, using only what had been observed by then, which is what makes a backtest meaningful.

`fmi clusters-build` groups entities that behave alike before you read any of that, so a tier or a migration can be read against a peer group instead of against the whole market.

## Where things live

| Path | What it is |
| --- | --- |
| `data/inbox/` | Where you save pages. The tool watches it. |
| `data/inbox/processed/<date>/` | Pages already ingested, moved out of the way. |
| `data/artifacts/<Source>/<date>/<observation>/` | The immutable evidence bundle: raw HTML, visible text, hashes. |
| `data/fmi.duckdb` | The database: observations, listings, snapshots, queue, runs. |

Override any of them with `FMI_DATA_DIR`, `FMI_ARTIFACTS_DIR` or `FMI_DUCKDB_PATH`.

## Access policy

The system may interact with publicly exposed, read-only search APIs (such as the
Algolia search endpoint served by Grailed's frontend) for market data collection.
Such endpoints are accessible without any authentication or agreement beyond what a
normal browser session provides. All other internal, credential-protected, or
private APIs remain out of scope unless explicitly documented. Collection must
respect the platform's robots.txt and reasonable rate limits.

## Related documents

- `docs/CAPTURE_STANDARD.md` lists the 18 capture controls and where each is enforced.
- `docs/ARCHITECTURE.md` describes the layers this feeds.
- `docs/GRAILED_ENGINE.md` describes direct search, partitioning, merging and scheduling.
- `docs/SHEET_MAP.md` maps every workbook sheet to the code that implements it.
