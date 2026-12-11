# Capture standard

The workbook's Collection Standard sheet (`spec/collection_standard.json`) defines 18 mandatory controls for every capture run. This document lists each control, its acceptance evidence, and where it is implemented in this codebase.

## Access stance

Three points frame everything below:

- **An access-denied response or challenge page is never parsed and never retried as content.** The HTTP clients raise on it (`fmi.capture.apis.raise_for_access` raises `AccessBlockedError` on 401/403; `fmi.capture.rate_limit` raises `StopRoute`), the run is recorded with a `blocked` result status, and the browser capture's classifier records a challenge page as a failed observation.
- **Which controls apply to which Grailed route.** The Grailed flow has two routes to the same public pages. The *search route* (`fmi.capture.apis.grailed_algolia`) uses the public read-only search configuration, is paced by a per-client delay or a limiter shared across workers, honours Retry-After on 429, and raises `AccessBlockedError` on 401/403. The *browser route* (`fmi.capture.fallback`) renders the pages in Chromium through Playwright with a fixed inter-request delay; it applies the page classification of control 5 (a page that is not content becomes an error record and is never parsed) and does not pass through the scope registry of control 1 or the `DomainRateLimiter` that implements control 12. Both routes accept optional operator-configured proxy egress (`FMI_PROXY_URL` / `FMI_PROXY_LIST`); with a proxy list configured the browser route moves to the next entry every 50 requests. `fmi.orchestration.prefect_flows` uses the search route by default and selects the browser route for a partition when the search client raises `AccessBlockedError`. The "Implemented in" lines below name the modules that implement each control; a route is covered by a control only where it uses those modules. See [GRAILED_ENGINE.md](GRAILED_ENGINE.md) for the browser context's configuration.
- **Official API or authorized export takes precedence.** When a sanctioned API or an authorized export covers a field, it is the system of record. Rendered pages may verify visual presentation but must never silently override authoritative values; conflicts produce a reconciliation row carrying both values and their provenance (control 18).

## The 18 controls

### 1. Scope gate
Before navigation, classify the source URL as official API, authorized export or account, permitted public page, archive, or local data.
**Acceptance evidence:** no browser run begins without an allowed access basis recorded in `capture_runs`.
**Implemented in:** `fmi.capture.scope_gate.classify_url` (deny by default; anything not in the reviewed registry is refused), recorded by `fmi.capture.envelope`.

### 2. Pinned runtime
Pin the Playwright package, browser engine and exact browser build in the lockfile or container.
**Acceptance evidence:** `playwright_version`, `browser_engine` and `browser_version` recorded on every page-capture run.
**Implemented in:** `fmi.capture.browser` (reads the pinned versions at run time), `fmi.capture.envelope.CaptureRunRecord` (these fields are mandatory when `capture_method` is `playwright_page`).

### 3. Deterministic context
Fixed locale, timezone, viewport, device scale factor, color scheme and default browser UA for the run.
**Acceptance evidence:** the recommended baseline is Chromium, 1440x1200, deviceScaleFactor 1, en-US, America/New_York, light color scheme; changes go through a versioned profile only.
**Implemented in:** `fmi.capture.browser` (the baseline profile is the default and profiles are versioned objects).

### 4. Identity and session
Clean anonymous context unless an authorized account is necessary; authorized storage state is separately managed and never embedded in the workbook or repo.
**Acceptance evidence:** profile name and whether authentication was used are recorded; no unrelated account data is collected.
**Implemented in:** `fmi.capture.browser` (anonymous context default), `fmi.capture.envelope` (profile and auth fields).

### 5. Navigation
Navigate only to configured source URLs; save requested URL, final URL, status and canonical link.
**Acceptance evidence:** access failures are recorded as failed observations; an error or challenge page is never misclassified as content.
**Implemented in:** `fmi.capture.browser` (URL allowlisting via the scope gate, result status classification), `raw_observations` columns for requested and final URLs.

### 6. Wait policy
Wait for DOMContentLoaded plus a source-specific stable content selector, then a short bounded quiet period.
**Acceptance evidence:** never rely on networkidle alone, because analytics and ads can stay active indefinitely.
**Implemented in:** `fmi.capture.browser` (per-source stable selector, bounded quiet period, no networkidle dependence).

### 7. Lazy content
Scroll deterministically in bounded increments to load listing images and details, then return to top before the screenshot.
**Acceptance evidence:** maximum scroll count and time are set; pages that never stabilize are logged.
**Implemented in:** `fmi.capture.browser` (bounded scroll loop with stabilization logging).

