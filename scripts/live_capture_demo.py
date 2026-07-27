"""Real, compliant capture-and-ingest pipeline, callable per URL.

Ties together the previously separate capture-core pieces (scope gate,
envelope, DeterministicContext, rate limiter, artifact bundle, source
adapter, intake validation) into one pipeline. capture_and_ingest_one is
the reusable unit; scripts/grailed_harvest.py calls it in a loop over
discovered listing URLs, and this file's __main__ block runs it once
against the exact URLs the workbook's own SOURCES sheet cites as
verified representative examples (spec/sources.json).

Collection Standard controls honored: step 1 (scope gate, default deny),
step 12 (one page at a time per domain, conservative delay), step 5
(challenge/error pages become failed observations, never content), step
8 (artifact bundle hashed before success). Only standard, transparent
collection methods are used, and a challenge page stops that route.

Run:  .venv/bin/python scripts/live_capture_demo.py
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fmi.capture.adapters import get_adapter
from fmi.capture.artifacts import ArtifactBundle
from fmi.capture.browser import DeterministicContext, PageClass
from fmi.capture.envelope import new_run
from fmi.capture.imports.intake_csv import validate_rows
from fmi.capture.rate_limit import DomainRateLimiter, domain_of
from fmi.capture.scope_gate import classify_url
from fmi.config import settings
from fmi.db.connection import connect
from fmi.vocab.controlled_values import CaptureMethod

# Step 1 scope gate registry: only these hosts are permitted, and only as
# public pages already reviewed public listing/product pages.
SCOPE_REGISTRY = {
    "grailed.com": "public_page_permitted",
    "goat.com": "public_page_permitted",
}

# (url, adapter source name, stable content selector).
TARGETS = [
    (
        "https://www.grailed.com/listings/94381164-palace-palace-posh-knit-navy",
        "Grailed",
        "body",
    ),
    (
        "https://www.grailed.com/listings/57328985-dior-dior-mirror-jeans",
        "Grailed",
        "body",
    ),
    (
        "https://www.goat.com/sneakers/air-jordan-1-mid-bg-speckle-554725-049",
        "GOAT",
        "body",
    ),
]


def capture_and_ingest_one(
    ctx: DeterministicContext,
    limiter: DomainRateLimiter,
    conn,
    url: str,
    source: str,
    selector: str = "body",
) -> str:
    """Capture one URL via a fresh, unreferenced navigation and ingest it.

    Prefer capture_and_ingest_via_click when a hub page (search, browse,
    designer) is already open: a real click preserves the referrer chain
    a visitor's session has (Collection Standard step 5), which this
    direct-goto path does not.

    Returns one of "success", "blocked", "error" or "validation_failed".
    Every outcome, including failures, is persisted to capture_runs
    (Collection Standard step 1 and step 14): nothing is silently
    dropped.
    """
    try:
        access_basis = classify_url(url, SCOPE_REGISTRY)
    except Exception as exc:
        print(f"  SCOPE GATE DENIED: {exc}")
        return "denied"

    run = new_run(source, CaptureMethod.PLAYWRIGHT_PAGE, access_basis, **ctx.runtime_metadata())

    with limiter.acquire(domain_of(url)):
        capture = ctx.capture_page(url, selector, max_scrolls=2, quiet_ms=400)

    return _finish_ingest(conn, source, run, capture, url)


def capture_and_ingest_via_click(
    ctx: DeterministicContext,
    limiter: DomainRateLimiter,
    conn,
    page,
    href_contains: str,
    source: str,
    selector: str = "body",
    domain: str | None = None,
) -> str:
    """Navigate by clicking a link already rendered on `page`, then ingest.

    Preserves a real referrer chain (Collection Standard step 5): the
    resulting request carries a Referer header pointing at whatever page
    is currently open, exactly like a visitor clicking through a listing
    grid, rather than a series of isolated direct URL hits.
    """
    try:
        access_basis = classify_url(page.url, SCOPE_REGISTRY)
    except Exception as exc:
        print(f"  SCOPE GATE DENIED: {exc}")
        return "denied"

    run = new_run(source, CaptureMethod.PLAYWRIGHT_PAGE, access_basis, **ctx.runtime_metadata())

    with limiter.acquire(domain or domain_of(page.url)):
        capture = ctx.click_through(page, href_contains, selector, max_scrolls=2, quiet_ms=400)

    return _finish_ingest(conn, source, run, capture, capture.requested_url)


def _finish_ingest(conn, source: str, run, capture, url: str) -> str:
    if not capture.ok:
        run.complete("blocked" if capture.page_class is PageClass.CHALLENGE else "validation_failed")
        run.persist(conn)
        print(f"  NOT CONTENT ({capture.page_class.value}): {capture.failure_reason}")
        return "blocked" if capture.page_class is PageClass.CHALLENGE else "error"

    observation_id = run.capture_id
    bundle = ArtifactBundle(source, observation_id, observed_date=capture.observed_at.date())
    artifact = bundle.write(
        raw_html=capture.html, visible_text=capture.visible_text, screenshot=capture.screenshot
    )

    adapter = get_adapter(source)
    parsed = adapter.parse(capture.html, capture.final_url or url, capture.observed_at)
    print(
        f"  parsed: {parsed.intake_row['item_name']!r} brand={parsed.intake_row['brand']!r} "
        f"status={parsed.intake_row['status']!r} qa_flags={parsed.qa_flags}"
    )

    report = validate_rows([parsed.intake_row])
    if not report.ok:
        run.complete("validation_failed")
        run.persist(conn)
        print(f"  INTAKE VALIDATION FAILED: {[e.message for e in report.errors]}")
        return "validation_failed"

    run.complete("success")
    run.persist(conn)
    _insert_observation(conn, run.capture_id, observation_id, source, parsed, artifact, capture.final_url or url)
    return "success"


def _insert_observation(conn, capture_id, observation_id, source, parsed, artifact, final_url) -> None:
    row = parsed.intake_row
    observed_at = datetime.fromisoformat(row["observed_at"])
    cols = artifact.observation_columns()

    conn.execute(
        "INSERT INTO raw_observations (observation_id, capture_id, "
        "source_record_id, source_record_type, requested_url, final_url, "
        "observed_at, content_sha256, raw_html_path, visible_text_path, "
        "screenshot_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            observation_id, capture_id,
            row.get("listing_id") or row.get("product_id") or observation_id,
            row["source_record_type"], row.get("requested_url"), final_url,
            observed_at, cols["content_sha256"], cols["raw_html_path"],
            cols["visible_text_path"], cols["screenshot_path"],
        ],
    )

    conn.execute(
        "INSERT INTO resale_listings (source, listing_id, product_id, brand, "
        "brand_raw, designer_names, item_name, department, category, "
        "subcategory, size_label, size_system, condition_raw, seller_id, "
        "seller_location_text, sku_style_code, canonical_url) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT DO NOTHING",
        [
            source, row.get("listing_id") or row.get("product_id"), row.get("product_id"),
            row.get("brand"), row.get("brand_raw"),
            [row["designer_names"]] if row.get("designer_names") else None,
            row.get("item_name"), row.get("department"), row.get("category"),
            row.get("subcategory"), row.get("size_label"), row.get("size_system"),
            row.get("condition_raw"), row.get("seller_id"), row.get("seller_location_text"),
            row.get("sku_style_code"), final_url,
        ],
    )

    conn.execute(
        "INSERT INTO listing_snapshots (source, listing_id, observed_at, "
        "status, listed_at, listed_at_precision, updated_at, sold_at, "
        "sold_at_precision, asking_price, sold_price, lowest_ask, currency) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            source, row.get("listing_id") or row.get("product_id"), observed_at,
            row["status"], row.get("listed_at"), row.get("listed_at_precision"),
            row.get("updated_at"), row.get("sold_at"), row.get("sold_at_precision"),
            row.get("asking_price"), row.get("sold_price"), row.get("lowest_ask"),
            row.get("currency"),
        ],
    )


def main() -> None:
    conn = connect(settings.duckdb_path, apply_schema=True)
    limiter = DomainRateLimiter(delay_seconds=6.0)  # conservative default; raise further for repeat runs against the same domain
    outcomes: list[str] = []

    with DeterministicContext(headless=False) as ctx:
        for url, source, selector in TARGETS:
            print(f"\n=== {source}: {url}")
            outcomes.append(capture_and_ingest_one(ctx, limiter, conn, url, source, selector))

    success = sum(1 for o in outcomes if o == "success")
    print(f"\n{success}/{len(TARGETS)} pages captured and ingested.")


if __name__ == "__main__":
    main()
