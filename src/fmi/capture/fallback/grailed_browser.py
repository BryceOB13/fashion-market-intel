"""Sequential browser route for publicly rendered Grailed pages."""

from __future__ import annotations

import json
import logging
from typing import Any

from fmi.capture.fallback.browser_fallback import BrowserFallbackCollector
from fmi.capture.apis import AccessBlockedError
from fmi.capture.browser import PageClass, classify_page

logger = logging.getLogger(__name__)


class GrailedBrowserCollector(BrowserFallbackCollector):
    """Grailed-specific browser collector."""

    def extract_page_data(self, listing_url: str) -> dict[str, Any]:
        """Return the listing object from a rendered ``__NEXT_DATA__`` payload."""
        from playwright.sync_api import Error as PlaywrightError

        page = self._new_page()
        try:
            response = page.goto(listing_url, wait_until="domcontentloaded", timeout=30_000)
            status = response.status if response is not None else None
            html = page.content()
            page_class = classify_page(status, html, page.title())
            if page_class is not PageClass.CONTENT:
                return {
                    "_error": {
                        "type": "access_challenge"
                        if page_class is PageClass.CHALLENGE
                        else "error",
                        "url": listing_url,
                        "http_status": status,
                    }
                }
            page.wait_for_selector("script#__NEXT_DATA__", timeout=15_000)
            raw = page.locator("script#__NEXT_DATA__").text_content() or ""
            payload = json.loads(raw)
            listing = ((payload.get("props") or {}).get("pageProps") or {}).get("listing")
            if not isinstance(listing, dict):
                return {
                    "_error": {
                        "type": "missing_listing_payload",
                        "url": listing_url,
                        "http_status": status,
                    }
                }
            listing.setdefault("url", listing_url)
            return listing
        except (json.JSONDecodeError, PlaywrightError) as exc:
            return {
                "_error": {
                    "type": "parse_error",
                    "url": listing_url,
                    "message": str(exc),
                }
            }
        finally:
            self._close_page(page)

    def collect_page_urls(self, hub_url: str) -> list[str]:
        """Load a public hub, perform bounded scrolling, and return card URLs."""
        page = self._new_page()
        try:
            response = page.goto(hub_url, wait_until="domcontentloaded", timeout=30_000)
            status = response.status if response is not None else None
            initial_html = page.content()
            if classify_page(status, initial_html, page.title()) is not PageClass.CONTENT:
                raise AccessBlockedError(f"hub page returned an access challenge: {hub_url}")
            page.wait_for_selector('a[href*="/listings/"]', timeout=20_000)
            previous_height = -1
            stable_rounds = 0
            for _ in range(10):
                height = int(page.evaluate("document.body.scrollHeight"))
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(750)
                if height == previous_height:
                    stable_rounds += 1
                    if stable_rounds >= 2:
                        break
                else:
                    stable_rounds = 0
                previous_height = height
            html = page.content()
            if classify_page(status, html, page.title()) is not PageClass.CONTENT:
                raise AccessBlockedError(f"hub page returned an access challenge: {hub_url}")
            hrefs = page.locator('a[href*="/listings/"]').evaluate_all(
                "els => els.map(el => el.href)"
            )
            return list(dict.fromkeys(str(url).split("?", 1)[0] for url in hrefs))
        finally:
            self._close_page(page)

    # Alias for backward compatibility
    def extract_listing_data(self, listing_url: str) -> dict[str, Any]:
        """Alias for extract_page_data."""
        return self.extract_page_data(listing_url)

    def collect_listing_urls_from_hub(self, hub_url: str) -> list[str]:
        """Alias for collect_page_urls."""
        return self.collect_page_urls(hub_url)


__all__ = ["GrailedBrowserCollector"]