### 8. Artifact bundle
Save raw HTML, visible text, JSON-LD or structured data, full-page screenshot, response metadata and extracted JSON.
**Acceptance evidence:** SHA-256 computed for each payload and written atomically before the observation is marked successful.
**Implemented in:** `fmi.capture.artifacts` (temp file plus os.replace per payload; `manifest.json` is written last and its presence marks success; hashes map to `raw_observations.content_sha256` and path columns).

### 9. Extraction
Prefer stable labels, semantic roles, JSON-LD and explicit page text; store source-native labels beside normalized fields.
**Acceptance evidence:** selectors live in a versioned per-source adapter; missing fields remain null, never guessed.
**Implemented in:** `fmi.capture.adapters.base` (JSON-LD first, then labeled visible text, then narrow class-based regexes; raw fields preserved beside normalized ones) and each per-source adapter.

### 10. Dates
Capture raw date and relative-time text plus the browser observation time before parsing.
**Acceptance evidence:** uncertainty is represented with precision and interval fields; an exact `sold_at` requires explicit source support.
**Implemented in:** `fmi.normalize.dates` (precision-aware parsing), `fmi.capture.adapters.base` (page adapters never emit `sold_at`; a sold state without a source-supplied time leaves it NULL with precision `unknown`).

### 11. Prices
Capture the label, numeric value, currency and context together.
**Acceptance evidence:** ask, original or retail, previous, sold, lowest ask and highest bid are distinguished, never conflated.
**Implemented in:** adapter price extraction (label plus value plus currency captured as a unit), `fmi.normalize.currency`, separate canonical columns per price kind, and the fact separation rule (`sold_price` only with an explicit sold status).

### 12. Rate and concurrency
One page at a time per domain with a conservative delay; honor published limits and Retry-After.
**Acceptance evidence:** a 403 or challenge is a stop condition for that route, not a signal to rotate identity or evade controls.
**Implemented in:** `fmi.capture.rate_limit.DomainRateLimiter` (per-domain serialization and delay, Retry-After parsing, `StopRoute`), `fmi.capture.apis.raise_for_access`.

### 13. Retries
Retry only transient network and 5xx failures, with a small bounded count and backoff.
**Acceptance evidence:** 429s are never hammered; deferral follows Retry-After; challenge pages are never retried as if they were content.
**Implemented in:** `fmi.capture.rate_limit` (bounded retry policy), `fmi.capture.apis.RateLimitedError` (carries the parsed Retry-After seconds).

### 14. Validation
Require source ID, final URL, observation time, status classification and at least one identity field before accepting a row.
**Acceptance evidence:** source-specific invariants, enum checks, currency checks and price-label checks all run.
**Implemented in:** `fmi.capture.imports.intake_csv.validate_rows` (the intake gate), controlled-value enforcement via `fmi.vocab.controlled_values`, pydantic model validators in `fmi.models`.

### 15. Consistency sample
Recapture at least 5 percent of pages in the same pinned profile and compare normalized fields and content hashes.
**Acceptance evidence:** differences must be explainable by a real page update, localization, or selector drift.
**Implemented in:** artifact content hashes (`fmi.capture.artifacts`) make the comparison deterministic; the recapture scheduling itself is an operational procedure that belongs to orchestration (scaffolded, see ARCHITECTURE.md on Dagster).

### 16. Human QA
Review ambiguous statuses, collection links, brand and designer resolution, non-inventory posts and sold-date uncertainty.
**Acceptance evidence:** reviewer, reviewed_at, decision and notes are stored.
**Implemented in:** the intake template's `review_status`, `reviewer` and `reviewed_at` columns (validated by `fmi.capture.imports.intake_csv`), plus confidence fields on links so low-confidence records can be queued for review.

### 17. Change control
Any selector, browser profile or normalization change increments the adapter version and triggers fixtures and evals.
**Acceptance evidence:** old raw artifacts are kept so historical rows can be re-derived without re-fetching.
**Implemented in:** `ADAPTER_VERSION` class constants on every adapter (`fmi.capture.adapters.base` stamps `adapter=<source>:<version>` into row notes), versioned browser profiles, versioned normalization tables in `fmi.normalize`, and immutable artifact bundles.

### 18. API/export precedence
When an official API or authorized export covers a field, it is the system of record; Playwright may verify visual presentation but must not silently override authoritative values.
**Acceptance evidence:** conflicts produce a reconciliation row with both values and provenance.
**Implemented in:** `fmi.capture.scope_gate` (access-basis classification puts API and export first), `fmi.capture.apis` (official clients for eBay, StockX, Exa), `fmi.capture.imports` (authorized Depop sales export, local Reddit archive); reconciliation rows carry both values with their capture provenance.
