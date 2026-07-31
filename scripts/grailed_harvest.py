"""Harvest real Grailed listing volume from designer pages, then ingest.

Grailed is the source given priority: it already has a live-calibrated
adapter (fmi.capture.adapters.grailed, __NEXT_DATA__-based). Per the
Collection Standard, discovery works by rendering a real designer page
the same compliant way as any other page capture and reading the listing
links that already appear in the rendered HTML
(GrailedAdapter.discover_listing_urls).

Each discovered listing is then reached by actually CLICKING its card on
the still-open designer page (DeterministicContext.click_through), then
navigating back (go_back) before clicking the next one, then ingested
through the same pipeline as scripts/live_capture_demo.py. This produces
a real referrer chain — designer page -> clicked listing -> back ->
next clicked listing — instead of a series of isolated direct URL hits,
which is the navigation graph a real visitor's browsing session actually
has (Collection Standard step 5). One page at a time per domain with a
conservative delay (step 12). A 403/challenge on any page stops that
route; it is never retried under a different identity.

Run:  .venv/bin/python scripts/grailed_harvest.py [designer_slug ...]
Defaults to a small set of designers if none are given.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Uses publicly accessible Grailed Algolia search endpoint.

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fmi.capture.adapters.grailed import GrailedAdapter
from fmi.capture.browser import DeterministicContext, PageClass
from fmi.capture.envelope import new_run
from fmi.capture.rate_limit import DomainRateLimiter, domain_of
from fmi.capture.scope_gate import classify_url
from fmi.config import settings
from fmi.db.connection import connect
from fmi.vocab.controlled_values import CaptureMethod

from live_capture_demo import SCOPE_REGISTRY, capture_and_ingest_via_click

DEFAULT_DESIGNERS = ["palace", "rick-owens"]
MAX_LISTINGS_PER_DESIGNER = 3


def harvest_designer_page(ctx, limiter, conn, slug: str):
    """Open one designer page (kept alive) and return (page, listing_ids).

    Returns (None, []) when the designer page itself is not content.
    listing_ids are the /listings/<id>- prefixes to click_through on,
    read from the rendered grid, not fetched separately.
    """
    url = f"https://www.grailed.com/designers/{slug}"
    access_basis = classify_url(url, SCOPE_REGISTRY)
    run = new_run("Grailed", CaptureMethod.PLAYWRIGHT_PAGE, access_basis, **ctx.runtime_metadata())
    with limiter.acquire(domain_of(url)):
        page, capture = ctx.open_page(url, "body", max_scrolls=3, quiet_ms=400)
    if not capture.ok:
        run.complete("blocked" if capture.page_class is PageClass.CHALLENGE else "validation_failed")
        run.persist(conn)
        print(f"  designer page {slug}: NOT CONTENT ({capture.page_class.value})")
        page.close()
        return None, []
    run.complete("success")
    run.persist(conn)
    urls = GrailedAdapter.discover_listing_urls(capture.html)
    # href fragments click_through can match on: the /listings/<id>-slug
    # path only, so the same link works whether or not query params
    # (Algolia tracking) are present in the rendered anchor.
    fragments = [u.split("grailed.com", 1)[1] for u in urls]
    print(f"  designer page {slug}: discovered {len(fragments)} listing URLs")
    return page, fragments


def main() -> None:
    designers = sys.argv[1:] or DEFAULT_DESIGNERS
    conn = connect(settings.duckdb_path, apply_schema=True)
    limiter = DomainRateLimiter(delay_seconds=6.0)
    total_success = 0
    total_attempted = 0

    with DeterministicContext(headless=False) as ctx:
        for slug in designers:
            print(f"\n=== Grailed designer: {slug}")
            page, fragments = harvest_designer_page(ctx, limiter, conn, slug)
            if page is None:
                continue
            try:
                for fragment in fragments[:MAX_LISTINGS_PER_DESIGNER]:
                    print(f"\n  -> click_through {fragment}")
                    total_attempted += 1
                    outcome = capture_and_ingest_via_click(
                        ctx, limiter, conn, page, fragment, "Grailed", "body",
                        domain="www.grailed.com",
                    )
                    if outcome == "success":
                        total_success += 1
                    if page.url.startswith("https://www.grailed.com/listings/"):
                        with limiter.acquire("www.grailed.com"):
                            ctx.go_back(page)
            finally:
                page.close()

    print(f"\n{total_success}/{total_attempted} listings captured and ingested "
          f"across {len(designers)} designers.")


if __name__ == "__main__":
    main()
